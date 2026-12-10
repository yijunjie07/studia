"""MOOC study failures must reach the web job's login and error handling."""
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.settings import SettingsStore
from web.server import Studia, drain


class ExpiringStudyClient:
    def __init__(self, failure, *, failure_at=1, login_valid=False):
        self.failure = failure
        self.failure_at = failure_at
        self.login_valid = login_valid
        self.access_token = "saved-token"
        self.closed = False
        self.writes = 0
        self.nodes = [{"id": "resource", "courseInfoId": "info", "courseId": "c1",
                       "parentId": "parent", "fileType": "ppt", "name": "课件"}]

    def study_design_list(self, info_id, course_id):
        return [{"id": "parent"}]

    def study_record_list(self, info_id, course_id):
        return []

    def get_cell_list(self, info_id, course_id, parent_id):
        return self.nodes

    def study_record(self, *args):
        self.writes += 1
        if self.writes == self.failure_at:
            raise self.failure
        return {"code": 200, "msg": "ok"}

    def get_info(self, strict=False):
        if not self.login_valid:
            raise AuthenticationExpired("登录已过期")

    def close(self):
        self.closed = True


class MoocStudyExpiryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(drain, 5)
        self.store = SettingsStore(directory.name)
        self.store.save_concurrency(ai=1, study=1)
        self.app = Studia(self.store, oauth=Mock(return_value=None))
        self.app._ai = Mock(return_value=Mock(session=Mock()))
        self.platform = self.app.platforms["mooc"]
        self.platform.rows = [{"id": "info", "courseId": "c1", "courseName": "网络课"}]

    def run_study(self, failure, **client_options):
        self.platform.client = ExpiringStudyClient(failure, **client_options)
        self.store.save_session("mooc", self.platform.client)
        with patch("mooc.main.time.sleep"):
            self.app.start_job({"platform": "mooc", "type": "study", "course": "c1"})
        for _ in range(500):
            if self.app.history:
                return self.app.history[0]
            time.sleep(0.02)
        self.fail("学习任务未结束")

    def test_expired_login_waits_and_expires_the_mooc_account(self):
        with patch.object(self.app, "expire", wraps=self.app.expire) as expire:
            job = self.run_study(AuthenticationExpired("登录已过期"))
        self.assertEqual(job["state"], "waiting")
        self.assertNotEqual(job["summary"], "学习完成")
        expire.assert_called_once_with(self.platform)
        self.assertTrue(self.platform.lapsed)
        self.assertIsNone(self.platform.client)
        self.assertIsNone(self.store.session("mooc"))

    def test_rate_limited_study_ends_in_error_not_done(self):
        with patch.object(self.app, "expire", wraps=self.app.expire) as expire:
            job = self.run_study(RequestRateLimited("请求过于频繁"))
        self.assertEqual(job["state"], "error")
        self.assertNotEqual(job["state"], "done")
        expire.assert_not_called()

    def test_valid_login_after_auth_error_is_an_error_not_waiting(self):
        self.app.issue_report = Mock(return_value=True)
        job = self.run_study(AuthenticationExpired("一次 403"), login_valid=True)
        self.assertEqual(job["state"], "error")
        self.assertIn("暂时拒绝", job["summary"])
        self.assertIsNotNone(self.platform.client)
        self.assertIsNotNone(self.store.session("mooc"))
        self.assertEqual(job["issue_check"]["items"][0]["code"], "job_error")
        self.assertEqual(job["issue_check"]["items"][0]["failure_class"], "protocol")

    def test_findings_survive_a_rate_limited_handler(self):
        self.app.issue_report = Mock(return_value=True)
        client = ExpiringStudyClient(RequestRateLimited("请求过于频繁"), failure_at=2)
        client.nodes = [
            {"id": "unknown", "courseInfoId": "info", "courseId": "c1",
             "parentId": "parent", "fileType": "new_interactive", "name": "互动环节"},
            {"id": "resource", "courseInfoId": "info", "courseId": "c1",
             "parentId": "parent", "fileType": "ppt", "name": "课件"},
        ]
        self.platform.client = client
        self.store.save_session("mooc", client)
        with patch("mooc.main.time.sleep"):
            self.app.start_job({"platform": "mooc", "type": "study", "course": "c1"})
        for _ in range(500):
            if self.app.history:
                break
            time.sleep(0.02)
        self.assertTrue(self.app.history, "学习任务未结束")
        job = self.app.history[0]
        self.assertEqual(job["state"], "error")
        self.assertEqual(job["issue_check"]["counts"]["unknown"], 1)
        self.assertEqual(job["issue_check"]["items"][0]["kind"], "new_interactive")


if __name__ == "__main__":
    unittest.main()
