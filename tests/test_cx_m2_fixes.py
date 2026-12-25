"""M2 review regressions for the Chaoxing adapter and web dispatch."""
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.auth import AuthenticationExpired
from core.exam_errors import ExamError
from cx.exam_api import CxExamAPI
from cx.questions import decode_work_page, runner_questions
from mooc.answer import AnswerRunner, attempt_state
from tests.test_cx_answer_web import Client
from tests.test_cx_exam_api import AI, COURSE, ITEM, OPENED, Client as ExamClient, Response
from tests.test_cx_questions import WORK_HTML
from web.icve import SITES
from web.server import Studia


class CxM2AdapterTest(unittest.TestCase):
    def test_work_answer_id_is_a_required_form_field(self):
        fields, _ = decode_work_page(WORK_HTML + '<input name="workAnswerId" value="88">')
        self.assertEqual(fields["workAnswerId"], "88")

    def test_multiple_and_judgement_records_use_platform_format(self):
        fields, raw = decode_work_page(WORK_HTML)
        api = CxExamAPI(Client())
        api._papers["9001"] = {"fields": fields, "raw": raw}
        data = api._payload("9001", [{"paperId": "200", "answer": "1,0"},
                                      {"paperId": "300", "answer": "1"}])
        self.assertEqual(data["answer200"], "AC")
        self.assertEqual(data["answer300"], "true")

    def test_option_prefix_requires_a_separator(self):
        _, raw = decode_work_page(WORK_HTML.replace("A. 山顶", "TCP/IP").replace("B. 山脚", "GDP"))
        self.assertEqual([o["text"] for o in raw[0]["options"]][:2], ["TCP/IP", "GDP"])

    def test_original_question_html_is_kept_for_replay(self):
        _, raw = decode_work_page(WORK_HTML.replace("最高处是？", '最高处是？<img src="https://img.example/q.png">'))
        question = runner_questions(raw)[0]
        self.assertIn("最高处是？", question["title"])
        self.assertIn('<img src="https://img.example/q.png">', question["raw_html"])

    def test_image_question_still_runs_through_the_shared_runner(self):
        client = ExamClient()
        original = client.session.request
        def request(method, url, **kwargs):
            if url.endswith("/api/work"):
                return Response(WORK_HTML.replace("最高处是？", '最高处是？<img src="https://img.example/q.png">'))
            return original(method, url, **kwargs)
        client.session.request = request
        api = CxExamAPI(client)
        api.register(ITEM)
        with tempfile.TemporaryDirectory() as directory:
            runner = AnswerRunner(api, AI(), output_dir=directory, auto_submit=False, max_workers=1)
            report = runner.run_paper(COURSE, ITEM, 1)
        self.assertEqual(report["status"], "preview")
        self.assertEqual(report["answers"][0]["answer"], "A")
        self.assertIn("<img", runner.capture["questions"][0]["raw_html"])
        self.assertEqual(client.session.writes, [])

    def test_attempt_state_has_three_real_states(self):
        self.assertEqual(attempt_state([{"id": "88", "workAnswerId": "88", "status": 0}], "88"), "draft")
        self.assertEqual(attempt_state([{"id": "88", "workAnswerId": "88", "status": 2}], "88"), "submitted")
        api = CxExamAPI(Client())
        api.register(ITEM)
        api._papers[ITEM["id"]]["known_attempts"] = 0
        api._records = lambda item: [{"id": "1", "status": 2}]
        self.assertFalse(api.verify_submitted(ITEM["id"], "88"))

    def test_historical_submission_does_not_turn_current_draft_into_submitted(self):
        client = Client()
        api = CxExamAPI(client)
        api.register(OPENED)
        client.session.request = lambda *a, **k: SimpleNamespace(
            text="第1次作答 已提交 <input value='88' name='workAnswerId'> 未提交 草稿",
            status_code=200, url="")
        rows = api.records(ITEM["id"])
        current = [row for row in rows if row.get("workAnswerId") == "88"]
        self.assertEqual(current[0]["status"], 0)
        self.assertEqual(api.completion_status(OPENED), "submitted")
        client.session.request = lambda *a, **k: SimpleNamespace(
            text="<input value='88' name='workAnswerId'> 未提交 草稿", status_code=200, url="")
        self.assertEqual(api.completion_status(OPENED), "draft")

    def test_record_read_rejects_login_and_unknown_pages(self):
        client = Client()
        api = CxExamAPI(client)
        api.register(OPENED)
        client.session.request = lambda *a, **k: SimpleNamespace(
            text='<a href="https://passport2.chaoxing.com">登录</a>', status_code=200, url="")
        with self.assertRaises(AuthenticationExpired):
            api.records(ITEM["id"])
        client.session.request = lambda *a, **k: SimpleNamespace(text="<html>未知页面</html>", status_code=200, url="")
        with self.assertRaises(ExamError):
            api.records(ITEM["id"])

    def test_completion_read_never_turns_a_bad_page_into_not_started(self):
        client = Client()
        api = CxExamAPI(client)
        api.register(OPENED)
        client.session.request = lambda *a, **k: SimpleNamespace(
            text='<a href="https://passport2.chaoxing.com">登录</a>', status_code=200, url="")
        with self.assertRaises(AuthenticationExpired):
            api.completion_status(OPENED)
        client.session.request = lambda *a, **k: SimpleNamespace(text="<html>未知页面</html>", status_code=200, url="")
        with self.assertRaises(ExamError):
            api.completion_status(OPENED)


