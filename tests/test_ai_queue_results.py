"""Actual runner results stay aligned when one paper fails in a batch."""
import unittest
from unittest.mock import Mock

from mooc import exam_api
from mooc.exam_api import ExamAPI, ExamError
from mooc.answer import AttemptClock


class ExamFailureClassificationTests(unittest.TestCase):
    def test_auth_rate_and_service_errors_are_global_but_permission_and_205_are_local(self):
        self.assertTrue(hasattr(exam_api,'ExamServiceError'),'global errors need a distinct type')
        session=Mock()
        session.headers={}
        api=ExamAPI(Mock(user_id='user',default_base_url='https://example.org',access_token='synthetic'),session)
        for http,code,global_error in ((401,None,True),(429,None,True),(503,None,True),
                                       (200,401,True),(200,429,True),(403,None,False),(200,205,False)):
            with self.subTest(http=http,code=code):
                session.request.return_value.status_code=http
                session.request.return_value.json.return_value={'code':code}
                with self.assertRaises(ExamError) as caught:api.paper('paper')
                self.assertEqual(isinstance(caught.exception,exam_api.ExamServiceError),global_error)

    def test_heartbeat_preserves_global_failure_type(self):
        self.assertTrue(hasattr(exam_api,'ExamServiceError'),'global errors need a distinct type')
        api=Mock()
        api.heartbeat.side_effect=exam_api.ExamServiceError('登录已失效')
        clock=AttemptClock(api,{'courseId':'c'},'exam','task',None,False)
        clock.stop_event=Mock()
        clock.stop_event.wait.return_value=False
        clock._loop()
        with self.assertRaises(exam_api.ExamServiceError):clock.check()
