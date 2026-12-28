"""职教云「最短交卷时间」: wait in real time, never call a refusal an unknown outcome, settle old unknowns."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from mooc.answer import AnswerRunner, min_submit_seconds, refused_min_seconds
from mooc.exam_api import ExamAPI, ExamError, PlatformRefusal

TOO_EARLY = "该作业须作答满5分钟，才能提交试卷!"


def question():
    return {"id": "q1", "typeId": 1, "title": "哪项是乐器？",
            "dataJson": json.dumps([{"SortOrder": 3, "Content": "钢琴"}, {"SortOrder": 0, "Content": "桌子"}])}


def refusal(msg=TOO_EARLY, code=205):
    return PlatformRefusal("平台拒绝请求（code=%s：%s）；请在网页检查开放时间、权限及作答条件" % (code, msg),
                           code=code, msg=msg)


class Timeline:
    """Stands in for both the attempt clocks and the job's cancel event: time moves only while the runner waits."""

    def __init__(self, cancel_after=None):
        self.now, self.waits, self.clocks, self.cancel_after = 12, [], [], cancel_after

    def clock(self, *args):
        timeline = self

        class Clock:
            def __init__(self):
                self.args, self.stopped = args, False

            @property
            def elapsed(self):
                return timeline.now

            def start(self):
                return self

            def check(self):
                pass

            def stop(self):
                self.stopped = True

        made = Clock()
        self.clocks.append(made)
        return made

    def wait(self, timeout):
        self.waits.append(timeout)
        self.now += timeout
        return self.cancel_after is not None and len(self.waits) >= self.cancel_after

    def is_set(self):
        return False


class HelperTests(unittest.TestCase):
    def test_minimum_comes_from_minutes_and_honours_no_limit(self):
        self.assertEqual(min_submit_seconds({"minSubmitDuration": 5}), 300)
        self.assertEqual(min_submit_seconds({"minSubmitDuration": "3"}, {"minSubmitDuration": 0}), 180)
        self.assertEqual(min_submit_seconds({"minSubmitDuration": 5, "minSubmitDurationLimit": 1}), 0)
        self.assertEqual(min_submit_seconds(None, {"minSubmitDuration": "x"}, {}), 0)

    def test_minimum_is_read_from_the_refusal_text(self):
        self.assertEqual(refused_min_seconds(refusal()), 300)
        self.assertEqual(refused_min_seconds(refusal("该测验须作答满 12 分钟，才能提交试卷!")), 720)
        self.assertIsNone(refused_min_seconds(refusal("无权限")))

    def test_only_a_business_code_on_a_write_is_a_refusal(self):
        session = Mock()
        session.headers = {}
        api = ExamAPI(Mock(user_id="user", default_base_url="https://example.org", access_token="t"), session)
        session.request.return_value.status_code = 200
        session.request.return_value.json.return_value = {"code": 205, "msg": TOO_EARLY, "data": None}
        with self.assertRaises(PlatformRefusal) as caught:
            api.submit({})
        self.assertEqual((caught.exception.code, caught.exception.msg), (205, TOO_EARLY))
        for payload in ({"code": 500}, {"data": "ok"}, []):
            session.request.return_value.json.return_value = payload
            with self.assertRaises(ExamError) as caught:
                api.submit({})
            self.assertNotIsInstance(caught.exception, PlatformRefusal)


class PaperCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.course = {"id": "course-info", "courseId": "course", "courseName": "石油加工生产技术"}
        self.item = {"id": "exam", "name": "第一次作业"}
        self.api = Mock()
        self.api.user_id = "user"
        self.api.records.return_value = [{"id": "task", "status": 0}]
        self.paper = {"name": "第一次作业", "questions": [question()],
                      "taskExamRecord": {"id": "task", "status": 0, "userId": "user"}}
        self.api.paper.return_value = self.paper
        self.api.verify_submitted.return_value = True
        self.ai = Mock()
        self.ai.config.model = "test-model"
        self.ai.answer.return_value = {"answer": "A", "explanation": "说明"}
        self.events = []

    def run_paper(self, timeline):
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True, output=Mock(),
                              clock_factory=timeline.clock, cancel_event=timeline, on_progress=self.events.append)
        return runner.run_paper(self.course, self.item, 1)


