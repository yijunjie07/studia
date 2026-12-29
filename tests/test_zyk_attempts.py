import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.exam_errors import ExamError, PlatformRefusal
from mooc.answer import AnswerRunner
from mooc.memory import MoocAnswerMemory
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

    def test_rerun_logs_list_score_and_historical_grades_without_sending_answers(self):
        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": [
                    {"id": "old-private", "status": "2", "score": 86, "totalScore": 100},
                    {"id": "pending-private", "status": "1", "score": None},
                    {"id": "other-private", "status": "2"},
                ]}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            raise AssertionError(url)

        api, session = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory, self.assertLogs("zyk.exam_api") as logs:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course"},
                {"id": "exam", "name": "网络测验", "score": "0.0", "status": 3, "answerCount": 0}, 3)
        self.assertEqual(report["failure_class"], "eligibility")
        self.assertIn("本次未交卷", report["message"])
        self.assertEqual([method for method, _, _ in session.calls], ["GET", "GET", "GET"])
        text = "\n".join(logs.output)
        self.assertIn("网络测验", text)
        self.assertIn("选卷列表 status=3 score=0", text)
        self.assertIn("answerCount=0", text)
        self.assertIn("已有交卷 3", text)
        self.assertIn("status=2 score=86 totalScore=100", text)
        self.assertIn("status=1 score=空", text)
        self.assertIn("status=2 score=缺失", text)
        self.assertNotIn("private", text)

    def test_grade_log_only_uses_the_confirmed_attempt_and_keeps_zero(self):
        def handler(method, url, kwargs):
            if method == "POST":
                return {"code": 200, "data": {"id": "new-private", "studentName": "private"}}
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": [
                    {"id": "old-private", "status": "2", "score": 97},
                    {"id": "new-private", "status": 2, "score": 0, "totalScore": 100},
                ]}
            raise AssertionError(url)

        api, session = self.make_api(handler)
        with self.assertLogs("zyk.exam_api") as logs:
            api.submit({"id": "draft-private", "examId": "exam", "categoryId": 3,
                        "taskExamProblemRecordList": [{"answer": 0}, {"answer": "private-answer"}]})
            self.assertTrue(api.verify_submitted("exam", "draft-private"))
        self.assertEqual([method for method, _, _ in session.calls], ["POST", "GET"])
        text = "\n".join(logs.output)
        self.assertIn("发送 2 题", text)
        self.assertIn("有值 2", text)
        self.assertIn("本次交卷回查", text)
        self.assertIn("status=2 score=0 totalScore=100", text)
        self.assertNotIn("97", text)
        self.assertNotIn("private", text)

    def test_confirmed_attempt_and_retry_have_distinct_redacted_diagnostics(self):
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows.copy()}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                rows.append({"id": "private-id", "status": "2", "score": 0})
                return {"code": 200, "data": 1}
            if url.endswith("/teacher/taskExamProblemRecord/examRecordPaperList"):
                return {"code": 200, "data": [dict(question(), answer="0", stuAnswer="3", isRight=False)]}
            raise AssertionError(url)

        course = {"id": "info", "_site": "zyk", "courseId": "course", "courseName": "网络"}
        methods = []
        with tempfile.TemporaryDirectory() as directory:
            for step, expected in (("本次", "submitted"), ("历史", "error")):
                api, session = self.make_api(handler)
                runner = AnswerRunner(api, self.make_ai(), directory, auto_submit=True, clock_factory=FakeClock,
                                      memory=MoocAnswerMemory(Path(directory) / "memory.json"))
                with self.assertLogs(level="INFO") as logs:
                    report = runner.run_paper(course, {"id": "exam", "name": "测验"}, 3)
                methods.extend(method for method, _, _ in session.calls)
                self.assertEqual(report["status"], expected)
                text = "\n".join(logs.output)
                self.assertIn(f"资源库{step}作答回读", text)
                self.assertIn("isRight 对 0，错 1", text)
                self.assertIn("资源库 · 课程「网络」", text)
                self.assertNotIn(directory, text)
                self.assertNotIn("private-id", text)
                if step == "历史":
                    self.assertIn("上次本地报告已交卷 1 题", text)
                    self.assertNotIn("本次交卷回查", text)
        self.assertEqual(methods.count("POST"), 1)

    def test_multiple_new_attempts_do_not_get_an_arbitrary_grade(self):
        api, _ = self.make_api(lambda *args: {"code": 200, "rows": [
            {"id": "one", "status": "2", "score": 95}, {"id": "two", "status": "2", "score": 30}]})
        api._synthetic_tasks["zyk-new-example"] = "exam"
        api._pre_submit["zyk-new-example"] = (set(), 0)
        with self.assertLogs("zyk.exam_api") as logs:
            self.assertTrue(api.verify_submitted("exam", "zyk-new-example"))
        text = "\n".join(logs.output)
        self.assertIn("无法唯一对应", text)
        self.assertNotIn("score=", text)

    def test_new_quiz_uses_first_submission_and_draft_keeps_its_record(self):
        def handler(method, url, kwargs):
            if method == "POST":
                return {"code": 200}
            if url.endswith("/teacher/exam/paper"):
                return dict(paper(), groupId=8, questions=[dict(question(), knowledgePointsId="point")])
            return {"code": 200, "rows": []}

        api, session = self.make_api(handler)
        task_id = api.paper("exam")["taskExamRecord"]["id"]
        payload = {"examId": "exam", "categoryId": 3, "groupId": 0,
                   "taskExamProblemRecordList": [{"questionNo": 0, "paperId": "question-1", "answer": "3"}]}
        with patch("zyk.exam_api.encrypt_zyk_payload", side_effect=lambda data: data):
            api.submit(dict(payload, id=task_id))
            api.submit(dict(payload, id="draft"))
        first, resumed = [(url, kw["data"]) for method, url, kw in session.calls if method == "POST"]
        self.assertTrue(first[0].endswith("/teacher/homeworkExam/add"))
        self.assertNotIn("id", first[1])
        self.assertEqual(first[1]["status"], "")
        self.assertEqual(first[1]["userId"], "")
        self.assertEqual(first[1]["groupId"], 8)
        self.assertEqual(first[1]["taskExamProblemRecordList"][0]["knowledgePointsId"], "point")
        self.assertTrue(resumed[0].endswith("/teacher/exam/record"))
        self.assertEqual(resumed[1]["id"], "draft")
        self.assertEqual(resumed[1]["status"], "")

    def test_all_zero_points_blocks_submission_before_generation(self):
        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/paper"):
                return dict(paper(), questions=[dict(question(), score="0.0"), dict(question(), id="q2", score=0)])
            return {"code": 200, "rows": []}

        api, session = self.make_api(handler)
        ai = self.make_ai()
        with tempfile.TemporaryDirectory() as directory, patch("zyk.exam_api.time.sleep"):
            report = self.make_runner(api, ai, directory).run_paper(
                {"id": "info", "_site": "zyk", "courseId": "course"}, {"id": "exam", "name": "测验"}, 3)
        self.assertFalse(any(method == "POST" for method, _, _ in session.calls))
        ai.answer.assert_not_called()
        self.assertTrue(report["stop_queue"])
        self.assertFalse(report.get("findings"))
        self.assertEqual(report["status"], "skipped")
        self.assertIn("未交卷", report["message"])

    def test_zero_grade_stops_on_conflict_or_incomplete_evidence_without_resubmission(self):
        for score, status, detail, memory, should_stop, should_file in (
                (0, 2, {"isRight": 1, "score": 5, "fraction": 0}, True, True, True),
                ("0.00", "2", {"isRight": True}, False, True, False),
                (0, 2, {"isRight": True, "score": "0.0", "fraction": 0}, True, True, False),
                (0, 2, {"isRight": 0, "fraction": 2}, False, True, True),
                (0, 2, None, False, True, False),
                (0, 2, {"isRight": 0}, False, False, False),
                (0, 1, {"isRight": True}, False, False, False),
                (None, 2, {"isRight": True}, False, False, False),
                (5, 2, {"isRight": True}, False, False, False)):
            with self.subTest(score=score, status=status, detail=detail), tempfile.TemporaryDirectory() as directory:
                rows = []

                def handler(method, url, kwargs):
                    if url.endswith("/teacher/exam/record/list"):
                        return {"code": 200, "rows": rows.copy()}
                    if url.endswith("/teacher/exam/paper"):
                        return paper()
                    if method == "POST":
                        rows.append({"id": "new-private", "score": score, "status": status})
                        return {"code": 200, "data": 1}
                    if url.endswith("/teacher/taskExamProblemRecord/examRecordPaperList"):
                        self.assertEqual(kwargs["params"]["taskId"], "new-private")
                        if detail is None:
                            return {"code": 400, "msg": "private"}
                        return {"code": 200, "data": [dict(question(), stuAnswer="private", **detail)]}
                    raise AssertionError(url)

                api, session = self.make_api(handler)
                runner = self.make_runner(api, self.make_ai(), directory)
                if memory:
                    runner.memory = MoocAnswerMemory(Path(directory) / "memory.json")
                course = {"id": "info", "_site": "zyk", "courseId": "course", "courseName": "网络"}
                item = {"id": "exam", "name": "测验"}
                report = runner.run_paper(course, item, 3)
                self.assertEqual(report["status"], "submitted")
                self.assertEqual(bool(report.get("stop_queue")), should_stop)
                self.assertEqual(bool(report.get("findings")), should_file)
                reads = [url for _, url, _ in session.calls if url.endswith("/examRecordPaperList")]
                self.assertEqual(len(reads), int(str(status) == "2" and score in (0, "0.00")))
                if should_file:
                    self.assertEqual(report["findings"][0]["code"], "paper_grade")
                    self.assertNotIn("private", json.dumps(report["findings"]))
                if should_stop:
                    self.assertIn("0 分", report["message"])
                    runner.run_paper(course, item, 3)
                    saved = json.loads(next((Path(directory) / "网络").glob("*.json")).read_text())
                    self.assertEqual(saved["status"], "submitted")
                    self.assertTrue(saved["stop_queue"])
                self.assertEqual(sum(method == "POST" for method, _, _ in session.calls), 1)


    def test_grade_review_rejects_duplicate_question_numbers_for_conflict(self):
        api, _ = self.make_api(lambda *args: {"code": 200, "rows": []})
        rows = [{"questionNo": 1, "stuAnswer": "A", "isRight": "1", "score": 5, "fraction": 5},
                {"questionNo": "1", "stuAnswer": "B", "isRight": "0", "score": 5, "fraction": 0}]
        from zyk.diagnostics import detail_stats
        api._zero_grades[("exam", "task")] = detail_stats(rows)
        with patch.object(api, "records", return_value=[{"id": "task", "status": "2", "score": 0}]):
            review = api.grade_review({"id": "c"}, "exam", "task", 2)
        self.assertIsNotNone(review)
        self.assertFalse(review["conflict"])
        self.assertIn("0 分", review["message"])

    def test_duplicate_detail_id_cannot_trigger_a_grade_report(self):
        from zyk.diagnostics import detail_stats

        api, _ = self.make_api(lambda *args: {"code": 200, "rows": []})
        row = {"id": "hidden-id", "isRight": 1, "score": 5, "stuAnswer": "hidden-answer"}
        api._zero_grades[("exam", "task")] = detail_stats([row, dict(row)])
        with patch.object(api, "records", return_value=[{"id": "task", "status": "2", "score": 0}]):
            review = api.grade_review({"id": "c"}, "exam", "task", 2)
        self.assertFalse(review["conflict"])
        self.assertIn("重复", review["message"])
        self.assertNotIn("hidden", str(review))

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

    def test_interim_zero_corrected_after_detail_read_does_not_trigger_a_report(self):
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows.copy()}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                rows.append({"id": "real", "status": 2, "score": 0})
                return {"code": 200, "data": {"id": "real"}}
            if url.endswith("/examRecordPaperList"):
                rows[0] = dict(rows[0], score=10)
                return {"code": 200, "data": [dict(question(), isRight=1, score=10, fraction=10, stuAnswer="3")]}
            raise AssertionError(url)

        api, session = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course"}, {"id": "exam", "name": "测验"}, 3)
        self.assertEqual(report["status"], "submitted")
        self.assertFalse(report.get("stop_queue"))
        self.assertFalse(report.get("findings"))
        self.assertEqual(sum(method == "POST" for method, _, _ in session.calls), 1)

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
        rows.append({"id": "new-draft", "status": "0"})
        self.assertEqual(api.completion_status("exam"), "draft")

    def test_unknown_record_id_never_sends_a_synthetic_id_for_grade_lookup(self):
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows.copy()}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                rows.append({"status": 2, "score": 0})
                return {"code": 200, "data": 1}
            return {"code": 200, "data": []}

        api, session = self.make_api(handler)
        with tempfile.TemporaryDirectory() as directory:
            report = self.make_runner(api, self.make_ai(), directory).run_paper(
                {"id": "info", "courseId": "course"}, {"id": "exam", "name": "测验"}, 3)
        self.assertEqual(report["status"], "submitted")
        self.assertTrue(report["stop_queue"])
        self.assertFalse(report.get("findings"))
        self.assertFalse(any(url.endswith("/examRecordPaperList") for _, url, _ in session.calls))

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

    def test_lagging_history_cannot_reopen_a_locally_confirmed_quiz(self):
        rows = []

        def handler(method, url, kwargs):
            if url.endswith("/teacher/exam/record/list"):
                return {"code": 200, "rows": rows.copy()}
            if url.endswith("/teacher/exam/paper"):
                return paper()
            if method == "POST":
                rows.append({"id": "real", "status": 2, "score": 10})
                return {"code": 200, "data": {"id": "real"}}
            raise AssertionError(url)

        with tempfile.TemporaryDirectory() as directory:
            args = ({"id": "info", "courseId": "course"}, {"id": "exam", "name": "测验"}, 3)
            api, _ = self.make_api(handler)
            self.assertEqual(self.make_runner(api, self.make_ai(), directory).run_paper(*args)["status"], "submitted")
            rows.clear()
            api, session = self.make_api(handler)
            report = self.make_runner(api, self.make_ai(), directory).run_paper(*args)
            self.assertFalse(any(method == "POST" for method, _, _ in session.calls))
            self.assertEqual(report["failure_class"], "eligibility")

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
