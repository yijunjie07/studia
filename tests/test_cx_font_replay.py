import tempfile
import unittest

from cx.exam_api import CxAnswerRunner, CxExamAPI
from tests.test_cx_exam_api import AI, COURSE, ITEM, Client
from tests.test_cx_questions import WORK_HTML
from web.replay import replay


class CxFontAndReplayTest(unittest.TestCase):
    def test_font_secret_makes_finding_without_ai_or_write(self):
        client = Client()
        client.session.request = lambda method, url, **kwargs: type("R", (), {
            "text": WORK_HTML.replace("最高处是？", '<span class="font-cxsecret"></span>'),
            "status_code": 200, "url": url})()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        class NoAI:
            config = type("Config", (), {"model": "fake-ai"})()
            def answer(self, question):
                raise AssertionError("加密题目不能交给 AI")
            guess = answer
        runner = CxAnswerRunner(CxExamAPI(client), NoAI(), temp.name, auto_submit=True, max_workers=1)
        report = runner.run_paper(COURSE, ITEM)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn("字体加密，暂无法读题", report["findings"][0]["detail"])
        self.assertEqual(report["findings"][0]["reason_key"], "font_decrypt_failed")
        self.assertEqual(report["findings"][0]["evidence"]["fixture"]["parser"], "cx.work")
        self.assertIsNone(report["answers"])

    def test_replay_uses_real_cx_parser(self):
        raw = {"id": "u-2", "typeId": 2, "title": "未知", "options": [{"label": "A", "value": "A", "text": "甲"}]}
        with self.assertRaisesRegex(ValueError, "暂不支持题型 2"):
            replay({"parser": "cx.work", "question": raw})


if __name__ == "__main__":
    unittest.main()
