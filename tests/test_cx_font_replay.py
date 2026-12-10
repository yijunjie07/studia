import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from cx.exam_api import CxExamAPI
from mooc.answer import AnswerRunner
from tests.test_cx_exam_api import AI, COURSE, ITEM, Client
from tests.test_cx_questions import WORK_HTML
from web.replay import replay
from web.server import Studia


class CxFontAndReplayTest(unittest.TestCase):
    def test_font_secret_makes_finding_without_ai_or_write(self):
        client = Client()
        def request(method, url, **kwargs):
            text = ("作答记录 暂无记录" if url.endswith("/work/record-list")
                    else WORK_HTML.replace("最高处是？", '<span class="font-cxsecret"></span>'))
            return type("R", (), {"text": text, "status_code": 200, "url": url})()
        client.session.request = request
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        class NoAI:
            config = type("Config", (), {"model": "fake-ai"})()
            def answer(self, question):
                raise AssertionError("加密题目不能交给 AI")
            guess = answer
        api = CxExamAPI(client)
        runner = AnswerRunner(api, NoAI(), temp.name, auto_submit=True, max_workers=1)
        app = Studia.__new__(Studia)
        app.progress_event = Mock()
        app.publish = Mock()
        app.courses = SimpleNamespace(forget=Mock())
        job = {"id": "j1", "cancel": threading.Event(), "course": "c1", "course_name": "课程"}
        app._answer_papers(SimpleNamespace(id="cx", spec={"name": "学习通"}), runner,
                           [(COURSE, ITEM, 1)], NoAI(), job)
        finding = job["findings"][0]
        self.assertEqual(finding["reason_key"], "font_decrypt_failed")
        self.assertEqual(finding["detail"], "字体加密，暂无法读题")
        self.assertEqual(finding["evidence"]["fixture"]["parser"], "cx.work")
        self.assertEqual(job["captures"][0]["status"], "needs_review")
        self.assertEqual(client.session.writes, [])

    def test_replay_uses_real_cx_parser(self):
        raw = {"id": "u-2", "typeId": 2, "title": "未知", "options": [{"label": "A", "value": "A", "text": "甲"}]}
        with self.assertRaisesRegex(ValueError, "暂不支持题型 2"):
            replay({"parser": "cx.work", "question": raw})


if __name__ == "__main__":
    unittest.main()
