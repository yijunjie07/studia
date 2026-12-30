import json
import tempfile
import unittest
from unittest.mock import Mock

import requests

from core.exam_errors import ExamError
from core.issue_check import build_issue_check, format_issue_markdown
from cx.exam_api import CxExamAPI, submitted_attempt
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

    def record_page(self, content):
        return ("<html><head><title>作答记录</title></head><body>"
                "<div class='AlertCon02'>此附件仅支持打开 1 次</div>"
                "<input type='hidden' name='workAnswerId' value='cx-work-work-1'>"
                + content + "</body></html>")

    def test_record_page_context_id_with_explicit_empty_list(self):
        self.api._papers["work-1"]["item"] = dict(ITEM, workAnswerId="cx-work-work-1")
        self.client.session.records = self.record_page("<p>暂无作答记录</p>")
        self.assertEqual(self.api.records("work-1"), [])

    def test_save_only_rechecks_the_opened_record_before_writing(self):
        report = self.run_paper(False)
        payload = {"examId": ITEM["id"], "taskExamProblemRecordList": [r["record"] for r in report["answers"]]}
        for body in ("<p>查看作答记录</p>",
                     "<li><span class='viewNum'>第1次</span><span class='viewStatus'>已交卷</span></li>"):
            self.client.session.records = self.record_page(body)
            with self.subTest(body=body), self.assertRaises(ExamError):
                self.api.submit(payload, save_only=True)
        self.assertEqual(self.client.session.writes, [])

    def test_numbered_records_in_a_div_and_without_page_chrome(self):
        row = "<div><span class='viewNum'>第1次</span><span class='viewStatus'>待批阅</span></div>"
        self.api._papers["work-1"]["item"] = OPENED
        for title in ("", "<title>作答记录</title>"):
            self.client.session.records = title + "<input name='workAnswerId' value='88'>" + row
            with self.subTest(title=title):
                self.assertEqual(self.api.completion_status(OPENED), "submitted")

    def test_draft_with_a_contradictory_positive_score_does_not_write(self):
        self.client.session.records = self.record_page(
            "<li><span class='viewNum'>第1次</span><span class='viewStatus'>草稿</span>"
            "<span class='viewScore'>90分</span></li>")
        self.assertIn("状态无法识别", self.run_paper(True)["message"])
        self.assertEqual(self.client.session.writes, [])

    def test_waiting_for_grade_on_numbered_record_prevents_another_write(self):
        row = ("<ul><li><span class='viewNum'>第1次</span>"
               "<span class='viewScore'>待批阅</span></li></ul>")
        self.client.session.records = self.record_page(row)
        report = self.run_paper(True)
        self.assertIn("状态已变化", report["message"])
        self.assertEqual(self.client.session.writes, [])

    def test_context_id_with_a_draft_row_is_answerable(self):
        row = ("<li><span class='viewNum'>第1次</span>"
               "<span class='viewStatus'>未提交</span></li>")
        submitted = row.replace("未提交", "已提交")
        self.client.session.records = [self.record_page(row), self.record_page(row),
                                       self.record_page(submitted)]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submitted")
        self.assertEqual([w["pyFlag"] for w in self.client.session.writes], ["1", ""])

    def test_reopened_numeric_draft_can_be_verified_before_a_grade_exists(self):
        self.api._papers["work-1"]["item"] = OPENED
        self.client.session.work = WORK_PAGE.replace("cx-work-work-1", "88")
        draft = ("<li><input name='workAnswerId' value='88'><span class='viewNum'>第2次</span>"
                 "<span class='viewStatus'>草稿</span></li>")
        self.client.session.records = [draft, draft, draft, draft.replace("草稿", "已提交")]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submitted", report["message"])
        self.assertEqual([w["pyFlag"] for w in self.client.session.writes], ["1", ""])

    def test_changed_unlinked_score_during_answering_blocks_both_writes(self):
        row = "<li><span class='viewNum'>第1次</span><span class='viewScore'>0分</span></li>"
        self.client.session.records = [row, row.replace("0分", "80分")]
        self.run_paper(True)
        self.assertEqual(self.client.session.writes, [])

    def test_opened_record_disappearing_prevents_a_synthetic_draft(self):
        draft = self.record_page("<li><span class='viewNum'>第1次</span>"
                                 "<span class='viewStatus'>草稿</span></li>")
        self.client.session.records = [draft, self.record_page("<p>暂无记录</p>")]
        self.run_paper(True)
        self.assertEqual(self.client.session.writes, [])

    def test_unknown_record_shape_names_the_visible_markers_in_the_diagnostic(self):
        self.api._papers["work-1"]["item"] = dict(ITEM, workAnswerId="cx-work-work-1")
        self.client.session.records = self.record_page(
            "<li><span class='viewNum'>第1次</span><span class='viewStatus'>陌生文字</span>"
            "<span class='viewScore'>80分</span></li>")
        with self.assertLogs("cx.exam_api", "WARNING") as logs, self.assertRaises(ExamError):
            self.api.records("work-1")
        self.assertIn("未知状态 1", logs.output[0])
        self.assertIn("分数 1", logs.output[0])
        self.assertNotIn("80分", logs.output[0])
        self.assertNotIn("陌生文字", logs.output[0])

    def test_conflicting_accessible_status_prevents_submission(self):
        self.client.session.records = self.record_page(
            "<li><span class='viewNum'>第1次</span>"
            "<span class='viewStatus' aria-label='待批阅'>草稿</span></li>")
        self.run_paper(True)
        self.assertEqual(self.client.session.writes, [])

    def test_mixed_history_only_the_open_draft_can_be_written(self):
        self.api._papers["work-1"]["item"] = OPENED
        def row(number, answer_id, label):
            return (f"<div class='recordItem'><span class='viewNum'>第{number}次</span>"
                    f"<input name='workAnswerId' value='{answer_id}'>"
                    f"<span class='recordStatus'>{label}</span></div>")
        self.client.session.records = ("<title>作答记录</title><div class='recordList'>"
                                       + row(1, "87", "已提交") + row(2, "88", "草稿") + "</div>")
        rows = self.api.records("work-1")
        self.assertEqual([(r["workAnswerId"], r["status"]) for r in rows], [("87", 2), ("88", 0)])
        self.assertEqual(self.api.completion_status(OPENED), "draft")
        self.client.session.work = WORK_PAGE.replace("cx-work-work-1", "88")
        self.assertEqual(self.api.paper("work-1")["taskExamRecord"]["status"], 0)
        self.client.session.records = self.client.session.records.replace("value='88'", "value='89'")
        with self.assertRaisesRegex(Exception, "作答记录状态无法识别"):
            self.api.records("work-1")

    def test_historical_score_change_cannot_verify_current_numbered_attempt(self):
        rows = [{"times": 1, "workAnswerId": "87", "status": 2, "score": 80},
                {"times": 2, "workAnswerId": "88", "status": 0, "score": None}]
        baseline = {1: dict(rows[0], score=0), 2: dict(rows[1])}
        self.assertIsNone(submitted_attempt(rows, "88", 0, baseline))
        rows[0]["times"] = 3
        rows[1]["status"] = 2
        self.assertEqual(submitted_attempt(rows, "88", 2, baseline), 2)
        self.assertIsNone(submitted_attempt(rows, "88", 0, {2: dict(rows[1])}))

    def test_score_only_row_with_context_id_and_unknown_state_stays_blocked(self):
        row = "<li><span class='viewNum'>第1次</span><span class='viewScore'>0分</span></li>"
        self.client.session.records = self.record_page(row)
        report = self.run_paper(True)
        self.assertIn("作答记录状态无法识别", report["message"])
        self.assertEqual(self.client.session.writes, [])
        check = build_issue_check({"platform": "cx"}, findings=report.get("findings"))
        self.assertIsNotNone(check)
        ev = check["items"][0]["evidence"]
        self.assertEqual((ev["stage"], ev["http_status"]), ("read_records", 200))
        self.assertEqual(ev["snapshot"]["reason"], "missing_status")
        self.assertEqual(ev["snapshot"]["matched_ids"], 1)
        self.assertEqual(ev["snapshot"]["scores"], 1)
        text = format_issue_markdown(check)
        self.assertIn("/mooc-ans/work/record-list", text)
        self.assertNotIn("cx-work-work-1", text)
        self.assertNotIn("此附件", text)

    def test_verification_keeps_the_record_page_reason_and_an_unknown_outcome(self):
        draft = self.record_page("<li><span class='viewNum'>第1次</span><span class='state'>草稿</span></li>")
        unknown = draft.replace("草稿", "个人内容")
        self.client.session.records = [draft, draft, unknown]
        report = self.run_paper(True)
        self.assertEqual(report["status"], "submission_unknown")
        self.assertEqual([w["pyFlag"] for w in self.client.session.writes], ["1", ""])
        ev = report["findings"][0]["evidence"]
        self.assertEqual(ev["snapshot"]["reason"], "unknown_status")
        self.assertEqual(ev["snapshot"]["unknown_states"], 1)
        self.assertNotIn("个人内容", str(ev))

    def test_status_fields_agree_before_a_record_is_actionable(self):
        self.api._papers["work-1"]["item"] = dict(ITEM, workAnswerId="cx-work-work-1")
        for label in ("<span class='workStatus'>已评阅</span>", "<span class='state'>待批阅</span>",
                      "<span class='status'>已提交</span>", "<input name='recordStatus' value='ungraded'>",
                      "<span data-status='pending_grade'></span>"):
            with self.subTest(label=label):
                row = "<li><span class='viewNum'>第1次</span>" + label + "</li>"
                self.client.session.records = self.record_page(row)
                self.assertEqual(self.api.records("work-1")[0]["status"], 2)
                self.client.session.records = self.record_page(row.replace("<li>", "<li data-status='draft'>"))
                with self.assertRaisesRegex(Exception, "作答记录状态无法识别"):
                    self.api.records("work-1")

    def test_titled_score_only_list_keeps_verifying_updates(self):
        def page(score):
            return ("<title>作答记录</title><ul><li><span class='viewNum'>第1次</span>"
                    f"<span class='viewScore'>{score}分</span></li></ul>")
        self.client.session.records = [page(0), page(0), page(80)]
        self.assertEqual(self.run_paper(True)["status"], "submitted")

    def test_hidden_status_in_a_visible_row_does_not_enable_a_write(self):
        row = ("<li><span class='viewNum'>第1次</span><span class='viewStatus'>"
               "<span hidden>未提交</span></span></li>")
        self.client.session.records = self.record_page(row)
        report = self.run_paper(True)
        self.assertIn("作答记录状态无法识别", report["message"])
        self.assertEqual(self.client.session.writes, [])

    def test_partial_record_page_reports_structure_without_popup_contents(self):
        self.api._papers["work-1"]["item"] = OPENED
        self.client.session.records = self.record_page(
            "<p>查看作答记录</p><script>const label = '暂无作答记录';</script>")
        with self.assertLogs("cx.exam_api", "WARNING") as logs:
            with self.assertRaisesRegex(Exception, "作答记录状态无法识别"):
                self.api.records("work-1")
        self.assertIn("作答序号 0", logs.output[0])
        self.assertIn("作答标识 1", logs.output[0])
        self.assertNotIn("此附件", logs.output[0])
        self.assertNotIn("cx-work-work-1", logs.output[0])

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
