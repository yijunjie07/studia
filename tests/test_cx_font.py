"""学习通字体加密：题目页的加密字体按思源黑体参考图还原成页面上显示的字。

tests/fixtures/cx-secret-font.ttf 是按平台的做法造的页字体（python -m tools.build_cx_font_table
<思源黑体 1.004> --test-font）：2026-12-13 毛概章节测验第 1 题里看到的乱码字，画成从题面推出来的原字；
「戀」画成一个方块，什么字都不像。"""
import base64
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from core.issue_check import build_issue_check, format_issue_markdown
from cx.exam_api import CxExamAPI
from cx.font import page_font, read_font
from cx.questions import FONT_ERROR, answer_record, decode_work_page, runner_questions
from mooc.answer import AnswerRunner
from mooc.parallel import prepared_items
from tests.test_cx_exam_api import AI, COURSE, ITEM, Client
from tools.save_fixture import extract
from web.replay import replay_item
from web.server import Studia

FONT = (Path(__file__).parent / "fixtures" / "cx-secret-font.ttf").read_bytes()
STYLE = ("<style id=\"cxSecretStyle\">@font-face{font-family:'font-cxsecret';src:url('data:application/font-ttf;"
         "charset=utf-8;base64,%s') format('truetype');}</style>")


def question(qid, number, kind, title, options, type_id=0):
    items = "".join('<li aria-label="%s" role="radio"><span class="num_option">%s</span>'
                    '<a class="font-cxsecret">%s</a></li>' % (label, label[0], label[2:-2]) for label in options)
    return ('<div class="singleQuesId" data="%s"><div class="TiMu" data="%d">'
            '<div class="Zy_TItle clearfix"><i class="fl" tabindex="0" role="option">%d</i>'
            '<div class="clearfix font-cxsecret fontLabel" tabindex="0" role="option">'
            '<span class="newZy_TItle">【%s】</span><p>%s</p></div></div></div>'
            '<ul class="Zy_ulTop">%s</ul></div>' % (qid, type_id, number, kind, title, items))


# Q1 as the page sent it (2026-12-13 report); Q2 lists its options out of letter order, as 形势与政策 did.
Q1 = question("405725933", 1, "单选题", "毛泽憬在《论十大关系》中憳出的憱宪主义建憭憯本憰针是？",
              ["A 调动憸切积憵忆憹为憱宪主义事业憴务选择", "B 正懀憿憾憺憽内部憻憼选择",
               "C 懆苏为鉴，澥懁自懅探恳社宪懅义道懄选择", "D 懏展應产襖，懋现懍家懎懐化选择"])
Q2 = question("405725934", 2, "单选题", "正懀憿憾憺憽内部憻憼是谁憳出的？",
              ["C 周恩来选择", "D 刘少奇选择", "A 毛泽憬选择", "B 朱德选择"])
Q3 = question("405725935", 3, "判断题", "憸戀是憺憽。", ["A 对选择", "B 错选择"], type_id=3)


def page(*questions, font=FONT):
    data = base64.b64encode(font).decode() if isinstance(font, bytes) else font
    return (STYLE % data + '<form id="form1"><input name="workId" value="9001">'
            '<input name="workAnswerId" value="cx-work-work-1">' + "".join(questions) + "</form>")


