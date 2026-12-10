import unittest

from cx.questions import (FONT_ERROR, answer_record, decode_work_page, prepare_question,
                          runner_questions)


WORK_HTML = r"""
<form id="form1">
<input name="workId" value="9001"><input name="courseId" value="101">
<input name="answer100" value="old"><input name="random" value="xyz">
<div class="singleQuesId" data="100"><div class="TiMu" data="0"><div class="Zy_TItle">最高处是？</div></div>
<ul><li aria-label="A. 山顶"><input name="answer100" value="A"></li><li aria-label="B. 山脚"><input name="answer100" value="B"></li></ul></div>
<div class="singleQuesId" data="200"><div class="TiMu" data="1"><div class="Zy_TItle">选择颜色</div></div>
<ul><li aria-label="C. 蓝"><input value="C"></li><li aria-label="A. 红"><input value="A"></li></ul></div>
<div class="singleQuesId" data="300"><div class="TiMu" data="3"><div class="Zy_TItle">水会结冰</div></div></div>
</form>
"""


class CxQuestionTest(unittest.TestCase):
    def test_decodes_form_and_keeps_option_order(self):
        fields, raw = decode_work_page(WORK_HTML)
        self.assertEqual(fields["workId"], "9001")
        self.assertNotIn("answer100", fields)
        self.assertEqual([q["typeId"] for q in raw], [0, 1, 3])
        self.assertEqual([o["value"] for o in raw[1]["options"]], ["C", "A"])
        converted = runner_questions(raw)
        self.assertEqual([q["typeId"] for q in converted], [1, 2, 3])
        self.assertEqual([o["Content"] for o in converted[1]["dataJson"]], ["蓝", "红"])
        self.assertEqual(prepare_question(raw[2])["type_name"], "判断")

    def test_answer_formats(self):
        _, raw = decode_work_page(WORK_HTML)
        self.assertEqual(answer_record(raw[0], "A"), {"paperId": "100", "answer": "0"})
        self.assertEqual(answer_record(raw[1], "C,A"), {"paperId": "200", "answer": "0,1"})
        self.assertEqual(answer_record(raw[2], "true"), {"paperId": "300", "answer": "1"})
        self.assertEqual(answer_record(raw[2], "错"), {"paperId": "300", "answer": "0"})

    def test_unknown_type_is_not_guessed(self):
        _, raw = decode_work_page(WORK_HTML)
        raw[0]["typeId"] = 2
        with self.assertRaisesRegex(ValueError, "暂不支持题型 2"):
            prepare_question(raw[0])
        self.assertEqual(runner_questions([raw[0]])[0]["typeId"], "cx-2")

    def test_font_secret_is_explicit(self):
        html = WORK_HTML.replace("<form", '<style id="cxSecretStyle"></style><form')
        html = html.replace("最高处是？", '<span class="font-cxsecret"></span>')
        _, raw = decode_work_page(html)
        self.assertTrue(all(q["error"] == FONT_ERROR for q in raw))
        self.assertTrue(all(q["typeId"] == "cxsecret" for q in runner_questions(raw)))


if __name__ == "__main__":
    unittest.main()
