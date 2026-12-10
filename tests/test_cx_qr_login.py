import json
import unittest

import requests

from core.auth import AuthenticationExpired, PlatformUnavailable
from cx.api import CxApi


class Response:
    def __init__(self, status=200, body="", payload=None, content=b"qr-image"):
        self.status_code = status
        self.text = body
        self._payload = payload
        self.content = content
        self.headers = {}
        self.url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def close(self):
        pass


class Session:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if url.endswith("/getauthstatus/v2"):
            self.cookies.set("_uid", "42", domain=".chaoxing.com")
        return reply

    def close(self):
        pass


class QrLoginTest(unittest.TestCase):
    def test_qr_start_uses_one_session_and_returns_image(self):
        session = Session([
            Response(body='<input id="uuid" value="page-id">'),
            Response(payload={"uuid": "new-id", "enc": "enc-1"}),
            Response(content=b"\x89PNGpicture"),
        ])
        client = CxApi(session=session)
        token, image = client.login_qr()
        self.assertEqual((token, image), ("new-id", b"\x89PNGpicture"))
        self.assertEqual([call[1].rsplit("/", 1)[-1].split("?")[0] for call in session.calls],
                         ["login", "refreshQRCode", "createqr"])
        self.assertEqual(session.calls[2][2]["params"]["type"], "3")

    def test_login_page_fields_are_fallback(self):
        session = Session([
            Response(body='<input id="uuid" value="page-id"><input id="enc" value="page-enc">'
                          '<input id="doubleFactorLogin" value="1"><input id="forbidotherlogin" value="1">'),
            requests.ConnectionError("offline"),
            Response(content=b"image"), Response(payload={"status": False, "type": "3"}),
        ])
        client = CxApi(session=session)
        self.assertEqual(client.login_qr(), ("page-id", b"image"))
        client.login_qr_status("page-id")
        self.assertEqual(session.calls[-1][2]["data"],
                         {"uuid": "page-id", "enc": "page-enc", "doubleFactorLogin": "1", "forbidotherlogin": "1"})

    def test_platform_statuses_are_translated(self):
        cases = [
            ({"status": True}, 1),
            ({"status": False, "type": "3"}, -1),
            ({"status": False, "type": "4"}, 0),
            ({"status": False, "type": "2"}, 2),
            ({"status": False, "type": "6"}, 3),
            ({"status": False, "type": "7"}, 2),
            ({"status": False, "type": "99"}, -1),
            ({"status": False, "type": "3", "mes": "二维码已过期"}, 2),
            ({"status": False, "type": "3", "mes": "用户取消"}, 3),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                session = Session([Response(payload=payload)])
                client = CxApi(session=session)
                client._qr = {"uuid": "id", "enc": "enc", "doubleFactorLogin": "0", "forbidotherlogin": "0"}
                self.assertEqual(client.login_qr_status("id")["status"], expected)

    def test_poll_network_error_is_not_logout(self):
        client = CxApi(session=Session([requests.Timeout("late")]))
        client._qr = {"uuid": "id", "enc": "enc", "doubleFactorLogin": "0", "forbidotherlogin": "0"}
        with self.assertRaises(PlatformUnavailable):
            client.login_qr_status("id")

    def test_finish_checks_uid_and_courses_before_serializing(self):
        session = Session([Response(body='<div class="course"><input class="courseId" value="1">'
                                         '<input class="clazzId" value="2">'
                                         '<a class="course-name" href="?cpi=3&x=1">课</a></div>')])
        session.cookies.set("_uid", "42", domain=".chaoxing.com")
        client = CxApi(session=session)
        client._qr_result = {"status": True}
        client.finish_qr_login("")
        self.assertEqual(json.loads(client.access_token)[0]["name"], "_uid")
        self.assertTrue(session.calls[-1][1].endswith("courselistdata"))

    def test_finish_rejects_missing_uid_and_two_factor(self):
        client = CxApi(session=Session([]))
        client._qr_result = {"status": True}
        with self.assertRaises(AuthenticationExpired):
            client.finish_qr_login("")

        session = Session([])
        session.cookies.set("UID", "42")
        client = CxApi(session=session)
        client._qr_result = {"status": True, "containTwoFactorLogin": True}
        with self.assertRaisesRegex(RuntimeError, "双因素"):
            client.finish_qr_login("")

    def test_new_qr_replaces_old_token(self):
        client = CxApi(session=Session([
            Response(body='<input id="uuid" value="old-page">'), Response(payload={"uuid": "old", "enc": "e1"}), Response(content=b"old"),
            Response(body='<input id="uuid" value="new-page">'), Response(payload={"uuid": "new", "enc": "e2"}), Response(content=b"new"),
        ]))
        self.assertEqual(client.login_qr()[0], "old")
        self.assertEqual(client.login_qr(), ("new", b"new"))


if __name__ == "__main__":
    unittest.main()
