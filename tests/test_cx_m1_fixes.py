"""M1 review fixes: cancellation, risk responses, unclear writes and protocol parameters."""
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from core.settings import SettingsStore
from cx.api import CxApi, CxCaptchaRequired
from cx.main import CxHandler
from cx.rules import handle_book, handle_document, handle_read, handle_video, _video_rt
from web.server import Studia, drain

from test_cx_study import COURSE, JOB, Response, Session


class RiskApiTest(unittest.TestCase):
    """The platform's verification replies (§6): stop the whole job, never move on."""

    def _client(self, reply):
        return CxApi(session=Session(reply))

    def test_video_report_recognises_verification_in_every_shape(self):
        # JSON with the video report's own field, no `status` key at all.
        with self.assertRaises(CxCaptchaRequired):
            self._client(Response({"isPassed": False, "msg": "操作异常，请稍后再试"})).video_progress(
                COURSE, JOB, "token", 0)
        # HTML verification page instead of JSON.
        with self.assertRaises(CxCaptchaRequired):
            self._client(Response(text="<html>请输入验证码</html>")).video_progress(
                COURSE, JOB, "token", 0)
        # Redirect to the verification page.
        redirect = Response(text="", status=302)
        redirect.headers = {"Location": "https://mooc1.chaoxing.com/verify?ticket=1"}
        with self.assertRaises(CxCaptchaRequired):
            self._client(redirect).video_progress(COURSE, JOB, "token", 0)
        # Face check marker inside a JSON body.
        with self.assertRaises(CxCaptchaRequired):
            self._client(Response({"isPassed": False, "msg": "chapterVideoFaceMaskDiv"})).video_progress(
                COURSE, JOB, "token", 0)
        # A plain operation anomaly is also the platform asking for a person.
        with self.assertRaises(CxCaptchaRequired):
            self._client(Response({"isPassed": False, "msg": "系统检测到操作异常"})).video_progress(
                COURSE, JOB, "token", 0)

    def test_media_status_also_stops_on_verification(self):
        with self.assertRaises(CxCaptchaRequired):
            self._client(Response({"status": False, "msg": "请完成验证码"})).video_status("object-1")

    def test_verification_on_first_unit_keeps_the_next_unit_untouched(self):
        # Real flow: two queued video units; the first report hits the risk guard.
        session = Session(Response({"isPassed": False, "msg": "操作异常"}))
        client = CxApi(session=session)
        handler = CxHandler(client, on_progress=lambda *args: None)
        job = {"id": "unit-1", "name": "视频一", "kind": "video", "state": "queued",
               "card": dict(JOB), "defaults": {}, "chapter_id": "8001",
               "course": COURSE, "dtype": "Video"}
        job2 = dict(job, id="unit-2", name="视频二", card=dict(JOB, jobid="job-2"))
        with self.assertRaises(CxCaptchaRequired):
            handler.handle_resource(job)
        self.assertEqual(len(session.calls), 1)  # no second report behind the guard


class CancelTest(unittest.TestCase):
    """Stopping, pausing or stepping aside is not a failure and files no finding."""

    class CancellingWait(threading.Event):
        """A video wait that ends as if the user had just pressed stop."""
        def wait(self, timeout=None):
            self.set()
            return True

    def test_cancelled_video_is_not_a_course_failure(self):
        """Direct handler run: a stop must not raise the course-failure error."""
        client = Mock()
        client.video_status.return_value = {"status": "success", "dtoken": "d", "duration": 125}
        client.video_progress.return_value = {"isPassed": False}
        cancel = self.CancellingWait()
        handler = CxHandler(client, cancel_event=cancel, on_progress=lambda *args: None)
        node = {"id": "unit-1", "name": "视频", "kind": "video", "state": "queued",
                "card": dict(JOB), "defaults": {}, "chapter_id": "8001",
                "course": COURSE, "dtype": "Video"}
        handler.resources = lambda course: iter([(node,)])
        handler._run_course(COURSE)
        self.assertFalse(handler._course_failed)
        self.assertEqual(client.video_progress.call_count, 1)
        self.assertEqual([item["code"] for item in handler.findings], [])


class UnclearWriteTest(unittest.TestCase):
    """A lost document/read/book answer is rechecked once, not judged failed (§6.3)."""

    def test_document_read_book_recheck_when_the_write_answer_is_lost(self):
        for handler in (handle_document, handle_read, handle_book):
            with self.subTest(handler=handler.__name__):
                client = Mock()
                client.complete_document = client.complete_read = client.complete_book = Mock(
                    side_effect=RuntimeError("响应超时"))
                client.unit_passed.return_value = True
                self.assertTrue(handler(client, COURSE, JOB, "8001", "jtoken"))
                client.unit_passed.assert_called_once()

    def test_recheck_that_fails_stays_unverified_and_never_rewrites(self):
        client = Mock()
        client.complete_document = Mock(side_effect=RuntimeError("响应超时"))
        client.unit_passed.side_effect = RuntimeError("读取失败")
        self.assertFalse(handle_document(client, COURSE, JOB, "8001", "jtoken"))
        client.complete_document.assert_called_once()

    def test_missing_business_status_is_not_accepted_even_if_recheck_says_passed(self):
        client = Mock()
        client.complete_document.return_value = {}
        client.unit_passed.return_value = True
        self.assertFalse(handle_document(client, COURSE, JOB, "8001", "jtoken"))
        client.unit_passed.assert_not_called()


