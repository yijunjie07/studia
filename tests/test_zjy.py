"""职教云（校内课）：记录加密、目录、学习上报与回查、作业取卷交卷。协议 2026-12-25 在真实账号上核对过。"""
import base64
import hashlib
import io
import json
import tempfile
import threading
import unittest
import zipfile
from contextlib import contextmanager
from email.utils import formatdate
from unittest.mock import Mock, patch
from urllib.parse import unquote

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.exam_errors import ExamError, TaskUnavailableError
from core.task_capabilities import task_availability
from mooc.memory import learn
from mooc.answer import AnswerRunner, attempt_state
from web.replay import replay_unit
from web.sandbox import icve_course, study_nodes
from web.server import Studia
from zjy.api import StudyPace, UnlearnableResource, ZjyApi, encrypt_param
from zjy.exam_api import ZjyExamAPI
from zjy.main import ZjyHandler, course_units, mark_bare
from zjy.rules import file_total, resolve_zjy_rule

COURSE = {"_site": "zjy", "id": "enrol", "courseId": "c", "courseInfoId": "ci", "classId": "k", "courseName": "语文",
          "isCriteria": 1}
QUESTION = {"id": "q1", "typeId": "1", "title": "选一个", "knowledgePointsId": "kp",
            "dataJson": '[{"SortOrder":0,"Content":"甲"},{"SortOrder":1,"Content":"乙"}]'}
THROTTLED = {"code": 500, "msg": "操作过于频繁，请稍等1分钟后再试"}


def reply(payload, status=200, headers=None):
    response = Mock(status_code=status)
    response.json.return_value = payload
    response.headers = headers or {}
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


