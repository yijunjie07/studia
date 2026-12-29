import json
import threading
import unittest
import urllib.parse
from unittest.mock import Mock

import requests

from core.auth import AuthenticationExpired, PlatformResponseError, PlatformUnavailable
from zhs.api import CaptchaRequired, ZHSApi, ZHSError
from zhs.main import ZHSHandler, course_units


def json_response(payload, status=200):
    response = Mock()
    response.status_code = status
    response.json.return_value = payload
    return response


def make_api(uuid="user-1"):
    session = Mock()
    session.cookies = requests.cookies.RequestsCookieJar()
    if uuid:
        raw = json.dumps({"uuid": uuid})
        session.cookies.set("CASLOGC", urllib.parse.quote(raw), domain=".zhihuishu.com", path="/")
    session.request = Mock()
    session.headers = {}
    return ZHSApi(session=session)


class HikeApiTest(unittest.TestCase):
    def test_hike_courses_is_a_fixed_get_with_session_and_no_redirects(self):
        client = make_api("user-9")
        client.session.request.return_value = json_response({
            "code": 200,
            "result": {"startInngcourseList": [
                {"courseId": 12, "courseName": "翻转课一"},
            ]},
        })
        self.assertEqual(client.hike_courses(), [{"courseId": 12, "courseName": "翻转课一"}])
        call = client.session.request.call_args
        self.assertEqual(call.args[0], "GET")
        self.assertEqual(call.args[1], "https://hikeservice.zhihuishu.com/student/course/aided/getMyCourseList")
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(call.kwargs["params"]["uuid"], "user-9")
        self.assertRegex(call.kwargs["params"]["data"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertIsNone(call.kwargs["data"])
        self.assertIsNone(call.kwargs["json"])

    def test_hike_resource_tree_is_a_fixed_get_with_course_id(self):
        client = make_api("user-9")
        client.session.request.return_value = json_response({"status": 200, "rt": [{"id": 1, "name": "章"}]})
        self.assertEqual(client.hike_resources(123), [{"id": 1, "name": "章"}])
        call = client.session.request.call_args
        self.assertEqual(call.args[0], "GET")
        self.assertEqual(
            call.args[1],
            "https://studyresources.zhihuishu.com/studyResources/stuResouce/queryResourceMenuTree",
        )
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(call.kwargs["params"]["courseId"], 123)
        self.assertRegex(str(call.kwargs["params"]["_"]), r"^\d{13}$")

    def test_missing_lists_are_not_empty_courses_or_empty_chapters(self):
        client = make_api()
        client.session.request.return_value = json_response({"code": 200, "message": "系统维护"})
        with self.assertRaises(PlatformResponseError):
            client.hike_courses()
        with self.assertRaises(PlatformResponseError):
            client.hike_resources(42)

    def test_hike_business_error_redirect_and_bad_tree_are_errors(self):
        client = make_api()
        client.session.request.return_value = json_response({"code": 500, "message": "boom"})
        with self.assertRaises(ZHSError):
            client.hike_courses()
        client.session.request.return_value = json_response({"code": 200, "result": {}}, status=302)
        with self.assertRaises(PlatformResponseError):
            client.hike_courses()
        client.session.request.return_value = json_response({"code": 200, "rt": {"not": "a list"}})
        with self.assertRaises(PlatformResponseError):
            client.hike_resources(1)

    def test_verification_interrupts_catalog_read_without_retry_or_redirect(self):
        for payload in (
            {"status": 200, "code": "-12", "rt": []},
            {"status": 500, "msg": "请完成滑块验证"},
            {"message": "请完成安全验证", "rt": []},
        ):
            with self.subTest(payload=payload):
                client = make_api()
                client.session.request.return_value = json_response(payload)
                with self.assertRaisesRegex(CaptchaRequired, "智慧树.*验证"):
                    client.hike_resources(1)
                client.session.request.assert_called_once()

    def test_my_course_list_reads_hike_only_with_uuid_and_dedupes_rows(self):
        client = make_api()
        barrier = threading.Barrier(3, timeout=5)

        def source(items):
            def read():
                barrier.wait()
                return items
            return read

        client.shared_courses = Mock(side_effect=source([
            {"secret": "s1", "recruitId": 9, "courseId": 3, "courseName": "共享"},
        ]))
        client.ai_courses = Mock(side_effect=source([
            {"courseId": 7, "classId": 8, "courseName": "智慧"},
        ]))
        client.hike_courses = Mock(side_effect=source([
            {"courseId": "12", "courseName": "翻转"},
            {"courseId": 12, "courseName": "重复"},
            {"courseId": 0, "courseName": "无效零"},
            {"courseId": -1, "courseName": "无效负"},
            {"courseId": "x", "courseName": "无效文本"},
            {"courseId": None, "courseName": "无效空"},
            {"courseId": True, "courseName": "无效布尔"},
            {"courseId": 13, "courseName": ""},
        ]))
        rows = client.my_course_list()["rows"]
        self.assertEqual([row["zhs"]["kind"] for row in rows], ["shared", "ai", "hike", "hike"])
        self.assertEqual(rows[2], {
            "courseName": "翻转",
            "courseInfoName": "翻转课",
            "zhs": {"kind": "hike", "courseId": 12},
        })
        self.assertEqual(rows[3], {
            "courseName": "未命名课程",
            "courseInfoName": "翻转课",
            "zhs": {"kind": "hike", "courseId": 13},
        })

        no_uuid = make_api(uuid=None)
        no_uuid.shared_courses = Mock(return_value=[])
        no_uuid.ai_courses = Mock(return_value=[])
        no_uuid.hike_courses = Mock(return_value=[{"courseId": 1, "courseName": "不应读取"}])
        self.assertEqual(no_uuid.my_course_list()["rows"], [])
        no_uuid.hike_courses.assert_not_called()

    def test_hike_failure_is_isolated_and_reported_as_unread(self):
        for error in (PlatformUnavailable("down"), AuthenticationExpired("expired")):
            with self.subTest(error=type(error).__name__):
                client = make_api()
                client.shared_courses = Mock(return_value=[
                    {"secret": "s1", "recruitId": 9, "courseId": 3, "courseName": "共享"},
                ])
                client.ai_courses = Mock(return_value=[
                    {"courseId": 7, "classId": 8, "courseName": "智慧"},
                ])
                client.hike_courses = Mock(side_effect=error)
                result = client.my_course_list()
                self.assertEqual([row["zhs"]["kind"] for row in result["rows"]], ["shared", "ai"])
                self.assertEqual(result.get("unread"), ["翻转课"])

    def test_only_hike_succeeding_with_real_courses_is_kept(self):
        client = make_api()
        client.shared_courses = Mock(side_effect=PlatformUnavailable("down"))
        client.ai_courses = Mock(side_effect=PlatformUnavailable("down"))
        client.hike_courses = Mock(return_value=[{"courseId": 12, "courseName": "翻转"}])
        result = client.my_course_list()
        self.assertEqual(result["rows"], [{
            "courseName": "翻转",
            "courseInfoName": "翻转课",
            "zhs": {"kind": "hike", "courseId": 12},
        }])

        empty = make_api()
        empty.shared_courses = Mock(side_effect=PlatformUnavailable("down"))
        empty.ai_courses = Mock(side_effect=PlatformUnavailable("down"))
        empty.hike_courses = Mock(return_value=[{"courseId": "bad", "courseName": "无效"}])
        with self.assertRaises(PlatformUnavailable):
            empty.my_course_list()

    def test_original_two_sources_keep_failure_and_login_semantics(self):
        client = make_api()
        client.shared_courses = Mock(side_effect=AuthenticationExpired("expired"))
        client.ai_courses = Mock(return_value=[])
        client.hike_courses = Mock(return_value=[])
        with self.assertRaises(AuthenticationExpired):
            client.my_course_list()

        client = make_api()
        client.shared_courses = Mock(side_effect=PlatformUnavailable("down"))
        client.ai_courses = Mock(side_effect=PlatformUnavailable("down"))
        client.hike_courses = Mock(side_effect=PlatformUnavailable("down"))
        with self.assertRaises(PlatformUnavailable):
            client.my_course_list()


class HikeUnitsTest(unittest.TestCase):
    def test_resource_kind_requires_file_metadata_for_non_video_nodes(self):
        client = Mock()
        client.hike_resources.return_value = [{"name": "第一章", "childList": [
            {"id": 1, "dataType": "3"},
            {"id": 2, "dataType": None, "fileId": "888"},
            {"id": 3, "dataType": 1, "fileId": 777, "fileName": "doc.pdf"},
            {"id": 4, "dataType": 1, "fileId": 777, "fileName": " "},
            {"id": 5, "dataType": 5, "totalTime": 20, "studyTime": 20},
            {"id": 6, "fileId": True},
            {"id": 7, "dataType": 3.5},
        ]}]
        units = course_units(client, {"zhs": {"kind": "hike", "courseId": 42}})[0]["units"]
        self.assertEqual([u["kind"] for u in units], ["video", "doc", "doc", "其他", "其他", "其他", "其他"])
        self.assertTrue(all(u["state"] == "skipped" for u in units))

    def test_progress_is_reread_and_requires_valid_whole_seconds(self):
        client = make_api()
        row = {"zhs": {"kind": "hike", "courseId": 42}}
        video = {"id": "1", "dataType": 3, "totalTime": "1"}
        client.session.request.side_effect = [
            json_response({"status": 200, "rt": [dict(video, studyTime=value)]})
            for value in (True, 1.5, "1")
        ]
        states = [course_units(client, row)[0]["units"][0]["state"] for _ in range(3)]
        self.assertEqual(states, ["skipped", "skipped", "done"])
        for call in client.session.request.call_args_list:
            self.assertEqual(call.args[0], "GET")
            self.assertTrue(call.args[1].endswith("/queryResourceMenuTree"))

    def test_empty_folders_are_not_documents_and_short_videos_keep_second_precision(self):
        client = Mock()
        client.hike_resources.return_value = [
            {"id": 1, "name": "空章节", "childList": []},
            {"id": 2, "name": "第二章", "childList": [
                {"id": 3, "name": "空节", "childList": []},
                {"id": 4, "name": "片头", "dataType": 3, "totalTime": 2, "studyTime": 1},
                {"id": 5, "name": "讨论"},
            ]},
        ]
        chapters = course_units(client, {"zhs": {"kind": "hike", "courseId": 42}})
        self.assertEqual([c["name"] for c in chapters], ["第二章"])
        video, other = chapters[0]["units"]
        self.assertIn("1/2 秒", video["note"])
        self.assertNotEqual(other["kind"], "doc")

    def test_empty_child_list_allows_only_proven_video_or_file_leaves(self):
        client = Mock()
        client.hike_resources.return_value = [
            {"id": 1, "name": "纯空根章节", "childList": []},
            {"id": 2, "name": "根级视频", "dataType": 3, "childList": [],
             "totalTime": 120, "studyTime": 120},
            {"id": 3, "name": "混排章节", "childList": [
                {"id": 4, "name": "空文件夹", "childList": []},
                {"id": 5, "name": "叶子视频", "dataType": "3", "childList": [],
                 "totalTime": 60, "studyTime": 10},
                {"id": 6, "name": "无类型文件", "dataType": None, "fileId": "66",
                 "childList": []},
                {"id": 7, "name": "命名文档", "dataType": 1, "fileId": 77,
                 "fileName": "讲义.pdf", "childList": []},
                {"id": 8, "name": "模糊测验", "dataType": 1, "childList": []},
                {"id": 9, "name": "只有文件名", "fileName": "说明.pdf", "childList": []},
                {"id": 10, "name": "非空子章", "childList": [
                    {"id": 11, "name": "深层空叶子", "childList": []},
                    {"id": 12, "name": "深层视频", "dataType": 3, "childList": [],
                     "totalTime": 30, "studyTime": 0},
                ]},
            ]},
        ]
        chapters = course_units(client, {"zhs": {"kind": "hike", "courseId": 42}})
        self.assertEqual([c["name"] for c in chapters], ["根级视频", "混排章节"])
        root_units = chapters[0]["units"]
        self.assertEqual([(u["id"], u["kind"], u["state"]) for u in root_units],
                         [("2", "video", "done")])
        units = chapters[1]["units"]
        self.assertEqual([u["id"] for u in units], ["5", "6", "7", "12"])
        self.assertEqual([u["kind"] for u in units], ["video", "doc", "doc", "video"])

    def test_nested_tree_marks_only_proven_progress_done_and_distinguishes_video_doc(self):
        class FakeClient:
            def __init__(self):
                self.calls = []
                self.tree = [{
                    "id": 10, "name": "第一章", "childList": [
                        {"id": 11, "name": "看完的视频", "dataType": 3,
                         "totalTime": 600, "studyTime": 600},
                        {"id": 12, "name": "看一半的视频", "dataType": 3,
                         "totalTime": 600, "studyTime": 300},
                        {"id": 13, "name": "文档", "dataType": 1, "fileId": 1313, "fileName": "doc.pdf",
                         "totalTime": 0, "studyTime": 0},
                        {"id": 14, "name": "嵌套章节", "childList": [
                            {"id": 15, "name": "嵌套视频", "dataType": 3,
                             "totalTime": 120, "studyTime": 0},
                            {"id": 16, "name": "没有时长", "dataType": 3,
                             "totalTime": 0, "studyTime": 50},
                        ]},
                    ],
                }]

            def hike_resources(self, course_id):
                self.calls.append(course_id)
                return self.tree

        client = FakeClient()
        row = {"courseName": "翻转课", "zhs": {"kind": "hike", "courseId": 42}}
        chapters = course_units(client, row)
        self.assertEqual(client.calls, [42])
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0]["name"], "第一章")
        units = chapters[0]["units"]
        self.assertEqual([unit["id"] for unit in units], ["11", "12", "13", "15", "16"])
        self.assertEqual([unit["kind"] for unit in units], ["video", "video", "doc", "video", "video"])
        self.assertEqual([unit["state"] for unit in units], ["done", "skipped", "skipped", "skipped", "skipped"])
        self.assertNotIn("note", units[0])
        self.assertIn("已学", units[1]["note"])
        self.assertIn("5/10", units[1]["note"])
        self.assertEqual(units[2]["note"], "请在智慧树学习")
        self.assertIn("已学", units[3]["note"])
        self.assertEqual(units[4]["note"], "请在智慧树学习")
        self.assertEqual([unit["id"] for unit in course_units(client, row)[0]["units"]],
                         [unit["id"] for unit in units])

    def test_directory_failure_is_reported_and_not_sent_to_shared_course(self):
        class BrokenClient:
            def hike_resources(self, course_id):
                raise PlatformUnavailable("目录读取失败")

            def shared_gologin(self, secret):
                raise AssertionError("翻转课不能走共享课流程")

        with self.assertRaises(PlatformUnavailable):
            course_units(BrokenClient(), {"courseName": "翻转课", "zhs": {"kind": "hike", "courseId": 42}})

        class BadShapeClient:
            def hike_resources(self, course_id):
                return {"not": "a list"}

        with self.assertRaises(ZHSError):
            course_units(BadShapeClient(), {"courseName": "翻转课", "zhs": {"kind": "hike", "courseId": 42}})

    def test_broken_nested_nodes_raise_zhs_error_instead_of_partial_catalog(self):
        row = {"zhs": {"kind": "hike", "courseId": 42}}
        bad_trees = [
            ["not-a-dict"],
            [{"name": "章", "childList": ["not-a-dict"]}],
            [{"name": "章", "childList": [
                {"id": 1, "dataType": 3, "totalTime": 60},
                {"name": "缺编号叶子", "dataType": 3, "totalTime": 60},
            ]}],
            [{"name": "章", "childList": [
                {"id": 0, "dataType": 3, "totalTime": 60},
            ]}],
            [{"name": "章", "childList": "not-a-list"}],
        ]
        for tree in bad_trees:
            with self.subTest(tree=tree):
                client = Mock()
                client.hike_resources.return_value = tree
                with self.assertRaises(ZHSError):
                    course_units(client, row)

        # Chapters without ids stay valid; empty folders without ids are still filtered.
        client = Mock()
        client.hike_resources.return_value = [
            {"name": "无编号空章", "childList": []},
            {"name": "无编号章", "childList": [
                {"name": "无编号空文件夹", "childList": []},
                {"id": 7, "name": "视频", "dataType": 3, "totalTime": 30, "studyTime": 30},
            ]},
        ]
        chapters = course_units(client, row)
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0]["name"], "无编号章")
        self.assertEqual([u["id"] for u in chapters[0]["units"]], ["7"])

    def test_cyclic_and_overdeep_trees_raise_zhs_error(self):
        row = {"zhs": {"kind": "hike", "courseId": 42}}
        a = {"id": 1, "name": "A", "childList": []}
        b = {"id": 2, "name": "B", "childList": [a]}
        a["childList"] = [b]
        self_ref = {"id": 3, "name": "自引用", "childList": []}
        self_ref["childList"].append(self_ref)

        deep = {"id": 99, "dataType": 3, "totalTime": 30}
        for level in range(300):
            deep = {"id": 1000 + level, "name": "层%d" % level, "childList": [deep]}

        for tree in ([a], [self_ref], [deep]):
            client = Mock()
            client.hike_resources.return_value = tree
            with self.assertRaises(ZHSError):
                course_units(client, row)

    def test_duplicate_leaves_dedupe_by_normalized_id_only_and_conflict_raises(self):
        row = {"zhs": {"kind": "hike", "courseId": 42}}
        leaf = {"id": 101, "name": "视频甲", "dataType": 3, "fileId": 5001, "totalTime": 60, "studyTime": 10}
        client = Mock()
        client.hike_resources.return_value = [
            {"name": "第一章", "childList": [dict(leaf), dict(leaf, id="101")]},
            {"name": "第二章", "childList": [
                dict(leaf, id="101"),
                {"id": 102, "name": "视频乙", "dataType": 3, "fileId": 5001, "totalTime": 60, "studyTime": 0},
            ]},
        ]
        chapters = course_units(client, row)
        self.assertEqual(len(chapters), 2)
        self.assertEqual([u["id"] for u in chapters[0]["units"]], ["101"])
        self.assertEqual([u["id"] for u in chapters[1]["units"]], ["102"])

        # Same node id with conflicting resource identity must fail rather than pick one.
        for override in ({"name": "另一个名字"}, {"fileId": 9999}, {"dataType": 1}):
            with self.subTest(override=override):
                client.hike_resources.return_value = [
                    {"name": "章", "childList": [dict(leaf), dict(leaf, **override)]},
                ]
                with self.assertRaises(ZHSError):
                    course_units(client, row)

    def test_completed_leaves_with_same_label_and_different_durations_conflict(self):
        leaf = {"id": 2, "name": "课件", "dataType": 3, "totalTime": 60, "studyTime": 90}
        client = Mock()
        client.hike_resources.return_value = [leaf, dict(leaf, totalTime=90)]
        with self.assertRaises(ZHSError):
            course_units(client, {"zhs": {"kind": "hike", "courseId": 42}})

    def test_handler_does_not_register_hike_as_study_or_answer(self):
        class NoStudyClient:
            def __init__(self):
                self.called = False

            def shared_gologin(self, secret):
                self.called = True
                raise AssertionError("翻转课不能走共享课流程")

        client = NoStudyClient()
        handler = ZHSHandler(
            client=client,
            course_rows=[{"courseName": "翻转课", "zhs": {"kind": "hike", "courseId": 42}}],
            sleep=lambda _seconds: None,
        )
        self.assertFalse(client.called)
        self.assertEqual([finding["code"] for finding in handler.findings], ["unsupported_course"])


if __name__ == "__main__":
    unittest.main()