class CxFontTest(unittest.TestCase):
    def test_font_error_survives_shared_runner_validation(self):
        _, raw = decode_work_page(page(Q3))
        converted = runner_questions(raw)
        items = prepared_items(converted, site="cx")
        self.assertEqual(str(items[0][2]), FONT_ERROR)

    def test_unreadable_option_keeps_decoded_stem_and_original_question_type(self):
        client = Client()
        client.session.work = page(question("17", 1, "单选题", "毛泽憬是谁？",
                                            ["A unknown戀选择", "B 可读选择"]))
        api = CxExamAPI(client)
        api.register(ITEM)
        with tempfile.TemporaryDirectory() as folder, self.assertLogs("cx.exam_api", "WARNING") as logs:
            result = AnswerRunner(api, AI(), folder, auto_submit=True).run_paper(COURSE, ITEM, 1)
        self.assertIn("字形差异过大", logs.output[0])
        self.assertIn("距离=", logs.output[0])
        self.assertNotIn("unknown", logs.output[0])
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(client.session.writes, [])
        finding, = result["findings"]
        self.assertEqual(finding["reason_key"], "font_decrypt_failed")
        self.assertEqual(finding["evidence"]["type_id"], 0)
        self.assertIn("毛泽东", finding["evidence"]["title"])

    def test_real_question_reads_as_the_page_shows_it(self):
        _, raw = decode_work_page(page(Q1))
        q = raw[0]
        self.assertEqual(q["error"], "")
        self.assertEqual(q["title"], "1 【单选题】 毛泽东在《论十大关系》中提出的社会主义建设基本方针是？")
        self.assertEqual([o["text"] for o in q["options"]],
                         ["调动一切积极因素为社会主义事业服务", "正确处理人民内部矛盾",
                          "以苏为鉴，独立自主探索社会主义道路", "发展生产力，实现国家工业化"])
        self.assertEqual([(o["label"], o["value"]) for o in q["options"]],
                         [("A", "A"), ("B", "B"), ("C", "C"), ("D", "D")])
        self.assertIn("毛泽憬", q["raw_html"])  # what the platform sent stays for reports
        self.assertGreater(q["cxFont"]["decoded"], 30)

    def test_out_of_order_options_keep_their_own_letters(self):
        _, raw = decode_work_page(page(Q2))
        options = raw[0]["options"]
        # Listed C, D, A, B on the page; kept in letter order, each with its own letter as the answer value.
        self.assertEqual([(o["label"], o["value"], o["text"]) for o in options],
                         [("A", "A", "毛泽东"), ("B", "B", "朱德"), ("C", "C", "周恩来"), ("D", "D", "刘少奇")])
        self.assertEqual(answer_record(raw[0], "A"), {"paperId": "405725934", "answer": "0"})

    def test_a_glyph_like_no_character_stops_only_its_question(self):
        _, raw = decode_work_page(page(Q1, Q3))
        self.assertEqual(raw[0]["error"], "")
        self.assertEqual(raw[1]["error"], FONT_ERROR)
        self.assertEqual(raw[1]["cxFont"]["unreadable"], "戀")
        self.assertIn("字形差异过大", raw[1]["cxFont"]["diagnostics"][0])

    def test_missing_or_broken_font_stops_every_question(self):
        for font in ("AAAA", ""):
            with self.subTest(font=font):
                _, raw = decode_work_page(page(Q1, Q2, font=font))
                self.assertEqual([q["error"] for q in raw], [FONT_ERROR, FONT_ERROR])

    def test_font_is_read_from_the_style_only(self):
        self.assertEqual(page_font(page(Q1)), FONT)
        no_id_style = STYLE.replace(' id="cxSecretStyle"', ' type="text/css"') % base64.b64encode(FONT).decode()
        self.assertEqual(page_font(no_id_style), FONT)
        self.assertIsNone(page_font("<style>@font-face{font-family:'other';src:url('data:x;base64,AAAA')}</style>"))
        self.assertIsNone(page_font("<p>base64,AAAA</p>"))
        font = read_font(FONT)
        self.assertEqual(font.decode("憺憽"), "人民")
        self.assertEqual(font.unknown, {"戀"})

    def test_plain_question_on_encrypted_page_is_not_rewritten(self):
        # 形势与政策 (2026-12-13): Q1-11 encrypted, Q12-30 plain. Plain questions without font-cxsecret
        # must keep chars like 宪/忆/戀 as written instead of mapping them through the secret font.
        plain_q = ('<div class="singleQuesId" data="405725999"><div class="TiMu" data="0">'
                   '<div class="Zy_TItle clearfix"><i class="fl">12</i>'
                   '<div class="clearfix fontLabel"><span class="newZy_TItle">【单选题】</span>'
                   '<p>回顾宪法与回忆中的戀字。</p></div></div></div>'
                   '<ul class="Zy_ulTop">'
                   '<li aria-label="A 回忆宪法选择"><span>A</span><a>回忆宪法</a></li>'
                   '<li aria-label="B 保持原样选择"><span>B</span><a>保持原样</a></li>'
                   '</ul></div>')
        _, raw = decode_work_page(page(Q1, plain_q))
        self.assertEqual(raw[0]["error"], "")
        self.assertIn("毛泽东", raw[0]["title"])
        self.assertEqual(raw[1]["error"], "")
        self.assertEqual(raw[1]["title"], "12 【单选题】 回顾宪法与回忆中的戀字。")
        self.assertEqual([o["text"] for o in raw[1]["options"]], ["回忆宪法", "保持原样"])
        self.assertNotIn("cxFont", raw[1])

    def test_ai_is_given_the_plain_question_and_the_platform_its_letters(self):
        client = Client()
        client.session.work = page(Q1, Q2)
        seen = []

        class AI:
            config = type("Config", (), {"model": "fake-ai"})()

            def answer(self, prepared):
                seen.append(str(prepared))
                return {"answer": "A", "confidence": 0.9, "brief": ""}

            guess = answer

        api = CxExamAPI(client)
        api.register(ITEM)
        with tempfile.TemporaryDirectory() as folder:
            report = AnswerRunner(api, AI(), output_dir=folder, auto_submit=False, max_workers=1).run_paper(COURSE, ITEM, 1)
        self.assertEqual(report["status"], "preview")
        self.assertTrue(any("毛泽东在《论十大关系》中提出" in text for text in seen))
        self.assertFalse(any("憬" in text for text in seen))
        records = [row["record"] for row in report["answers"]]
        api.submit({"examId": ITEM["id"], "taskExamProblemRecordList": records}, save_only=True)
        sent = client.session.writes[0]
        self.assertEqual((sent["answer405725933"], sent["answer405725934"]), ("A", "A"))  # 毛泽东 is A

    def test_only_the_unreadable_question_is_reported(self):
        client = Client()
        client.session.work = page(Q1, Q3)

        class AI:
            config = type("Config", (), {"model": "fake-ai"})()

            def answer(self, prepared):
                return {"answer": "A", "confidence": 0.9, "brief": ""}

            guess = answer

        api = CxExamAPI(client)
        app = Studia.__new__(Studia)
        app.progress_event = Mock()
        app.publish = Mock()
        app.courses = SimpleNamespace(forget=Mock())
        job = {"id": "j1", "cancel": threading.Event(), "course": "c1", "course_name": "毛概"}
        with tempfile.TemporaryDirectory() as folder:
            runner = AnswerRunner(api, AI(), folder, auto_submit=True, max_workers=1)
            app._answer_papers(SimpleNamespace(id="cx", spec={"name": "学习通"}), runner, [(COURSE, ITEM, 1)], AI(), job)
        font_findings = [f for f in job["findings"] if f.get("reason_key") == "font_decrypt_failed"]
        self.assertEqual([f["evidence"]["fixture"]["question"]["id"] for f in font_findings], ["405725935"])
        self.assertEqual(job["captures"][0]["status"], "needs_review")
        self.assertEqual(client.session.writes, [])  # half a paper is never handed in
        check = build_issue_check(job, findings=job["findings"])
        md = format_issue_markdown(check)
        sample, = extract(md)
        failed = sample["question"]["cxFont"]
        self.assertEqual(set(failed["glyphs"]), {"戀"})
        pixels = failed["glyphs"]["戀"]
        self.assertEqual([len(row) for row in pixels], [16] * 16)
        self.assertGreater(max(max(row) for row in pixels), 0)
        self.assertNotIn("base64,", md)
        self.assertNotIn("workAnswerId", md)

    def test_a_kept_font_failure_waits_for_the_next_real_run(self):
        # The report keeps the question, not the page's font, so replaying it offline proves nothing.
        _, raw = decode_work_page(page(Q3))
        item = {"code": "paper_error", "detail": FONT_ERROR, "reason_key": "font_decrypt_failed",
                "evidence": {"stage": "parse_question", "fixture": {"parser": "cx.work", "question": raw[0]}}}
        self.assertIsNone(replay_item(item))


if __name__ == "__main__":
    unittest.main()
