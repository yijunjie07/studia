"""职教云（校内课）：记录加密、目录、学习上报与回查、作业取卷交卷。协议 2026-12-25 在真实账号上核对过。"""
import base64
import hashlib
import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from core.auth import PlatformUnavailable
from core.exam_errors import ExamError, TaskUnavailableError
from core.task_capabilities import task_availability
from mooc.memory import learn
from mooc.answer import attempt_state
from web.replay import replay_unit
from web.sandbox import icve_course, study_nodes
from zjy.api import ZjyApi, encrypt_param
from zjy.exam_api import ZjyExamAPI
from zjy.main import ZjyHandler, course_units
from zjy.rules import file_total, resolve_zjy_rule

COURSE = {"_site": "zjy", "id": "enrol", "courseId": "c", "courseInfoId": "ci", "classId": "k", "courseName": "语文",
          "isCriteria": 1}
QUESTION = {"id": "q1", "typeId": "1", "title": "选一个", "knowledgePointsId": "kp",
            "dataJson": '[{"SortOrder":0,"Content":"甲"},{"SortOrder":1,"Content":"乙"}]'}


def reply(payload, status=200):
    response = Mock(status_code=status)
    response.json.return_value = payload
    return response


def decrypt(param, token):
    key = hashlib.md5(token.encode()).hexdigest()[:16].encode()
    return json.loads(unpad(AES.new(key, AES.MODE_ECB).decrypt(base64.b64decode(unquote(param))), 16))


def leaf(number, kind="video", speed=0, **extra):
    return dict({"id": "n%s" % number, "name": "课件%s" % number, "fileType": kind, "speed": speed, "children": [],
                 "fileUrl": json.dumps({"url": "doc/g@%s" % number})}, **extra)


