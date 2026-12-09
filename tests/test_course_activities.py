"""Offline activity flow: platform state gates every AI-generated submission."""
import threading
import unittest
from datetime import datetime
from unittest.mock import patch


from mooc.activities import CourseActivities, discussion_open
from mooc.main import AIMoocHandler
from ai.client import AIError, AIResponseError, AIServiceError
from core.auth import AuthenticationExpired
from core.api_client import RequestRateLimited

COURSE = {"id": "ci", "courseId": "c", "courseName": "数据结构"}
OPEN = {"id": "d", "title": "第一章讨论", "zt": 1}
DONE = {"star": 5, "content": "已有评价"}
AUTO = object()


class FakeAI:
    def __init__(self, answers=("快速排序平均效率较高。", "课程结构清晰，内容实用。"), action=None):
        self.answers = iter(answers)
        self.action = action
        self.questions = []

    def answer(self, question):
        self.questions.append(question)
        if self.action:
            self.action()
        answer = next(self.answers, None)
        if isinstance(answer, Exception):
            raise answer
        return {"answer": answer, "explanation": ""}


class ActivityClient:
    """Model the documented server endpoints, not the activity implementation."""
    def __init__(self, discussions=(OPEN,), evaluation=DONE):
        self.discussions = list(discussions)
        self.evaluation = evaluation
        self.joined = set()
        self.pages = []
        self.writes = []
        self.details = {row['id']: dict(row, content="比较快速排序和冒泡排序的效率。")
                        for row in discussions if isinstance(row, dict) and row.get('id')}
        self.list_response = self.evaluation_response = AUTO
        self.reply_response = self.submit_response = {"code": 200}

    def discussion_list(self, course_id, course_info_id, page_num=1, page_size=20):
        self.pages.append(page_num)
        if self.list_response is not AUTO:
            return self.list_response
        pending = [row for row in self.discussions if row.get('id') not in self.joined]
        start = (page_num - 1) * page_size
        return {"code": 200, "rows": pending[start:start + page_size], "total": len(pending)}

    def discussion_detail(self, discuss_id):
        return {"code": 200, "data": self.details.get(discuss_id)}

    def add_discussion_reply(self, course_info_id, course_id, discuss_id, content):
        self.writes.append(("reply", course_info_id, course_id, discuss_id, content))
        if self.reply_response == {"code": 200}:
            self.joined.add(discuss_id)
        return self.reply_response

    def course_evaluation(self, course_info_id):
        return ({"code": 200, "data": self.evaluation} if self.evaluation_response is AUTO
                else self.evaluation_response)

    def submit_course_evaluation(self, course_info_id, course_id, content, star=5):
        self.writes.append(("evaluation", course_info_id, course_id, content, star))
        if self.submit_response == {"code": 200}:
            self.evaluation = {"star": star, "content": content}
        return self.submit_response

    def study_design_list(self, *args):
        return []

    def study_record_list(self, *args):
        return []


