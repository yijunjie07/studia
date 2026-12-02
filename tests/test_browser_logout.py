"""Explicit logout must clear the browser's shared SSO session (issue #9).

Clearing only the local cache leaves the account's token cookie in the shared
default browser, so the next /sso/auth visit silently restores the old account.
The official /loginOut route clears that cookie and forwards to the login page.
"""
import re
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse


from mooc.oauth_login import OAuthLoginHandler, oauth_login

AUTH = "https://sso.icve.com.cn/sso/auth"
LOGOUT = "https://sso.icve.com.cn/loginOut"
CALLBACK = "http://localhost:45678/login"


def query(url):
    return {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}


class LoginUrlTests(unittest.TestCase):
    """The URLs the production code actually opens in the browser."""

    def open_url(self, **kwargs):
        handler = OAuthLoginHandler(port=45678)
        with patch("mooc.oauth_login.webbrowser.open") as opened:
            handler.open_login_page(**kwargs)
        return opened.call_args[0][0]

    def test_regular_login_keeps_sso_auth_contract(self):
        url = self.open_url()
        self.assertTrue(url.startswith(AUTH + "?"))
        self.assertEqual(query(url), {"mode": "simple", "source": "2", "redirect": CALLBACK})

    def test_forced_logout_uses_official_route_then_returns_to_login(self):
        url = self.open_url(force_logout=True)
        self.assertTrue(url.startswith(LOGOUT + "?"))
        self.assertEqual(query(url), {"source": "2", "redirect": CALLBACK})

    def test_official_route_redirects_straight_to_the_local_callback(self):
        """官方 /loginOut 用 ?|& 正则取首个 redirect/source，未编码的值必须只有一个。"""
        url = self.open_url(force_logout=True)
        stripped = url.split("?", 1)[1]
        match = re.search(r"[?|&]redirect=([^&;]+?)(&|#|;|$)", stripped)
        self.assertIsNotNone(match)
        # 官方路由拼出的下一个地址，取到的 redirect 必须仍是本地回调。
        next_url = "/sso/auth?source=%s&redirect=%s" % (query(url)["source"], match.group(1))
        self.assertEqual(parse_qs(urlparse(next_url).query)["redirect"], [CALLBACK])
        self.assertEqual(next_url.count("redirect="), 1)
        self.assertEqual(next_url.count("source="), 1)

    def test_convenience_entry_forwards_force_logout_to_the_browser(self):
        with patch("mooc.oauth_login.webbrowser.open") as opened, \
             patch.object(OAuthLoginHandler, "wait_for_token", return_value="synthetic"):
            oauth_login(timeout=1, force_logout=True)
        self.assertTrue(opened.call_args[0][0].startswith(LOGOUT + "?"))


if __name__ == "__main__":
    unittest.main()