class FakeSite:
    """The site as seen on 2026-12-25: a record's progress is actualNum / totalNum, at most 5 seconds a report."""

    def __init__(self, tree, accept=True):
        self.tree, self.accept, self.sent, self.records, self.asked = tree, accept, [], {}, []
        self.details = {}

    def study_nodes(self, course, parent_id=0, level=1):
        self.asked.append((parent_id, level))
        return [dict(node) for node in self.tree.get(parent_id, [])]

    def cell_info(self, cell_id, class_id):
        node = next(n for nodes in self.tree.values() for m in nodes for n in [m] + (m.get("children") or [])
                    if n["id"] == cell_id)
        return dict(node, studentStudyRecord=self.records.get(cell_id), **self.details)

    def resource_args(self, url):
        return {"duration": "00:00:55.0400000"} if url.endswith("1") else {"page_count": 12}

    def study_record(self, record):
        self.sent.append(record)
        if self.accept:
            self.records[record["sourceId"]] = {"speed": record["actualNum"] * 100 // record["totalNum"]}
        return {"code": 200, "msg": "操作成功"}

    def clone(self):
        return self

    def close(self):
        pass


@patch("zjy.main.random.uniform", return_value=0)
class StudyTest(unittest.TestCase):
    def tree(self, *leaves):
        return {0: [{"id": "a", "name": "第一章", "fileType": "父节点"}],
                "a": [{"id": "b", "name": "第一节", "fileType": "子节点"}],
                "b": [{"id": "f", "name": "文件夹", "fileType": "文件夹", "children": list(leaves)},
                      {"id": "empty", "name": "空文件夹", "fileType": "文件夹", "children": []}]}

    def study(self, site):
        return ZjyHandler(client=site, course_rows=[COURSE])

    def test_the_directory_is_read_level_by_level(self, _):
        site = FakeSite(self.tree(leaf(1, speed=100), leaf(2, "ppt"), leaf(3, "作业")))
        chapters = course_units(site, COURSE)
        self.assertEqual(site.asked, [(0, 1), ("a", 2), ("b", 3)])
        self.assertEqual([(c["name"], [(u["id"], u["state"]) for u in c["units"]]) for c in chapters],
                         [("第一章", [("n1", "done"), ("n2", "queued")])])
        self.assertEqual(course_units(site, dict(COURSE, isCriteria=0)), [])

    def test_courseware_is_opened_then_finished_and_checked(self, _):
        site = FakeSite(self.tree(leaf(1), leaf(2, "ppt"), leaf(3, "png"), leaf(4, speed=100)))
        handler = self.study(site)
        ids = {"courseInfoId": "ci", "classId": "k"}
        self.assertEqual(site.sent, [
            dict(ids, sourceId="n1", actualNum=1, lastNum=1, totalNum=55, studyTime=1),
            dict(ids, sourceId="n1", actualNum=55, lastNum=55, totalNum=55, studyTime=5),
            dict(ids, sourceId="n2", actualNum=1, lastNum=1, totalNum=12, studyTime=1),
            dict(ids, sourceId="n2", actualNum=12, lastNum=12, totalNum=12, studyTime=5),
            dict(ids, sourceId="n3", actualNum=1, lastNum=1, totalNum=1, studyTime=1)])
        self.assertEqual(handler.findings, [])

    def test_a_record_the_site_took_but_did_not_count_is_an_error(self, _):
        handler = self.study(FakeSite(self.tree(leaf(1)), accept=False))
        self.assertEqual([f["code"] for f in handler.findings], ["unverified_unit"])
        self.assertTrue(handler._course_failed)

    def test_attachments_of_an_explanation_are_reported_one_by_one(self, _):
        site = FakeSite(self.tree(leaf(9, "知识点讲解", fileUrl=None)))
        site.details = {"knowledgeExplainStudyDetails": [
            {"resourceId": "r1", "fileType": "video", "fileUrl": '{"url":"doc/g@1"}'},
            {"resourceId": "r2", "fileType": "pdf", "fileUrl": '{"url":"doc/g@2"}'}]}
        self.study(site)
        self.assertEqual([(r["resourceId"], r["actualNum"], r["resourceTotalNum"], r["totalNum"]) for r in site.sent],
                         [("r1", 55, 55, 67), ("r2", 12, 12, 67)])

    def test_a_stopped_task_sends_nothing(self, _):
        site, cancel = FakeSite(self.tree(leaf(1))), threading.Event()
        cancel.set()
        ZjyHandler(client=site, course_rows=[COURSE], cancel_event=cancel)
        self.assertEqual(site.sent, [])

    def test_an_unknown_type_is_reported_and_can_be_replayed(self, _):
        handler = self.study(FakeSite(self.tree(leaf(1, "全景"))))
        finding = next(f for f in handler.findings if f["code"] == "unknown_type")
        self.assertEqual(replay_unit(finding["evidence"]["unit"])[0], False)
        nodes = study_nodes("mooc", handler.findings)
        course = icve_course(nodes)(nodes, "语文")
        ZjyHandler(client=course, course_rows=[course.row])
        self.assertEqual(course_units(course, course.row)[0]["units"][0]["state"], "done")

    def test_a_file_without_a_length_is_not_guessed(self, _):
        with self.assertRaises(RuntimeError):
            file_total(resolve_zjy_rule("video"), '{"url":"x"}', lambda url: {}, lambda text: 0)


class ApiTest(unittest.TestCase):
    def api(self):
        with patch.object(ZjyApi, "get_info"):
            api = ZjyApi(access_token="tok")
        api.session = Mock()
        return api

    def test_a_record_is_posted_the_way_the_page_seals_it(self):
        api = self.api()
        api.session.post.return_value = reply({"code": 200})
        record = {"sourceId": "n", "name": "语文" * 40}
        api.study_record(record)
        param = api.session.post.call_args.kwargs["json"]["param"]
        # The server URL-decodes the body: a bare "+" would reach it as a space (参数解析失败).
        self.assertNotIn("+", param)
        self.assertEqual(decrypt(param, "tok"), record)
        self.assertIn("%2B", encrypt_param({"n": list(range(200))}, "tok"))

    @patch("zjy.api.time.sleep")
    def test_a_directory_that_keeps_failing_is_not_an_empty_one(self, _):
        api = self.api()
        api.session.request.return_value = reply({"code": 500, "msg": "内部服务器错误"})
        with self.assertRaises(PlatformUnavailable):
            api.study_nodes(COURSE)
        self.assertEqual(api.session.request.call_count, 3)
        api.session.request.return_value = reply([{"id": "a"}])
        self.assertEqual(api.study_nodes(COURSE), [{"id": "a"}])


class ExamTest(unittest.TestCase):
    def setUp(self):
        self.api = ZjyExamAPI(Mock(user_id="u", access_token="tok", default_base_url="https://x"), session=Mock(headers={}))
        self.api.session.request.side_effect = self.serve
        self.records, self.items, self.calls, self.body = [], [], [], None
        self.makes = [{"id": "real", "status": 1}]
        patcher = patch("zjy.exam_api.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, method, url, **kwargs):
        path = url[len("https://x"):]
        self.calls.append((method, path))
        if path == "/spoc/exam/answeredExamList":
            return reply({"code": 200, "total": len(self.items), "rows": self.items})
        if path == "/spoc/exam/record/list":
            return reply({"code": 200, "total": len(self.records), "rows": list(self.records)})
        if path == "/spoc/exam/paper":
            return reply({"name": "作业", "duration": "0", "questions": [QUESTION, {"id": "q2", "typeId": 6, "title": "谈谈"}]})
        if (method, path) == ("POST", "/spoc/exam/record"):
            self.body = json.loads(unquote(base64.b64decode(kwargs["data"]).decode()))
            self.records.extend(self.makes)
            return reply({"code": 200, "msg": "操作成功"})
        if path == "/spoc/taskExamProblemRecord/examRecordPaperList":
            self.assertEqual(kwargs["params"]["taskId"], "real")
            return reply({"code": 200, "data": [dict(QUESTION, answer="1", recordAnswer="0", paperId=None)]})
        raise AssertionError(path)

    def listed(self, category=1, **item):
        self.items = [dict({"id": "e", "name": "第一次作业", "categoryId": str(category), "typeId": "1",
                            "questionSettingMethod": "1", "status": None}, **item)]
        return self.api.catalog(COURSE, category)[0]

    def test_exams_are_listed_but_never_opened(self):
        item = self.listed(2)
        self.assertFalse(task_availability(item, 2).available)
        with self.assertRaises(TaskUnavailableError):
            self.api.paper("e")
        self.assertNotIn(("GET", "/spoc/exam/paper"), self.calls)

    def test_only_question_bank_papers_are_offered(self):
        self.assertTrue(task_availability(self.listed(), 1).available)
        for extra in ({"typeId": "2"}, {"typeId": "3"}, {"typeId": "4"}, {"questionSettingMethod": "3"}):
            self.assertFalse(task_availability(self.listed(**extra), 1).available, extra)

    def test_a_paper_is_handed_in_and_confirmed_by_its_new_record(self):
        self.listed(groupId="g")
        paper = self.api.paper("e")
        task = paper["taskExamRecord"]["id"]
        self.assertIsNone(paper["surplusSecond"])
        self.assertEqual(attempt_state(self.api.records("e"), task), "draft")
        self.api.submit({"examId": "e", "categoryId": 1, "courseId": "c", "courseInfoId": "ci", "examTime": 30, "id": task,
                         "examName": "作业", "taskExamProblemRecordList": [
                             {"questionNo": 0, "paperId": "q1", "answer": "1"}, {"questionNo": 1, "paperId": "q2", "answer": "好"}]})
        self.assertNotIn("id", self.body)  # the platform makes the record; the stand-in id stays here
        self.assertEqual({k: self.body[k] for k in ("classId", "groupId", "userId", "isLast", "device")},
                         {"classId": "k", "groupId": "g", "userId": "u", "isLast": True, "device": 1})
        first, second = self.body["taskExamProblemRecordList"]
        self.assertEqual((first["knowledgePointsId"], "fileInfo" in first, second["fileInfo"]), ("kp", False, "[]"))
        self.assertTrue(self.api.verify_submitted("e", task))
        self.assertEqual(attempt_state(self.api.records("e"), task), "submitted")
        memory = Mock()
        self.assertEqual(learn(self.api, memory, dict(COURSE, id="ci"), "e", task), 1)
        self.assertEqual(memory.remember_correct.call_args.args[1], ["乙"])

    def test_a_hand_in_that_left_no_record_is_not_confirmed(self):
        self.makes = []
        self.listed()
        task = self.api.paper("e")["taskExamRecord"]["id"]
        self.api.submit({"examId": "e", "id": task, "taskExamProblemRecordList": []})
        self.assertFalse(self.api.verify_submitted("e", task))

    def test_a_paper_already_handed_in_or_left_open_is_not_opened_again(self):
        self.listed()
        for status in (0, 1, 2):
            self.records = [{"id": "old", "status": status}]
            with self.assertRaises(TaskUnavailableError):
                self.api.paper("e")
        self.assertNotIn(("GET", "/spoc/exam/paper"), self.calls)

    def test_an_unreadable_history_is_not_no_history(self):
        self.listed()
        self.api.session.request.side_effect = lambda *a, **k: reply({"code": 200, "rows": None, "total": 3})
        with self.assertRaises(ExamError):
            self.api.completion_status("e")


if __name__ == "__main__":
    unittest.main()
