"""职教云联动登录：只给没有可用登录的另一个平台补登录，主平台不等联动。"""
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from core.settings import SettingsStore
from web.login import Login
from web.platforms import PLATFORMS
from web.server import Studia


def client_of(token):
    client = Mock(access_token=token)
    client.my_course_list.return_value = {"rows": []}
    return client


class LinkedLoginTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SettingsStore(directory.name)
        self.app = Studia(self.store, oauth_url=lambda pid, here=False: "https://sso.example/")
        self.mooc, self.zyk = self.app.platforms["mooc"], self.app.platforms["zyk"]
        self.mooc_client, self.zyk_client = client_of("mooc-tok"), client_of("zyk-tok")
        self.apis = patch.dict(PLATFORMS["mooc"], {"api": lambda **kw: self.mooc_client}), \
            patch.dict(PLATFORMS["zyk"], {"api": lambda **kw: self.zyk_client})
        for patcher in self.apis:
            patcher.start()
            self.addCleanup(patcher.stop)

    def sign_in(self, pid):
        self.app.login.start(pid)
        self.app.login.finish_browser(pid, "shared-sso-token")

    def test_a_signed_in_platform_is_not_dropped_when_the_other_one_signs_in(self):
        signed_in = client_of("mooc-old")
        self.mooc.client, self.mooc.rows = signed_in, [{"courseName": "网络课"}]
        self.mooc.cache = {("units", "c1"): (0, [{"units": []}])}
        self.store.save_session("mooc", signed_in)
        self.sign_in("zyk")
        self.assertIs(self.mooc.client, signed_in)
        signed_in.close.assert_not_called()
        self.assertEqual(self.mooc.rows, [{"courseName": "网络课"}])
        self.assertEqual(self.mooc.cache, {("units", "c1"): (0, [{"units": []}])})
        self.assertEqual(self.store.session("mooc")["access_token"], "mooc-old")
        self.assertIs(self.zyk.client, self.zyk_client)
        self.assertTrue(self.app.logged_in(self.zyk))

    def test_a_saved_session_counts_as_a_usable_login(self):
        # 重启后还没建客户端：平台上的登录还在，联动会把它换掉。
        self.store.save_session("mooc", client_of("mooc-saved"))
        self.sign_in("zyk")
        self.assertEqual(self.store.session("mooc")["access_token"], "mooc-saved")
        self.assertIsNone(self.mooc.client)

    def test_a_platform_that_never_signed_in_is_linked(self):
        self.sign_in("zyk")
        self.assertIs(self.mooc.client, self.mooc_client)
        self.assertTrue(self.app.logged_in(self.mooc))

    def test_an_expired_platform_is_linked(self):
        self.mooc.lapsed = True  # the platform confirmed the login gone: nothing left to keep
        self.sign_in("zyk")
        self.assertIs(self.mooc.client, self.mooc_client)
        self.assertFalse(self.mooc.lapsed)
        self.assertTrue(self.app.logged_in(self.mooc))

    def test_the_main_platform_is_done_before_the_other_one_is_linked(self):
        linking, release = threading.Event(), threading.Event()
        connect = self.app.login._connect_browser

        def slow(platform, token):
            if platform.id == "mooc":
                linking.set()
                release.wait(10)
            return connect(platform, token)
        self.app.login._connect_browser = slow
        tab = queue.Queue()
        self.app.subscribers.add(tab)
        self.app.login.start("zyk")
        worker = threading.Thread(target=self.app.login.finish_browser, args=("zyk", "shared-sso-token"), daemon=True)
        worker.start()
        try:
            self.assertTrue(linking.wait(10))
            self.assertEqual(self.zyk.login["status"], "done")
            self.assertEqual(tab.get_nowait(), {"type": "account"})
            self.assertIsNone(self.mooc.client)
        finally:
            release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIs(self.mooc.client, self.mooc_client)
        self.assertEqual(tab.get_nowait(), {"type": "account"})

    def test_a_failing_link_does_not_fail_the_main_login(self):
        self.app.login.start("zyk")
        with patch.dict(PLATFORMS["mooc"], {"api": Mock(side_effect=RuntimeError("连不上"))}):
            self.app.login.finish_browser("zyk", "shared-sso-token")
        self.assertEqual(self.zyk.login["status"], "done")
        self.assertIs(self.zyk.client, self.zyk_client)
        self.assertIsNone(self.mooc.client)

    def test_a_failing_duplicate_callback_does_not_undo_a_finished_sign_in(self):
        # The first callback is done and still linking the other platform when a second one arrives and fails.
        self.app.login.start("mooc")
        self.app.login.finish_browser("mooc", "shared-sso-token")
        with patch.dict(PLATFORMS["mooc"], {"api": Mock(side_effect=RuntimeError("授权码已用过"))}):
            self.app.login.finish_browser("mooc", "shared-sso-token")
        self.assertEqual(self.mooc.login["status"], "done")
        self.assertIs(self.mooc.client, self.mooc_client)

    def test_a_new_sign_in_that_fails_still_says_so(self):
        self.app.login.start("mooc")
        with patch.dict(PLATFORMS["mooc"], {"api": Mock(side_effect=RuntimeError("连不上"))}):
            self.app.login.finish_browser("mooc", "shared-sso-token")
        self.assertEqual(self.mooc.login["status"], "failed")


if __name__ == "__main__":
    unittest.main()
