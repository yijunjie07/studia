"""Final pre-launch fixes: login redirect, risk answers on reads, replay preparation, catalog reuse."""
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from core.auth import AuthenticationExpired
from core.settings import SettingsStore
from cx.api import CxApi, CxCaptchaRequired
from cx.main import CxHandler
from web.server import HttpError, Studia

from test_cx_study import COURSE, Response, Session


class PassportRedirectTest(unittest.TestCase):
    """A 302 to the login page is an expired login, not an unknown success or a 500."""

    def test_chapters_redirect_is_authentication_expired(self):
        redirect = Response(text="", status=302)
        redirect.headers = {"Location": "https://passport2.chaoxing.com/fanyalogin"}
        with self.assertRaises(AuthenticationExpired):
            CxApi(session=Session(redirect)).chapters(COURSE)

    def test_signed_in_keeps_three_states(self):
        self.assertTrue(CxApi(session=Session(Response(text="暂无课程"))).signed_in())
        self.assertIsNone(CxApi(session=Session(AuthenticationExpired("稍后再试"))).signed_in())
        redirect = Response(text="", status=302)
        redirect.headers = {"Location": "https://passport2.chaoxing.com/fanyalogin"}
        self.assertFalse(CxApi(session=Session(redirect)).signed_in())

        class NoSession:
            headers = {}
            cookies = __import__("requests").cookies.RequestsCookieJar()

            def request(self, *args, **kwargs):
                raise AssertionError("不应请求")

            def close(self):
                pass

        self.assertFalse(CxApi(session=NoSession()).signed_in())

    def test_read_captcha_becomes_409_with_a_chinese_message(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["cx"]

        class Guard:
            def my_course_list(self):
                raise CxCaptchaRequired("请完成验证码")

            def chapters(self, course):
                raise CxCaptchaRequired("请完成验证码")

            def close(self):
                pass

        platform.client = Guard()
        with self.assertRaises(HttpError) as caught:
            app.courses.list("cx")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("验证码", str(caught.exception))
        for call in (lambda: app.courses.units("cx", "101:202"),
                     lambda: app.courses.tasks("cx", "101:202")):
            with self.subTest(call=call):
                with self.assertRaises(HttpError) as caught:
                    call()
                self.assertEqual(caught.exception.status, 409)


class CatalogReuseTest(unittest.TestCase):
    """One job reads the course catalog once; studying and answering share the read."""

    class CountingClient:
        session = None

        def __init__(self):
            self.chapters_reads = 0
            self.cards_reads = 0
            self.session = Session(Response(text="暂无记录"))

        def my_course_list(self):
            return [{"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"}]

        def chapters(self, course):
            self.chapters_reads += 1
            return [{"name": "第一章", "chapters": [{"id": "8001", "name": "节", "available": True}]}]

        def cards_for(self, course, chapter):
            self.cards_reads += 1
            return ({"knowledgeid": "8001", "jtoken": "j", "ktoken": "kt"}, [
                {"type": "video", "jobid": "v1", "objectId": "o", "job": True,
                 "duration": 60, "property": {"name": "视频"}},
                {"type": "workid", "jobid": "work-9", "enc": "enc", "property": {"name": "章节测验"}}])

        def close(self):
            pass

    def setUp(self):
        self.client = self.CountingClient()

    def test_handler_reads_the_catalog_once_per_instance(self):
        handler = CxHandler(self.client, on_progress=lambda *args: None, cancel_event=threading.Event())
        handler.resources(COURSE)
        units = handler.course_units({"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"})
        self.assertEqual(units[0]["units"][0]["id"], "v1")
        self.assertEqual(self.client.chapters_reads, 1)
        self.assertEqual(self.client.cards_reads, 1)

    def test_shared_cache_serves_both_study_and_answer(self):
        shared = {}
        study = CxHandler(self.client, on_progress=lambda *args: None, cancel_event=threading.Event(),
                          catalog_cache=shared)
        study.resources(COURSE)
        from cx.exam_api import CxExamAPI
        api = CxExamAPI(self.client, catalog_cache=shared)
        items = api.catalog({"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"})
        self.assertEqual(items[0]["id"], "work-9")
        self.assertEqual(self.client.chapters_reads, 1)
        self.assertEqual(self.client.cards_reads, 1)

    def test_exam_api_still_works_without_a_shared_cache(self):
        from cx.exam_api import CxExamAPI
        items = CxExamAPI(self.client).catalog({"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"})
        self.assertEqual(items[0]["id"], "work-9")
        self.assertEqual(self.client.chapters_reads, 1)

    def test_web_reads_share_one_cached_catalog(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["cx"]
        platform.client = self.client
        platform.cache.clear()
        with patch("cx.api.READ_PAUSES", ()), patch("core.api_client.READ_PAUSES", ()):
            app.courses.units("cx", "101:202")
            app.courses.tasks("cx", "101:202")
        self.assertEqual(self.client.chapters_reads, 1)
        self.assertEqual(self.client.cards_reads, 1)

    def test_forget_clears_the_shared_catalog(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["cx"]
        platform.client = self.client
        platform.cache.clear()
        app.courses.units("cx", "101:202")
        app.courses.forget(platform, "101:202")
        app.courses.units("cx", "101:202")
        self.assertEqual(self.client.chapters_reads, 2)


class ReplayPreparationTest(unittest.TestCase):
    """A cx.work replay prepares questions through the real answering path, not cx.questions.prepare_question."""

    def test_cx_work_replay_uses_the_runner_shape(self):
        from web.replay import replay
        raw = {"id": "q1", "typeId": 0, "title": "题干", "raw_html": "",
               "options": [{"label": "A", "text": "甲", "value": "0"},
                           {"label": "B", "text": "乙", "value": "1"}]}
        prepared = replay({"parser": "cx.work", "question": raw})
        self.assertEqual(prepared[0]["type_id"], 1)
        self.assertEqual([o["value"] for o in prepared[0]["options"]], ["0", "1"])

    def test_chapter_work_is_never_a_study_finding_or_a_replay_failure(self):
        from web.replay import replay_unit
        client = CatalogReuseTest.CountingClient()
        handler = CxHandler(client, on_progress=lambda *args: None, cancel_event=threading.Event())
        units = handler.course_units({"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"})
        self.assertEqual(units[0]["units"][0]["id"], "v1")
        self.assertEqual([f["code"] for f in handler.findings], [])
        self.assertTrue(replay_unit({"parser": "cx.unit", "data": {
            "type": "workid", "jobid": "w1", "property": {"name": "章节测验"}}})[0])

    def test_kept_chapter_work_replays_as_an_answer_paper(self):
        from web import sandbox
        exams = sandbox.CxExams([{"kind": "章节测验", "name": "章节测验", "questions": [{
            "id": "q1", "typeId": 0, "title": "题干", "raw_html": "",
            "options": [{"label": "A", "text": "甲", "value": "0"},
                        {"label": "B", "text": "乙", "value": "1"}]}]}], "课")
        paper = exams.paper("replay-1")
        self.assertEqual(paper["taskExamRecord"]["status"], "0")
        from mooc.parallel import prepared_items
        items = prepared_items(paper["questions"])
        self.assertEqual([e for _, _, e in items], [None])


if __name__ == "__main__":
    unittest.main()
