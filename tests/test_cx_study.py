import hashlib
import json
import threading
import unittest
from unittest.mock import Mock

import requests

from core.auth import PlatformUnavailable
from core.exam_errors import PlatformRefusal
from cx.api import CxApi, CxCaptchaRequired
from cx.rules import handle_document, handle_video


class Response:
    def __init__(self, payload=None, status=200, text=None):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload) if text is None and payload is not None else (text or "")
        self.content = self.text.encode()
        self.url = "https://mooc1.chaoxing.com/mooc-ans/multimedia/log"
        self.closed = False

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def close(self):
        self.closed = True


class Session:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.cookies.set("_uid", "42")
        self.cookies.set("fid", "1024")
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        pass


COURSE = {"courseId": "101", "clazzId": "202", "cpi": "303"}
JOB = {
    "type": "video", "jobid": "job-1", "objectId": "object-1", "otherInfo": "node_8001",
    "duration": 125, "reportTimeInterval": 60,
}


class CxWriteApiTest(unittest.TestCase):
    def test_video_parameters_and_enc_formula(self):
        session = Session(Response({"isPassed": False}))
        client = CxApi(session=session)
        client.video_progress(COURSE, JOB, "token", 60, "Video", 0, "0.9")
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://mooc1.chaoxing.com/mooc-ans/multimedia/log/a/303/token")
        params = kwargs["params"]
        expected = "[202][42][job-1][object-1][60000][d_yHJ!$pdA~5][125000][0_125]"
        self.assertEqual(params["enc"], hashlib.md5(expected.encode()).hexdigest())
        self.assertEqual(params["clipTime"], "0_125")
        self.assertEqual(params["playingTime"], 60)
        self.assertEqual(params["duration"], 125)
        self.assertEqual(params["isdrag"], 0)
        self.assertEqual(params["dtype"], "Video")
        self.assertEqual(params["view"], "pc")
        self.assertEqual(params["rt"], "0.9")
        self.assertEqual(params["userid"], "42")
        self.assertIn("_t", params)

    def test_video_status_requires_success_payload(self):
        client = CxApi(session=Session(Response({"status": "success", "dtoken": "d", "duration": 125})))
        status = client.video_status("object-1")
        self.assertEqual(status["dtoken"], "d")
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=Session(Response({"status": "error"}))).video_status("object-1")

    def test_http_200_with_false_status_is_not_success(self):
        client = CxApi(session=Session(Response({"status": False, "msg": "未完成"})))
        with self.assertRaises(PlatformRefusal):
            client.complete_document(COURSE, JOB, "8001", "jtoken")

    def test_write_timeout_is_not_retried(self):
        session = Session(requests.Timeout("late"))
        client = CxApi(session=session)
        with self.assertRaises(PlatformUnavailable):
            client.complete_read(COURSE, JOB, "8001", "jtoken")
        self.assertEqual(len(session.calls), 1)

    def test_video_gives_up_only_after_three_unclear_reports_in_a_row(self):
        client = FakeClient(passed=False)
        client.video_progress = Mock(side_effect=PlatformUnavailable("响应超时"))
        cancel = Mock(spec=threading.Event)
        cancel.is_set.return_value = False
        cancel.wait.return_value = False
        self.assertFalse(handle_video(client, COURSE, dict(JOB), cancel))
        # Each unclear report is rechecked once; the next report waits a real interval like the player.
        self.assertEqual([c.args[3] for c in client.video_progress.call_args_list], [0, 60, 120])
        self.assertEqual(client.rechecks, 3)
        self.assertEqual(cancel.wait.call_count, 2)

    def test_one_dropped_report_does_not_end_the_video(self):
        # Seen live 2026-12-10: a connection dropped at 360 s and the whole 32-minute video was abandoned.
        client = FakeClient(passed=False)
        real = client.video_progress
        replies = iter([PlatformUnavailable("ConnectionError")])

        def flaky(*args):
            error = next(replies, None)
            if error is not None:
                client.reports.append(("lost",))
                raise error
            return real(*args)

        client.video_progress = flaky
        cancel = Mock(spec=threading.Event)
        cancel.is_set.return_value = False
        cancel.wait.return_value = False
        self.assertTrue(handle_video(client, COURSE, dict(JOB), cancel))
        self.assertEqual([r[0] for r in client.reports], ["lost", 60, 120, 125])
        self.assertEqual(client.rechecks, 1)

    def test_captcha_and_operation_anomaly_stop_as_human_verification(self):
        for payload in ({"status": False, "msg": "请完成验证码"}, {"status": False, "msg": "操作异常"},
                        {"status": False, "msg": "需要人脸识别"}):
            with self.subTest(payload=payload):
                client = CxApi(session=Session(Response(payload)))
                with self.assertRaises(CxCaptchaRequired):
                    client.complete_book(COURSE, JOB, "8001", "jtoken")
        client = CxApi(session=Session(Response({"status": False}, status=403)))
        with self.assertRaises(CxCaptchaRequired):
            client.complete_book(COURSE, JOB, "8001", "jtoken")


class FakeClient:
    def __init__(self, passed=False):
        self.passed = passed
        self.reports = []
        self.rechecks = 0

    def video_status(self, object_id, fid=None, dtype="Video"):
        return {"status": "success", "dtoken": "d", "duration": 125}

    def video_progress(self, course, job, dtoken, playing_time, dtype, isdrag, rt):
        self.reports.append((playing_time, isdrag, dtype, rt))
        return {"isPassed": playing_time == 125}

    def unit_passed(self, course, job):
        self.rechecks += 1
        return self.passed


class VideoRhythmTest(unittest.TestCase):
    def test_real_time_cancellable_rhythm_and_drag_sequence(self):
        client = FakeClient()
        cancel = Mock(spec=threading.Event)
        cancel.is_set.return_value = False
        cancel.wait.return_value = False
        self.assertTrue(handle_video(client, COURSE, dict(JOB), cancel))
        self.assertEqual([(x[0], x[1]) for x in client.reports], [(0, 3), (60, 0), (120, 0), (125, 4)])
        self.assertEqual([call.args[0] for call in cancel.wait.call_args_list], [60, 60, 5])
        self.assertEqual(client.rechecks, 0)  # the final response explicitly confirmed completion

    def test_recheck_is_required_when_final_response_does_not_confirm(self):
        client = FakeClient(passed=True)
        client.video_progress = lambda *args: (client.reports.append((args[4], args[6])) or {"isPassed": False})
        cancel = Mock(spec=threading.Event)
        cancel.is_set.return_value = False
        cancel.wait.return_value = False
        job = dict(JOB, duration=1, reportTimeInterval=60)
        self.assertTrue(handle_video(client, COURSE, job, cancel))
        self.assertEqual(client.rechecks, 1)

    def test_unconfirmed_recheck_returns_false_for_finding(self):
        client = FakeClient(passed=False)
        client.video_progress = lambda *args: {"isPassed": False}
        cancel = Mock(spec=threading.Event)
        cancel.is_set.return_value = False
        cancel.wait.return_value = False
        self.assertFalse(handle_video(client, COURSE, dict(JOB, duration=1), cancel))
        self.assertEqual(client.rechecks, 1)


class DocumentHandlerTest(unittest.TestCase):
    def test_document_still_requires_recheck(self):
        client = Mock()
        client.complete_document.return_value = {"status": True}
        client.unit_passed.return_value = False
        self.assertFalse(handle_document(client, COURSE, JOB, "8001", "token"))
        client.complete_document.assert_called_once()
        client.unit_passed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
