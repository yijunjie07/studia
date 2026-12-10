"""What the first sign-in with a real 学习通 account showed (2026-12-10)."""
import unittest
from unittest.mock import patch

from cx.api import DESKTOP_UA, PASSPORT, UA, CxApi
from cx.decode import decode_course_list


class FakeResponse:
    def __init__(self, status=200, text="", content=b"", payload=None, headers=None, url=""):
        self.status_code, self.text, self.content = status, text, content
        self._payload, self.headers, self.url = payload, headers or {}, url

    def json(self):
        return self._payload

    def close(self):
        pass


LOGIN_PAGE = '<html><input type="hidden" id="uuid" value="u-1"/><input type="hidden" id="enc" value="e-1"/></html>'


class QrNeedsTheDesktopPageTest(unittest.TestCase):
    def test_qr_sign_in_asks_passport2_as_a_desktop_browser(self):
        # With the phone UA passport2 answers /login with a redirect to /mlogin, which has no QR code.
        seen = []

        def request(session, method, url, **kwargs):
            agent = (kwargs.get("headers") or {}).get("User-Agent") or session.headers.get("User-Agent")
            seen.append((url, agent))
            if url.endswith("/login"):
                if agent != DESKTOP_UA:
                    return FakeResponse(302, headers={"Location": PASSPORT + "/mlogin?null"})
                return FakeResponse(text=LOGIN_PAGE, url=url)
            if url.endswith("/refreshQRCode"):
                return FakeResponse(payload={"uuid": "u-2", "enc": "e-2"})
            if url.endswith("/createqr"):
                return FakeResponse(content=b"\x89PNG....")
            return FakeResponse(payload={"status": False, "type": "3", "mes": "未登录"})

        with patch("requests.Session.request", new=request):
            client = CxApi()
            token, image = client.login_qr()
            client.login_qr_status(token)
        self.assertEqual((token, image[:4]), ("u-2", b"\x89PNG"))
        self.assertTrue(all(agent == DESKTOP_UA for url, agent in seen if url.startswith(PASSPORT)), seen)
        self.assertNotEqual(UA, DESKTOP_UA)  # the rest of 学习通 keeps the phone UA


class EmptyCourseListTest(unittest.TestCase):
    def test_the_real_no_courses_page_reads_as_empty(self):
        # The shape a real account without courses got back from visit/courselistdata (text trimmed).
        page = ('<div class="path-box clear"><div class="breadcrumb fl"><span class="active">全部课程</span></div></div>'
                '<div class="course-list"><div class="null-data"><p>暂无课程</p></div></div>'
                '<script>function checkSuperClassStatus(courseId, classId) {}</script>')
        self.assertEqual(decode_course_list(page), [])


if __name__ == "__main__":
    unittest.main()
