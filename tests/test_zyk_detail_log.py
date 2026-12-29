import unittest
from copy import deepcopy
from unittest.mock import MagicMock, patch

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


if __name__ == "__main__":
    unittest.main()
