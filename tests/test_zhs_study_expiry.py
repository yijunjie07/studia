"""Zhihuishu study-write expiry and refused-request reporting through real web jobs."""
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

from core.auth import AuthenticationExpired
from core.settings import SettingsStore
from web.hosting import Hub
from web.server import JOBS, Studia, drain
from zhs.api import STUDY_GATEWAY, ZHSApi

AI_ROW = {"courseName": "智慧课", "courseInfoName": "智慧课程",
          "zhs": {"kind": "ai", "courseId": 7, "classId": 8}}
SHARED_ROW = {"courseName": "共享课", "courseInfoName": "共享课",
              "zhs": {"kind": "shared", "secret": "s1", "recruitId": 5, "courseId": 42}}
SUMMARY = "智慧树学习接口的登录已过期，请重新扫码登录"


def response(payload=None, status=200):
    result = Mock(status_code=status)
    result.json.return_value = payload or {}
    return result


def make_client(dispatch):
    session = Mock()
    session.headers = {}
    session.cookies = requests.cookies.RequestsCookieJar()
    session.cookies.set("SESSION", "saved", domain="zhihuishu.com")
    session.request.side_effect = dispatch
    return ZHSApi(session=session)


def finish(app, body):
    started = app.start_job(body)
    waiter = threading.Event()
    for _ in range(500):
        # The per-user queue clears before on_run records the outcome. JOBS clears after it.
        if app.history and started["id"] not in JOBS:
            return app.history[0]
        waiter.wait(0.02)
    raise AssertionError("学习任务未结束")


class ZhsStudyExpiryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(drain, 5)
        self.runs = []
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None),
                          issue_report=lambda: True,
                          on_run=lambda check, run: self.runs.append((check, run)) or bool(check))
        self.platform = self.app.platforms["zhs"]

    def install(self, client, row):
        self.platform.client = client
        self.platform.rows = [row]
        self.app.store.save_session("zhs", client)

    def run_ai(self, login_status):
        def dispatch(method, url, **kwargs):
            if url.endswith("/queryStudentAICourseList"):
                return response({"code": 0, "rt": []}, login_status)
            if url.endswith("/knowledge-study/course-basic"):
                return response({"code": 200, "data": {"cakeThemeList": [
                    {"knowledgeList": [{"knowledgeId": 1, "knowledgeName": "知识点"}]}]}})
            if url.endswith("/resources/list-knowledge-resource"):
                return response({"code": 200, "data": {"resourceList": [{
                    "studyStatus": 0, "schedule": 100,
                    "resourcesDetail": {"resourcesType": 1, "resourcesDistributeType": 3,
                                        "resourcesFileId": "f1", "resourcesName": "视频"},
                }]}})
            if url.endswith("/resources-lab/get-video-time"):
                return response({"code": 200, "data": [{"time": 10}]})
            if url.endswith("/studyRecord/report"):
                return response(status=401)
            raise AssertionError("unexpected request: " + url)

        client = make_client(dispatch)
        client.open_video = Mock()
        self.install(client, AI_ROW)
        with patch("zhs.main.time.sleep"):
            return finish(self.app, {"platform": "zhs", "type": "study", "course": "ai-7"})

    def run_shared_write(self, status=200, network_error=False, app=None):
        app = app or self.app
        platform = app.platforms["zhs"]

        def dispatch(method, url, **kwargs):
            if url.endswith("/queryStudentAICourseList"):
                return response({"code": 0, "rt": []})
            if url == STUDY_GATEWAY + "/learning/saveDatabaseIntervalTimeV2":
                if network_error:
                    raise requests.ConnectionError("offline")
                return response(status=status)
            raise AssertionError("unexpected request: " + url)

        client = make_client(dispatch)
        platform.client = client
        platform.rows = [SHARED_ROW]
        app.store.save_session("zhs", client)

        def handler(**kwargs):
            kwargs["client"].shared_save_progress({})

        platform.spec = dict(platform.spec, handler=handler)
        return finish(app, {"platform": "zhs", "type": "study", "course": "shared-42"})

    def test_ai_report_401_with_valid_course_list_waits_without_losing_login(self):
        with self.assertLogs("web.server", "WARNING") as logs:
            job = self.run_ai(login_status=200)
        self.assertEqual((job["state"], job["summary"]), ("waiting", SUMMARY))
        self.assertIsNotNone(self.platform.client)
        self.assertIsNotNone(self.app.store.session("zhs"))
        self.assertNotIn("issue_check", job)
        self.assertEqual(self.runs[-1][0], None)
        self.assertTrue(any("studyRecord/report" in line and "HTTP 401" in line for line in logs.output))

    def test_ai_report_401_with_expired_course_list_lapses_login(self):
        job = self.run_ai(login_status=401)
        self.assertEqual(job["state"], "waiting")
        self.assertIn("登录已过期", job["summary"])
        self.assertIsNone(self.platform.client)
        self.assertIsNone(self.app.store.session("zhs"))
        self.assertNotIn("issue_check", job)

    def test_ai_complete_401_is_also_a_study_login_expiry(self):
        client = make_client(lambda method, url, **kwargs: response(status=401))
        with self.assertRaises(AuthenticationExpired) as caught:
            client.ai_complete(7, 8, 1, "r1")
        self.assertEqual(type(caught.exception).__name__, "StudyAuthenticationExpired")
        self.assertEqual(caught.exception.endpoint, "studyRecord/completed")
        self.assertEqual(caught.exception.status, 401)

    def test_shared_write_401_with_valid_login_is_a_protocol_finding(self):
        job = self.run_shared_write(status=401)
        self.assertEqual(job["state"], "error")
        self.assertIn("暂时拒绝", job["summary"])
        item = job["issue_check"]["items"][0]
        self.assertEqual(item["code"], "job_error")
        self.assertEqual(item["failure_class"], "protocol")
        self.assertIn("saveDatabaseIntervalTimeV2", item["detail"])
        self.assertIn("HTTP 401", item["detail"])
        self.assertTrue(job["issue_check"]["filed"])
        self.assertIsNotNone(self.app.store.session("zhs"))

    def test_transient_write_failures_stay_out_of_adaptation_reports(self):
        for status, network_error in ((429, False), (503, False), (200, True)):
            with self.subTest(status=status, network_error=network_error):
                job = self.run_shared_write(status=status, network_error=network_error)
                self.assertEqual(job["state"], "error")
                self.assertNotIn("issue_check", job)
                self.assertIsNone(self.runs[-1][0])


class HostedRefusalReportTests(unittest.TestCase):
    def test_record_run_archives_the_protocol_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            self.addCleanup(drain, 5)
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            uid = hub.accounts.create_user("alice", "alice-password")
            app = hub.app(uid)
            platform = app.platforms["zhs"]

            def dispatch(method, url, **kwargs):
                if url.endswith("/queryStudentAICourseList"):
                    return response({"code": 0, "rt": []})
                if url == STUDY_GATEWAY + "/learning/saveDatabaseIntervalTimeV2":
                    return response(status=401)
                raise AssertionError("unexpected request: " + url)

            client = make_client(dispatch)
            platform.client = client
            platform.rows = [SHARED_ROW]
            app.store.save_session("zhs", client)
            platform.spec = dict(platform.spec,
                                 handler=lambda **kwargs: kwargs["client"].shared_save_progress({}))
            job = finish(app, {"platform": "zhs", "type": "study", "course": "shared-42"})
            for _ in range(100):
                if job.get("issue_check", {}).get("filed"):
                    break
                threading.Event().wait(0.02)
            self.assertTrue(job["issue_check"]["filed"])
            reports = hub.accounts.issue_reports()
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["payload"]["items"][0]["code"], "job_error")
            self.assertEqual(reports[0]["payload"]["items"][0]["failure_class"], "protocol")


if __name__ == "__main__":
    unittest.main()