class ActivityTests(unittest.TestCase):
    def run_course(self, client=None, ai=None, cancel=None):
        return CourseActivities(client or ActivityClient(), ai or FakeAI(),
                                cancel_event=cancel).run_course(COURSE)

    def test_discussion_uses_topic_content_and_limits_plain_text_to_20_characters(self):
        client = ActivityClient()
        ai = FakeAI(["<b>快速排序</b>\n" + "效率较高" * 20])
        result = self.run_course(client, ai)
        self.assertEqual(result['discussion_posted'], 1)
        self.assertEqual(client.writes[0][:4], ("reply", "ci", "c", "d"))
        text = client.writes[0][4]
        self.assertLessEqual(len(text), 20)
        self.assertNotIn('<', text)
        self.assertNotIn('\n', text)
        self.assertIn('比较快速排序和冒泡排序', ai.questions[0]['context'])
        self.assertNotIn('courseInfoId', str(ai.questions))

    def test_pending_pages_are_all_read_before_posts_and_duplicate_ids_only_post_once(self):
        rows = [dict(OPEN, id=str(i)) for i in range(25)] + [dict(OPEN, id="0")]
        client = ActivityClient(rows)
        ai = FakeAI(["快速排序效率较高"] * 26,
                    action=lambda: self.assertEqual(client.pages, [1, 2]))
        result = self.run_course(client, ai)
        self.assertEqual(result['discussion_posted'], 25)
        self.assertEqual(len(client.writes), 25)

    def test_joined_discussions_and_existing_evaluation_do_not_generate_or_post(self):
        client = ActivityClient()
        client.joined.add('d')
        ai = FakeAI()
        result = self.run_course(client, ai)
        self.assertEqual(client.writes, [])
        self.assertEqual(ai.questions, [])
        self.assertEqual(result['evaluation'], 'evaluated')

    def test_missing_or_invalid_evaluation_state_never_posts(self):
        for response in (None, {}, {"code": 200}, {"code": 500, "data": None},
                         {"data": None}, {"code": 200, "data": {}}, {"code": 200, "data": False}):
            with self.subTest(response=response):
                client = ActivityClient([])
                client.evaluation_response = response
                result = self.run_course(client)
                self.assertEqual(client.writes, [])
                self.assertEqual(result['evaluation'], 'failed')

    def test_five_star_evaluation_uses_ai_and_does_not_repeat_on_next_run(self):
        client, ai = ActivityClient([], evaluation=None), FakeAI(["知识体系清晰，内容丰富。"])
        result = self.run_course(client, ai)
        self.assertEqual(result['evaluation'], 'submitted')
        self.assertEqual(client.writes, [("evaluation", "ci", "c", "知识体系清晰，内容丰富。", 5)])
        self.assertIn('数据结构', ai.questions[0]['context'])
        self.run_course(client, ai)
        self.assertEqual(len(client.writes), 1)

    def test_empty_nontext_or_failed_ai_counts_as_failure(self):
        for answer in (None, [], 5, "   ", "<p></p>", AIError('服务不可用')):
            with self.subTest(answer=answer):
                client = ActivityClient()
                result = self.run_course(client, FakeAI([answer]))
                self.assertEqual(client.writes, [])
                self.assertEqual(result['discussion_failed'], 1)
                client = ActivityClient([], evaluation=None)
                result = self.run_course(client, FakeAI([answer]))
                self.assertEqual(client.writes, [])
                self.assertEqual(result['evaluation'], 'failed')

    def test_a_malformed_ai_reply_is_asked_again_before_giving_up(self):
        bad = AIResponseError("AI 响应不是完整的答案 JSON（模型回的不是 JSON）；本题未作答")
        client, ai = ActivityClient(), FakeAI([bad, "坚持实证，敢于质疑。"])
        result = self.run_course(client, ai)
        self.assertEqual(result['discussion_posted'], 1)
        self.assertEqual(client.writes, [("reply", "ci", "c", "d", "坚持实证，敢于质疑。")])
        client, ai = ActivityClient(), FakeAI([bad, bad, bad, "不会再问到这里。"])
        result = self.run_course(client, ai)
        self.assertEqual((result['discussion_failed'], len(ai.questions)), (1, 3))
        self.assertEqual(client.writes, [])

    def test_incomplete_or_failed_directory_blocks_all_discussion_writes(self):
        for response in (None, {"code": 500, "rows": [], "total": 0},
                         {"code": 200, "rows": [OPEN], "total": 2},
                         {"code": 200, "rows": [], "total": 1},
                         {"code": 200, "rows": [OPEN]},
                         {"code": 200, "rows": [OPEN], "total": 0},
                         {"code": 200, "rows": ["bad"], "total": 1}):
            with self.subTest(response=response):
                client = ActivityClient()
                client.list_response = response
                result = self.run_course(client)
                self.assertEqual(client.writes, [])
                self.assertEqual(result['discussion_failed'], 1)

    def test_unknown_or_rejected_write_is_never_retried_or_successful(self):
        for response in (None, {}, {"msg": "unknown"}, {"code": 500}):
            with self.subTest(response=response):
                client = ActivityClient()
                client.reply_response = response
                result = self.run_course(client)
                self.assertEqual(len(client.writes), 1)
                self.assertEqual(result['discussion_failed'], 1)
                client = ActivityClient([], evaluation=None)
                client.submit_response = response
                result = self.run_course(client)
                self.assertEqual(len(client.writes), 1)
                self.assertEqual(result['evaluation'], 'failed')

    def test_cancellation_during_ai_never_reaches_either_write(self):
        for discussions, evaluation in (([OPEN], DONE), ([], None)):
            with self.subTest(discussions=discussions):
                cancel = threading.Event()
                client = ActivityClient(discussions, evaluation)
                self.run_course(client, FakeAI(action=cancel.set), cancel)
                self.assertEqual(client.writes, [])

    def test_window_is_checked_again_after_ai_generation(self):
        client = ActivityClient()
        with patch('mooc.activities.discussion_open', side_effect=[True, True, False]):
            self.run_course(client)
        self.assertEqual(client.writes, [])

    def test_authentication_and_rate_limits_stop_before_other_writes(self):
        for response, error in (({"code": 401}, AuthenticationExpired),
                                ({"code": 429}, RequestRateLimited)):
            with self.subTest(response=response):
                client = ActivityClient(evaluation=None)
                client.list_response = response
                with self.assertRaises(error):
                    self.run_course(client)
                self.assertEqual(client.writes, [])

    def test_resource_complete_course_still_runs_activities_and_ai_failure_marks_course_error(self):
        for answer, expected in (("快速排序效率较高", 'success'), (None, 'error')):
            client, events = ActivityClient(), []
            AIMoocHandler(client=client, course_rows=[COURSE], activity_ai=FakeAI([answer]),
                          on_progress=events.append)
            self.assertEqual([e.status for e in events if e.kind == 'result'], [expected])

    def test_ai_service_failure_stops_further_ai_requests_and_marks_course_error(self):
        client = ActivityClient([OPEN, dict(OPEN, id='d2')], evaluation=None)
        ai, events = FakeAI([AIServiceError('鉴权失败')]), []
        handler = AIMoocHandler(client=client, course_rows=[COURSE], activity_ai=ai,
                                on_progress=events.append)
        self.assertEqual(len(ai.questions), 1)
        self.assertTrue(handler.cancel_event.is_set())
        self.assertEqual(client.writes, [])
        self.assertEqual([e.status for e in events if e.kind == 'result'], ['error'])

    def test_cancel_during_detail_does_not_start_ai_generation(self):
        client, cancel, ai = ActivityClient(), threading.Event(), FakeAI()
        original = client.discussion_detail
        def detail(discuss_id):
            cancel.set()
            return original(discuss_id)
        client.discussion_detail = detail
        self.run_course(client, ai, cancel)
        self.assertEqual(ai.questions, [])
        self.assertEqual(client.writes, [])

    def test_beijing_windows_server_state_and_invalid_times_are_not_bypassed(self):
        now = datetime.fromisoformat('2026-10-15T22:00:00+08:00')
        cases = [({}, True), ({'startTime': '2026-10-15 22:00:00'}, True),
                 ({'endTime': '2026-10-15 22:00:00'}, True),
                 ({'startTime': '2026-10-15 22:00:01'}, False),
                 ({'endTime': '2026-10-15 21:59:59'}, False),
                 ({'startTime': '2026-10-15T14:00:01Z'}, False),
                 ({'endTime': 'bad'}, False), ({'startTime': 123}, False),
                 ({'startTime': '2026-10-16', 'endTime': '2026-10-14'}, False),
                 ({'zt': 0}, False), ({'zt': '2'}, False)]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertEqual(discussion_open(row, now=now), expected)

    def test_prefers_guess_mode_and_handles_image_only_discussion_body(self):
        class GuessCapableAI:
            def __init__(self):
                self.answer_calls = []
                self.guess_calls = []

            def answer(self, question):
                self.answer_calls.append(question)
                return {"answer": None, "explanation": "缺少图片"}

            def guess(self, question):
                self.guess_calls.append(question)
                return {"answer": "导数反映函数局部变化率。", "explanation": "基于主题作答"}

        client = ActivityClient()
        client.details['d']['content'] = '<p><img src="https://example.test/formula.png"></p>'
        ai = GuessCapableAI()
        result = self.run_course(client, ai)
        self.assertEqual(result['discussion_posted'], 1)
        self.assertEqual(ai.answer_calls, [])
        self.assertEqual(len(ai.guess_calls), 1)
        self.assertIn('正文为空或仅含图片/附件', ai.guess_calls[0]['context'])
        self.assertEqual(client.writes[0][4], '导数反映函数局部变化率。')

    def test_retries_once_on_malformed_ai_response_and_logs_explanation_on_null(self):
        client = ActivityClient()
        ai = FakeAI([AIResponseError('AI 响应不是完整的答案 JSON'), '导函数描述导数变化规律。'])
        result = self.run_course(client, ai)
        self.assertEqual(result['discussion_posted'], 1)
        self.assertEqual(len(ai.questions), 2)

        class NullWithReasonAI:
            def answer(self, question):
                return {"answer": None, "explanation": "缺少题目附图"}

        messages = []
        class CaptureLog:
            def error(self, fmt, *args):
                messages.append(fmt % args)
            def info(self, fmt, *args):
                pass

        client2 = ActivityClient()
        result2 = CourseActivities(client2, NullWithReasonAI(), log=CaptureLog()).run_course(COURSE)
        self.assertEqual(result2['discussion_failed'], 1)
        self.assertTrue(any('缺少题目附图' in m for m in messages))


if __name__ == '__main__':
    unittest.main()
