import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.exam_errors import ExamError, PlatformRefusal
from mooc.answer import AnswerRunner
from zyk.exam_api import ZykExamAPI, _extract_record_id


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, handler):
        self.headers = {}
        self.handler = handler
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return FakeResponse(self.handler(method, url, kwargs))


class FakeClock:
    elapsed = 12

    def __init__(self, *args):
        pass

    def start(self):
        return self

    def check(self):
        pass

    def stop(self):
        pass


def question():
    return {
        "id": "question-1",
        "typeId": 1,
        "typeName": "单选题",
        "title": "哪项是乐器？",
        "dataJson": json.dumps([
            {"SortOrder": 3, "Content": "钢琴"},
            {"SortOrder": 0, "Content": "桌子"},
        ]),
    }


def paper():
    return {
        "id": "exam",
        "name": "测试作业",
        "duration": None,
        "surplusSecond": 300,
        "questions": [question()],
    }


class ZykAttemptTests(unittest.TestCase):
    def make_api(self, handler):
        client = SimpleNamespace(
            user_id="user", access_token="token",
            default_base_url="https://zyk.example/prod-api",
        )
        session = FakeSession(handler)
        return ZykExamAPI(client, session=session), session

    def make_runner(self, api, ai, directory):
        return AnswerRunner(
            api, ai, directory, auto_submit=True, output=Mock(),
            clock_factory=FakeClock,
        )

    def make_ai(self):
        ai = Mock()
        ai.config.model = "test-model"
        ai.answer.return_value = {"answer": "A", "confidence": 0.9, "explanation": "说明"}
        return ai

    def test_submitted_paper_stops_before_ai_and_post(self):
        rows = [{"id": "old-record", "status": "1"}]

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, session = self.make_api(handler)
        ai = self.make_ai()
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, ai, directory).run_paper(
                {"id": "info", "courseId": "course", "courseName": "课程"},
                {"id": "exam", "name": "作业"}, 1,
            )
        self.assertEqual(report["status"], "error")
        self.assertIn("平台未提供新的可作答记录", report["message"])
        ai.answer.assert_not_called()
        self.assertFalse(any(method == "POST" for method, _, _ in session.calls))

    def test_snapshot_read_failure_is_error_not_submission_unknown(self):
        calls = 0

        def handler(method, url, kwargs):
            nonlocal calls
            if url.endswith("/teacher/exam/record/list"):
                calls += 1
                if calls == 1:
                    return {"code": 200, "rows": []}
                return {"code": 400, "msg": "read failed"}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, session = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course", "courseName": "课程"},
                {"id": "exam", "name": "作业"}, 1,
            )
        self.assertEqual(report["status"], "error")
        self.assertNotEqual(report["status"], "submission_unknown")
        self.assertFalse(any(method == "POST" for method, _, _ in session.calls))

    def test_numeric_data_is_not_a_record_id(self):
        self.assertIsNone(_extract_record_id({"code": 200, "data": 1}))
        self.assertIsNone(_extract_record_id({"code": 200, "data": True}))
        record_id = "123e4567-e89b-12d3-a456-426614174000"
        self.assertEqual(_extract_record_id({"code": 200, "data": record_id}), record_id)

    def test_verify_remembers_real_id_for_answer_learning(self):
        real_id = "real-record"
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                return {"code": 200, "data": 1}
            if url.endswith("/teacher/taskExamProblemRecord/examRecordPaperList"):
                self.assertEqual(kwargs["params"]["taskId"], real_id)
                return {"code": 200, "data": []}
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, _ = self.make_api(handler)
        task_id = api.paper("exam")["taskExamRecord"]["id"]
        api.submit({"id": task_id, "examId": "exam", "categoryId": 1})
        self.assertNotIn(task_id, api._submitted_record_ids)
        rows.append({"id": real_id, "status": "1"})
        self.assertTrue(api.verify_submitted("exam", task_id))
        self.assertEqual(api._submitted_record_ids[task_id], real_id)
        api.request("GET", "/course/exam/record/getInfo", params={
            "taskId": task_id, "examId": "exam", "courseInfoId": "info",
        })
        # A confirmed attempt reads as handed in, so the pre-submit check stops any second submit.
        self.assertIn({"id": task_id, "status": "2"}, api.records("exam"))

    def test_write_refusal_type_depends_on_business_code(self):
        response = {"code": 205, "msg": "作答时间不足"}
        api, _ = self.make_api(lambda *args: response)
        with self.assertRaises(PlatformRefusal) as caught:
            api._request("POST", "/teacher/exam/record")
        self.assertEqual(caught.exception.code, 205)
        self.assertEqual(caught.exception.msg, "作答时间不足")

        response = {"code": 500, "msg": "server error"}
        with self.assertRaises(ExamError) as caught:
            api._request("POST", "/teacher/exam/record")
        self.assertNotIsInstance(caught.exception, PlatformRefusal)

        response = [1]
        with self.assertRaises(ExamError) as caught:
            api._request("POST", "/teacher/exam/record")
        self.assertNotIsInstance(caught.exception, PlatformRefusal)

    def test_refusal_with_virtual_draft_is_retryable_error(self):
        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": []}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if url.endswith("/teacher/homeworkExam/add") and method == "POST":
                return {"code": 205, "msg": "当前作业不能提交"}
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, _ = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course", "courseName": "课程"},
                {"id": "exam", "name": "作业"}, 1,
            )
        self.assertEqual(report["status"], "error")
        self.assertIn("平台上仍是未交的草稿", report["message"])

    def test_completion_status_one_is_submitted_and_ignores_virtual_rows(self):
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            raise AssertionError("unexpected request")

        api, _ = self.make_api(handler)
        api.paper("exam")
        self.assertEqual(api.completion_status("exam"), "not_started")
        rows.append({"id": "real", "status": "1"})
        self.assertEqual(api.completion_status("exam"), "submitted")

    def test_browser_submission_during_ai_stops_duplicate_submit(self):
        rows = []
        record_reads = 0

        def handler(method, url, kwargs):
            nonlocal record_reads
            if url.endswith("/teacher/exam/record/list"):
                record_reads += 1
                if record_reads == 3:
                    rows.append({"id": "browser-record", "status": "1"})
                return {"code": 200, "rows": rows}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, session = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course", "courseName": "课程"},
                {"id": "exam", "name": "作业"}, 1,
            )
        self.assertEqual(report["status"], "error")
        self.assertNotEqual(report["status"], "submitted")
        self.assertNotEqual(report["status"], "submission_unknown")
        self.assertFalse(any(method == "POST" for method, _, _ in session.calls))

    def test_verify_uses_snapshot_when_response_id_is_not_listed(self):
        response_id = "123e4567-e89b-12d3-a456-426614174000"
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                return {"code": 200, "data": {"id": response_id}}
            raise AssertionError("unexpected request: %s %s" % (method, url))

        api, _ = self.make_api(handler)
        task_id = api.paper("exam")["taskExamRecord"]["id"]
        api.submit({"id": task_id, "examId": "exam", "categoryId": 1})
        rows.append({"id": "another-record", "status": "2"})
        with patch("zyk.exam_api.time.sleep"):
            self.assertTrue(api.verify_submitted("exam", task_id))
        self.assertEqual(api._submitted_record_ids[task_id], "another-record")


if __name__ == "__main__":
    unittest.main()
