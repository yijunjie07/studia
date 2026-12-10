"""What the first sign-in with a real 学习通 account showed (2026-12-10)."""
import unittest
from unittest.mock import patch

from cx.api import DESKTOP_UA, PASSPORT, UA, CxApi
from cx.decode import decode_cards, decode_course_list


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


class RealCourseListTest(unittest.TestCase):
    def test_course_rows_carry_the_course_person_id(self):
        # The shape a real account with courses got back (ids changed, text trimmed).
        page = (
            '<div class="course-list" id="courseList"><div id="stuNormalCourseListDiv">'
            '<div class="course clearfix learnCourse stu_200" info="200_300" id="c_100">'
            '<div class="course-cover"><input type="hidden" class="clazzId" name="clazzId" value="200"/>'
            '<input type="hidden" class="courseId" name="courseId" value="100"/>'
            '<input type="hidden" class="curPersonId" value="300"/>'
            '<a href="https://mooc1.chaoxing.com/visit/stucoursemiddle?courseid=100&clazzid=200&cpi=300&ismooc2=1&v=2"><img/></a></div>'
            '<div class="course-info"><h3 class="inlineBlock"><a class="color1" '
            'href="https://mooc1.chaoxing.com/visit/stucoursemiddle?courseid=100&clazzid=200&cpi=300&ismooc2=1&v=2">'
            '<span class="course-name overHidden2" title="大学中庸精读">大学中庸精读</span></a></h3>'
            '<p class="line2 color3" title="刘老师">刘老师</p><p>开课时间：2026-07-28～2027-01-31</p></div></div>'
            '</div></div>')
        (row,) = decode_course_list(page)
        self.assertEqual((row["courseId"], row["clazzId"], row["cpi"]), ("100", "200", "300"))
        self.assertEqual((row["courseName"], row["teacher"]), ("大学中庸精读", "刘老师"))


class CardPagesTest(unittest.TestCase):
    def test_a_page_past_the_last_reads_as_empty(self):
        # Real page 2 of a one-page chapter: the template placeholder is left unrendered.
        page = '<script>var mArg = ""; try{ mArg = $mArg; }catch(e){ } uParse(".ans-cc",null,mArg);</script>'
        self.assertEqual(decode_cards(page), ({}, []))


class DoneMarkTest(unittest.TestCase):
    def test_a_done_task_point_loses_its_job_mark(self):
        from cx.rules import card_passed, card_state
        pending = {"type": "document", "jobid": "177", "job": True, "property": {}}
        done = {"type": "document", "jobid": "177", "property": {}}  # real card right after 添加考核点成功
        attachment = {"type": "document", "property": {}}  # no jobid: not a task point
        self.assertEqual((card_passed(pending), card_passed(done), card_passed(attachment)), (False, True, False))
        self.assertEqual((card_state(pending), card_state(done)), ("queued", "done"))
        self.assertTrue(card_passed({"type": "video", "jobid": "1", "job": True, "isPassed": True}))


class MediaRequestsComeFromThePlayerTest(unittest.TestCase):
    def test_status_and_progress_carry_the_player_page_as_referer(self):
        # Without it /ananas/status answers 403 and the study job stops on its first video.
        import requests
        from cx.api import PLAYER_REFERERS

        calls = []

        class Session:
            cookies = requests.cookies.RequestsCookieJar()
            headers = {}

            def request(self, method, url, **kwargs):
                calls.append((url, (kwargs.get("headers") or {}).get("Referer")))
                if "/ananas/status/" in url:
                    return FakeResponse(payload={"status": "success", "dtoken": "d", "duration": 10},
                                        text='{"status":"success"}', url=url)
                return FakeResponse(payload={"isPassed": False}, text='{"isPassed":false}', url=url)

            def close(self):
                pass

        client = CxApi(session=Session())
        client.user_id = "1"
        client.video_status("obj", fid="9", dtype="Audio")
        client.video_progress({"clazzId": "2", "courseId": "3", "cpi": "4"},
                              {"jobid": "j", "objectId": "obj", "duration": 10, "otherInfo": "x"}, "d", 0)
        self.assertEqual([referer for _, referer in calls], [PLAYER_REFERERS["Audio"], PLAYER_REFERERS["Video"]])


class OneCourseAtATimeTest(unittest.TestCase):
    def test_a_second_chaoxing_course_waits_for_the_first(self):
        from web.server import HttpError, Studia
        app = Studia.__new__(Studia)
        app.jobs = {"a": {"kind": "study", "platform": "cx", "course": "1:1", "course_name": "大学中庸精读",
                          "title": "自动学习"}}
        with self.assertRaises(HttpError) as caught:
            app._check_conflicts("cx", "2:2", "study")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("大学中庸精读", str(caught.exception))
        app._check_conflicts("cx", "2:2", "answer")  # answering another course is not a study write


if __name__ == "__main__":
    unittest.main()