class ParameterTest(unittest.TestCase):
    """The write parameters come from the real course/user values (§1.3, §4.2, §4.5)."""

    def test_complete_requests_take_courseid_from_the_course_row(self):
        session = Session(Response({"status": True}))
        client = CxApi(session=session)
        client.complete_document(COURSE, JOB, "8001", "jtoken")
        params = session.calls[0][2]["params"]
        self.assertEqual(params["courseid"], "101")
        self.assertEqual(params["clazzid"], "202")

    def test_video_status_uses_the_cookie_fid(self):
        session = Session(Response({"status": "success", "dtoken": "d", "duration": 125}))
        session.cookies.set("fid", "2048")
        client = CxApi(session=session)
        client.video_status("object-1")
        self.assertEqual(session.calls[0][2]["params"]["k"], "2048")

    def test_otherinfo_is_cut_before_the_first_ampersand(self):
        session = Session(Response({"isPassed": True}))
        client = CxApi(session=session)
        job = dict(JOB, otherInfo="nodeId_8001-3837-142d&courseId=10969644&rt=1")
        client.video_progress(COURSE, job, "token", 0)
        self.assertEqual(session.calls[0][2]["params"]["otherInfo"], "nodeId_8001-3837-142d")

    def test_rt_only_allows_documented_speeds(self):
        # The card's own speed is passed through only when the platform documents it.
        self.assertEqual(_video_rt(dict(JOB, property={"rt": "0.9"})), "0.9")
        self.assertEqual(_video_rt(dict(JOB, property={"rt": "1"})), "1")
        # 1.5x or 2x would claim a speed the study never used; fall back like the doc says.
        self.assertEqual(_video_rt(dict(JOB, property={"rt": "2"}, otherInfo="-rt_1")), "1")
        self.assertEqual(_video_rt(dict(JOB, property={"rt": "1.5"})), "0.9")
        self.assertEqual(_video_rt(dict(JOB, property={})), "0.9")


class StopEndToEndTest(unittest.TestCase):
    """Stopping the real job thread ends it as `stopped`, not as a failed job with a finding."""

    def test_user_stop_ends_stopped_without_job_error(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(drain, 5)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        app.courses.forget = Mock()
        app.preferences.autostart = True

        class SlowClient:
            def __init__(self):
                self.access_token = "cookies"
                self.reports = 0
                self.first_report = threading.Event()

            def my_course_list(self):
                return [{"courseId": "101", "clazzId": "202", "cpi": "303",
                         "courseName": "停课", "teacher": "老师"}]

            def chapters(self, course):
                return [{"name": "第一章", "chapters": [
                    {"id": "8001", "name": "节", "jobCount": 1, "available": True}]}]

            def cards_for(self, course, chapter):
                return ({"knowledgeid": "8001", "jtoken": "j"}, [
                    {"type": "video", "jobid": "v1", "objectId": "o", "job": True,
                     "duration": 120, "property": {"name": "长视频"}}])

            def video_status(self, object_id, fid=None, dtype="Video"):
                return {"status": "success", "duration": 120, "dtoken": "d"}

            def video_progress(self, *args):
                self.reports += 1
                self.first_report.set()
                return {"isPassed": False}

            def unit_passed(self, course, job):
                return True

            def close(self):
                pass

        client = SlowClient()
        app.platforms["cx"].client = client
        app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        self.assertTrue(client.first_report.wait(5), "视频首枪上报没有发生")
        job_id = next(iter(app.jobs))
        app.stop_job(job_id)
        for _ in range(500):
            if app.history:
                job = app.history[0]
                break
            time.sleep(0.02)
        else:
            self.fail("学习任务未结束")
        self.assertEqual(job["state"], "stopped")
        self.assertEqual((job.get("issue_check") or {"items": []}).get("items"), [])


class RiskStopEndToEndTest(unittest.TestCase):
    """A risk answer stops the real job thread as `waiting`, with no adaptation finding."""

    def test_risk_guard_stops_the_job_and_skips_the_rest(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(drain, 5)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        app.courses.forget = Mock()
        app.preferences.autostart = True

        class RiskClient:
            def __init__(self):
                self.access_token = "cookies"
                self.calls = 0

            def my_course_list(self):
                return [{"courseId": "101", "clazzId": "202", "cpi": "303",
                         "courseName": "风控课", "teacher": "老师"}]

            def chapters(self, course):
                return [{"name": "第一章", "chapters": [
                    {"id": "8001", "name": "节", "jobCount": 2, "available": True}]}]

            def cards_for(self, course, chapter):
                return ({"knowledgeid": "8001", "jtoken": "j"}, [
                    {"type": "video", "jobid": "v1", "objectId": "o", "job": True,
                     "duration": 1, "property": {"name": "视频一"}},
                    {"type": "video", "jobid": "v2", "objectId": "o2", "job": True,
                     "duration": 1, "property": {"name": "视频二"}},
                ])

            def video_status(self, object_id, fid=None, dtype="Video"):
                return {"status": "success", "duration": 1, "dtoken": "d"}

            def video_progress(self, *args):
                self.calls += 1
                session = Session(Response({"isPassed": False, "msg": "操作异常"}))
                CxApi(session=session).video_progress(COURSE, JOB, "token", 0)
                return {"isPassed": False}

            def unit_passed(self, course, job):
                return True

            def close(self):
                pass

        client = RiskClient()
        app.platforms["cx"].client = client
        app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        for _ in range(500):
            if app.history:
                job = app.history[0]
                break
            time.sleep(0.02)
        else:
            self.fail("学习任务未结束")
        self.assertEqual(job["state"], "waiting")
        self.assertEqual(client.calls, 1)
        self.assertNotIn("job_error", [item["code"] for item in (job.get("issue_check") or {}).get("items", [])])


if __name__ == "__main__":
    unittest.main()
