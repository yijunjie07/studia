import json
import tempfile
import unittest
from unittest.mock import Mock

import requests

from cx.exam_api import CxExamAPI
from mooc.answer import AnswerRunner
from tests.test_cx_questions import WORK_HTML


class Response:
    def __init__(self, text="", payload=None):
        self.text = text if payload is None else json.dumps(payload, ensure_ascii=False)
        self.status_code = 200
        self.url = "https://mooc1.chaoxing.com/test"


class FakeSession:
    def __init__(self):
        self.writes = []
        self.records = "作答记录 暂无记录"
        self.detail = "第1次作答 我的答案 正确答案"
        self.timeout_writes = 0

    def request(self, method, url, **kwargs):
        if url.endswith("/api/work"):
            return Response(WORK_HTML)
        if url.endswith("/work/record-list"):
            if isinstance(self.records, list):
                return Response(self.records.pop(0) if len(self.records) > 1 else (self.records[0] if self.records else ""))
            return Response(self.records)
        if url.endswith("/work/record-detail"):
            return Response(self.detail)
        if url.endswith("/work/addStudentWorkNew"):
            self.writes.append(dict(kwargs["data"]))
            if self.timeout_writes:
                self.timeout_writes -= 1
                raise requests.ReadTimeout("late")
            return Response(payload={"status": True, "msg": "ok"})
        raise AssertionError(url)


class Client:
    def __init__(self):
        self.session = FakeSession()
        self._read_retries = 0

    @property
    def user_id(self):
        return "42"


ITEM = {"id": "work-1", "name": "章节测验", "workId": "9001", "courseId": "101",
        "clazzId": "202", "cpi": "42", "knowledgeid": "303", "ktoken": "kt", "enc": "enc",
        "originJobId": "work-1"}
COURSE = {"id": "101:202", "courseId": "101", "clazzId": "202", "cpi": "42"}


class AI:
    config = type("Config", (), {"model": "fake-ai"})()

    def answer(self, question):
        if question["type_id"] == 3:
            return {"answer": True, "confidence": 0.9, "brief": ""}
        return {"answer": "A" if question["type_id"] == 1 else ["A", "B"], "confidence": 0.9, "brief": ""}

    guess = answer


class CxExamTest(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.api = CxExamAPI(self.client)
        self.api.register(ITEM)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def run_paper(self, auto):
        runner = AnswerRunner(self.api, AI(), output_dir=self.temp.name, auto_submit=auto, max_workers=1)
        return runner.run_paper(COURSE, ITEM, 1)

    def test_preview_generates_without_writing(self):
        report = self.run_paper(False)
        self.assertEqual(report["status"], "preview")
        self.assertEqual(len(self.client.session.writes), 0)

    def test_auto_submit_saves_then_submits_once(self):
        self.client.session.records = ["作答记录 暂无记录", "草稿", "第1次作答 成绩 90 <input name='workAnswerId' value='cx-work-work-1'> 已提交"]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submitted")
        self.assertEqual([w["pyFlag"] for w in self.client.session.writes], ["1", ""])

    def test_submit_timeout_is_never_retried_and_is_unknown(self):
        # Saving succeeds; only the irreversible final write times out.
        original = self.client.session.request
        calls = []
        def request(method, url, **kwargs):
            if url.endswith("addStudentWorkNew") and kwargs["data"].get("pyFlag") == "":
                calls.append(1)
                raise requests.ReadTimeout("late")
            return original(method, url, **kwargs)
        self.client.session.request = request
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submission_unknown")
        self.assertEqual(len(calls), 1)

    def test_three_completion_states(self):
        self.assertEqual(self.api.completion_status(ITEM), "not_started")
        self.client.session.records = "第1次作答 成绩 80 <input name='workAnswerId' value='cx-work-work-1'> 已提交"
        self.assertEqual(self.api.completion_status(ITEM), "submitted")
        self.client.session.records = "作答记录 暂无记录"
        self.api._papers["work-1"] = {"draft": True, "task_id": "cx-work-work-1"}
        self.assertEqual(self.api.completion_status(ITEM), "draft")

    def test_draft_record_is_not_handed_in(self):
        self.client.session.records = "第1次作答 <input name='workAnswerId' value='88'> 未提交 草稿"
        rows = self.api.records("work-1")
        self.assertEqual([r["status"] for r in rows], [0, 0])
        self.assertEqual(self.api.completion_status(ITEM), "draft")

    def test_draft_paper_opens_for_more_answers(self):
        self.client.session.records = "第1次作答 <input name='workAnswerId' value='88'> 未提交 草稿"
        self.api.records("work-1")
        paper = self.api.paper("work-1")
        self.assertEqual(paper["taskExamRecord"]["status"], 0)
        self.assertEqual(paper["taskExamRecord"]["id"], "88")
        self.assertGreaterEqual(len(paper["questions"]), 1)

    def test_current_draft_stays_answerable_after_an_older_submission(self):
        self.client.session.records = "第1次作答 已提交 <input name='workAnswerId' value='88'> 未提交 草稿"
        self.api.records("work-1")
        paper = self.api.paper("work-1")
        self.assertEqual(paper["taskExamRecord"]["status"], 0)
        self.assertEqual(paper["taskExamRecord"]["id"], "88")

    def test_work_heartbeat_is_a_safe_noop(self):
        self.assertEqual(self.api.heartbeat(COURSE, "work-1", "cx-work-work-1", 30), {"status": True})

    def test_missing_record_detail_never_reports_submitted(self):
        self.client.session.records = ["作答记录 暂无记录", "草稿", "第1次作答 <input name='workAnswerId' value='cx-work-work-1'> 已提交"]
        self.client.session.detail = "网络错误"
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submission_unknown")


if __name__ == "__main__":
    unittest.main()
