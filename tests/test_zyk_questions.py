import copy
import json
import unittest

from web.replay import replay
from mooc.questions import answer_record, prepare_question, question_fingerprint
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


def tail_placeholder_question():
    return {
        "typeId": 1,
        "typeName": "单选题",
        "title": "示例",
        "id": "q",
        "dataJson": json.dumps([
            {"SortOrder": str(index), "name": chr(65 + index), "Content": text}
            for index, text in enumerate(["甲", "乙", "丙", "丁", ""])
        ], ensure_ascii=False),
    }


class TrailingPlaceholderOptionTest(unittest.TestCase):
    def test_tail_empty_placeholder_filtered_for_options_but_kept_raw(self):
        raw = tail_placeholder_question()
        original_items = json.loads(raw["dataJson"])
        prepared = prepare_question(raw, 0)

        self.assertEqual([x["label"] for x in prepared["options"]], ["A", "B", "C", "D"])
        self.assertEqual([x["value"] for x in prepared["options"]], ["0", "1", "2", "3"])
        self.assertEqual(prepared["raw_options"], original_items)

        record = answer_record(prepared, "D")
        self.assertEqual(record["answer"], "3")
        self.assertEqual(json.loads(record["optionSort"]), original_items)
        self.assertEqual(json.loads(question_fingerprint(prepared)["raw_options"]), original_items)
        with self.assertRaisesRegex(ValueError, "未知选项"):
            answer_record(prepared, "E")

    def test_preserved_fixture_and_answer_memory_parse_the_same_real_options(self):
        raw = tail_placeholder_question()
        prepared, = replay({"parser": "mooc", "question": raw})
        memory = dict(raw, answer="2")
        _normalize_memory_questions([memory])
        self.assertEqual(prepare_question(memory, 1)["options"], prepared["options"])
        self.assertEqual(answer_record(prepared, "C")["answer"], memory["answer"])

    def test_missing_or_misnumbered_options_still_stop_the_paper(self):
        raw = tail_placeholder_question()
        items = json.loads(raw["dataJson"])
        invalid = [
            [items[0], dict(items[1], Content="")],
            [items[0], dict(items[1], Content=""), *items[2:]],
            [*items[:3], dict(items[3], Content=""), items[4]],
            [*items[:4], dict(items[4], name="F")],
            [*items[:4], dict(items[4], SortOrder="3")],
            [*items[:4], dict(items[4], attachment="unrecognized")],
        ]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                prepare_question(dict(raw, dataJson=options), 0)

    def test_media_and_valid_fifth_choice_are_kept(self):
        raw = tail_placeholder_question()
        items = json.loads(raw["dataJson"])
        for changes in ({"Content": "戊"}, {"Content": "<img src='a.png'>"},
                        {"imageUrl": "https://example.invalid/a.png"}, {}):
            with self.subTest(changes=changes):
                candidate = dict(raw, dataJson=[*items[:4], dict(items[4], **changes)])
                if not changes:
                    candidate["fileUrl"] = "https://example.invalid/file.png"
                q = prepare_question(candidate, 1)
                self.assertEqual(answer_record(q, "E")["answer"], "4")


if __name__ == "__main__":
    unittest.main()