class StudyClock(threading.Event):
    """Advance through the platform's wait without sleeping."""

    def __init__(self):
        super().__init__()
        self.now = 0

    def wait(self, timeout):
        self.now += timeout
        return self.is_set()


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

    def test_lazy_and_named_directories_load_at_their_parents_level(self, _):
        tree = {0: [
            {"id": "c1", "name": "章一", "fileType": "章", "isLeaf": 0},
            {"id": "m1", "name": "模块", "fileType": "模块"},
            {"id": "d1", "name": "目录", "fileType": "dir"},
            {"id": "o1", "name": "其他目录", "fileType": "其他", "isLeaf": "0"},
            {"id": "wrap", "name": "内嵌节", "fileType": "节", "children": [
                {"id": "sub", "name": "内嵌懒章", "fileType": "章", "isLeaf": "0"}]}],
            "c1": [{"id": "u1", "name": "单元", "fileType": "单元"},
                   {"id": "sec", "name": "节", "fileType": "节", "isLeaf": "0"}],
            "u1": [leaf(15)], "sec": [leaf(10)], "m1": [leaf(11)],
            "d1": [leaf(12)], "o1": [leaf(13)], "sub": [leaf(14)]}
        site = FakeSite(tree)
        chapters = course_units(site, COURSE)
        self.assertEqual([u["id"] for c in chapters for u in c["units"]],
                         ["n15", "n10", "n11", "n12", "n13", "n14"])
        self.assertCountEqual(site.asked, [(0, 1), ("c1", 2), ("m1", 2), ("d1", 2), ("o1", 2),
                                           ("u1", 3), ("sec", 3), ("sub", 3)])

    def test_explicit_leaves_answers_knowledge_and_empty_dirs_are_not_probed_or_listed(self, _):
        tree = {0: [
            {"id": "hw", "name": "作业", "fileType": "作业", "isLeaf": 0, "examId": "e"},
            {"id": "exam", "name": "考试", "fileType": "考试", "isLeaf": "0"},
            {"id": "kp", "name": "讲解", "fileType": "知识点讲解", "isLeaf": 0},
            {"id": "vid", "name": "视频", "fileType": "video", "isLeaf": 1,
             "fileUrl": '{"url":"a.mp4"}'},
            {"id": "vid0", "name": "带文件视频", "fileType": "video", "isLeaf": 0,
             "fileUrl": '{"url":"b.mp4"}'},
            {"id": "oth", "name": "其他叶子", "fileType": "other", "fileUrl": '{"url":"a.mp4"}'},
            {"id": "empty", "name": "空章", "fileType": "章", "isLeaf": 0},
            {"id": "emptyf", "name": "空文件夹", "fileType": "文件夹", "children": []}],
            "empty": []}
        site = FakeSite(tree)
        chapters = course_units(site, COURSE)
        self.assertEqual([u["id"] for c in chapters for u in c["units"]],
                         ["kp", "vid", "vid0", "oth"])
        self.assertEqual(site.asked, [(0, 1), ("empty", 2)])

    def test_directory_depth_is_capped_and_unfetched_containers_are_not_courseware(self, _):
        chain = {0: [{"id": "d1", "name": "目录1", "fileType": "章", "isLeaf": 0}]}
        for i in range(1, 8):
            chain["d%d" % i] = [{"id": "d%d" % (i + 1), "name": "目录", "fileType": "章", "isLeaf": 0}]
        site = FakeSite(chain)
        chapters = course_units(site, COURSE)
        self.assertEqual(chapters, [])
        self.assertLessEqual(max(lv for _, lv in site.asked), 5)

    def test_empty_child_arrays_can_mark_a_lazy_parent_but_inline_files_keep_their_order(self, _):
        inline = leaf(2, "pdf")
        for i in range(6):
            inline = {"id": str(i), "fileType": "文件夹", "children": [inline]}
        site = FakeSite({0: [{"id": "p", "fileType": "父节点", "children": []}, inline,
                             {"id": "o", "fileType": "其他", "isLeaf": "0", "children": []}],
                         "p": [leaf(1)], "o": [leaf(3)]})
        self.assertEqual([u["id"] for c in course_units(site, COURSE) for u in c["units"]], ["n1", "n2", "n3"])
        self.assertCountEqual(site.asked, [(0, 1), ("p", 2), ("o", 2)])

    def test_explicit_leaves_with_files_and_assessments_are_never_expanded(self, _):
        site = FakeSite({0: [leaf(1, "任务", isLeaf="1", fileUrl={"url": "a.pdf"}),
                             {"id": "2", "fileType": "EXAM", "isLeaf": 0},
                             {"id": "3", "fileType": "homework", "isLeaf": "0"},
                             {"id": "4", "fileType": "图文", "isLeaf": 0},
                             {"id": "5", "fileType": "链接", "isLeaf": 0, "linkUrl": "abc"}]})
        self.assertEqual([u["id"] for c in course_units(site, COURSE) for u in c["units"]], ["n1", "4", "5"])
        self.assertEqual(site.asked, [(0, 1)])

    def test_a_timed_chapter_waits_for_its_time(self, _):
        tree = self.tree(leaf(1), leaf(2, controlType=2, fixedPublishTime="2020-01-01 08:00:00"))
        site = FakeSite(tree)
        self.assertEqual([u["state"] for u in course_units(site, COURSE)[0]["units"]], ["queued", "queued"])
        tree["b"][0].update(topicControlType="2", topicFixedPublishTime="2999-01-02 08:00:00")  # on the folder above
        units = course_units(site, COURSE)[0]["units"]
        self.assertEqual([(u["state"], u["note"]) for u in units], [("skipped", "2999-01-02 08:00 开放")] * 2)
        self.study(site)
        self.assertEqual(site.sent, [])

    def test_a_simulation_that_is_a_video_is_learned_as_one(self, _):
        film = leaf(1, "虚拟仿真", fileUrl=json.dumps({"url": "doc/g@a.mp4"}))
        site = FakeSite(self.tree(film, leaf(2, "SZJC")))
        site.resource_args = lambda url: {"duration": "00:00:55"}
        handler = self.study(site)
        self.assertEqual({row["totalNum"] for row in site.sent}, {55})
        self.assertEqual(handler.findings, [])
        self.assertTrue(resolve_zjy_rule("虚拟仿真", '{"url":"a.zip"}').known)
        self.assertFalse(resolve_zjy_rule("新类型", '{"url":"a.mp4"}').known)
        self.assertEqual(course_units(site, COURSE)[0]["units"][1]["state"], "skipped")  # 数字教材

    def test_archives_are_downloads_and_other_courseware_still_runs(self, _):
        archive = leaf(1, "压缩包", fileUrl={"url": "ssykt/files.zip"})
        site = FakeSite(self.tree(archive, leaf(2, "img")))
        unit = course_units(site, COURSE)[0]["units"][0]
        self.assertEqual(unit["state"], "skipped")
        self.assertIn("下载", unit["note"])
        self.assertTrue(replay_unit({"parser": "zjy.unit", "data": archive})[0])
        self.assertEqual(self.study(site).findings, [])
        self.assertEqual([r["sourceId"] for r in site.sent], ["n2"])

    def test_other_courseware_is_skipped_upfront_with_a_platform_hint(self, _):
        kinds = ("other", " OTHER ", "其他", "\t其它\n")
        others = [leaf(i, kind, fileUrl={"url": "a.mp4"}) for i, kind in enumerate(kinds, 1)]
        site = FakeSite(self.tree(*others, leaf(5, "img", name="other 其他命名")))
        site.cell_info = Mock(wraps=site.cell_info)
        units = course_units(site, COURSE)[0]["units"]
        self.assertEqual([u["state"] for u in units], ["skipped"] * 4 + ["queued"])
        for node, unit in zip(others, units):
            self.assertIn("请在平台查看", unit["note"])
            self.assertEqual(replay_unit({"parser": "zjy.unit", "data": node}), (True, unit["note"]))
        self.assertEqual(self.study(site).findings, [])
        self.assertEqual([r["sourceId"] for r in site.sent], ["n5"])
        self.assertEqual([c.args[0] for c in site.cell_info.call_args_list], ["n5", "n5"])
        self.assertFalse(resolve_zjy_rule("其它类型").known)
        self.assertEqual(resolve_zjy_rule("未收录", {"url": "a.other"}).action, "study")

        events = []
        only = FakeSite(self.tree(*others))
        ZjyHandler(client=only, course_rows=[COURSE], on_progress=events.append)
        self.assertEqual(only.sent, [])
        self.assertEqual([e.status for e in events if e.kind == "result"], ["skipped"])

    def test_courses_without_courseware_are_told_apart_from_unlearned_ones(self, _):
        rows = [dict(COURSE, studySpeed=0), dict(COURSE, studySpeed=0, isCriteria=0), dict(COURSE, studySpeed=3)]
        mark_bare(FakeSite(self.tree(leaf(1))), rows)
        self.assertEqual([row.get("_bare") for row in rows], [False, True, None])
        rows = [dict(COURSE, studySpeed=0)]
        mark_bare(FakeSite({}), rows)
        self.assertTrue(rows[0]["_bare"])
        rows = [dict(COURSE, studySpeed=0)]
        mark_bare(Mock(study_nodes=Mock(side_effect=PlatformUnavailable("忙"))), rows)
        self.assertNotIn("_bare", rows[0])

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

    def test_an_unlearnable_resource_is_skipped_and_later_units_continue(self, _):
        site = FakeSite(self.tree(leaf(1), leaf(2, "img"), leaf(3, fileUrl=json.dumps({"url": "doc/g@1"}))))
        save, asked = site.study_record, []
        info = site.cell_info

        def cell_info(cell_id, class_id):
            asked.append(cell_id)
            return info(cell_id, class_id)

        def refuse(record):
            if record["sourceId"] == "n1":
                site.sent.append(record)
                return {"code": 500, "msg": "该资源类型无法学习"}
            if record["sourceId"] == "n3" and record["actualNum"] == 55:
                site.sent.append(record)
                return {"code": 500, "message": "该资源类型不支持学习"}
            return save(record)

        site.cell_info, site.study_record = cell_info, refuse
        with self.assertLogs("zjy.main", level="INFO") as logs:
            handler = ZjyHandler(client=site, course_rows=[COURSE])
        self.assertEqual([r["sourceId"] for r in site.sent], ["n1", "n2", "n3", "n3"])
        self.assertNotIn("n1", site.records)
        self.assertEqual(site.records["n2"]["speed"], 100)
        self.assertEqual(site.records["n3"]["speed"], 1)
        self.assertEqual(asked.count("n1"), 1)
        self.assertEqual(asked.count("n3"), 1)
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_failed)
        self.assertTrue(handler._course_processed)
        text = "\n".join(logs.output)
        self.assertIn("跳过", text)
        self.assertIn("该资源类型无法学习", text)
        self.assertIn("该资源类型不支持学习", text)

    def test_a_course_with_only_an_unlearnable_unit_is_skipped_not_done(self, _):
        site = FakeSite(self.tree(leaf(1)))
        site.study_record = Mock(return_value={"code": 500, "msg": "该资源类型无法学习"})
        events = []
        handler = ZjyHandler(client=site, course_rows=[COURSE], on_progress=events.append)
        site.study_record.assert_called_once()
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_failed)
        self.assertFalse(handler._course_processed)
        self.assertEqual([e.status for e in events if e.kind == "result"], ["skipped"])

    def test_only_explicit_resource_type_refusals_are_skipped(self, _):
        for payload in (
                {"code": 500, "msg": "无法学习"},
                {"code": 500, "msg": "暂时无法学习，请稍后再试"},
                {"code": 500, "msg": "系统繁忙，暂时无法学习"},
                {"code": 500, "msg": "没有权限学习该资源"},
                {"code": 500, "msg": "资源尚未开放，无法学习"},
                {"code": 500, "msg": "内部服务器错误"},
                {"code": 500, "msg": "该资源类型未知，无法学习"},
                {"code": 500, "msg": "用户类型无法学习"},
                {"code": 500, "msg": "该资源类型暂时无法学习，请稍后重试"},
                {"code": 500, "msg": "当前账号类型无法学习"},
                {"code": 500, "msg": "课程未开放，该资源类型无法学习"},
                {"code": 500, "msg": "无权限，该资源类型无法学习"},
                {"code": 500, "msg": "系统维护，该资源类型无法学习"},
                {"code": 500, "msg": "该资源类型无法学习，请稍后重试"},
                {"code": 500, "msg": "资源类型无法学习：无权限"},
                {"code": 500, "msg": "该资源类型不支持在线学习"},
                {"code": 0, "msg": "该资源类型无法学习"},
                {"code": 400, "msg": "该资源类型无法学习"},
                {"code": 500, "msg": "操作成功", "message": "该资源类型无法学习"}):
            with self.subTest(payload=payload):
                site = FakeSite(self.tree(leaf(1)))
                site.study_record = Mock(return_value=payload)
                handler = self.study(site)
                self.assertEqual([f["code"] for f in handler.findings], ["resource_error"])
                self.assertTrue(handler._course_failed)
                site.study_record.assert_called_once()

    def test_explicit_resource_type_refusals_with_punctuation_are_skipped(self, _):
        for payload in (
                {"code": 500, "msg": "资源类型无法学习，请核对数据！"},
                {"code": "500", "message": "该 课件 类型 不支持 学习！"},
                {"code": 500, "message": "文件类型无法学习"}):
            with self.subTest(payload=payload):
                site = FakeSite(self.tree(leaf(1)))
                site.study_record = Mock(return_value=payload)
                handler = self.study(site)
                self.assertEqual(handler.findings, [])
                self.assertFalse(handler._course_failed)
                self.assertFalse(handler._course_processed)
                site.study_record.assert_called_once()

    def test_auth_and_rate_limit_codes_are_not_taken_as_unlearnable(self, _):
        for code, error in ((401, AuthenticationExpired), (403, AuthenticationExpired),
                            (429, RequestRateLimited)):
            with self.subTest(code=code):
                site = FakeSite(self.tree(leaf(1)))
                site.study_record = Mock(return_value={"code": code, "msg": "该资源类型无法学习"})
                with self.assertRaises(error):
                    self.study(site)
                site.study_record.assert_called_once()

    def test_a_success_code_is_not_read_as_an_unlearnable_refusal(self, _):
        site = FakeSite(self.tree(leaf(1)))
        site.study_record = Mock(return_value={"code": 200, "msg": "该资源类型无法学习"})
        handler = self.study(site)
        self.assertEqual([f["code"] for f in handler.findings], ["unverified_unit"])
        self.assertTrue(handler._course_failed)

    def test_a_retry_after_cooldown_that_is_unlearnable_is_skipped(self, _):
        site, clock = FakeSite(self.tree(leaf(1), leaf(2, "img"))), StudyClock()
        save, writes = site.study_record, []

        def limited_then_unlearnable(record):
            writes.append((clock.now, record["sourceId"], record["actualNum"]))
            if record["sourceId"] == "n1":
                if len(writes) == 1:
                    return THROTTLED
                return {"code": 500, "msg": "该资源类型无法学习"}
            return save(record)

        site.study_record = limited_then_unlearnable
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual([(key, number) for _, key, number in writes],
                         [("n1", 1), ("n1", 1), ("n2", 1)])
        self.assertGreaterEqual(writes[1][0] - writes[0][0], 60)
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_failed)
        self.assertTrue(handler._course_processed)
        self.assertEqual(site.records["n2"]["speed"], 100)

    def test_web_job_cannot_report_completion_when_a_write_failed(self, _):
        site = FakeSite(self.tree(leaf(1)))
        site.study_record = Mock(return_value={"code": 500, "msg": "内部服务器错误"})
        job = {}
        with self.assertRaisesRegex(RuntimeError, "课件"):
            Studia._run_handler(ZjyHandler, {"client": site, "course_rows": [COURSE]}, job)
        site.study_record.assert_called_once()
        self.assertEqual([f["code"] for f in job["findings"]], ["resource_error"])

    def test_waits_then_resumes_only_the_refused_step_and_verifies_it(self, _):
        site, clock = FakeSite(self.tree(leaf(1), leaf(2, "img"))), StudyClock()
        save, writes = site.study_record, []

        def limited(record):
            writes.append((clock.now, record["sourceId"], record["actualNum"]))
            if len(writes) == 2:
                return THROTTLED
            return save(record)

        site.study_record = limited
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual([(key, number) for _, key, number in writes],
                         [("n1", 1), ("n1", 55), ("n1", 55), ("n2", 1)])
        self.assertGreaterEqual(writes[2][0] - writes[1][0], 60)
        self.assertEqual(handler.findings, [])
        self.assertEqual(site.records["n1"]["speed"], 100)

    def test_recheck_after_cooldown_avoids_repeating_a_completed_write(self, _):
        site, clock = FakeSite(self.tree(leaf(1))), StudyClock()

        def completed_elsewhere(record):
            site.records[record["sourceId"]] = {"speed": 100}
            return {"code": "500", "message": "操作过于频繁，请稍等 1 分钟后再试"}

        site.study_record = Mock(side_effect=completed_elsewhere)
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertGreaterEqual(clock.now, 60)
        site.study_record.assert_called_once()
        self.assertEqual(handler.findings, [])
        self.assertTrue(handler._course_processed)

    def test_persistent_throttling_stops_dispatch_instead_of_failing_every_resource(self, _):
        site, clock = FakeSite(self.tree(leaf(1), leaf(2, "img"), leaf(3, "img"))), StudyClock()
        site.study_record = Mock(return_value=THROTTLED)
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
            with self.assertRaisesRegex(RequestRateLimited, "频繁"):
                ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(site.study_record.call_count, 2)
        self.assertTrue(all(call.args[0]["sourceId"] == "n1" for call in site.study_record.call_args_list))

    def test_pause_during_cooldown_prevents_more_writes(self, _):
        site, cancel = FakeSite(self.tree(leaf(1), leaf(2, "img"))), threading.Event()
        site.study_record = Mock(return_value=THROTTLED)
        cancel.wait = Mock(side_effect=lambda timeout: cancel.set() or True)
        handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=cancel)
        site.study_record.assert_called_once()
        self.assertTrue(cancel.is_set())
        self.assertEqual(handler.findings, [])

    def test_retry_after_cooldown_stays_inside_shared_pace_turn(self, _):
        site, clock = FakeSite(self.tree(leaf(1))), StudyClock()
        site.study_pace = StudyPace()
        in_turn = [0]
        real_turn = site.study_pace.turn

        @contextmanager
        def tracked_turn(cancel):
            with real_turn(cancel):
                in_turn[0] += 1
                try:
                    yield
                finally:
                    in_turn[0] -= 1

        site.study_pace.turn = tracked_turn
        save, calls = site.study_record, []

        def throttled_once(record):
            calls.append(in_turn[0])
            if len(calls) == 1:
                return THROTTLED
            return save(record)

        site.study_record = throttled_once
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(calls), calls)
        self.assertTrue(handler._course_processed)

    def test_repeated_rate_limits_across_records_stop_within_a_bound(self, _):
        site, clock = FakeSite(self.tree(*[leaf(i, "img") for i in range(1, 13)])), StudyClock()
        site.study_pace = StudyPace()
        save, calls = site.study_record, []

        def throttle_every_first_attempt(record):
            calls.append(record["sourceId"])
            if len(calls) % 2 == 1:
                return THROTTLED
            return save(record)

        site.study_record = throttle_every_first_attempt
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            with self.assertRaisesRegex(RequestRateLimited, "频繁|限流"):
                ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertLess(len(calls), 24)
        self.assertLess(len(site.records), 12)
        self.assertEqual(site.study_pace.limit_streak, 5)  # the final refusal counts once
        self.assertGreater(site.study_pace.next_write, clock.now)  # cooldown still shared after stopping

    def test_cancel_during_recheck_does_not_resend(self, _):
        site, clock = FakeSite(self.tree(leaf(1))), StudyClock()
        site.study_pace = StudyPace()
        writes = []

        def limited(record):
            writes.append(record)
            return THROTTLED

        site.study_record = limited
        real_cell_info = site.cell_info
        checked = []

        def cancel_on_recheck(cell_id, class_id):
            check = real_cell_info(cell_id, class_id)
            if writes and not checked:
                checked.append(True)
                clock.set()
            return check

        site.cell_info = cancel_on_recheck
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(len(writes), 1)
        self.assertFalse(handler._course_processed)

    def test_attachments_of_an_explanation_are_reported_one_by_one(self, _):
        site = FakeSite(self.tree(leaf(9, "知识点讲解", fileUrl=None)))
        site.details = {"knowledgeExplainStudyDetails": [
            {"resourceId": "r1", "fileType": "video", "fileUrl": '{"url":"doc/g@1"}'},
            {"resourceId": "r2", "fileType": "pdf", "fileUrl": '{"url":"doc/g@2"}'}]}
        self.study(site)
        self.assertEqual([(r["resourceId"], r["actualNum"], r["resourceTotalNum"], r["totalNum"]) for r in site.sent],
                         [("r1", 55, 55, 67), ("r2", 12, 12, 67)])

    def test_an_unsupported_attachment_prevents_a_partial_group_write(self, _):
        site = FakeSite(self.tree(leaf(1, "知识点讲解")))
        site.details = {"knowledgeExplainStudyDetails": [
            {"resourceId": "r1", "fileType": "img"},
            {"resourceId": "r2", "fileType": "其它", "fileUrl": {"url": "a.pdf", "page_count": 8}}]}
        handler = self.study(site)
        self.assertEqual(site.sent, [])
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_processed)

    def test_assessments_are_excluded_from_the_courseware_list_and_detail(self, _):
        site = FakeSite(self.tree(leaf(1, " Exam "), leaf(2, "HOMEWORK"), leaf(3, "img")))
        site.cell_info = Mock(return_value=leaf(3, "作业"))
        self.assertEqual([u["id"] for u in course_units(site, COURSE)[0]["units"]], ["n3"])
        handler = self.study(site)
        site.cell_info.assert_called_once_with("n3", "k")
        self.assertEqual(site.sent, [])
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_processed)

    def test_conflicting_details_never_use_the_catalog_quantity(self, _):
        site = FakeSite(self.tree(leaf(1, "img")))
        site.cell_info = Mock(return_value=leaf(1, "video"))
        handler = self.study(site)
        self.assertEqual(site.sent, [])
        self.assertFalse(handler._course_processed)
        self.assertEqual(handler.findings, [])

    def test_cooldown_recheck_stops_stale_writes_if_the_resource_changed(self, _):
        picture = leaf(1, "img")
        file = {"resourceId": "a", "fileType": "img"}
        group = leaf(2, "知识点讲解", knowledgeExplainStudyDetails=[file])
        for original, changed in (
                (picture, {"fileType": "homework"}),
                (picture, {"fileType": "文档"}),
                (picture, {"fileType": "链接"}),
                (picture, {"fileUrl": {"url": "replacement.jpg"}}),
                (leaf(1, fileUrl={"videoTime": 35}), {"fileUrl": {"videoTime": 52}}),
                (dict(picture, resourceId="old"), {"resourceId": "new"}),
                (group, {"knowledgeExplainStudyDetails": [dict(file, resourceId="b")]}),
                (group, {"knowledgeExplainStudyDetails": [file, dict(file, resourceId="b")]}),
                (group, {"knowledgeExplainStudyDetails": []})):
            with self.subTest(changed=changed):
                clock = StudyClock()
                site = FakeSite(self.tree(original))
                updated = dict(original, studentStudyRecord=None, **changed)
                site.cell_info = Mock(side_effect=[original, updated])
                site.study_record = Mock(return_value=THROTTLED)
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
                    handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
                site.study_record.assert_called_once()
                self.assertEqual(handler.findings, [])
                self.assertFalse(handler._course_processed)

    def test_file_progress_changes_alone_do_not_invalidate_a_cooldown_check(self, _):
        file = {"resourceId": "a", "fileType": "img", "speed": 0}
        original = leaf(2, "知识点讲解", knowledgeExplainStudyDetails=[file])
        updated = dict(original, studentStudyRecord=None, knowledgeExplainStudyDetails=[dict(file, speed=30)])
        site, clock = FakeSite(self.tree(original)), StudyClock()
        site.cell_info = Mock(side_effect=[original, updated, {"studentStudyRecord": {"speed": 100}}])
        site.study_record = Mock(side_effect=[THROTTLED, {"code": 200}])
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
            handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(site.study_record.call_count, 2)
        self.assertTrue(handler._course_processed)
        self.assertEqual(handler.findings, [])

    def test_an_other_type_in_the_detail_blocks_the_first_write_or_retry(self, _):
        for limited in (False, True):
            with self.subTest(limited=limited):
                node, clock = leaf(1, "img"), StudyClock()
                site = FakeSite(self.tree(node))
                changed = dict(node, fileType=" OTHER ", studentStudyRecord=None)
                site.cell_info = Mock(side_effect=[node, changed] if limited else [changed])
                site.study_record = Mock(return_value=THROTTLED if limited else {"code": 200})
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
                    handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=clock)
                self.assertEqual(site.study_record.call_count, 1 if limited else 0)
                self.assertEqual(handler.findings, [])
                self.assertFalse(handler._course_processed)

    def test_a_stopped_task_sends_nothing(self, _):
        site, cancel = FakeSite(self.tree(leaf(1))), threading.Event()
        cancel.set()
        ZjyHandler(client=site, course_rows=[COURSE], cancel_event=cancel)
        self.assertEqual(site.sent, [])

    def test_pause_between_writes_is_not_a_failed_course_or_resource(self, _):
        site, cancel, events = FakeSite(self.tree(leaf(1))), threading.Event(), []
        save = site.study_record

        def pause(record):
            cancel.set()
            return save(record)

        site.study_record = pause
        handler = ZjyHandler(client=site, course_rows=[COURSE], cancel_event=cancel, on_progress=events.append)
        self.assertEqual(len(site.sent), 1)
        self.assertEqual(handler.findings, [])
        self.assertFalse(any(e.status in ("error", "failed") for e in events))
        site.study_record = save
        self.study(site)
        self.assertEqual([r["actualNum"] for r in site.sent], [1, 55])

    def test_an_unknown_type_is_reported_and_can_be_replayed(self, _):
        handler = self.study(FakeSite(self.tree(leaf(1, "全景"))))
        finding = next(f for f in handler.findings if f["code"] == "unknown_type")
        self.assertEqual(replay_unit(finding["evidence"]["unit"])[0], False)
        nodes = study_nodes("mooc", handler.findings)
        course = icve_course(nodes)(nodes, "语文")
        ZjyHandler(client=course, course_rows=[course.row])
        self.assertEqual(course_units(course, course.row)[0]["units"][0]["state"], "done")

    def test_an_unknown_type_is_only_exempt_for_an_explicit_refusal(self, _):
        for message, expected in (("该资源类型无法学习", []), ("内部服务器错误", ["unknown_type", "resource_error"])):
            with self.subTest(message=message):
                site = FakeSite(self.tree(leaf(1, "全景")))
                site.study_record = Mock(return_value={"code": 500, "msg": message})
                handler = self.study(site)
                site.study_record.assert_called_once()
                self.assertCountEqual([f["code"] for f in handler.findings], expected)

    def test_pptx_without_preview_pages_uses_the_slide_index_and_still_verifies_progress(self, _):
        file = {"url": "zjy/course.pptx", "fileType": "pptx", "isExist": False,
                "ossOriUrl": "https://file.icve.com.cn/zjy/course.pptx"}
        site = FakeSite(self.tree(leaf(2, "ppt", fileUrl=json.dumps(file))))
        site.resource_args = Mock(return_value={"page_count": "null"})
        site.pptx_pages = Mock(return_value=23)
        handler = self.study(site)
        site.pptx_pages.assert_called_once_with(file["ossOriUrl"])
        self.assertEqual([(row["actualNum"], row["totalNum"]) for row in site.sent], [(1, 23), (23, 23)])
        self.assertEqual(handler.findings, [])
        self.assertEqual(site.records["n2"]["speed"], 100)

    def test_unreadable_pptx_is_never_reported_as_one_page(self, _):
        file = {"url": "zjy/x.pptx", "ossOriUrl": "https://file.icve.com.cn/zjy/x.pptx"}
        site = FakeSite(self.tree(leaf(2, "ppt", fileUrl=file)))
        site.resource_args = Mock(return_value={})
        site.pptx_pages = Mock(return_value=0)
        handler = self.study(site)
        self.assertEqual(site.sent, [])
        self.assertIn("页数", handler.findings[0]["detail"])
        self.assertTrue(handler._course_failed)

    def test_a_file_without_a_length_is_not_guessed(self, _):
        with self.assertRaises(RuntimeError):
            file_total(resolve_zjy_rule("video"), '{"url":"x"}', lambda url: {}, lambda text: 0)

    def test_link_alone_cannot_confirm_video_duration(self, _):
        site = FakeSite(self.tree(leaf(1, fileUrl=None, linkUrl="example")))
        handler = self.study(site)
        self.assertEqual(site.sent, [])
        self.assertEqual(handler.findings, [])
        self.assertTrue(handler._course_pending)

    def test_video_with_no_file_or_link_keeps_the_expired_file_error(self, _):
        site = FakeSite(self.tree(leaf(1, fileUrl=None)))
        handler = self.study(site)
        self.assertEqual(site.sent, [])
        self.assertTrue(handler._course_failed)
        self.assertIn("课件文件已失效", handler.findings[0]["detail"])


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

    def test_another_course_on_the_same_login_observes_the_cooldown_after_pause(self):
        api, clock = self.api(), StudyClock()
        node = leaf(1, "img")
        api.study_nodes = Mock(return_value=[node])
        api.cell_info = Mock(side_effect=[node, node, {"studentStudyRecord": {"speed": 100}}])
        api.session.post.side_effect = [reply(THROTTLED), reply({"code": 200})]
        pause = threading.Event()
        pause.wait = Mock(side_effect=lambda timeout: pause.set() or True)
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), patch("zjy.main.random.uniform", return_value=0):
            ZjyHandler(client=api, course_rows=[COURSE], cancel_event=pause)
            ZjyHandler(client=api, course_rows=[dict(COURSE, courseInfoId="other")], cancel_event=clock)
        self.assertGreaterEqual(clock.now, 60)
        self.assertEqual(api.session.post.call_count, 2)

    def http_study(self, node):
        api, clock = self.api(), StudyClock()
        api.study_nodes = Mock(return_value=[node])
        api.resource_args = Mock(return_value={"duration": "00:00:55"})
        return api, clock

    def test_http_429_retry_after_seconds_waits_and_resends_only_refused_step(self):
        node = leaf(1)
        api, clock = self.http_study(node)
        api.session.post.side_effect = [
            reply({"code": 429}, status=429, headers={"Retry-After": "30"}),
            reply({"code": 200}),
            reply({"code": 200}),
        ]
        api.cell_info = Mock(side_effect=[
            dict(node, studentStudyRecord=None),
            dict(node, studentStudyRecord=None),
            {"studentStudyRecord": {"speed": 100}},
        ])
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        sent = [decrypt(call.kwargs["json"]["param"], "tok") for call in api.session.post.call_args_list]
        self.assertEqual([(r["actualNum"], r["studyTime"]) for r in sent], [(1, 1), (1, 1), (55, 5)])
        self.assertEqual(clock.now, 30)
        self.assertEqual(handler.findings, [])
        self.assertTrue(handler._course_processed)

    def test_http_429_http_date_waits_and_cooldown_is_never_shortened(self):
        node = leaf(1, "img")
        api, clock = self.http_study(node)
        api.session.post.side_effect = [
            reply({"code": 429}, status=429, headers={"Retry-After": formatdate(1045, usegmt=True)}),
            reply({"code": 200}),
        ]
        api.cell_info = Mock(side_effect=[
            dict(node, studentStudyRecord=None),
            dict(node, studentStudyRecord={"speed": 0}),
            {"studentStudyRecord": {"speed": 100}},
        ])
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.api.time.time", return_value=1000), \
                patch("zjy.main.random.uniform", return_value=0):
            api.study_pace.defer(20)
            api.study_pace.defer(5)  # a shorter pause must not cut an existing cooldown
            self.assertEqual(api.study_pace.next_write, 20)
            handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        # 20s shared cooldown, then the full 45s asked for by HTTP-date (from receipt at t=20).
        self.assertEqual(clock.now, 65)
        self.assertEqual(api.session.post.call_count, 2)
        self.assertTrue(handler._course_processed)

    def test_http_429_cooldown_survives_pause_and_is_shared_with_the_next_course(self):
        node = leaf(1, "img")
        api, clock = self.http_study(node)
        api.cell_info = Mock(side_effect=[node, node, {"studentStudyRecord": {"speed": 100}}])
        api.session.post.side_effect = [reply({"message": "请等待 25 秒后再试"}, status=429), reply({"code": 200})]
        pause = threading.Event()
        pause.wait = Mock(side_effect=lambda timeout: pause.set() or True)
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), patch("zjy.main.random.uniform", return_value=0):
            ZjyHandler(client=api, course_rows=[COURSE], cancel_event=pause)
            self.assertEqual(api.session.post.call_count, 1)
            ZjyHandler(client=api, course_rows=[dict(COURSE, courseInfoId="other")], cancel_event=clock)
        self.assertEqual(clock.now, 25)
        self.assertEqual(api.session.post.call_count, 2)

    def test_http_429_without_valid_retry_after_stops_without_blind_retry(self):
        past = formatdate(990, usegmt=True)
        cases = [
            (None, {"code": 429}),
            ("-3", {"code": 429}),
            ("abc", {"code": 429}),
            ("1.5", {"code": 429}),
            ("99999", {"code": 429}),
            ("9" * 5000, {"code": 429}),
            ("١٢", {"code": 429}),
            (past, {"code": 429}),
            # JSON keys must never impersonate the Retry-After HTTP header.
            (None, {"code": 429, "retry_after": "5", "_retryAfter": "5", "headers": {"Retry-After": "5"}}),
        ]
        for header, body in cases:
            with self.subTest(header=header, body=body):
                node = leaf(1, "img")
                api, clock = self.http_study(node)
                headers = {"Retry-After": header} if header is not None else {}
                api.session.post.return_value = reply(body, status=429, headers=headers)
                api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                        patch("zjy.api.time.time", return_value=1000), \
                        patch("zjy.main.random.uniform", return_value=0):
                    with self.assertRaises(RequestRateLimited):
                        ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                self.assertEqual(api.session.post.call_count, 1)

    def test_http_429_zero_retry_after_and_trailing_message_are_honoured(self):
        for limited in (
            reply({"code": 429}, status=429, headers={"Retry-After": "0"}),
            reply({"code": 429, "msg": "操作过于频繁，请等待5秒后重试，系统繁忙"}, status=429),
        ):
            with self.subTest(limited=limited):
                node = leaf(1, "img")
                api, clock = self.http_study(node)
                api.session.post.side_effect = [limited, reply({"code": 200})]
                api.cell_info = Mock(side_effect=[
                    dict(node, studentStudyRecord=None),
                    {"studentStudyRecord": {"speed": 0}},
                    {"studentStudyRecord": {"speed": 100}},
                ])
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                        patch("zjy.main.random.uniform", return_value=0):
                    handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                self.assertTrue(handler._course_processed)
                self.assertEqual(api.session.post.call_count, 2)
                if limited.headers:
                    self.assertEqual(clock.now, 0)
                else:
                    self.assertEqual(clock.now, 5)

    def test_throttled_write_requires_a_known_progress_state_to_retry(self):
        node = leaf(1, "img")
        for bad in ({}, {"studentStudyRecord": {}}, {"studentStudyRecord": {"speed": "未知"}}):
            with self.subTest(bad=bad):
                api, clock = self.http_study(node)
                api.cell_info = Mock(side_effect=[dict(node, studentStudyRecord=None), bad])
                api.session.post.return_value = reply({}, status=429, headers={"Retry-After": "10"})
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                        self.assertRaisesRegex(RequestRateLimited, "进度"):
                    ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                self.assertEqual(api.session.post.call_count, 1)

    def test_http_429_recheck_is_final_when_complete_and_skips_an_already_open_video(self):
        node = leaf(1)
        for speed, writes in ((100, 1), (12, 2)):
            with self.subTest(speed=speed):
                api, clock = self.http_study(node)
                api.session.post.side_effect = [
                    reply({}, status=429, headers={"Retry-After": "12"}), reply({"code": 200})]
                api.cell_info = Mock(side_effect=[
                    dict(node, studentStudyRecord=None), {"studentStudyRecord": {"speed": speed}},
                    {"studentStudyRecord": {"speed": 100}}])
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
                    handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                self.assertTrue(handler._course_processed)
                self.assertEqual(api.session.post.call_count, writes)
                self.assertEqual(api.cell_info.call_count, writes + 1)
                if speed == 12:
                    sent = decrypt(api.session.post.call_args.kwargs["json"]["param"], "tok")
                    self.assertEqual(sent["actualNum"], 55)

    def test_business_429_chinese_wait_and_invalid_business_429(self):
        node = leaf(1, "img")
        api, clock = self.http_study(node)
        api.session.post.side_effect = [
            reply({"code": 429, "msg": "操作过于频繁，请稍等 40 秒后再试"}),
            reply({"code": 200}),
        ]
        api.cell_info = Mock(side_effect=[
            dict(node, studentStudyRecord=None),
            dict(node, studentStudyRecord={"speed": 0}),
            {"studentStudyRecord": {"speed": 100}},
        ])
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(clock.now, 40)
        self.assertEqual(api.session.post.call_count, 2)
        self.assertTrue(handler._course_processed)

        for message in ("操作过于频繁", "请稍等 99 分钟后再试",
                        "请稍等 0 秒后再试", "5秒内请求过多", "请在5秒之前完成",
                        "请稍等 -5 秒后再试", "请稍等 1.5 秒后再试", "请稍等 1 分钟 30 秒后再试"):
            with self.subTest(message=message):
                api, clock = self.http_study(node)
                api.session.post.return_value = reply({"code": 429, "msg": message})
                api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                        patch("zjy.main.random.uniform", return_value=0):
                    with self.assertRaises(RequestRateLimited):
                        ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                self.assertEqual(api.session.post.call_count, 1)

    def test_http_429_second_limit_stops_and_auth_500_network_are_not_rewritten(self):
        node = leaf(1, "img")
        api, clock = self.http_study(node)
        api.session.post.side_effect = [
            reply({"code": 429}, status=429, headers={"Retry-After": "15"}),
            reply({"code": 429}, status=429, headers={"Retry-After": "15"}),
        ]
        api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=0):
            with self.assertRaises(RequestRateLimited):
                ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(api.session.post.call_count, 2)
        self.assertGreaterEqual(clock.now, 15)

        api, clock = self.http_study(node)
        api.session.post.return_value = reply({"code": 401, "msg": "未登录"}, status=401)
        api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
        with self.assertRaises(AuthenticationExpired):
            ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(api.session.post.call_count, 1)

        api, clock = self.http_study(node)
        api.session.post.return_value = reply({"code": 500, "msg": "内部服务器错误"}, status=500)
        api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
        with patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(api.session.post.call_count, 1)
        self.assertEqual([f["code"] for f in handler.findings], ["resource_error"])

        api, clock = self.http_study(node)
        api.session.post.side_effect = requests.ConnectionError("dropped")
        api.cell_info = Mock(return_value=dict(node, studentStudyRecord=None))
        with patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
        self.assertEqual(api.session.post.call_count, 1)
        self.assertEqual([f["code"] for f in handler.findings], ["resource_error"])

    def test_dynamic_pace_stretches_on_limit_and_recovers_gradually(self):
        clock, pace = StudyClock(), StudyPace()
        client = Mock(study_pace=pace)
        handler = ZjyHandler(client=client, course_rows=[], cancel_event=clock, max_workers=2)
        responses = [THROTTLED] + [{"code": 200, "msg": "操作成功"}] * 50
        client.study_record = Mock(side_effect=lambda record: responses.pop(0))
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=3.0):
            base_interval = 3.0
            with pace.turn(clock):
                delay = handler._send({"sourceId": "a"})
            self.assertEqual(delay, 60)
            self.assertGreater(pace.stretch, 1.0)
            self.assertEqual(handler.max_workers, 2)  # unchanged, never grown

            # A normal write after the cooldown is spaced by the stretched interval.
            with pace.turn(clock):
                self.assertIsNone(handler._send({"sourceId": "b"}))
            self.assertGreater(pace.next_write - clock.now, base_interval)

            # Normal responses gradually recover toward (never below) the base interval.
            for _ in range(40):
                with pace.turn(clock):
                    handler._send({"sourceId": "c"})
            self.assertEqual(pace.stretch, 1.0)

        # The shared pace stretches spacing for another course on the same login too.
        other = ZjyHandler(client=client, course_rows=[], cancel_event=clock, max_workers=1)
        client.study_record = Mock(return_value=THROTTLED)
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=3.0):
            with other._pace.turn(clock):
                other._send({"sourceId": "x"})
        self.assertGreater(handler._pace.stretch, 1.0)

    def test_zero_or_short_retry_after_uses_the_new_stretched_spacing(self):
        api, clock = self.api(), StudyClock()
        api.session.post.side_effect = [
            reply({"code": 429}, status=429, headers={"Retry-After": "0"}),
            reply({"code": 429}, status=429, headers={"Retry-After": "1"}),
            reply({"code": 200}),
        ]
        handler = ZjyHandler(client=api, course_rows=[], cancel_event=clock)
        starts = []
        with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                patch("zjy.main.random.uniform", return_value=2.0):
            for key in ("a", "b", "c"):
                with api.study_pace.turn(clock):
                    starts.append(clock.now)
                    handler._send({"sourceId": key})
        # The first two limits stretch the 2s base to 3s, then 4.5s.
        self.assertEqual(starts, [0, 3.0, 7.5])

    def test_non_limit_failures_break_clean_writes_without_relaxing_limits(self):
        for failure, error in (
                ({"code": 500, "msg": "内部服务器错误"}, RuntimeError),
                (requests.Timeout("slow"), requests.Timeout),
                ({}, RuntimeError),
                ({"code": 500, "msg": "该资源类型无法学习"}, UnlearnableResource)):
            with self.subTest(failure=failure):
                clock, pace = StudyClock(), StudyPace()
                client = Mock(study_pace=pace)
                success = {"code": 200}
                client.study_record.side_effect = [THROTTLED] + [success] * 4 + [failure] + [success] * 5
                handler = ZjyHandler(client=client, course_rows=[], cancel_event=clock)

                def send():
                    with pace.turn(clock):
                        return handler._send({"sourceId": "x"})

                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now):
                    self.assertEqual(send(), 60)
                    for _ in range(4):
                        send()
                    self.assertEqual(pace.clean_writes, 4)
                    with self.assertRaises(error):
                        send()
                    self.assertEqual(pace.clean_writes, 0)
                    for _ in range(4):
                        send()
                    self.assertEqual((pace.stretch, pace.limit_streak), (1.5, 1))
                    send()
                    self.assertEqual((pace.stretch, pace.limit_streak), (1.0, 0))

    def test_untimed_429_slows_shared_pace_without_retry(self):
        node = leaf(1, "img")
        for status in (429, 200):
            with self.subTest(status=status):
                api, clock = self.http_study(node)
                starts = []

                def post(*args, **kwargs):
                    starts.append(clock.now)
                    if len(starts) == 1:
                        return reply({"code": 429}, status=status)
                    return reply({"code": 200})

                api.session.post.side_effect = post
                api.cell_info = Mock(side_effect=[node, node, {"studentStudyRecord": {"speed": 100}}])
                with patch("zjy.api.time.monotonic", side_effect=lambda: clock.now), \
                        patch("zjy.main.random.uniform", return_value=2.0):
                    with self.assertRaises(RequestRateLimited):
                        ZjyHandler(client=api, course_rows=[COURSE], cancel_event=clock)
                    api.session.post.assert_called_once()
                    self.assertEqual((api.study_pace.stretch, api.study_pace.limit_streak), (1.5, 1))
                    self.assertEqual(clock.now, 0)
                    clock = StudyClock()
                    other = dict(COURSE, courseInfoId="other")
                    handler = ZjyHandler(client=api, course_rows=[other], cancel_event=clock)
                self.assertTrue(handler._course_processed)
                self.assertEqual(starts, [0, 3.0])

    def test_unknown_study_write_response_is_never_resent(self):
        for outcome in (None, {}, requests.Timeout("slow")):
            with self.subTest(outcome=outcome):
                site = FakeSite({0: [leaf(1, "img")]})
                if isinstance(outcome, Exception):
                    site.study_record = Mock(side_effect=outcome)
                else:
                    site.study_record = Mock(return_value=outcome)
                with patch("zjy.main.random.uniform", return_value=0):
                    handler = ZjyHandler(client=site, course_rows=[COURSE], max_workers=1)
                self.assertEqual(site.study_record.call_count, 1)
                self.assertFalse(handler._course_processed)

    @patch("zjy.api.requests.get")
    def test_pptx_pages_reads_only_the_directory_from_the_file_server(self, get):
        api = self.api()
        source = io.BytesIO()
        with zipfile.ZipFile(source, "w") as archive:
            for name in ("ppt/media/image.png", "ppt/presentation.xml", "ppt/slides/slide1.xml", "ppt/slides/slide3.xml",
                         "ppt/slides/_rels/slide1.xml.rels", "ppt/slideMasters/slideMaster1.xml", "ppt/notesSlides/notesSlide1.xml"):
                archive.writestr(name, b"test")
        response = get.return_value
        response.status_code = 206
        response.iter_content.return_value = [source.getvalue()[25:]]
        url = "https://file.icve.com.cn/zjy/test.pptx?signature=private"
        self.assertEqual(api.pptx_pages(url), 2)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertTrue(get.call_args.kwargs["headers"]["Range"].startswith("bytes=-"))
        self.assertNotIn("Authorization", get.call_args.kwargs["headers"])
        api.session.request.assert_not_called()
        response.close.assert_called_once()
        response.iter_content.return_value = [b"not a slide deck"]
        self.assertEqual(api.pptx_pages(url), 0)
        response.status_code = 200
        response.iter_content.return_value = [bytes(1024 * 1024), source.getvalue()]
        self.assertEqual(api.pptx_pages(url), 0)
        response.status_code = 302
        self.assertEqual(api.pptx_pages(url), 0)
        get.reset_mock()
        for bad in ("http://file.icve.com.cn/a.pptx", "https://file.icve.com.cn@elsewhere.invalid/a.pptx",
                    "https://file.icve.com.cn.evil.invalid/a.pptx", "https://file.icve.com.cn/a.pdf"):
            self.assertEqual(api.pptx_pages(bad), 0)
        get.assert_not_called()

    @patch("zjy.api.time.sleep")
    def test_a_directory_that_keeps_failing_is_not_an_empty_one(self, _):
        api = self.api()
        api.session.request.return_value = reply({"code": 500, "msg": "内部服务器错误"})
        with self.assertRaises(PlatformUnavailable):
            api.study_nodes(COURSE)
        self.assertEqual(api.session.request.call_count, 3)
        api.session.request.return_value = reply([{"id": "a"}])
        self.assertEqual(api.study_nodes(COURSE), [{"id": "a"}])

    def test_cell_info_unlearnable_is_skipped_without_retry_or_write(self):
        api = self.api()
        api.study_nodes = Mock(return_value=[leaf(1, "全景"), leaf(2, "img")])
        bad = reply({"code": 500, "msg": "资源类型无法学习，请核对数据！"})
        opened = reply({"code": 200, "data": dict(leaf(2, "img"), studentStudyRecord=None)})
        done = reply({"code": 200, "data": dict(leaf(2, "img"), studentStudyRecord={"speed": 100})})
        api.session.request.side_effect = [bad, opened, done]
        api.session.post.return_value = reply({"code": 200})
        with patch("zjy.api.time.sleep") as sleep, patch("zjy.main.random.uniform", return_value=0):
            handler = ZjyHandler(client=api, course_rows=[COURSE])
        self.assertEqual([c.kwargs["params"]["id"] for c in api.session.request.call_args_list], ["n1", "n2", "n2"])
        posts = [decrypt(c.kwargs["json"]["param"], "tok") for c in api.session.post.call_args_list]
        self.assertEqual([p["sourceId"] for p in posts], ["n2"])
        sleep.assert_not_called()
        self.assertTrue(all(r.close.called for r in (bad, opened, done)))
        self.assertEqual(handler.findings, [])
        self.assertFalse(handler._course_failed)
        self.assertTrue(handler._course_processed)

    @patch("zjy.api.time.sleep")
    def test_a_type_refusal_on_a_directory_read_is_still_a_directory_failure(self, _):
        api = self.api()
        api.session.request.return_value = reply({"code": 500, "msg": "该资源类型无法学习"})
        with self.assertRaises(PlatformUnavailable):
            api.study_nodes(COURSE)
        self.assertEqual(api.session.request.call_count, 3)

    @patch("zjy.api.time.sleep")
    def test_cell_info_other_500_retries_and_auth_429_keep_errors(self, sleep):
        api = self.api()
        for status, payload, error, tries in (
                (200, {"code": 500, "msg": "内部服务器错误"}, PlatformUnavailable, 3),
                (200, {"code": 500, "msg": "该资源类型暂时无法学习，请稍后重试"}, PlatformUnavailable, 3),
                (401, {"code": 401, "msg": "未授权"}, AuthenticationExpired, 1),
                (200, {"code": 429, "msg": "频繁"}, RequestRateLimited, 1)):
            with self.subTest(payload=payload):
                responses = [reply(payload, status=status) for _ in range(tries)]
                api.session.request.side_effect = responses
                with self.assertRaises(error):
                    api.cell_info("n1", "k")
                self.assertEqual(api.session.request.call_count, tries)
                self.assertTrue(all(r.close.called for r in responses))
                api.session.request.reset_mock()
        self.assertEqual(sleep.call_count, 4)


