import unittest
import tempfile
from unittest.mock import patch

import requests

from core.auth import AuthenticationExpired
from core.settings import SettingsStore
from cx.api import CxApi
from cx.main import CxHandler
from web.platforms import PLATFORMS
from web.server import Studia


COURSE = '<div class="course"><input class="courseId" value="1"><input class="clazzId" value="2">' \
         '<a class="course-name" href="?cpi=3&x=1">课程 login 指南</a></div>'


class Response:
    status_code = 200
    content = b""
    headers = {}

    def __init__(self, text=COURSE, url="https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"):
        self.text = text
        self.url = url

    def close(self):
        pass


class Session:
    def __init__(self, reply):
        self.reply = reply
        self.headers = {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.calls = 0

    def request(self, *args, **kwargs):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def close(self):
        pass


class SessionTest(unittest.TestCase):
    def test_cookie_round_trip_and_uid_fallback(self):
        session = Session(Response())
        session.cookies.set("_uid", "123", domain=".chaoxing.com", path="/")
        token = CxApi(session=session).access_token
        restored = CxApi(access_token=token, session=Session(Response()))
        self.assertEqual(restored.user_id, "123")

        session = Session(Response())
        session.cookies.set("UID", "456")
        self.assertEqual(CxApi(session=session).user_id, "456")

    def test_bad_saved_cookie_and_missing_uid_are_expired(self):
        with self.assertRaises(AuthenticationExpired):
            CxApi(access_token="not-json")
        with self.assertRaises(AuthenticationExpired):
            CxApi(access_token='[{"name":"other","value":"x"}]')

    def test_signed_in_three_states(self):
        client = CxApi(session=Session(Response()))
        self.assertFalse(client.signed_in())
        self.assertEqual(client.session.calls, 0)

        session = Session(Response())
        session.cookies.set("_uid", "123")
        self.assertTrue(CxApi(session=session).signed_in())

        session = Session(requests.ConnectionError("offline"))
        session.cookies.set("_uid", "123")
        self.assertIsNone(CxApi(session=session).signed_in())

    def test_login_word_and_single_403_do_not_expire_session(self):
        session = Session(Response())
        session.cookies.set("_uid", "123")
        self.assertTrue(CxApi(session=session).signed_in())

        denied = Response()
        denied.status_code = 403
        session = Session(denied)
        session.cookies.set("_uid", "123")
        self.assertIsNone(CxApi(session=session).signed_in())

    def test_explicit_login_redirect_is_expired(self):
        response = Response(text='<form id="login" action="/fanyalogin"></form>',
                            url="https://passport2.chaoxing.com/login")
        session = Session(response)
        session.cookies.set("_uid", "123")
        self.assertFalse(CxApi(session=session).signed_in())


class EndToEndFakeCxTest(unittest.TestCase):
    def test_scan_login_courses_units_and_state(self):
        class Client:
            def __init__(self):
                self.access_token = "cookies"

            def login_qr(self):
                return "ticket", b"\x89PNG"

            def login_qr_status(self, token):
                return {"status": 1}

            def finish_qr_login(self, once):
                pass

            def my_course_list(self):
                return [{"courseName": "软件基础", "courseId": "101", "clazzId": "202", "studySpeed": None}]

            def chapters(self, course):
                return [{"name": "第一章", "chapters": [{"id": "8001", "available": True}]}]

            def cards_for(self, course, chapter):
                return {}, [{"type": "video", "jobid": "v1", "job": True,
                             "property": {"name": "视频任务"}, "isPassed": False}]

            def shared_exam_sso(self):
                pass

            def close(self):
                pass

        client = Client()
        app = Studia(SettingsStore(tempfile.mkdtemp()), oauth=None)
        with patch.dict(PLATFORMS["cx"], {"api": lambda: client}), patch("web.login.threading.Thread"):
            started = app.login.start("cx")
            self.assertTrue(started["qr"].startswith("data:image/png;base64,"))
            self.assertEqual(app.login.status("cx", started["id"])["status"], "done")
        listed = app.courses.list("cx")
        self.assertEqual(listed["courses"][0]["id"], "101:202")
        self.assertTrue(listed["courses"][0]["features"]["answer"])  # M2 chapter work only
        units = app.courses.units("cx", "101:202")
        self.assertEqual(units["chapters"][0]["units"][0],
                         {"id": "v1", "name": "视频任务", "kind": "video", "state": "queued"})
        state = app.state()
        cx = next(p for p in state["platforms"] if p["id"] == "cx")
        self.assertEqual((cx["name"], cx["login"], cx["logged_in"]), ("学习通", "qr", True))


if __name__ == "__main__":
    unittest.main()
