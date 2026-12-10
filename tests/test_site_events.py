"""Members' and administrators' actions on the site's administrator-only 时间线."""
import json
import os
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.issue_check import build_issue_check, make_finding
from core.observability.runs import build_run
from web.hosting import MAX_TIMELINE, HostedAccess, Hub
from web.login import Login
from web.server import JOBS, NOT_HANDLED, ROUTES, HttpError, drain


class SiteEventsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hub = Hub(temporary.name, "http://127.0.0.1:8080", key=os.urandom(32))
        self.access = HostedAccess(self.hub, 8080)
        self.accounts = self.hub.accounts
        self.req = Mock(headers={}, client_address=("127.0.0.1", 12345))
        self.admin = self.hub.accounts.create_user("admin", "admin-password", role="admin")
        self.alice = self.hub.accounts.create_user("alice", "alice-password")
        self.ctx_admin = {"app": self.hub.app(self.admin), "user": self.hub.accounts.user(self.admin),
                          "session": {"csrf": "c"}, "token": "t"}
        self.ctx_alice = {"app": self.hub.app(self.alice), "user": self.hub.accounts.user(self.alice),
                          "session": {"csrf": "c"}, "token": "t"}
        self.addCleanup(self.cleanup_jobs)

    def cleanup_jobs(self):
        for app in self.hub.apps.values():
            if getattr(app, "handler_release", None) is not None:
                app.handler_release.set()
            app.closing = True
            app.stop_job()
        drain(5)

    def call(self, method, path, body=None, ctx=None):
        context = ctx or self.ctx_admin
        result = self.access.private(self.req, method, path, {}, body or {}, context)
        if result is not NOT_HANDLED:
            return result
        for route_method, pattern, handler in ROUTES:
            match = re.fullmatch(pattern, path)
            if method == route_method and match:
                return handler(context["app"], match, {}, body or {})
        raise AssertionError("no route: " + path)

    def actions(self):
        return [event for event in self.call("GET", "/api/admin/timeline")["events"] if event["type"] == "action"]

    def study(self, course="ai-c1"):
        app = self.ctx_alice["app"]
        app.platforms["zhs"].rows = [{"courseName": "网络课", "zhs": {"kind": "ai", "courseId": "c1"}},
                                     {"courseName": "第二课", "zhs": {"kind": "ai", "courseId": "c2"}}]
        app.platforms["zhs"].client = Mock(access_token="token")
        app.handler_release = threading.Event()
        entered = threading.Event()

        def handler(cancel_event, **kwargs):
            entered.set()
            while not app.handler_release.wait(0.02):
                if cancel_event.wait(0.02):
                    return
        app.platforms["zhs"].spec = dict(app.platforms["zhs"].spec, handler=handler)
        app.zhs_parallel = lambda: True
        job_id = self.call("POST", "/api/jobs", {"platform": "zhs", "type": "study", "course": course},
                           self.ctx_alice)["id"]
        self.assertTrue(entered.wait(2))
        return job_id

    def test_run_and_start_share_a_job_id_and_active_tracks_unfinished_jobs(self):
        job_id = self.study()
        self.assertEqual(self.call("GET", "/api/admin/timeline")["active"],
                         [{"job_id": job_id, "state": "running", "username": "alice"}])

        app = self.ctx_alice["app"]
        self.call("POST", "/api/jobs/pause", {"id": job_id}, self.ctx_alice)
        deadline = time.time() + 2
        while app.jobs[job_id]["state"] != "paused" and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.call("GET", "/api/admin/timeline")["active"],
                         [{"job_id": job_id, "state": "paused", "username": "alice"}])

        self.call("POST", "/api/jobs/stop", {"id": job_id}, self.ctx_alice)
        deadline = time.time() + 2
        while (job_id in app.jobs or job_id in JOBS) and time.time() < deadline:
            time.sleep(0.02)
        result = self.call("GET", "/api/admin/timeline")
        events = result["events"]
        run = next(event for event in events if event["type"] == "run" and event["job_id"] == job_id)
        start = next(event for event in events if event["type"] == "action" and event["kind"] == "start")
        self.assertEqual(run["job_id"], start["job_id"])
        self.assertNotIn(job_id, [job["job_id"] for job in result["active"]])

    def test_replay_result_has_its_job_id_but_members_never_see_it(self):
        node = {"id": "n9", "name": "虚拟仿真实验", "fileType": "vr_lab"}
        finding = make_finding("unknown_type", name=node["name"], kind=node["fileType"], detail="未知类型",
                               evidence={"stage": "study_unit", "unit": {"parser": "mooc.unit", "data": node}})
        data = {"id": "source-job", "kind": "study", "title": "自动学习", "platform": "mooc", "course": "c1",
                "course_name": "高等数学", "state": "done", "summary": "学习完成", "started": 100.0,
                "ended": 160.0, "lines": [], "findings": [finding]}
        self.hub.record_run(self.alice, build_issue_check(data, findings=[finding]), build_run(data))
        report_id = self.hub.accounts.issue_reports()[0]["id"]
        started = self.call("POST", "/api/admin/reports/%s/replay" % report_id, {"kind": "study"})
        app = self.ctx_admin["app"]
        deadline = time.time() + 5
        while (started["id"] in app.jobs or started["id"] in JOBS) and time.time() < deadline:
            time.sleep(0.02)

        events = self.call("GET", "/api/admin/timeline")["events"]
        replay = next(event for event in events if event["type"] == "report"
                      and event["event"] in ("replay_ok", "replay_failed"))
        self.assertEqual(replay["job_id"], started["id"])
        self.assertTrue(all("job_id" not in event for event in events if event["type"] == "report"
                            and event["event"] not in ("replay_ok", "replay_failed")))
        mine = self.call("GET", "/api/my/reports", ctx=self.ctx_alice)
        self.assertNotIn("job_id", json.dumps(mine))
        with self.assertRaises(HttpError) as denied:
            self.access.private(self.req, "GET", "/api/admin/timeline", {}, {}, self.ctx_alice)
        self.assertEqual(denied.exception.status, 403)

    def test_a_members_job_actions_reach_the_real_admin_timeline(self):
        job_id = self.study()
        app = self.ctx_alice["app"]
        app.job_limit, app.zhs_parallel = lambda: 0, lambda: True
        for action, body in (("timer", {"at": time.time() + 3600}), ("timer", {"at": None}),
                             ("pause", {}), ("continue", {}), ("move", {"to": 0})):
            self.call("POST", "/api/jobs/" + action, dict(body, id=job_id), self.ctx_alice)
        self.call("POST", "/api/jobs/stop", {"id": job_id}, self.ctx_alice)

        events = list(reversed(self.actions()))
        self.assertEqual([event["kind"] for event in events],
                         ["start", "timer", "timer_off", "pause", "continue", "move", "stop"])
        start = events[0]
        self.assertEqual((start["username"], start["by"], start["platform"], start["course_id"],
                          start["course_name"], start["job_id"], start["job_kind"], start["job_title"]),
                         ("alice", "", "zhs", "ai-c1", "网络课", job_id, "study", "自动学习"))
        self.assertRegex(events[1]["note"], r"^\d\d:\d\d$")
        self.assertEqual(events[2]["note"], "")

    def test_administrator_and_timer_actions_say_who_did_them(self):
        app = self.ctx_alice["app"]
        first, second = self.study(), self.study("ai-c2")
        self.call("POST", "/api/admin/users/%s/jobs/%s/pause" % (self.alice, second))
        self.call("POST", "/api/admin/users/%s/jobs/%s/stop" % (self.alice, second))
        self.call("POST", "/api/jobs/timer", {"id": first, "at": time.time() + 3600}, self.ctx_alice)
        job = app.jobs[first]
        app.pause_job(first, who="定时", note="定时暂停（12:00）")
        by_kind = {(event["kind"], event["job_id"]): event for event in self.actions()}
        self.assertEqual(by_kind["pause", second]["by"], "管理员")
        self.assertEqual(by_kind["stop", second]["by"], "管理员")
        self.assertEqual(by_kind["pause", first]["by"], "定时")
        self.assertEqual(by_kind["pause", first]["note"], "")

    def test_restart_resume_and_replay_starts_are_recorded(self):
        app = self.ctx_alice["app"]
        self.study()
        app.shutdown()
        drain(5)
        app.closing = False
        app.resume()
        event = next(event for event in self.actions() if event["kind"] == "restart_resume")
        self.assertEqual((event["username"], event["by"], event["note"]), ("alice", "系统", ""))
        result = self.hub.app(self.admin).start_replay({"report_id": "r1", "kind": "study", "platform": "mooc",
                                                         "course_name": "回放课", "nodes": []})
        replay = next(event for event in self.actions() if event["job_id"] == result["id"])
        self.assertEqual((replay["kind"], replay["username"], replay["by"]), ("start", "admin", ""))

    def test_paused_job_restart_starts_a_new_event_chain(self):
        app = self.ctx_alice["app"]
        old_job_id = self.study()
        self.call("POST", "/api/jobs/pause", {"id": old_job_id}, self.ctx_alice)
        deadline = time.time() + 2
        while app.jobs[old_job_id]["state"] != "paused" and time.time() < deadline:
            time.sleep(0.02)
        app.shutdown()
        drain(5)
        app.closing = False
        app.resume()

        active = self.call("GET", "/api/admin/timeline")["active"]
        job_id = next(job["job_id"] for job in active if job["username"] == "alice")
        self.assertNotEqual(job_id, old_job_id)
        event = next(event for event in self.actions()
                     if event["kind"] == "restart_resume" and event["job_id"] == job_id)
        self.assertEqual((event["by"], event["note"]), ("系统", "paused"))

        self.call("POST", "/api/jobs/continue", {"id": job_id}, self.ctx_alice)
        self.call("POST", "/api/jobs/stop", {"id": job_id}, self.ctx_alice)
        deadline = time.time() + 2
        while (job_id in app.jobs or job_id in JOBS) and time.time() < deadline:
            time.sleep(0.02)
        chain = [event["kind"] if event["type"] == "action" else "run"
                 for event in reversed(self.call("GET", "/api/admin/timeline")["events"])
                 if event.get("job_id") == job_id and (event["type"] == "run" or event["kind"] != "stop")]
        self.assertEqual(chain, ["restart_resume", "continue", "run"])

    def test_stopping_an_already_stopping_job_is_not_recorded_again(self):
        app = self.ctx_alice["app"]
        job_id = self.study()
        self.call("POST", "/api/jobs/stop", {"id": job_id}, self.ctx_alice)
        app.stop_job(who="管理员")
        app.shutdown()
        stops = [event for event in self.actions() if event["kind"] == "stop" and event["job_id"] == job_id]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["by"], "")

    def test_platform_login_and_logout_events(self):
        app = self.ctx_alice["app"]
        login = Login(app)
        mooc = app.platform("mooc")

        def connected(platform, token):
            platform.client = Mock()
        with patch.object(login, "_connect_browser", side_effect=connected), \
                patch.object(login, "_browser_platforms", return_value=[mooc]):
            login.finish_browser("mooc", "token")
        qr = Mock()
        qr.access_token = "token"
        qr.login_qr_status.return_value = {"status": 1, "oncePassword": "once"}
        zhs = app.platform("zhs")
        zhs.qr["q1"] = {"client": qr, "qr": {}, "refreshes": 0}
        with patch.object(login, "_exam_sso"):
            self.assertEqual(login.status("zhs", "q1")["status"], "done")
        login.logout("mooc")
        events = [e for e in self.actions() if e["kind"] in ("platform_login", "platform_logout")]
        self.assertEqual([(e["kind"], e["platform"], e["by"]) for e in reversed(events)],
                         [("platform_login", "mooc", ""), ("platform_login", "zhs", ""),
                          ("platform_logout", "mooc", "")])

    def test_password_and_linuxdo_login_events(self):
        response = self.access.public(self.req, "POST", "/api/auth/login", {}, {"username": "admin", "password": "admin-password"})
        self.assertEqual(response.status, 200)
        state = "state"
        self.hub.pending_linuxdo[state] = {"action": "login", "uid": None, "expires": time.time() + 60}
        with patch.object(self.hub, "linuxdo_active", return_value=True), \
                patch("web.hosting.linuxdo_exchange", return_value={"id": 42, "username": "linux-user"}):
            response = self.hub.linuxdo_callback(code="code", state=state, cookie_state=state, error="",
                                                  session_uid=None, ip="127.0.0.1")
        self.assertEqual(response[0], 302)
        events = [e for e in self.actions() if e["kind"] == "signin"]
        self.assertEqual([e["kind"] for e in reversed(events)], ["signin", "signin"])
        self.assertTrue(all(e["platform"] == "" and e["by"] == "" for e in events))

    def test_signin_event_storage_failure_does_not_break_signin(self):
        with patch.object(self.accounts, "add_event", side_effect=RuntimeError("database is locked")):
            response = self.access.public(self.req, "POST", "/api/auth/login", {},
                                          {"username": "alice", "password": "alice-password"})
            self.assertEqual(response.status, 200)
            state = "state"
            self.hub.pending_linuxdo[state] = {"action": "login", "uid": None, "expires": time.time() + 60}
            with patch.object(self.hub, "linuxdo_active", return_value=True), \
                    patch("web.hosting.linuxdo_exchange", return_value={"id": 42, "username": "linux-user"}):
                response = self.hub.linuxdo_callback(code="code", state=state, cookie_state=state, error="",
                                                      session_uid=None, ip="127.0.0.1")
            self.assertEqual(response[0], 302)

    def test_members_cannot_read_actions_and_members_api_never_returns_them(self):
        self.study()
        with self.assertRaises(HttpError) as denied:
            self.access.private(self.req, "GET", "/api/admin/timeline", {}, {}, self.ctx_alice)
        self.assertEqual(denied.exception.status, 403)
        result = self.call("GET", "/api/my/reports", ctx=self.ctx_alice)
        self.assertTrue(all(event.get("type") != "action" for event in result.get("reports", [])))

    def test_events_are_pruned_and_timeline_is_mixed_sorted_and_limited(self):
        now = time.time()
        self.accounts.add_event(self.alice, {"kind": "old"}, username="alice", at=now - 31 * 86400)
        self.accounts.add_event(self.alice, {"kind": "new", "by": "成员"}, username="alice", at=now - 2)
        with patch.object(self.accounts, "timeline_runs", return_value=[{"id": "run", "at": now - 1}]), \
                patch.object(self.accounts, "issue_reports", return_value=[{
                    "id": "r", "platform": "zhs", "course_id": "c", "course_name": "课", "status": "open",
                    "timeline": [{"at": now - 3, "status": "open", "event": "found"}], "runs": []}]):
            events = self.hub.timeline()["events"]
        self.assertEqual([e["id"] for e in events], ["run", events[1]["id"], "r:0"])
        self.assertEqual([e["type"] for e in events], ["run", "action", "report"])
        with patch.object(self.hub, "check_replays"), patch.object(self.accounts, "timeline_runs", return_value=[]), \
                patch.object(self.accounts, "issue_reports", return_value=[]), \
                patch.object(self.accounts, "timeline_events", return_value=[
                    {"id": str(i), "at": now - i} for i in range(MAX_TIMELINE + 10)]):
            self.assertEqual(len(self.hub.timeline()["events"]), MAX_TIMELINE)

    def test_broken_event_callback_cannot_break_a_job(self):
        app = self.ctx_alice["app"]
        app.on_event = Mock(side_effect=RuntimeError("storage unavailable"))
        job_id = self.study()
        self.assertIn(job_id, app.jobs)
        self.call("POST", "/api/jobs/pause", {"id": job_id}, self.ctx_alice)


if __name__ == "__main__":
    unittest.main()
