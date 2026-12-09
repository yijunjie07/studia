import copy
import unittest

from mooc.questions import answer_record, prepare_question
from zyk.questions import (
    _judgement_mapping_from_question,
    _normalize_memory_questions,
    _normalize_question_types,
    platform_records,
)


def choice_question(kind=1, orders=("A", "B", "C", "D")):
    return {
        "id": "q-choice",
        "typeId": 1,
        "typeName": "单选题" if kind == 1 else "多选题",
        "title": "测试选择题",
        "dataJson": [
            {"SortOrder": order, "Content": "选项%s" % index}
            for index, order in enumerate(orders)
        ],
    }


class ZykQuestionsTest(unittest.TestCase):
    def test_letter_single_choice_round_trip(self):
        raw = choice_question()
        maps = {}
        _normalize_question_types([raw], maps)
        prepared = prepare_question(raw, 0)
        self.assertEqual([x["value"] for x in prepared["options"]], ["0", "1", "2", "3"])

        record = answer_record(prepared, "B")
        self.assertEqual(record["answer"], "1")
        self.assertEqual(platform_records([record], maps)[0]["answer"], "B")

    def test_letter_multiple_choice_round_trip(self):
        raw = choice_question(kind=2)
        maps = {}
        _normalize_question_types([raw], maps)
        prepared = prepare_question(raw, 0)
        record = answer_record(prepared, ["A", "C"])
        self.assertEqual(record["answer"], "0,2")
        self.assertEqual(platform_records([record], maps)[0]["answer"], "A,C")

    def test_numeric_option_sort_orders_are_unchanged(self):
        raw = choice_question(kind=2, orders=(7, 9))
        maps = {}
        _normalize_question_types([raw], maps)
        prepared = prepare_question(raw, 0)
        self.assertEqual([x["value"] for x in prepared["options"]], ["7", "9"])
        self.assertEqual(maps, {})
        self.assertEqual(answer_record(prepared, ["A", "B"])["answer"], "7,9")

    def test_unknown_and_empty_type_names_are_unsupported(self):
        for type_name in ("匹配题", ""):
            with self.subTest(type_name=type_name):
                raw = {"id": "q-unknown", "typeId": 4, "typeName": type_name, "title": "未知题"}
                _normalize_question_types([raw], {})
                with self.assertRaisesRegex(ValueError, "暂不支持题型"):
                    prepare_question(raw, 0)
                self.assertEqual(raw["typeName"], type_name)

    def test_judgement_words_match_whole_normalized_content(self):
        cases = (("正确", "不正确"), ("对", "不对"), ("是", "否"))
        for true_text, false_text in cases:
            with self.subTest(true_text=true_text, false_text=false_text):
                raw = {
                    "typeId": 4,
                    "dataJson": [
                        {"SortOrder": "A", "Content": " %s。 " % true_text},
                        {"SortOrder": "B", "Content": false_text},
                    ],
                }
                self.assertEqual(
                    _judgement_mapping_from_question(raw),
                    {"1": "A", "0": "B"},
                )

    def test_memory_answer_matches_answer_record_format(self):
        original = choice_question(kind=2)
        original["answer"] = "B,D"
        working = copy.deepcopy(original)
        memory = copy.deepcopy(original)
        maps = {}
        _normalize_question_types([working], maps)
        prepared = prepare_question(working, 0)
        record = answer_record(prepared, ["B", "D"])

        _normalize_memory_questions([memory])
        self.assertEqual(memory["answer"], record["answer"])
        self.assertEqual(platform_records([record], maps)[0]["answer"], original["answer"])

    def test_judgement_html_parentheses_and_negative_phrases(self):
        cases = (
            (["<p>错误</p>", "<p>正确</p>"], {"1": "B", "0": "A"}),
            (["正确（√）", "错误（×）"], {"1": "A", "0": "B"}),
            (["对", "不正确"], {"1": "A", "0": "B"}),
            (["对", "不对"], {"1": "A", "0": "B"}),
            (["是", "不是"], {"1": "A", "0": "B"}),
        )
        for contents, expected in cases:
            with self.subTest(contents=contents):
                raw = {
                    "typeId": 3,
                    "dataJson": [
                        {"SortOrder": code, "Content": content}
                        for code, content in zip(("A", "B"), contents)
                    ],
                }
                self.assertEqual(_judgement_mapping_from_question(raw), expected)

    def test_memory_judgement_without_options_keeps_platform_answer(self):
        raw = {
            "id": "q-judgement",
            "typeId": 3,
            "typeName": "判断题",
            "answer": "A",
            "dataJson": [],
        }
        _normalize_memory_questions([raw])
        self.assertEqual(raw["answer"], "A")
        self.assertEqual(raw["typeId"], 3)


if __name__ == "__main__":
    unittest.main()
