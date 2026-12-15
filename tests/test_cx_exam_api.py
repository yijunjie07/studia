import json
import tempfile
import unittest
from unittest.mock import Mock

import requests

from cx.exam_api import CxExamAPI
from mooc.answer import AnswerRunner
from tests.test_cx_questions import WORK_HTML

# The opened work page names this attempt (its workAnswerId field); record-list is asked about that attempt.
WORK_PAGE = WORK_HTML.replace("</form>", '<input name="workAnswerId" value="cx-work-work-1"></form>')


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
        self.work = WORK_PAGE
        self.record_reads = []

    def request(self, method, url, **kwargs):
        if url.endswith("/api/work"):
            return Response(self.work)
        if url.endswith("/work/record-list"):
            self.record_reads.append(dict(kwargs.get("params") or {}))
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
OPENED = dict(ITEM, workAnswerId="88")  # an attempt the work page has handed out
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

    def test_unopened_work_takes_its_state_from_the_card(self):
        # Before the work page is opened there is no attempt for record-list to answer about.
        self.assertEqual(self.api.completion_status(dict(ITEM, jobid="work-1", job=True)), "not_started")
        self.assertEqual(self.api.completion_status(dict(ITEM, jobid="work-1")), "submitted")
        self.assertEqual(self.api.completion_status(dict(ITEM, isPassed=True)), "submitted")
        self.assertEqual(self.client.session.record_reads, [])

    def test_opened_attempt_states_come_from_the_record_list(self):
        self.client.session.records = "第1次作答 成绩 80 <input name='workAnswerId' value='88'> 已提交"
        self.assertEqual(self.api.completion_status(OPENED), "submitted")
        self.client.session.records = "作答记录 暂无记录"
        self.assertEqual(self.api.completion_status(OPENED), "not_started")
        self.api._papers["work-1"] = {"draft": True, "task_id": "cx-work-work-1"}
        self.assertEqual(self.api.completion_status(ITEM), "draft")
        self.assertEqual(self.client.session.record_reads[0]["workAnswerId"], "88")

    def test_draft_record_is_not_handed_in(self):
        self.api._papers["work-1"]["item"] = OPENED
        self.client.session.records = "第1次作答 <input name='workAnswerId' value='88'> 未提交 草稿"
        rows = self.api.records("work-1")
        self.assertEqual([r["status"] for r in rows], [0, 0])
        self.assertEqual(self.api.completion_status(OPENED), "draft")

    def test_draft_paper_opens_for_more_answers(self):
        self.client.session.work = WORK_HTML.replace("</form>", '<input name="workAnswerId" value="88"></form>')
        self.client.session.records = "第1次作答 <input name='workAnswerId' value='88'> 未提交 草稿"
        self.api.records("work-1")
        paper = self.api.paper("work-1")
        self.assertEqual(paper["taskExamRecord"]["status"], 0)
        self.assertEqual(paper["taskExamRecord"]["id"], "88")
        self.assertGreaterEqual(len(paper["questions"]), 1)

    def test_current_draft_stays_answerable_after_an_older_submission(self):
        self.client.session.work = WORK_HTML.replace("</form>", '<input name="workAnswerId" value="88"></form>')
        self.client.session.records = "第1次作答 已提交 <input name='workAnswerId' value='88'> 未提交 草稿"
        self.api.records("work-1")
        paper = self.api.paper("work-1")
        self.assertEqual(paper["taskExamRecord"]["status"], 0)
        self.assertEqual(paper["taskExamRecord"]["id"], "88")

    def test_record_list_is_never_asked_before_the_page_names_the_attempt(self):
        # 2026-12-12 (形势与政策): asking record-list with an empty workAnswerId got a page that is no
        # record list, and the whole paper stopped before it was even opened.
        self.client.session.records = "<html><body><div class='main'>别的页面</div></body></html>"
        self.assertEqual(self.api.records("work-1"), [])
        self.assertEqual(self.client.session.record_reads, [])
        self.client.session.records = ["作答记录 暂无记录", "草稿", "第1次作答 <input name='workAnswerId' value='cx-work-work-1'> 已提交"]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submitted")
        self.assertTrue(all(read["workAnswerId"] == "cx-work-work-1" for read in self.client.session.record_reads))

    def test_score_list_confirms_the_attempt_updated_in_place(self):
        # The layout the reference clients read: span.viewNum 「第N次」 + span.viewScore 「N分」; opening the page
        # makes a 0-score row, the submit updates that same row.
        def page(score):
            return ('<ul class="recordList"><li><span class="viewNum">第1次</span>'
                    '<span class="viewScore">%s分</span></li></ul>' % score)
        self.client.session.records = [page(0), page(0), page(80)]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submitted")
        self.assertEqual([w["pyFlag"] for w in self.client.session.writes], ["1", ""])

    def test_unchanged_score_list_is_never_taken_as_handed_in(self):
        page = '<li><span class="viewNum">第1次</span><span class="viewScore">0分</span></li>'
        self.client.session.records = page
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submission_unknown")
        self.assertEqual(len([w for w in self.client.session.writes if w["pyFlag"] == ""]), 1)

    def test_unknown_record_page_logs_its_shape_not_its_text(self):
        self.api._papers["work-1"]["item"] = OPENED
        self.client.session.records = ("<html><head><title>出错了</title></head>"
                                       "<body><div class='errorBox tip'>张三 123456</div></body></html>")
        with self.assertLogs("cx.exam_api", "WARNING") as logs:
            with self.assertRaisesRegex(Exception, "作答记录页面结构未知"):
                self.api.records("work-1")
        line = logs.output[0]
        self.assertIn("出错了", line)
        self.assertIn("errorBox", line)
        self.assertNotIn("张三", line)
        self.assertNotIn("123456", line)

    def test_platform_message_box_says_why(self):
        # 2026-12-13: record-list answered with a message box titled 「提交失败」; its words are the clue.
        self.api._papers["work-1"]["item"] = OPENED
        self.client.session.records = ("<html><head><title>提交失败</title></head><body>"
                                       "<div class='AlertCon02 clearfix'><div class='con02 no fl'>"
                                       "<p>作业已过期 2026-12-01</p></div></div></body></html>")
        with self.assertLogs("cx.exam_api", "WARNING") as logs:
            with self.assertRaises(Exception):
                self.api.records("work-1")
        self.assertIn("提示：作业已过期 ####-##-##", logs.output[0])

    def test_result_page_is_never_answered(self):
        self.client.session.work = ('<div class="TiMu singleQuesId" data="100"><div class="TiMu" data="0">'
                                    '<div class="Zy_TItle">最高处是？</div></div>'
                                    '<span>我的答案：</span><div class="answerCon">A</div></div>')
        report = self.run_paper(True)
        self.assertEqual(report["status"], "skipped")
        self.assertEqual(self.client.session.writes, [])

    def test_work_heartbeat_is_a_safe_noop(self):
        self.assertEqual(self.api.heartbeat(COURSE, "work-1", "cx-work-work-1", 30), {"status": True})

    def test_missing_record_detail_never_reports_submitted(self):
        self.client.session.records = ["作答记录 暂无记录", "草稿", "第1次作答 <input name='workAnswerId' value='cx-work-work-1'> 已提交"]
        self.client.session.detail = "网络错误"
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submission_unknown")

    def test_record_reads_use_form_work_relation_id_when_work_id_absent_or_empty(self):
        detail_reads = []
        original = self.client.session.request
        def request(method, url, **kwargs):
            if url.endswith("/work/record-detail"):
                detail_reads.append(dict(kwargs.get("params") or {}))
            return original(method, url, **kwargs)
        self.client.session.request = request
        for idx, snippet in enumerate(('<input name="workRelationId" value="48712345">',
                                       '<input name="workId" value=""><input name="workRelationId" value="48712345">')):
            with self.subTest(snippet=snippet):
                self.client.session.record_reads.clear()
                detail_reads.clear()
                self.client.session.work = (WORK_HTML.replace('<input name="workId" value="9001">', snippet)
                                            .replace("</form>", '<input name="workAnswerId" value="88"></form>'))
                self.client.session.records = [
                    "作答记录 暂无记录",
                    "草稿",
                    "第1次作答 <input name='workAnswerId' value='88'> 已提交",
                ]
                eid = "work-hex-%d" % idx
                hex_item = dict(ITEM, id=eid, workId="3d6da5e1c992453bb433d1423d601e3c", originJobId=eid)
                self.api.register(hex_item)
                runner = AnswerRunner(self.api, AI(), output_dir=self.temp.name, auto_submit=True, max_workers=1)
                report = runner.run_paper(COURSE, hex_item, 1)
                self.assertEqual(report["status"], "submitted")
                self.assertTrue(self.client.session.record_reads)
                self.assertTrue(all(r["workId"] == "48712345" for r in self.client.session.record_reads))
                self.assertEqual([r["workId"] for r in detail_reads], ["48712345"])


if __name__ == "__main__":
    unittest.main()