class MinimumTimeTests(PaperCase):
    def test_finished_answers_wait_for_the_teachers_minimum_then_submit(self):
        self.paper["minSubmitDuration"] = 5
        timeline = Timeline()
        self.assertEqual(self.run_paper(timeline)["status"], "submitted")
        self.api.submit.assert_called_once()
        self.assertEqual(self.api.submit.call_args.args[0]["examTime"], 315)
        self.assertEqual(sum(timeline.waits), 303)
        self.assertLessEqual(max(timeline.waits), 10)
        self.assertTrue(any(e.name.startswith("等满 5 分钟再交卷") for e in self.events))

    def test_a_paper_without_a_minimum_submits_at_once(self):
        timeline = Timeline()
        self.assertEqual(self.run_paper(timeline)["status"], "submitted")
        self.assertEqual(timeline.waits, [])

    def test_a_refusal_naming_a_minimum_waits_with_heartbeats_and_submits_again(self):
        self.api.submit.side_effect = [refusal(), None]
        timeline = Timeline()
        self.assertEqual(self.run_paper(timeline)["status"], "submitted")
        self.assertEqual(self.api.submit.call_count, 2)
        self.assertEqual(self.api.submit.call_args.args[0]["examTime"], 315)
        attempt, beats = timeline.clocks
        self.assertTrue(attempt.stopped and beats.stopped)
        self.assertEqual(beats.args[2:4], ("exam", "task"))

    def test_a_refusal_after_waiting_is_an_error_with_the_answers_kept(self):
        self.paper["minSubmitDuration"] = 5
        self.api.submit.side_effect = refusal()
        report = self.run_paper(Timeline())
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["failure_class"], "protocol")
        self.assertEqual(report["findings"][0]["reason_key"], "submit_refused")
        self.assertIn("仍是未交的草稿", report["message"])
        self.api.submit.assert_called_once()
        # The next run reuses the saved answer for the same open attempt.
        self.api.submit.side_effect = None
        self.assertEqual(self.run_paper(Timeline())["status"], "submitted")
        self.ai.answer.assert_called_once()

    def test_any_other_refusal_on_an_open_draft_is_an_error_not_an_unknown(self):
        self.api.submit.side_effect = refusal("已超过截止时间", code=206)
        report = self.run_paper(Timeline())
        self.assertEqual((report["status"], report["failure_class"]), ("error", "protocol"))
        self.api.submit.assert_called_once()

    def test_a_refusal_the_platform_record_cannot_confirm_stays_unknown(self):
        self.api.records.side_effect = [[{"id": "task", "status": 0}], [{"id": "task", "status": 0}], []]
        self.api.submit.side_effect = refusal()
        self.assertEqual(self.run_paper(Timeline())["status"], "submission_unknown")

    def test_stopping_the_job_while_waiting_keeps_the_answers_unsubmitted(self):
        self.paper["minSubmitDuration"] = 5
        report = self.run_paper(Timeline(cancel_after=2))
        self.assertEqual((report["status"], report["failure_class"]), ("paused", "transient"))
        self.api.submit.assert_not_called()
        self.assertEqual(self.run_paper(Timeline())["status"], "submitted")
        self.ai.answer.assert_called_once()

    def test_too_little_time_left_for_the_minimum_stops_before_ai(self):
        self.paper.update(minSubmitDuration=5, surplusSecond=200)
        report = self.run_paper(Timeline())
        self.assertEqual((report["status"], report["failure_class"]), ("error", "eligibility"))
        self.ai.answer.assert_not_called()


class EarlierUnknownTests(PaperCase):
    """A report left at submission_unknown is checked against the platform's record of that attempt."""

    def leave_unknown(self):
        self.api.submit.side_effect = ExamError("timeout")
        self.api.records.return_value = []
        self.assertEqual(self.run_paper(Timeline())["status"], "submission_unknown")
        self.api.submit.side_effect = None

    def test_found_submitted_on_the_platform(self):
        self.leave_unknown()
        self.api.records.return_value = [{"id": "task", "status": 2}]
        report = self.run_paper(Timeline())
        self.assertEqual(report["status"], "submitted")
        self.assertNotIn("findings", report)
        self.api.paper.assert_called_once()
        self.api.submit.assert_called_once()
        saved = json.loads(next(Path(self.temp.name).rglob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "submitted")

    def test_still_a_draft_is_submitted_again_with_the_saved_answers(self):
        self.leave_unknown()
        self.api.records.return_value = [{"id": "task", "status": 0}]
        self.assertEqual(self.run_paper(Timeline())["status"], "submitted")
        self.ai.answer.assert_called_once()
        self.assertEqual(self.api.submit.call_count, 2)

    def test_an_attempt_awaiting_review_settles_the_old_report_without_resubmitting(self):
        self.leave_unknown()
        self.api.records.return_value = [{"id": "task", "status": "1"}]
        report = self.run_paper(Timeline())
        self.assertEqual(report["status"], "submitted")
        self.assertEqual(report["submitted_task_ids"], ["task"])
        self.assertNotIn("findings", report)
        self.api.paper.assert_called_once()
        self.api.submit.assert_called_once()

    def test_no_record_keeps_it_skipped_without_stopping_the_queue(self):
        self.leave_unknown()
        report = self.run_paper(Timeline())
        self.assertEqual(report["status"], "submission_unknown")
        self.assertTrue(report["reused"])
        self.assertFalse(report.get("stop_queue"))
        self.api.submit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
