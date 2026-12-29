import unittest
from copy import deepcopy
from unittest.mock import MagicMock, patch

from zyk.diagnostics import detail_stats, detail_summary, zero_grade_note, zero_grade_warning
from zyk.exam_api import ZykExamAPI


class ZykDetailLogTest(unittest.TestCase):
    def setUp(self):
        client = MagicMock(user_id="user-secret-888", access_token="tok",
                           default_base_url="https://zyk.icve.com.cn/prod-api")
        self.session = MagicMock()
        self.api = ZykExamAPI(client, session=self.session)

    def get_info(self, payload):
        resp = MagicMock(status_code=200)
        resp.json.return_value = payload
        self.session.request.return_value = resp
        with self.assertLogs("zyk.exam_api", level="INFO") as captured:
            result = self.api.request(
                "GET", "/course/exam/record/getInfo",
                params={"taskId": "record-secret-777", "examId": "exam-42", "studentId": "user-secret-888"},
            )
        summary = [line for line in captured.output if "exam_id=exam-42" in line]
        self.assertEqual(len(summary), 1)
        return result, summary[0]

    def test_summary_counts_leaves_student_fields_and_is_right(self):
        questions = [
            {"id": "q-secret-101", "paperId": "p-secret-102", "title": "秘密题干九八七",
             "typeName": "单选题", "stuAnswer": 0, "answer": "A", "isRight": True},
            {"typeName": "单选题", "stuAnswer": "0", "answer": "B", "isRight": False},
            {"typeName": "多选题", "recordAnswer": "A,C", "answer": "A,B", "isRight": "1"},
            {"typeName": "单选题", "studentAnswer": "秘密作答文本", "answer": "秘密标准答案", "isRight": "false"},
            {"typeName": "单选题", "stuAnswer": "", "answer": "A", "isRight": None},
            {"typeName": "单选题", "stuAnswer": None, "answer": "A"},
            {"typeName": "单选题", "answer": "A", "isRight": "未知"},
            {"typeName": "组合题", "questionSubList": [
                {"stuAnswer": "  ", "answer": "B"},
                {"recordAnswer": "", "answer": "C"},
            ]},
        ]
        for payload in ({"code": 200, "data": questions}, {"code": 200, "data": {"questions": questions}}):
            with self.subTest(wrapped=isinstance(payload["data"], dict)):
                result, line = self.get_info(deepcopy(payload))
                self.assertIn("共 9 题", line)
                self.assertIn("本人作答有值 4，空 4，缺字段 1", line)
                self.assertIn("isRight 对 2，错 2，未知 5", line)
                self.assertIn("本人 数字2、字母1、其他1", line)
                self.assertIn("标准 字母6、其他1", line)
                self.assertLessEqual(len(line), 200)
                self.assertIn("秘密作答文本", str(result))
                self.assertNotIn("秘密作答文本", line)
                self.assertNotIn("秘密标准答案", line)
                self.assertNotIn("user-secret-888", line)
                self.assertNotIn("record-secret-777", line)
                self.assertNotIn("q-secret-101", line)
                self.assertNotIn("p-secret-102", line)
                self.assertNotIn("秘密题干九八七", line)

    def test_log_runs_before_normalization_and_keeps_return_behavior(self):
        raw = [{"id": "q-secret-1", "typeName": "判断题", "answer": "A", "stuAnswer": "A",
                "dataJson": '[{"SortOrder":"A","Content":"正确"},{"SortOrder":"B","Content":"错误"}]'}]
        result, line = self.get_info({"code": 200, "data": raw})
        self.assertIn("标准 字母1", line)
        self.assertEqual(result["data"]["questions"][0]["typeId"], 3)
        self.assertEqual(result["data"]["questions"][0]["answer"], "1")
        self.assertEqual(result["data"]["questions"][0]["paperId"], "q-secret-1")

    def test_empty_and_missing_structures(self):
        for data in ([], {"questions": []}, {}, {"questions": None}, None, "bad"):
            with self.subTest(data=data):
                result, line = self.get_info({"code": 200, "data": data})
                self.assertIn("共 0 题" if data in ([], {"questions": []}) else "未返回题目列表", line)
                self.assertLessEqual(len(line), 200)
                expected = {"questions": data} if isinstance(data, list) else data
                self.assertEqual(result["data"], expected)
        result, line = self.get_info({"code": 200})
        self.assertIn("未返回题目列表", line)
        self.assertNotIn("data", result)

    def test_non_get_info_does_not_log_summary(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": 200, "rows": []}
        self.session.request.return_value = resp
        with patch("zyk.exam_api.logger.info") as info:
            self.api.request("GET", "/teacher/exam/record/list", params={"examId": "exam-42"})
        info.assert_not_called()


class DetailStatsTest(unittest.TestCase):
    def test_zero_missing_nested_and_right_positive(self):
        questions = [
            {"score": 10, "fraction": 0, "isRight": "0", "stuAnswer": "A"},
            {"score": "0", "fraction": "0.5", "isRight": True, "recordAnswer": ""},
            {"score": "2.50", "fraction": "2.5", "isRight": "true"},
            {"isRight": "bad"},
            {"questionSubList": [
                {"score": 5, "fraction": "1.25", "isRight": "false", "studentAnswer": "AB"},
            ]},
        ]
        stats = detail_stats(questions)
        for key in ("total", "filled", "empty", "missing", "right", "wrong",
                    "right_positive", "score_count", "fraction_count"):
            self.assertIs(type(stats[key]), int, key)
        self.assertEqual((stats["total"], stats["filled"], stats["empty"], stats["missing"]), (5, 2, 1, 2))
        self.assertEqual((stats["right"], stats["wrong"], stats["right_positive"]), (2, 2, 1))
        self.assertEqual((stats["score_count"], stats["fraction_count"]), (4, 4))
        self.assertEqual((stats["score_sum"], stats["fraction_sum"]), ("17.5", "4.25"))

        zero_only = detail_stats([{"score": "0.00", "fraction": 0, "isRight": "1"}])
        self.assertEqual((zero_only["score_sum"], zero_only["fraction_sum"]), ("0", "0"))
        self.assertEqual(zero_only["right_positive"], 0)

    def test_ignores_invalid_huge_boolean_and_imprecise_values(self):
        bad_values = [True, False, -1, "-0.1", float("inf"), float("-inf"), float("nan"),
                      "Infinity", "NaN", "1e100", 10**20, "0." + "1" * 30, "abc", None, ""]
        questions = [{"score": v, "fraction": v, "isRight": "1"} for v in bad_values]
        stats = detail_stats(questions)
        self.assertEqual(stats["total"], len(bad_values))
        self.assertEqual(stats["right"], len(bad_values))
        self.assertEqual(stats["score_count"], 0)
        self.assertEqual(stats["fraction_count"], 0)
        self.assertIsNone(stats["score_sum"])
        self.assertIsNone(stats["fraction_sum"])
        self.assertEqual(stats["right_positive"], 0)

        for bad in (None, "bad", {}, ["not-a-dict"]):
            empty = detail_stats(bad)
            self.assertEqual(empty["total"], 0)
            self.assertIsNone(empty["score_sum"])

    def test_summary_reuses_stats_and_redacts(self):
        plain = [{"typeName": "单选题", "stuAnswer": "A", "answer": "B", "isRight": "1"}]
        expected = ("共 1 题 · 本人作答有值 1，空 0，缺字段 0 · "
                    "isRight 对 1，错 0，未知 0 · 客观题编码 本人 字母1，标准 字母1")
        self.assertEqual(detail_summary(plain), expected)

        graded = [{"id": "q-secret", "title": "秘密题干", "typeName": "单选题",
                   "stuAnswer": "秘密作答", "answer": "秘密答案", "isRight": "1",
                   "score": 10, "fraction": 0},
                  {"score": 10, "fraction": 10, "isRight": "0"}]
        stats = detail_stats(graded)
        line = detail_summary(graded)
        self.assertIn("分值 20/2题", line)
        self.assertIn("实得 10/2题", line)
        for secret in ("q-secret", "秘密题干", "秘密作答", "秘密答案"):
            self.assertNotIn(secret, line)
            self.assertNotIn(secret, repr(stats))

    def test_compound_parent_placeholders_and_shared_paper_do_not_discard_valid_grades(self):
        rows = [{"id": "a", "paperId": "shared", "questionNo": 1, "isRight": 0, "stuAnswer": "A"},
                {"id": "b", "paperId": "shared", "questionNo": 2, "isRight": 0, "stuAnswer": "B"}]
        for questions in (rows, [{"stuAnswer": "", "isRight": None, "questionSubList": rows}]):
            with self.subTest(questions=questions):
                stats = detail_stats(questions)
                self.assertTrue(stats["reliable"])
                self.assertEqual(zero_grade_warning(stats, 2), "")

    def test_repeated_ids_and_invalid_answers_cannot_explain_a_zero(self):
        for key in ("id", "paperId", "questionNo"):
            rows = [{key: 9, "stuAnswer": 0, "isRight": 0}, {key: "9", "stuAnswer": 1, "isRight": 0}]
            with self.subTest(key=key):
                stats = detail_stats(rows)
                self.assertFalse(stats["reliable"])
                self.assertIn("重复", detail_summary(rows))
                self.assertNotIn("全错", zero_grade_note(stats))
        for value in ([], {}, [None, ""], {"answer": []}, "  ", None):
            with self.subTest(answer=value):
                stats = detail_stats([{"isRight": False, "stuAnswer": value}])
                self.assertEqual(stats["empty"], 1)
                self.assertTrue(zero_grade_warning(stats, 1))
                self.assertNotIn("全错", zero_grade_note(stats))

    def test_duplicate_and_corrupt_detail_evidence_not_treated_as_all_wrong(self):
        base = [{"questionNo": 1, "stuAnswer": "A", "isRight": "0", "score": 5},
                {"questionNo": 2, "stuAnswer": "B", "isRight": "0", "score": 5}]
        for bad in (
                [dict(base[0]), dict(base[0], questionNo="1")],
                [dict(base[0]), dict(base[1], questionNo=1), ],
                [{"questionNo": 1, "stuAnswer": "A", "isRight": "0",
                  "questionSubList": "broken"}],
                [{"questionNo": 1, "questionSubList": [base[0], "junk"]}],
                [{"questionNo": 1, "stuAnswer": "A", "isRight": "0",
                  "questionSubList": [dict(base[1], questionNo=2)]}],
        ):
            with self.subTest(bad=bad):
                stats = detail_stats(bad if len(bad) == 2 else [base[1]] + bad)
                self.assertNotEqual(zero_grade_note(stats), "已提交，平台判定 2 题全错")
                if stats["total"] == 2:
                    self.assertTrue(zero_grade_warning(stats, 2))
        # Anonymous leaves without questionNo and normal distinct numbers still work.
        anon = detail_stats([{"stuAnswer": "A", "isRight": "0"}, {"stuAnswer": "B", "isRight": "0"}])
        self.assertEqual(zero_grade_note(anon), "已提交，平台判定 2 题全错")
        self.assertEqual(zero_grade_warning(anon, 2), "")
        self.assertTrue(detail_stats(base)["score_sum"] == "10")


if __name__ == "__main__":
    unittest.main()