class ExamTest(unittest.TestCase):
    def setUp(self):
        self.api = ZjyExamAPI(Mock(user_id="u", access_token="tok", default_base_url="https://x"), session=Mock(headers={}))
        self.api.session.request.side_effect = self.serve
        self.records, self.items, self.calls, self.body = [], [], [], None
        self.makes = [{"id": "real", "status": 1}]
        self.homework = {"name": "作业", "duration": "0", "questions": [QUESTION, {"id": "q2", "typeId": 6, "title": "谈谈"}]}
        self.submit_reply = {"code": 200, "msg": "操作成功"}
        self.info = {}
        self.left = 0
        self.beat_reply = {"code": 200, "data": {"time": 100}}
        self.exam = {"name": "期末", "duration": "60", "surplusSecond": 3000, "signId": "a+b", "groupId": "g", "optionDisorder": 1,
                     "taskExamRecord": {"id": "real", "status": 0},
                     "questions": [QUESTION, {"id": "q2", "typeId": 11, "title": "读", "questionSubList": [
                         {"id": "s1", "typeId": 6, "title": "谈谈", "knowledgePointsId": "kp2"}]}]}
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
            self.assertEqual((kwargs["params"]["classId"], kwargs["params"]["device"]), ("k", "1"))
            self.paper_params = kwargs["params"]
            return reply(self.homework)
        if path == "/spoc/exam/info":
            self.assertEqual(kwargs["params"], {"id": "e", "classId": "k"})
            return reply({"code": 200, "data": dict(self.info, answerCount=self.left)})
        if path == "/spoc/exam/loadExamPaper":
            self.assertEqual(kwargs["json"], {"device": "1", "id": "e", "resitId": None, "classId": "k"})
            return reply({"code": 200, "data": self.exam})
        if path == "/spoc/exam/record/saveInfo":
            return reply({"code": 200, "data": {"id": "made"}})
        if path == "/spoc/exam/record/updateExamTime":
            self.beat = kwargs["json"]
            return reply(self.beat_reply)
        if (method, path) == ("POST", "/spoc/exam/record"):
            self.body = json.loads(unquote(base64.b64decode(kwargs["data"]).decode()))
            self.records.extend(self.makes)
            return reply(self.submit_reply)
        if path == "/spoc/taskExamProblemRecord/examRecordPaperList":
            self.assertEqual(kwargs["params"]["taskId"], "real")
            return reply({"code": 200, "data": [dict(QUESTION, answer="1", recordAnswer="0", paperId=None)]})
        raise AssertionError(path)

    def listed(self, category=1, **item):
        self.items = [dict({"id": "e", "name": "第一次作业", "categoryId": str(category), "typeId": "1",
                            "questionSettingMethod": "1", "status": None}, **item)]
        return self.api.catalog(COURSE, category)[0]

    def hand_in(self, paper):
        self.api.submit({"examId": "e", "categoryId": 2, "courseId": "c", "courseInfoId": "ci", "examTime": 30,
                         "id": paper["taskExamRecord"]["id"], "examName": "期末", "taskExamProblemRecordList": [
                             {"questionNo": 0, "paperId": "q1", "answer": "1", "optionSort": "[]"},
                             {"questionNo": "[1, 0]", "paperId": "q2", "paperSubId": "s1", "answer": "好"}]})

    def test_an_exam_goes_in_under_its_own_record_and_signature(self):
        item = self.listed(2)
        self.assertTrue(task_availability(item, 2).available)
        self.assertTrue(item["_start"])
        paper = self.api.paper("e")
        self.assertEqual((paper["taskExamRecord"]["id"], paper["surplusSecond"]), ("real", 3000))
        self.hand_in(paper)
        self.assertEqual({k: self.body[k] for k in ("id", "sid", "groupId", "classId", "categoryId", "isAuto", "device")},
                         {"id": "real", "sid": "a+b", "groupId": "g", "classId": "k", "categoryId": 2, "isAuto": 0, "device": "1"})
        self.assertEqual(self.body["examTime"], 60 * 60 - 3000 + 30)  # what was used before it was opened here counts
        self.assertEqual(self.body["taskExamProblemRecordList"], [
            {"answer": "1", "paperId": "q1", "knowledgePointsId": "kp", "questionNo": 1, "typeId": "1", "optionSort": "[]"},
            {"answer": "好", "paperId": "q2", "paperSubId": "s1", "knowledgePointsId": "kp2", "questionNo": 2, "typeId": "6",
             "fileInfo": "[]"}])
        self.assertTrue(self.api.verify_submitted("e", "real"))

    def test_the_shared_runner_takes_an_exam_from_opening_to_confirmed(self):
        item = self.listed(2)
        self.exam["questions"] = [QUESTION, {"id": "q3", "typeId": "3", "title": "对吗"}]
        ai = Mock()
        ai.config.model = "m"
        ai.answer.side_effect = lambda q: {"answer": True if q["type"] == "判断题" else "B", "confidence": 1, "explanation": ""}
        with tempfile.TemporaryDirectory() as directory:
            report = AnswerRunner(self.api, ai, output_dir=directory, auto_submit=True).run_paper(dict(COURSE, id="ci"), item, 2)
        self.assertEqual(report["status"], "submitted", report.get("message"))
        self.assertEqual([(r["questionNo"], r["answer"]) for r in self.body["taskExamProblemRecordList"]], [(1, "1"), (2, "1")])
        self.assertEqual(sum(path == "/spoc/exam/loadExamPaper" for _, path in self.calls), 1)

    def test_an_exam_left_open_goes_on_and_a_handed_in_one_does_not(self):
        self.listed(2)
        self.records = [{"id": "real", "status": 0}]
        self.assertEqual(self.api.paper("e")["taskExamRecord"]["id"], "real")
        self.exam["taskExamRecord"]["status"] = 1
        with self.assertRaises(TaskUnavailableError):
            self.api.paper("e")
        self.calls.clear()
        self.records = [{"id": "real", "status": 2}]
        with self.assertRaises(TaskUnavailableError):
            self.api.paper("e")
        self.assertNotIn(("POST", "/spoc/exam/loadExamPaper"), self.calls)

    def test_an_exam_without_a_record_gets_one(self):
        self.listed(2)
        self.exam.update(taskExamRecord=None, surplusSecond=None)
        paper = self.api.paper("e")
        self.assertEqual((paper["taskExamRecord"]["id"], paper["surplusSecond"]), ("made", None))

    def test_the_exam_clock_is_reported_and_only_a_real_end_stops_it(self):
        self.listed(2)
        self.api.paper("e")
        self.api.heartbeat(dict(COURSE, id="ci"), "e", "real", 10)
        self.assertEqual((self.beat["taskId"], self.beat["examTime"], self.beat["sid"]), ("real", 10, "a%2Bb"))
        self.beat_reply = {"code": 500, "msg": "内部服务器错误"}
        self.api.heartbeat(dict(COURSE, id="ci"), "e", "real", 10)
        self.beat_reply = {"code": 500, "msg": "您已在另一台设备作答"}
        with self.assertRaises(ExamError):
            self.api.heartbeat(dict(COURSE, id="ci"), "e", "real", 10)

    def test_a_paper_that_is_over_says_so_instead_of_sending_people_to_the_platform(self):
        over = {"startTime": "2026-12-01 08:00:00", "endTime": "2026-12-02 08:00:00"}
        for category, extra in ((2, {}), (2, {"typeId": "2"}), (1, {"typeId": "3"}), (1, {"questionSettingMethod": "3"})):
            self.assertEqual(task_availability(self.listed(category, **dict(over, **extra)), category).label, "已截止")
        self.assertEqual(task_availability(self.listed(1, typeId="3"), 1).label, "暂不支持")

    def test_a_paper_out_of_attempts_is_not_offered(self):
        item = self.listed(status=2, frequency="1")
        self.assertEqual(task_availability(item, 1).label, "次数用完")
        self.assertNotIn(("GET", "/spoc/exam/info"), self.calls)
        self.assertEqual(task_availability(self.listed(status=1, frequency="2"), 1).label, "次数用完")

    def test_a_paper_with_attempts_left_may_be_done_again_but_is_not_called_for(self):
        self.left = 1
        self.records = [{"id": "old", "status": 2}]
        item = self.listed(status=2, frequency="2")
        self.assertTrue(task_availability(item, 1).available)
        self.assertEqual((item["_left"], item["_handed_in"], "_redo" in item), (1, True, False))
        self.assertTrue(self.api.paper("e")["questions"])
        self.left = 0  # used up elsewhere since the list was read
        with self.assertRaises(TaskUnavailableError):
            self.api.paper("e")

    def test_a_paper_the_teacher_returned_is_to_be_done_again(self):
        self.left = 1
        self.records = [{"id": "old", "status": -1}]
        item = self.listed(status=-1, frequency="1")
        self.assertTrue(task_availability(item, 1).available)  # -1 is 未开始 on the other sites
        self.assertTrue(item["_redo"] and item["_returned"])
        self.assertEqual(self.api.completion_status("e"), "not_started")
        task = self.api.paper("e")["taskExamRecord"]["id"]
        self.records.append({"id": "real", "status": 1})
        self.assertTrue(self.api.verify_submitted("e", task))

    def test_a_count_that_cannot_be_read_or_an_archived_paper_is_not_offered(self):
        self.left = None
        self.assertEqual(task_availability(self.listed(status=2, frequency="3"), 1).label, "状态未知")
        self.assertTrue(task_availability(self.listed(status=2, frequency="99"), 1).available)  # no limit
        self.assertEqual(task_availability(self.listed(isRecovery=1), 1).label, "已归档")

    def test_the_list_itself_tells_what_was_handed_in(self):
        for status in (1, 2):
            self.assertTrue(self.listed(2, status=status)["_handed_in"])
        self.assertNotIn("_handed_in", self.listed(2))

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
        self.assertEqual({k: self.body[k] for k in ("classId", "groupId", "userId", "isLast", "device", "updateBy", "updateTime")},
                         {"classId": "k", "groupId": "g", "userId": "", "isLast": True, "device": "1",
                          "updateBy": "", "updateTime": ""})
        first, second = self.body["taskExamProblemRecordList"]
        self.assertEqual((first["knowledgePointsId"], "fileInfo" in first, second["fileInfo"]), ("kp", False, "[]"))
        self.assertNotIn("knowledgePointsId", second)
        self.assertTrue(self.api.verify_submitted("e", task))
        self.assertEqual(attempt_state(self.api.records("e"), task), "submitted")
        memory = Mock()
        self.assertEqual(learn(self.api, memory, dict(COURSE, id="ci"), "e", task), 1)
        self.assertEqual(memory.remember_correct.call_args.args[1], ["乙"])

    def test_random_homework_uses_the_web_header_and_the_group_from_the_opened_paper(self):
        item = self.listed(questionSettingMethod="2", classGroupId="not-the-paper-group", resitId="null")
        self.info, self.left = {"groupId": "initial"}, 1
        self.homework.update(groupId=0, questions=[dict(QUESTION, knowledgePointsId=None),
                                                   {"id": "q2", "typeId": "3", "title": "对吗"}])
        ai = Mock()
        ai.config.model = "m"
        ai.answer.side_effect = lambda q: {"answer": True if q["type"] == "判断题" else "B"}
        with tempfile.TemporaryDirectory() as directory:
            report = AnswerRunner(self.api, ai, directory, auto_submit=True).run_paper(dict(COURSE, id="ci"), item, 1)
        self.assertEqual(report["status"], "submitted", report.get("message"))
        self.assertEqual(self.api.session.headers["log-equipment"], "3")
        self.assertEqual(self.paper_params["groupId"], "initial")
        self.assertEqual(self.body["groupId"], 0)
        self.assertEqual(self.body["resitId"], "")
        self.assertNotIn("id", self.body)
        first, second = self.body["taskExamProblemRecordList"]
        self.assertEqual([r["questionNo"] for r in (first, second)], [0, 1])
        self.assertEqual([opt["SortOrder"] for opt in json.loads(first["optionSort"])], ["0", "1"])
        self.assertNotIn("knowledgePointsId", first)
        self.assertNotIn("knowledgePointsId", second)

    def test_only_a_new_run_with_confirmed_zero_submissions_can_reopen_the_failed_homework(self):
        item = self.listed(questionSettingMethod="2")
        self.homework.update(questions=[QUESTION])
        self.info = {"examStatus": 2, "allSubmitCount": 0, "taskId": None}
        self.left = 1
        self.submit_reply = {"code": 500, "msg": 'For input string: "null"'}
        self.makes = []
        ai = Mock()
        ai.config.model = "m"
        ai.answer.return_value = {"answer": "A"}

        def run():
            # A new job has no in-memory mapping for the temporary task id from the old report.
            api = ZjyExamAPI(Mock(user_id="u", access_token="tok", default_base_url="https://x"), session=Mock(headers={}))
            api.session.request.side_effect = self.serve
            api.register(item)
            return AnswerRunner(api, ai, directory, auto_submit=True).run_paper(dict(COURSE, id="ci"), item, 1)

        with tempfile.TemporaryDirectory() as directory:
            first = run()
            self.assertEqual(first["status"], "submission_unknown")
            self.assertIn("解析交卷参数", first["message"])
            self.assertEqual(self.calls.count(("POST", "/spoc/exam/record")), 1)
            self.submit_reply, self.makes = {"code": 200}, [{"id": "real", "status": 1}]
            self.records = [{"id": "other", "status": 1}]
            self.assertEqual(run()["status"], "submission_unknown")
            self.records = []
            for extra in ({"allSubmitCount": None}, {"allSubmitCount": 1}, {"taskId": "draft"}, {"examStatus": 3}):
                with patch.dict(self.info, extra):
                    self.assertEqual(run()["status"], "submission_unknown")
            self.assertEqual(self.calls.count(("GET", "/spoc/exam/paper")), 1)
            self.assertEqual(self.calls.count(("POST", "/spoc/exam/record")), 1)
            self.assertEqual(run()["status"], "submitted")
            self.assertEqual(self.calls.count(("POST", "/spoc/exam/record")), 2)

    def test_the_legacy_null_error_is_not_a_general_retry_for_unknown_submissions(self):
        self.listed(questionSettingMethod="2", _completion_status="not_started")
        self.info, self.left = {"examStatus": "2", "allSubmitCount": "0"}, 1
        previous = {"exam_id": "e", "category": 1, "task_id": "zjy-new-old", "status": "submission_unknown",
                    "message": '平台拒绝请求（code=500：For input string: "null"）；请在网页检查开放时间、权限及作答条件'}
        for extra in ({"message": "timeout"}, {"status": "submitting"}, {"task_id": "real"}, {"category": 2},
                      {"submitted_task_ids": ["old"]}, {"exam_id": "different"}):
            self.assertFalse(self.api.can_reopen_unrecorded("e", dict(previous, **extra)))
        self.assertTrue(self.api.can_reopen_unrecorded("e", previous))
        self.left = 0
        self.assertFalse(self.api.can_reopen_unrecorded("e", previous))

    def test_a_hand_in_that_left_no_record_is_not_confirmed(self):
        self.makes = []
        self.listed()
        task = self.api.paper("e")["taskExamRecord"]["id"]
        self.api.submit({"examId": "e", "id": task, "taskExamProblemRecordList": []})
        self.assertFalse(self.api.verify_submitted("e", task))
        self.assertIsNone(attempt_state(self.api.records("e"), task))
        with self.assertRaises(ExamError):
            self.api.submit({"examId": "e", "id": task, "taskExamProblemRecordList": []})
        self.assertEqual(self.calls.count(("POST", "/spoc/exam/record")), 1)

    def test_a_paper_already_handed_in_or_left_open_is_not_opened_again(self):
        self.listed()
        for status in (0, 1, 2):
            self.records = [{"id": "old", "status": status}]
            with self.assertRaises(TaskUnavailableError):
                self.api.paper("e")
        self.assertNotIn(("GET", "/spoc/exam/paper"), self.calls)

    def test_an_unreadable_history_is_not_no_history(self):
        self.listed()
        for rows in (None, []):
            self.api.session.request.side_effect = lambda *a, **k: reply({"code": 200, "rows": rows, "total": 3})
            with self.assertRaises(ExamError):
                self.api.completion_status("e")


if __name__ == "__main__":
    unittest.main()
