import tempfile
import unittest
from unittest.mock import Mock

from core.auth import AuthenticationExpired, PlatformUnavailable
from core.settings import SettingsStore
from cx.decode import course_id
from web.platforms import _course_id
from web.server import HttpError, Studia


class CxM0ServerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))

    def test_unknown_signed_in_state_keeps_the_saved_login(self):
        platform = self.app.platforms["cx"]
        platform.client = Mock(access_token="cookies")
        platform.client.signed_in.return_value = None
        self.app.store.save_session("cx", platform.client)
        error = self.app.expire(platform)
        self.assertEqual(error.status, 503)
        self.assertIsNotNone(platform.client)
        self.assertIsNotNone(self.app.store.session("cx"))

    def test_read_only_platform_refuses_study_before_queueing(self):
        with self.assertRaises(HttpError) as raised:
            self.app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        self.assertEqual(raised.exception.status, 400)
        self.assertIn("学习通暂不支持自动学习", str(raised.exception))
        self.assertEqual(self.app.jobs, {})
        self.assertEqual(self.app.history, [])

    def test_course_id_has_one_algorithm_even_without_clazz_id(self):
        for row in ({"courseId": "101"}, {"courseId": "101", "clazzId": "202"}):
            with self.subTest(row=row):
                self.assertEqual(_course_id("cx", row), course_id(row))


class QrRefreshFailureTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))

    def check_refresh_failure(self, pid):
        platform = self.app.platforms[pid]
        client = Mock()
        client.login_qr_status.return_value = {"status": 2}
        client.login_qr.side_effect = PlatformUnavailable("网络中断")
        platform.qr["qr-1"] = {"client": client, "qr": "old", "refreshes": 0}
        result = self.app.login.status(pid, "qr-1")
        self.assertEqual(result, {"status": "waiting", "message": "二维码刷新失败，稍后自动重试"})
        self.assertIn("qr-1", platform.qr)
        self.assertEqual(platform.qr["qr-1"]["qr"], "old")
        self.assertEqual(platform.qr["qr-1"]["refreshes"], 1)

    def test_cx_refresh_failure_waits_and_keeps_login_record(self):
        self.check_refresh_failure("cx")

    def test_zhs_refresh_failure_waits_and_keeps_login_record(self):
        self.check_refresh_failure("zhs")


if __name__ == "__main__":
    unittest.main()