class CxM2WebTest(unittest.TestCase):
    def app(self):
        app = Studia.__new__(Studia)
        app.store = SimpleNamespace(concurrency=lambda: {"ai": 1}, path="/tmp/settings.json")
        app.reports_dir = "/tmp/reports"
        app.memory = None
        app.mooc_memory = None
        app.answer_pace = lambda: "fast"
        app.client = Mock(return_value=object())
        app._answer_papers = Mock(return_value="处理完成 1/1 份试卷")
        app._ai = Mock(return_value=SimpleNamespace(session=Mock()))
        return app

    def test_real_answer_dispatches_all_three_platforms(self):
        job = {"cancel": threading.Event()}
        app = self.app()
        with patch("web.server.ZHSAnswerRunner") as zhs, patch("web.server.AnswerRunner") as shared, \
                patch.dict(SITES["mooc"], {"exams": Mock()}), patch("web.server.CxExamAPI") as cx:
            for platform in ("zhs", "mooc", "cx"):
                with self.subTest(platform=platform):
                    app._answer(SimpleNamespace(id=platform, spec={"name": platform}), [], False, job)
                    if platform == "zhs":
                        zhs.assert_called_once()
                        shared.assert_not_called()
                    else:
                        shared.assert_called_once()
                        (SITES["mooc"]["exams"] if platform == "mooc" else cx).assert_called_once()
                    app._answer_papers.assert_called_once()
                    for mock in (zhs, shared, SITES["mooc"]["exams"], cx, app._answer_papers):
                        mock.reset_mock()

    def test_cx_finding_uses_chapter_work_label(self):
        app = Studia.__new__(Studia)
        app.progress_event = Mock()
        app.publish = Mock()
        app.courses = SimpleNamespace(forget=Mock())
        runner = Mock()
        def run_paper(*args):
            runner.capture = {"parser": "mooc", "questions": [{"id": "q1", "typeId": 0}]}
            return {"status": "error", "message": "无法读取", "failure_class": "protocol"}
        runner.run_paper.side_effect = run_paper
        job = {"id": "j1", "cancel": threading.Event(), "course": "c1", "course_name": "课程"}
        app._answer_papers(SimpleNamespace(id="cx", spec={"name": "学习通"}), runner,
                           [({"courseId": "1"}, dict(ITEM), 1)], Mock(), job)
        self.assertEqual(job["findings"][0]["kind"], "章节测验")
        self.assertEqual(job["captures"][0]["parser"], "cx.work")


if __name__ == "__main__":
    unittest.main()
