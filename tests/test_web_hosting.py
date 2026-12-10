import http.client
import json
import logging
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import urllib3

import web.accounts
import web.hosting
from web.accounts import AccountError, Accounts, Sessions, Throttle
from core.settings import SettingsError
from web.hosting import COOKIE, EncryptedSettingsStore, HostedAccess, Hub, _key_file, export_logs, load_key, main
from web.login import Login
from web.server import JOBS, Studia, StudiaServer, _EventLogHandler, make_handler


class HostedServerTest(unittest.TestCase):
    def setUp(self):
        fast = patch.object(web.accounts, "ITERATIONS", 1000)
        fast.start()
        self.addCleanup(fast.stop)
        shared = patch.dict(os.environ, {"STUDIA_DEFAULT_API_KEY": "test-shared-key"})
        shared.start()
        self.addCleanup(shared.stop)
        # The admin's default model is tested before it is saved: answer as a provider would.
        self.detected, self.connect_error = "chat_completions", None
        def check(client):
            if self.connect_error:
                raise web.hosting.AIError(self.connect_error)
            client.config.api_format = self.detected
        connection = patch("web.hosting.AIClient.check_connection", check)
        connection.start()
        self.addCleanup(connection.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = StudiaServer(("127.0.0.1", 0), None)
        self.port = self.server.server_address[1]
        self.hub = Hub(directory.name, "http://127.0.0.1:%d" % self.port, key=os.urandom(32))
        self.hub.later = lambda fn, *args: fn(*args)  # mail the request doesn't wait for: inline, so tests can read it
        resolve = patch("web.preferences.resolve_host", return_value={"93.184.216.34"})  # model hosts: public, without DNS
        self.resolved = resolve.start()
        self.addCleanup(resolve.stop)
        self.server.RequestHandlerClass = make_handler(HostedAccess(self.hub, self.port))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.admin_id = self.hub.accounts.create_user("admin", "admin-password", role="admin")

    def request(self, method, path, body=None, cookie=None, csrf=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Host": host or "127.0.0.1:%d" % self.port}
        if cookie:
            headers["Cookie"] = "%s=%s" % (COOKIE, cookie)
        if csrf:
            headers["X-Studia-CSRF"] = csrf
        data = json.dumps(body) if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        set_cookie = response.getheader("Set-Cookie") or ""
        token = set_cookie.split(";")[0].split("=", 1)[1] if set_cookie.startswith(COOKIE + "=") else None
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode()
        return response.status, payload, token, set_cookie

    def test_first_visit_sets_up_the_admin_with_the_logged_code(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:%d" % self.port, key=os.urandom(32))
            self.server.RequestHandlerClass = make_handler(HostedAccess(hub, self.port))
            self.assertTrue(self.request("GET", "/api/mode")[1]["setup"])
            form = {"username": "owner", "password": "owner-password"}
            self.assertEqual(self.request("POST", "/api/auth/setup", dict(form, code="0000-0000-0000"))[0], 403)
            status, payload, token, _ = self.request("POST", "/api/auth/setup", dict(form, code=hub.setup_code.lower()))
            self.assertEqual((status, payload["user"]["role"]), (200, "admin"))
            self.assertTrue(token)
            self.assertFalse(self.request("GET", "/api/mode")[1]["setup"])
            self.assertEqual(self.request("POST", "/api/auth/setup", dict(form, code="x"))[0], 409)

    def login(self, username, password):
        status, _, token, _ = self.request("POST", "/api/auth/login", {"username": username, "password": password})
        self.assertEqual(status, 200)
        csrf = self.request("GET", "/api/auth/me", cookie=token)[1]["csrf"]
        return token, csrf

    # ------------------------------------------------------------ email, username, password links

    def mail_ready(self):
        """Pretend the admin set up a mail server; every message lands in the returned list."""
        sent = []
        server = Mock(send_message=sent.append)
        opened = patch("web.hosting.smtp_open", return_value=server)
        opened.start()
        self.addCleanup(opened.stop)
        self.hub.site_store.set("smtp", {"host": "smtp.example.com", "port": 465, "security": "ssl", "username": "bot@example.com",
                                         "password": "smtp-secret", "sender": "bot@example.com", "sender_name": "Studia"})
        return sent

    def test_admin_sets_up_mail_only_after_it_signs_in(self):
        token, csrf = self.login("admin", "admin-password")
        post = lambda body: self.request("POST", "/api/admin/settings", body, cookie=token, csrf=csrf)
        self.assertFalse(self.request("GET", "/api/auth/me", cookie=token)[1]["mail"])
        config = {"host": "smtp.qq.com", "security": "ssl", "username": "me@qq.com", "password": "auth-code"}
        with patch("web.hosting.smtp_open", side_effect=web.hosting.smtplib.SMTPAuthenticationError(535, b"bad")):
            status, reply, _, _ = post({"smtp": config})
        self.assertEqual(status, 400)
        self.assertIn("账号或密码", reply["error"])
        self.assertIsNone(self.hub.smtp())
        with patch("web.hosting.smtp_open") as opened:
            saved = post({"smtp": config})[1]["smtp"]
            self.assertEqual(opened.call_args[0][0]["port"], 465)  # the default port of the chosen security
            self.assertEqual((saved["sender"], saved["password_hint"]), ("me@qq.com", "已保存"))
            self.assertNotIn("password", saved)
            self.assertNotIn(b"auth-code", (self.hub.data / "site" / "settings.enc").read_bytes())
            self.assertEqual(post({"smtp": dict(config, password="", sender_name="课程助手")})[0], 200)
            self.assertEqual(self.hub.smtp()["password"], "auth-code")  # blank keeps it on the same server
            self.assertEqual(post({"smtp": dict(config, host="smtp.evil.example", password="")})[0], 400)
            self.assertEqual(post({"smtp": dict(config, security="tls")})[0], 400)
        self.assertTrue(self.request("GET", "/api/auth/me", cookie=token)[1]["mail"])
        self.assertIsNone(post({"smtp": None})[1]["smtp"])

    def test_email_is_bound_with_the_code_mailed_to_it(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.create_user("bob", "bob-password")
        token, csrf = self.login("alice", "alice-password")
        post = lambda path, body=None: self.request("POST", path, body or {}, cookie=token, csrf=csrf)
        self.assertIn("没有配置邮件服务", post("/api/auth/email/code", {"email": "a@example.com"})[1]["error"])
        sent = self.mail_ready()
        self.assertEqual(post("/api/auth/password")[1]["error"], "请先绑定邮箱")
        self.assertEqual(post("/api/auth/email/code", {"email": "not-an-email"})[0], 400)
        self.assertEqual(post("/api/auth/email/code", {"email": "Alice@Example.com"})[0], 200)
        self.assertEqual(post("/api/auth/email/code", {"email": "Alice@Example.com"})[0], 429)  # one a minute
        self.assertEqual(sent[0]["To"], "Alice@Example.com")
        code = re.search(r"\d{6}", sent[0].get_body(("plain",)).get_content())[0]
        self.assertIn(">%s</div>" % code, sent[0].get_body(("html",)).get_content())  # the designed mail shows it too
        self.assertEqual(post("/api/auth/email", {"code": "000000" if code != "000000" else "111111"})[1]["error"], "验证码不正确")
        self.assertEqual(post("/api/auth/email", {"code": code})[1]["user"]["email"], "Alice@Example.com")
        self.assertEqual(post("/api/auth/email", {"code": code})[0], 400)  # used up
        bob_token, bob_csrf = self.login("bob", "bob-password")
        status, reply, _, _ = self.request("POST", "/api/auth/email/code", {"email": "alice@example.com"}, cookie=bob_token, csrf=bob_csrf)
        self.assertIn("已经绑定了其他账号", reply["error"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.hub.accounts.user(alice)["email"], "Alice@Example.com")

    def test_password_changes_only_through_the_newest_mailed_link(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.set_email(alice, "alice@example.com")
        token, csrf = self.login("alice", "alice-password")
        sent = self.mail_ready()
        link = lambda: re.search(r"/#/reset/([\w-]+)", sent[-1].get_body(("plain",)).get_content())[1]
        self.assertEqual(self.request("POST", "/api/auth/password", {}, cookie=token, csrf=csrf)[1], {"email": "alice@example.com"})
        old = link()
        page = sent[-1].get_body(("html",)).get_content()
        self.assertIn('href="%s/#/reset/%s"' % (self.hub.public_url, old), page)
        self.assertIn("alice，你好", page)
        self.request("POST", "/api/auth/password", {}, cookie=token, csrf=csrf)
        reset = lambda t, password="brand-new-pass": self.request("POST", "/api/auth/reset", {"token": t, "password": password})
        self.assertEqual(reset(old)[0], 400)  # superseded by the newer mail
        self.assertEqual(reset(link(), "short")[0], 400)  # a too-short password does not use up the link
        status, payload, cookie, _ = reset(link())
        self.assertEqual((status, payload["user"]["username"]), (200, "alice"))
        self.assertTrue(cookie)
        self.assertEqual(self.request("GET", "/api/auth/me", cookie=token)[0], 401)  # other devices are signed out
        self.assertEqual(reset(link())[0], 400)  # single use
        self.login("alice", "brand-new-pass")

    def test_forgot_password_answers_the_same_for_unknown_accounts(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.set_email(alice, "alice@example.com")
        self.hub.accounts.create_user("nomail", "nomail-password")
        forgot = lambda login: self.request("POST", "/api/auth/forgot", {"login": login})
        self.assertEqual(forgot("alice")[0], 400)  # no mail server: ask the admin
        sent = self.mail_ready()
        self.assertEqual([forgot(x)[:2] for x in ("ghost", "nomail")], [(200, {}), (200, {})])
        self.assertEqual(sent, [])
        self.assertEqual(forgot("ALICE@example.com")[0], 200)
        self.assertEqual([m["To"] for m in sent], ["alice@example.com"])
        self.hub.accounts.set_disabled(alice, True)
        self.assertEqual(forgot("alice")[0], 200)
        self.assertEqual(len(sent), 1)  # a disabled account gets no link
        self.assertEqual([forgot("alice")[0] for _ in range(2)], [200, 429])  # five an hour from one address

    def raw(self, request_bytes):
        """Send bytes as they are (headers http.client would fix up) and read the status line."""
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(request_bytes)
            return sock.recv(4096).split(b"\r\n", 1)[0]

    def test_bodies_must_be_honest_json(self):
        head = "POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n" % self.port
        body = b'{"username": "admin", "password": "nope"}'
        # A negative length used to read until the client hung up, past the 64 KB limit; now it is refused at once.
        self.assertIn(b"400", self.raw(head.encode() + b"Content-Length: -1\r\n\r\n" + body))
        self.assertIn(b"400", self.raw(head.encode() + b"Content-Length: abc\r\n\r\n" + body))
        self.assertIn(b"400", self.raw(head.encode() + b"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"))
        # Another site can post text/plain or a form without asking first: such a post can't sign anyone in.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/auth/login", body=b'{"username": "admin", "password": "admin-password"}',
                     headers={"Host": "127.0.0.1:%d" % self.port, "Content-Type": "text/plain"})
        response = conn.getresponse()
        response.read()
        self.assertEqual((response.status, response.getheader("Set-Cookie")), (415, None))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/auth/login", body=json.dumps({"username": "admin", "password": "admin-password"}),
                     headers={"Host": "127.0.0.1:%d" % self.port, "Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})
        response = conn.getresponse()
        response.read()
        self.assertEqual((response.status, response.getheader("Set-Cookie")), (403, None))
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "admin", "password": "admin-password"})[0], 200)

    def login_from(self, ip, username, password):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/auth/login", body=json.dumps({"username": username, "password": password}),
                     headers={"Host": "127.0.0.1:%d" % self.port, "Content-Type": "application/json", "X-Forwarded-For": ip})
        response = conn.getresponse()
        response.read()
        return response.status

    def test_parallel_guesses_are_counted_before_they_are_checked(self):
        # 20 connections at once, more than socketserver's default backlog of 5: on Linux some then waited a second
        # and now and then one was reset. StudiaServer makes room for them.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(20) as pool:
            statuses = list(pool.map(lambda _: self.login_from("", "admin", "nope"), range(20)))
        self.assertEqual(statuses.count(401), 5)
        self.assertEqual(statuses.count(429), 15)

    def test_strangers_cannot_lock_someone_out_from_their_own_address(self):
        self.hub.trust_proxy = True
        for ip in ("203.0.113.1", "203.0.113.2"):
            for _ in range(5):
                self.assertEqual(self.login_from(ip, "admin", "nope"), 401)
            self.assertEqual(self.login_from(ip, "admin", "admin-password"), 429)  # that address waits
        self.assertEqual(self.login_from("198.51.100.7", "admin", "admin-password"), 200)  # the admin's own does not
        # The admin's success cleared the account's count; a guesser rotating addresses still runs out at 30.
        hopping = [self.login_from("192.0.2.%d" % n, "admin", "nope") for n in range(35)]
        self.assertEqual((hopping.count(401), hopping.count(429)), (30, 5))

    def test_replacing_a_bound_email_takes_the_password_and_tells_the_old_address(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.set_email(alice, "alice@example.com")
        token, csrf = self.login("alice", "alice-password")
        post = lambda path, body: self.request("POST", path, body, cookie=token, csrf=csrf)
        sent = self.mail_ready()
        self.assertEqual(post("/api/auth/email/code", {"email": "thief@example.org"})[1]["error"], "当前密码不正确")
        self.assertEqual(post("/api/auth/email/code", {"email": "thief@example.org", "password": "guess"})[0], 403)
        self.assertEqual(sent, [])
        self.assertEqual(post("/api/auth/email/code", {"email": "new@example.org", "password": "alice-password"})[0], 200)
        code = re.search(r"\d{6}", sent[0].get_body(("plain",)).get_content())[0]
        self.assertEqual(post("/api/auth/email", {"code": code})[1]["user"]["email"], "new@example.org")
        self.assertEqual([m["To"] for m in sent], ["new@example.org", "alice@example.com"])
        notice = sent[1].get_body(("plain",)).get_content()
        self.assertIn("n*w@example.org", notice)
        self.assertNotIn("new@example.org", notice)
        self.assertEqual(post("/api/auth/email/code", {"email": "a,b@example.org", "password": "alice-password"})[0], 400)

    def test_an_event_stream_ends_when_its_session_does(self):
        import socket
        token, csrf = self.login("admin", "admin-password")
        with patch("web.server.STREAM_PING", 0.2):
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(("GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s=%s\r\n\r\n" % (self.port, COOKIE, token)).encode())
            self.assertIn(b"200", sock.recv(4096))
            self.assertEqual(self.request("POST", "/api/auth/logout", {}, cookie=token, csrf=csrf)[0], 200)
            deadline, closed = time.time() + 4, False
            while time.time() < deadline and not closed:
                closed = sock.recv(4096) == b""
            self.assertTrue(closed)

    def test_a_person_holds_only_a_few_event_streams(self):
        import socket
        from web.server import STREAMS_PER_PERSON
        token, _ = self.login("admin", "admin-password")
        with patch("web.server.STREAM_PING", 0.2):
            socks = []
            for _ in range(STREAMS_PER_PERSON + 1):
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                self.addCleanup(sock.close)
                sock.sendall(("GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s=%s\r\n\r\n" % (self.port, COOKIE, token)).encode())
                sock.recv(4096)
                socks.append(sock)
            deadline, closed, said = time.time() + 4, False, b""
            while time.time() < deadline and not closed:
                chunk = socks[0].recv(4096)
                said, closed = said + chunk, chunk == b""
            self.assertTrue(closed)  # the oldest made room
            self.assertIn(b'"evicted"', said)  # and was told so, so that tab waits instead of reconnecting at once
            socks[-1].settimeout(1)
            self.assertIn(b"ping", socks[-1].recv(4096))

    def test_members_cannot_point_models_at_the_servers_own_network(self):
        self.hub.accounts.create_user("alice", "alice-password")
        token, csrf = self.login("alice", "alice-password")
        model = lambda url: self.request("POST", "/api/settings/models", {"provider_name": "x", "base_url": url, "model": "m",
                                                                         "api_key": "sk-probe-0001"}, cookie=token, csrf=csrf)
        for address in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "fd00::1"):
            self.resolved.return_value = {address}
            status, reply = model("https://inside.example/v1")[:2]
            self.assertEqual((status, reply["error"]), (400, "API 地址必须是公网上的服务，不能指向服务器本机或内网"), address)
        self.resolved.side_effect = OSError("no such host")
        self.assertIn("找不到", model("https://nowhere.example/v1")[1]["error"])
        self.resolved.side_effect, self.resolved.return_value = None, {"93.184.216.34"}
        self.assertEqual(model("https://api.example.com/v1")[0], 200)

    def test_username_can_change_but_stays_unique(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        token, csrf = self.login("alice", "alice-password")
        rename = lambda name: self.request("POST", "/api/auth/username", {"username": name}, cookie=token, csrf=csrf)
        self.assertEqual(rename("ADMIN")[1]["error"], "用户名已被使用")
        self.assertEqual(rename("a")[0], 400)
        self.assertEqual(rename("小爱")[1]["user"]["username"], "小爱")
        self.assertEqual(self.hub.app(alice).owner, "小爱")  # runtime log lines follow the new name
        self.login("小爱", "alice-password")
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "alice", "password": "alice-password"})[0], 401)

    def test_everything_but_login_needs_a_session(self):
        self.assertEqual(self.request("GET", "/api/mode")[1], {
            "mode": "hosted", "setup": False, "speed": 1.0,
            "register": {"open": True, "invite": True, "email": False},
            "oauth": {"enabled": False, "linuxdo": False},
        })
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/api/mode", host="evil.example")[0], 403)

    def test_admin_sets_job_limits_and_sees_everyones_jobs(self):
        token, csrf = self.login("admin", "admin-password")
        alice = self.hub.accounts.create_user("alice", "alice-password")
        post = lambda path, body: self.request("POST", path, body, cookie=token, csrf=csrf)
        settings = self.request("GET", "/api/admin/settings", cookie=token)[1]
        self.assertEqual((settings["max_jobs"], settings["zhs_parallel_study"]), (4, False))
        self.assertEqual(post("/api/admin/settings", {"max_jobs": 2})[1], dict(settings, max_jobs=2))
        self.assertFalse(self.hub.app(alice).zhs_parallel())
        self.assertTrue(post("/api/admin/settings", {"zhs_parallel_study": True})[1]["zhs_parallel_study"])
        self.assertTrue(self.hub.app(alice).zhs_parallel())
        post("/api/admin/settings", {"zhs_parallel_study": False})
        # The Zhihuishu answer pace is the admin's call for the whole site; people only see it.
        self.assertEqual(settings["answer_pace"], "steady")
        alice_token, alice_csrf = self.login("alice", "alice-password")
        self.assertEqual(post("/api/admin/settings", {"answer_pace": "turbo"})[0], 400)
        self.assertEqual(post("/api/admin/settings", {"answer_pace": "fast"})[1]["answer_pace"], "fast")
        mine = self.request("GET", "/api/settings", cookie=alice_token)[1]
        self.assertEqual((mine["pace"], mine["pace_locked"]), ("fast", True))
        status, reply, _, _ = self.request("POST", "/api/settings/pace", {"pace": "steady"}, cookie=alice_token, csrf=alice_csrf)
        self.assertEqual((status, self.hub.app(alice).answer_pace()), (403, "fast"))
        post("/api/admin/settings", {"answer_pace": "steady"})
        self.assertEqual(self.hub.app(alice).answer_pace(), "steady")
        self.assertEqual(self.hub.job_limit(alice), 2)
        self.assertEqual(post("/api/admin/users/%s/limit" % alice, {"max_jobs": 6})[0], 200)
        self.assertEqual(self.hub.job_limit(alice), 6)
        self.assertEqual(post("/api/admin/users/%s/limit" % alice, {"max_jobs": ""})[0], 200)
        self.assertEqual(self.hub.job_limit(alice), 2)
        self.assertEqual(post("/api/admin/settings", {"max_jobs": 0})[0], 400)
        app = self.hub.app(alice)
        app.jobs = {"j1": {"id": "j1", "kind": "study", "title": "自动学习", "course": "c", "course_name": "课",
                           "platform": "zhs", "state": "queued", "summary": "", "started": 1, "ended": None,
                           "lines": [], "cancel": threading.Event()}}
        admin_app = self.hub.app(self.request("GET", "/api/auth/me", cookie=token)[1]["user"]["id"])
        admin_app.jobs = {"mine": dict(app.jobs["j1"], id="mine", cancel=threading.Event())}   # under 我的, not 全站
        people = self.request("GET", "/api/admin/jobs", cookie=token)[1]["people"]
        admin_app.jobs = {}
        self.assertEqual([(u["username"], u["limit"], [j["state"] for j in u["jobs"]]) for u in people], [("alice", 2, ["queued"])])
        self.assertEqual(post("/api/admin/users/%s/jobs/j1/pause" % alice, {})[0], 200)
        self.assertEqual(app.jobs["j1"]["state"], "paused")
        alice_token, alice_csrf = self.login("alice", "alice-password")   # people order their own jobs too
        self.assertEqual(self.request("POST", "/api/jobs/continue", {"id": "j1"}, cookie=alice_token, csrf=alice_csrf)[0], 200)
        self.assertNotEqual(app.jobs["j1"]["state"], "paused")
        self.assertEqual(post("/api/admin/users/%s/jobs/j1/stop" % alice, {})[0], 200)
        self.assertTrue(app.jobs["j1"]["cancel"].is_set())
        status, text, _, _ = self.request("GET", "/api/admin/logs?kind=audit&from=%d&to=%d" % (time.time() - 3600, time.time() + 60), cookie=token)
        self.assertEqual(status, 200)
        self.assertIn("admin:limit", text)   # the limit changes above were recorded
        self.assertEqual(self.request("GET", "/api/admin/logs?kind=app&from=x&to=1", cookie=token)[0], 400)
        # A user cannot reach any of it.
        user_token, user_csrf = self.login("alice", "alice-password")
        self.assertEqual(self.request("POST", "/api/admin/settings", {"max_jobs": 20},
                                      cookie=user_token, csrf=user_csrf)[0], 403)

    def test_admin_state_and_events_report_site_job_count(self):
        import socket
        token, _ = self.login("admin", "admin-password")
        alice = self.hub.accounts.create_user("alice", "alice-password")
        alice_token, _ = self.login("alice", "alice-password")
        self.assertEqual(self.request("GET", "/api/state", cookie=token)[1]["site_jobs"], 0)
        self.assertNotIn("site_jobs", self.request("GET", "/api/state", cookie=alice_token)[1])

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(("GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s=%s\r\n\r\n" % (self.port, COOKIE, token)).encode())
        self.assertIn(b"200", sock.recv(4096))

        alice_app = self.hub.app(alice)
        admin_app = self.hub.app(self.admin_id)
        job = {"id": "j1", "kind": "study", "title": "自动学习", "course": "c", "course_name": "课",
               "platform": "zhs", "state": "running", "summary": "", "started": 1, "ended": None,
               "lines": [], "cancel": threading.Event()}
        alice_app.jobs["j1"] = job
        alice_app.publish({"type": "job", "id": "j1", "state": "running"})
        self.assertEqual(self.request("GET", "/api/state", cookie=token)[1]["site_jobs"], 1)
        self.assertIn(b'"type": "site_jobs", "count": 1', sock.recv(4096))

        # The admin's own jobs live in jobs, not site_jobs (no double-counting).
        admin_app.jobs["mine"] = dict(job, id="mine", cancel=threading.Event())
        admin_app.publish({"type": "job", "id": "mine", "state": "running"})
        self.assertEqual(self.request("GET", "/api/state", cookie=token)[1]["site_jobs"], 1)

        alice_app.jobs.pop("j1", None)
        alice_app.publish({"type": "job", "id": "j1", "state": "done"})
        self.assertEqual(self.request("GET", "/api/state", cookie=token)[1]["site_jobs"], 0)
        self.assertIn(b'"type": "site_jobs", "count": 0', sock.recv(4096))

    def test_admin_state_and_events_report_open_report_count(self):
        import socket
        from core.issue_check import build_issue_check, make_finding

        alice_id = self.hub.accounts.create_user("alice", "alice-password")
        admin_tok, admin_csrf = self.login("admin", "admin-password")
        alice_tok, alice_csrf = self.login("alice", "alice-password")
        self.assertEqual(self.request("GET", "/api/state", cookie=admin_tok)[1]["open_reports"], 0)
        self.assertNotIn("open_reports", self.request("GET", "/api/state", cookie=alice_tok)[1])

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(("GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s=%s\r\n\r\n" % (self.port, COOKIE, admin_tok)).encode())
        self.assertIn(b"200", sock.recv(4096))

        job = {"id": "jobcount1", "kind": "study", "title": "自动学习", "course": "c1", "course_name": "大学英语",
               "platform": "mooc", "state": "done", "summary": "", "started": 1.0, "ended": 2.0, "lines": [], "progress": {}}
        job["issue_check"] = build_issue_check(job, findings=[make_finding("unknown_type", name="互动环节", kind="h5_lab")],
                                               course_meta={"type": "AI优课", "kind": "mooc", "progress": 50})
        self.hub.app(alice_id).history.insert(0, job)
        self.hub.record_run(alice_id, job["issue_check"], {"job_id": job["id"], "platform": "mooc", "course_id": job["course"], "course_name": job["course_name"], "state": "done", "story": {}})
        rid = self.request("POST", "/api/reports", {"job_id": "jobcount1", "note": "补充说明"}, cookie=alice_tok, csrf=alice_csrf)[1]["id"]
        self.assertIn(b'"type": "open_reports", "count": 1', sock.recv(4096))
        self.assertEqual(self.request("GET", "/api/state", cookie=admin_tok)[1]["open_reports"], 1)

        # 处理中 is no longer waiting for a first look.
        self.request("POST", f"/api/admin/reports/{rid}/status", {"status": "fixing"}, cookie=admin_tok, csrf=admin_csrf)
        self.assertIn(b'"type": "open_reports", "count": 0', sock.recv(4096))
        self.assertEqual(self.request("GET", "/api/state", cookie=admin_tok)[1]["open_reports"], 0)

        self.request("POST", f"/api/admin/reports/{rid}/status", {"status": "open"}, cookie=admin_tok, csrf=admin_csrf)
        self.assertIn(b'"type": "open_reports", "count": 1', sock.recv(4096))
        self.request("POST", f"/api/admin/reports/{rid}/delete", {}, cookie=admin_tok, csrf=admin_csrf)
        self.assertIn(b'"type": "open_reports", "count": 0', sock.recv(4096))

    def test_admin_default_model_is_live_private_and_survives_restart(self):
        from core.ai_config import AIConfig, DEFAULT_PROFILE_ID, default_config
        token, csrf = self.login("admin", "admin-password")
        alice = self.hub.accounts.create_user("alice", "alice-password")
        bob = self.hub.accounts.create_user("bob", "bob-password")
        app = self.hub.app(alice)
        other = self.hub.app(bob)
        custom = AIConfig("https://private.example/v1", "personal", "personal-secret")
        profile_id = other.store.save_ai_profile(custom)
        other.store.activate_ai_profile(profile_id)
        old = app.store.ai_config()
        app.store.save_ai_health(old, "ok")
        initial = self.request("GET", "/api/admin/settings", cookie=token)[1]["default_model"]
        self.assertEqual(initial["model"], default_config().model)
        self.assertNotIn("api_key", initial)
        form = {"provider_name": "站点服务", "base_url": "https://site.example/v1",
                "model": "site-model", "api_key": "sk-site-private-12345678", "api_format": "responses"}
        self.detected = "responses"
        status, result, _, _ = self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(result["default_model"]["key_hint"], "sk-…5678")
        self.assertNotIn(form["api_key"], json.dumps(result))
        # No intervening HTTP request: queued jobs resolve the new default themselves.
        self.assertEqual(app.store.ai_config(), AIConfig(**form))
        # The admin's test counts for every user: nobody sees an untested default.
        self.assertEqual(app.store.ai_health(app.store.ai_config())["status"], "ok")
        self.assertEqual(result["default_model"]["health"], "ok")
        self.assertEqual(result["default_model"]["source"], "site")
        self.assertEqual(other.store.ai_config(), custom)
        self.assertEqual(other.store.ai_profiles()[0].id, DEFAULT_PROFILE_ID)
        self.assertEqual(other.store.ai_profiles()[0].config, AIConfig(**form))
        self.assertFalse(other.store.ai_profiles()[0].active)
        late = self.hub.accounts.create_user("late", "late-password")
        self.assertEqual(self.hub.app(late).store.ai_config(), AIConfig(**form))
        restarted = Hub(self.hub.data, self.hub.public_url, key=self.hub.key)
        self.assertEqual(restarted.app(alice).store.ai_config(), AIConfig(**form))
        self.assertEqual(restarted.app(bob).store.ai_config(), custom)
        public = self.request("GET", "/api/settings", cookie=token)[1]
        self.assertNotIn(form["api_key"], json.dumps(public))
        self.assertFalse(public["models"][0]["deletable"])
        for path in self.hub.data.rglob("*"):
            if path.is_file():
                self.assertNotIn(form["api_key"].encode(), path.read_bytes(), str(path))
        self.assertEqual(self.hub.site_store.path.stat().st_mode & 0o777, 0o600)
        self.assertIn("admin:settings", (self.hub.data / "audit.log").read_text())
        # Blank keys retain the server-side value, not the masked hint from GET.
        form.update(model="replacement", api_key="  ")
        self.assertEqual(self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)[0], 200)
        self.assertEqual(app.store.ai_config().api_key, "sk-site-private-12345678")
        self.assertEqual(app.store.ai_config().model, "replacement")
        self.assertEqual(old.model, default_config().model)  # clients already running keep their snapshot
        form.update(api_format="auto", api_key="")
        self.assertEqual(self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)[0], 200)
        def detect(client):
            client.config.api_format = "responses"
        with patch("web.preferences.AIClient.check_connection", detect):
            self.assertEqual(app.preferences.test_model(DEFAULT_PROFILE_ID)["health"], "ok")
        self.assertEqual(app.store.ai_config().api_format, "responses")
        self.assertEqual(app.store.ai_health(app.store.ai_config())["status"], "ok")

    def test_default_model_is_tested_before_it_is_saved(self):
        token, csrf = self.login("admin", "admin-password")
        alice = self.hub.accounts.create_user("alice", "alice-password")
        app = self.hub.app(alice)
        before = self.hub.default_model()
        form = {"base_url": "https://broken.example/v1", "model": "m", "api_key": "sk-broken-key"}
        self.connect_error = "401 Unauthorized"
        status, result, _, _ = self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)
        self.assertEqual(status, 400)
        self.assertIn("401 Unauthorized", json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.hub.default_model(), before)
        self.assertEqual(app.store.ai_config(), before)
        # Testing the live default records the outcome for the site, and users see it.
        status, result, _, _ = self.request("POST", "/api/admin/default-model/test", {}, cookie=token, csrf=csrf)
        self.assertEqual((status, result["health"]), (200, "error"))
        self.assertEqual(app.store.ai_health(app.store.ai_config())["status"], "error")
        self.connect_error = None
        self.assertEqual(self.request("POST", "/api/admin/default-model/test", {}, cookie=token, csrf=csrf)[1]["health"], "ok")
        self.assertEqual(app.store.ai_health(app.store.ai_config())["status"], "ok")
        # A saved site default can be withdrawn back to the built-in one.
        self.assertEqual(self.request("POST", "/api/admin/settings", {"default_model": dict(form, base_url="https://ok.example/v1")},
                                      cookie=token, csrf=csrf)[0], 200)
        settings = self.request("GET", "/api/admin/settings", cookie=token)[1]
        self.assertEqual((settings["default_model"]["source"], settings["builtin_available"]), ("site", True))
        self.assertEqual(app.store.ai_config().base_url, "https://ok.example/v1")
        status, settings, _, _ = self.request("POST", "/api/admin/settings", {"default_model": None}, cookie=token, csrf=csrf)
        self.assertEqual((status, settings["default_model"]["source"]), (200, "builtin"))
        self.assertEqual(app.store.ai_config(), before)

    def test_blank_key_is_not_sent_to_a_new_host(self):
        token, csrf = self.login("admin", "admin-password")
        path = "/api/admin/settings"
        before = self.hub.default_model()
        form = {"base_url": "https://other.example/v1", "model": "m", "api_key": ""}
        status, result, _, _ = self.request("POST", path, {"default_model": form}, cookie=token, csrf=csrf)
        self.assertEqual(status, 400)
        self.assertIn("API Key", result["error"] if isinstance(result, dict) else result)
        self.assertEqual(self.hub.default_model(), before)
        # Same host, different path and model: the saved key is kept.
        form.update(base_url="https://mochif.com/v2", model="other")
        self.assertEqual(self.request("POST", path, {"default_model": form}, cookie=token, csrf=csrf)[0], 200)
        self.assertEqual(self.hub.default_model().api_key, "test-shared-key")

    def test_without_shared_key_there_is_no_builtin_until_admin_sets_one(self):
        from core.ai_config import DEFAULT_PROFILE_ID
        token, csrf = self.login("admin", "admin-password")
        alice = self.hub.accounts.create_user("alice", "alice-password")
        with patch.dict(os.environ, {"STUDIA_DEFAULT_API_KEY": ""}):
            self.assertIsNone(self.hub.app(alice).store.ai_config())
            self.assertEqual(self.hub.app(alice).store.ai_profiles(), [])
            self.assertIsNone(self.request("GET", "/api/admin/settings", cookie=token)[1]["default_model"])
            form = {"base_url": "https://site.example/v1", "model": "m", "api_key": ""}
            self.assertEqual(self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)[0], 400)
            form["api_key"] = "sk-site-key"
            self.assertEqual(self.request("POST", "/api/admin/settings", {"default_model": form}, cookie=token, csrf=csrf)[0], 200)
            profile = self.hub.app(alice).store.ai_profiles()[0]
            self.assertEqual((profile.id, profile.config.api_key, profile.active), (DEFAULT_PROFILE_ID, "sk-site-key", True))

    def test_default_model_permissions_and_validation(self):
        from core.ai_config import DEFAULT_PROFILE_ID
        token, csrf = self.login("admin", "admin-password")
        self.hub.accounts.create_user("alice", "alice-password")
        user, user_csrf = self.login("alice", "alice-password")
        path = "/api/admin/settings"
        form = {"base_url": "https://site.example/v1", "model": "test", "api_key": "private-key"}
        self.assertEqual(self.request("GET", path)[0], 401)
        self.assertEqual(self.request("GET", path, cookie=user)[0], 403)
        self.assertEqual(self.request("POST", path, {"default_model": form}, cookie=user, csrf=user_csrf)[0], 403)
        self.assertEqual(self.request("POST", path, {"default_model": form}, cookie=token)[0], 403)
        before = self.hub.default_model()
        for invalid in ([], "x", {}, dict(form, model=" "), dict(form, model=12), dict(form, api_key=None),
                        dict(form, base_url="http://example.com/v1"), dict(form, base_url="https://example.com/v1?key=secret")):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("POST", path, {"default_model": invalid, "max_jobs": 2}, cookie=token, csrf=csrf)[0], 400)
                self.assertEqual(self.hub.default_model(), before)
                self.assertEqual(self.hub.default_job_limit(), 4)
        for suffix, body in (("", form), ("/delete", {})):
            self.assertEqual(self.request("POST", "/api/settings/models/" + DEFAULT_PROFILE_ID + suffix,
                                          body, cookie=user, csrf=user_csrf)[0], 400)
        # Reading a failed save never creates a site secret or replaces the built-in fallback.
        self.assertFalse(self.hub.site_store.path.exists())

    def test_login_cookie_csrf_and_logout(self):
        status, _, token, header = self.request("POST", "/api/auth/login", {"username": "ADMIN", "password": "admin-password"})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=Lax", header)
        me = self.request("GET", "/api/auth/me", cookie=token)[1]
        self.assertEqual(me["user"]["role"], "admin")
        self.assertEqual(self.request("POST", "/api/auth/logout", {}, cookie=token)[0], 403)
        self.assertEqual(self.request("POST", "/api/auth/logout", {}, cookie=token, csrf=me["csrf"])[0], 200)
        self.assertEqual(self.request("GET", "/api/state", cookie=token)[0], 401)

    def test_login_accepts_username_or_bound_email(self):
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.set_email(alice, "Alice@Example.com")
        self.hub.accounts.create_user("nomail", "nomail-password")

        for body in (
            {"username": "alice", "password": "alice-password"},
            {"username": "alice@example.com", "password": "alice-password"},
            {"login": "ALICE@EXAMPLE.COM", "password": "alice-password"},
        ):
            with self.subTest(body=body):
                status, payload, token, _ = self.request("POST", "/api/auth/login", body)
                self.assertEqual(status, 200)
                self.assertEqual(payload["user"]["username"], "alice")
                self.assertEqual(self.request("GET", "/api/auth/me", cookie=token)[1]["user"]["id"], alice)

        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "alice@example.com", "password": "wrong"})[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "ghost@example.com", "password": "alice-password"})[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "", "password": "nomail-password"})[0], 401)

        self.hub.accounts.set_email(alice, "new@example.com")
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "alice@example.com", "password": "alice-password"})[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "new@example.com", "password": "alice-password"})[0], 200)

        self.hub.accounts.set_disabled(alice, True)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "new@example.com", "password": "alice-password"})[0], 403)

    def test_account_login_throttle_is_shared_between_username_and_email(self):
        self.hub.trust_proxy = True
        alice = self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.set_email(alice, "alice@example.com")
        for i in range(15):
            self.assertEqual(self.login_from("192.0.2.%d" % i, "alice", "nope"), 401)
        for i in range(15, 30):
            self.assertEqual(self.login_from("192.0.2.%d" % i, "ALICE@example.com", "nope"), 401)
        self.assertEqual(self.login_from("192.0.2.99", "alice", "nope"), 429)
        self.assertEqual(self.login_from("192.0.2.100", "alice@example.com", "nope"), 429)

    def test_repeated_failures_lock_the_login(self):
        for _ in range(5):
            self.assertEqual(self.request("POST", "/api/auth/login", {"username": "admin", "password": "nope"})[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "admin", "password": "admin-password"})[0], 429)

    def test_invite_registration_is_single_use(self):
        token, csrf = self.login("admin", "admin-password")
        code = self.request("POST", "/api/admin/invites", {"days": 3}, cookie=token, csrf=csrf)[1]["code"]
        status, payload, new_token, _ = self.request("POST", "/api/auth/register",
                                                     {"invite": code.lower(), "username": "alice", "password": "alice-password"})
        self.assertEqual((status, payload["user"]["role"]), (200, "user"))
        self.assertTrue(new_token)
        again = self.request("POST", "/api/auth/register", {"invite": code, "username": "bob", "password": "bob-password"})
        self.assertEqual(again[0], 400)
        invites = self.request("GET", "/api/admin/invites", cookie=token)[1]["invites"]
        self.assertEqual(invites[0]["state"], "used")

    def registration(self, token, csrf, **rules):
        return self.request("POST", "/api/admin/settings", {"registration": rules}, cookie=token, csrf=csrf)

    def test_registration_starts_as_before_invite_only(self):
        self.assertEqual(self.request("GET", "/api/mode")[1]["register"], {"open": True, "invite": True, "email": False})
        status, reply, _, _ = self.request("POST", "/api/auth/register", {"username": "alice", "password": "alice-password"})
        self.assertEqual((status, reply["error"]), (400, "邀请码无效或已过期"))

    def test_closed_registration_turns_away_even_a_valid_invite(self):
        token, csrf = self.login("admin", "admin-password")
        code = self.request("POST", "/api/admin/invites", {"days": 3}, cookie=token, csrf=csrf)[1]["code"]
        self.assertEqual(self.registration(token, csrf, open=False)[1]["registration"], {"open": False, "invite": True, "email": False})
        self.assertFalse(self.request("GET", "/api/mode")[1]["register"]["open"])
        status, reply, _, _ = self.request("POST", "/api/auth/register", {"invite": code, "username": "alice", "password": "alice-password"})
        self.assertEqual((status, reply["error"]), (403, "现在不开放注册"))
        self.assertEqual(self.request("POST", "/api/auth/register/code", {"email": "a@example.com"})[0], 403)
        self.assertEqual(self.request("GET", "/api/admin/invites", cookie=token)[1]["invites"][0]["state"], "open")

    def test_registration_rules_only_admins_change_and_only_as_booleans(self):
        token, csrf = self.login("admin", "admin-password")
        self.assertEqual(self.registration(token, csrf, open="no")[0], 400)
        self.assertEqual(self.registration(token, csrf, anyone=True)[0], 400)
        self.hub.accounts.create_user("bob", "bob-password")
        bob_token, bob_csrf = self.login("bob", "bob-password")
        self.assertEqual(self.registration(bob_token, bob_csrf, open=False)[0], 403)
        self.assertTrue(self.hub.registration()["open"])

    def test_open_registration_without_invites(self):
        token, csrf = self.login("admin", "admin-password")
        self.registration(token, csrf, invite=False)
        status, reply, new_token, _ = self.request("POST", "/api/auth/register", {"username": "alice", "password": "alice-password"})
        self.assertEqual((status, reply["user"]["username"]), (200, "alice"))
        self.assertTrue(new_token)
        self.assertEqual(self.request("POST", "/api/auth/register", {"username": "Alice", "password": "other-password"})[1]["error"], "用户名已被使用")

    def test_registration_with_a_mailed_code_binds_the_email(self):
        token, csrf = self.login("admin", "admin-password")
        status, reply, _, _ = self.registration(token, csrf, invite=False, email=True)
        self.assertEqual(status, 400)
        self.assertIn("先配置邮件服务", reply["error"])
        sent = self.mail_ready()
        self.assertEqual(self.registration(token, csrf, invite=False, email=True)[1]["registration"]["email"], True)
        self.assertIn("先关掉", self.request("POST", "/api/admin/settings", {"smtp": None}, cookie=token, csrf=csrf)[1]["error"])
        form = {"username": "alice", "password": "alice-password", "email": "Alice@Example.com"}
        register = lambda **extra: self.request("POST", "/api/auth/register", dict(form, **extra))
        self.assertEqual(register(code="123456")[1]["error"], "请先给邮箱发送验证码")
        code_for = lambda email: self.request("POST", "/api/auth/register/code", {"email": email})
        self.assertEqual(code_for("not-an-email")[0], 400)
        self.assertEqual(code_for("Alice@Example.com")[0], 200)
        self.assertEqual(code_for("alice@example.com")[0], 429)  # one a minute per address
        code = re.search(r"\d{6}", sent[0]["Subject"]).group()
        self.assertIn("完成注册", sent[0].get_body(("html",)).get_content())
        self.assertEqual(register(code="000000" if code != "000000" else "111111")[1]["error"], "验证码不正确")
        self.hub.accounts.create_user("alice", "someone-else")
        self.assertEqual(register(code=code)[1]["error"], "用户名已被使用")  # the code is still good
        status, reply, _, _ = register(code=code, username="alice2")
        self.assertEqual((status, reply["user"]["email"]), (200, "Alice@Example.com"))
        self.assertEqual(register(code=code, username="alice3")[1]["error"], "请先给邮箱发送验证码")  # used up
        self.assertEqual(code_for("ALICE@example.com")[1]["error"], "这个邮箱已经注册过了")

    def test_admin_nudges_the_animation_speed_for_everyone(self):
        self.assertEqual(self.request("GET", "/api/mode")[1]["speed"], 1.0)
        token, csrf = self.login("admin", "admin-password")
        post = lambda speed: self.request("POST", "/api/admin/settings", {"ui_speed": speed}, cookie=token, csrf=csrf)
        self.assertEqual(post(1.3000000001)[1]["ui_speed"], 1.3)  # kept to one decimal, as the stepper shows it
        self.assertEqual(self.request("GET", "/api/mode")[1]["speed"], 1.3)  # every page, signed in or not
        for bad in (0.4, 2.1, "fast", True, None):
            self.assertEqual(post(bad)[0], 400)
        self.assertEqual(self.hub.ui_speed(), 1.3)
        self.hub.accounts.create_user("bob", "bob-password")
        bob_token, bob_csrf = self.login("bob", "bob-password")
        self.assertEqual(self.request("POST", "/api/admin/settings", {"ui_speed": 2.0}, cookie=bob_token, csrf=bob_csrf)[0], 403)

    def test_last_seen_counts_cookie_visits_not_only_password_logins(self):
        token, csrf = self.login("admin", "admin-password")
        code = self.request("POST", "/api/admin/invites", {"days": 3}, cookie=token, csrf=csrf)[1]["code"]
        alice = self.request("POST", "/api/auth/register",
                             {"invite": code, "username": "alice", "password": "alice-password"})[2]
        self.request("GET", "/api/auth/me", cookie=alice)
        seen = {u["username"]: u["last_login"] for u in self.request("GET", "/api/admin/users", cookie=token)[1]["users"]}
        self.assertIsNotNone(seen["alice"])

    def test_users_cannot_see_each_others_data(self):
        self.hub.accounts.create_user("alice", "alice-password")
        self.hub.accounts.create_user("bob", "bob-password")
        alice, alice_csrf = self.login("alice", "alice-password")
        bob, _ = self.login("bob", "bob-password")
        status = self.request("POST", "/api/settings/models", {"provider_name": "Alice 私有", "base_url": "https://a.example/v1",
                                                               "model": "m", "api_key": "sk-alice-secret-0001"},
                              cookie=alice, csrf=alice_csrf)[0]
        self.assertEqual(status, 200)
        alice_models = [m["provider"] for m in self.request("GET", "/api/settings", cookie=alice)[1]["models"]]
        bob_models = [m["provider"] for m in self.request("GET", "/api/settings", cookie=bob)[1]["models"]]
        self.assertIn("Alice 私有", alice_models)
        self.assertNotIn("Alice 私有", bob_models)
        uids = {u["username"]: u["id"] for u in self.hub.accounts.users()}
        self.assertNotEqual(self.hub.app(uids["alice"]).store.directory, self.hub.app(uids["bob"]).store.directory)
        self.assertEqual(self.request("GET", "/api/admin/users", cookie=bob)[0], 403)

    def test_user_settings_are_encrypted_on_disk(self):
        self.hub.accounts.create_user("alice", "alice-password")
        alice, csrf = self.login("alice", "alice-password")
        self.request("POST", "/api/settings/models", {"provider_name": "私有", "base_url": "https://a.example/v1",
                                                      "model": "m", "api_key": "sk-alice-secret-0001"}, cookie=alice, csrf=csrf)
        files = list((self.hub.data / "users").rglob("settings*"))
        self.assertEqual([f.name for f in files], ["settings.enc"])
        self.assertNotIn("sk-alice-secret", files[0].read_text())
        self.assertEqual(oct(files[0].stat().st_mode & 0o777), "0o600")

    def test_audit_log_records_sign_ins_and_admin_actions_without_secrets(self):
        self.request("POST", "/api/auth/login", {"username": "admin", "password": "not-it"})
        token, csrf = self.login("admin", "admin-password")
        self.request("POST", "/api/admin/invites", {"days": 1}, cookie=token, csrf=csrf)
        lines = [json.loads(l) for l in (self.hub.data / "audit.log").read_text().splitlines()]
        self.assertEqual([(l["action"], l["ok"]) for l in lines], [("login", False), ("login", True), ("admin:invites", True)])
        self.assertNotIn("not-it", (self.hub.data / "audit.log").read_text())
        self.assertEqual(oct((self.hub.data / "audit.log").stat().st_mode & 0o777), "0o600")
        status, _, _, _ = self.request("GET", "/api/mode")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/mode", headers={"Host": "127.0.0.1:%d" % self.port})
        self.assertEqual(conn.getresponse().getheader("X-Frame-Options"), "DENY")
        conn.close()

    def test_disabled_user_is_signed_out_immediately(self):
        uid = self.hub.accounts.create_user("alice", "alice-password")
        alice, _ = self.login("alice", "alice-password")
        token, csrf = self.login("admin", "admin-password")
        self.assertEqual(self.request("POST", "/api/admin/users/%s/disable" % uid, {}, cookie=token, csrf=csrf)[0], 200)
        self.assertEqual(self.request("GET", "/api/state", cookie=alice)[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "alice", "password": "alice-password"})[0], 403)
        self.assertEqual(self.request("POST", "/api/admin/users/%s/disable" % self.admin_id, {}, cookie=token, csrf=csrf)[0], 400)

    def test_oauth_callback_nonce_is_single_use_and_bound_to_its_user(self):
        url = self.hub.oauth_url(self.admin_id, "mooc", here=True)
        self.assertIn("redirect=http%3A%2F%2F127.0.0.1", url)
        nonce = url.rsplit("%2F", 1)[1]
        with patch.object(Login, "finish_browser") as finish:
            status, page, _, _ = self.request("GET", "/oauth/callback/%s?token=abc" % nonce)
            self.assertEqual(status, 200)
            self.assertNotIn("abc", page)
            self.assertIn("url=http://127.0.0.1", page)  # back to Studia by itself: WeChat has no tab to close
            self.assertIn("#/login/mooc", page)
            for _ in range(50):
                if finish.called:
                    break
                time.sleep(0.01)
            finish.assert_called_once_with("mooc", "abc")
            self.assertEqual(self.request("GET", "/oauth/callback/%s?token=abc" % nonce)[0], 400)
        other = self.hub.accounts.create_user("alice", "alice-password")
        alice, _ = self.login("alice", "alice-password")
        nonce = self.hub.oauth_url(other, "mooc").rsplit("%2F", 1)[1]
        admin, _ = self.login("admin", "admin-password")
        self.assertEqual(self.request("GET", "/oauth/callback/%s?token=abc" % nonce, cookie=admin)[0], 400)

    def test_oauth_callback_in_a_tab_of_its_own_leaves_studia_to_the_tab_that_opened_it(self):
        nonce = self.hub.oauth_url(self.admin_id, "mooc").rsplit("%2F", 1)[1]
        with patch.object(Login, "finish_browser"):
            status, page, _, _ = self.request("GET", "/oauth/callback/%s?token=abc" % nonce)
        self.assertEqual(status, 200)
        self.assertNotIn("http-equiv=refresh", page)  # it would turn the SSO tab into a second Studia
        self.assertNotIn("返回 Studia", page)
        self.assertIn("可以关闭这个页面", page)

    def test_login_start_records_whether_the_page_goes_to_the_sso_itself(self):
        token, csrf = self.login("admin", "admin-password")
        for body, here in (({"here": True}, True), ({}, False)):
            status, started, _, _ = self.request("POST", "/api/platforms/mooc/login", body, cookie=token, csrf=csrf)
            self.assertEqual(status, 200)
            nonce = started["open"].rsplit("%2F", 1)[1]
            self.assertIs(self.hub.pending_oauth[nonce][3], here)

    # ------------------------------------------------------------ Linux DO OAuth

    def http_call(self, method, path, body=None, cookies=None, csrf=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Host": "127.0.0.1:%d" % self.port}
        if cookies:
            headers["Cookie"] = "; ".join("%s=%s" % (k, v) for k, v in cookies.items() if v)
        if csrf:
            headers["X-Studia-CSRF"] = csrf
        data = json.dumps(body) if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode()
        return response.status, payload, response.headers

    @staticmethod
    def _cookies_from(headers):
        parsed = {}
        for line in headers.get_all("Set-Cookie") or []:
            pair = line.split(";", 1)[0]
            if "=" in pair:
                name, value = pair.split("=", 1)
                parsed[name.strip()] = value.strip()
        return parsed

    def _enable_linuxdo(self):
        token, csrf = self.login("admin", "admin-password")
        status, reply, _, _ = self.request(
            "POST", "/api/admin/settings",
            {"oauth": {"linuxdo": {"client_id": "ld-client-id", "client_secret": "ld-secret-123456"}, "enabled": True}},
            cookie=token, csrf=csrf,
        )
        self.assertEqual(status, 200)
        return token, csrf, reply["oauth"]

    def test_admin_manages_oauth_master_switch_and_linuxdo_credentials(self):
        token, csrf = self.login("admin", "admin-password")
        post = lambda oauth: self.request("POST", "/api/admin/settings", {"oauth": oauth}, cookie=token, csrf=csrf)
        # Cannot turn on the master switch until Linux DO is configured.
        self.assertEqual(post({"enabled": True})[0], 400)
        self.assertEqual(post({"enabled": "yes"})[0], 400)
        # Invalid enabled alongside valid credentials must not save partial state.
        self.assertEqual(post({"linuxdo": {"client_id": "cid", "client_secret": "csec-12345678"}, "enabled": "bad"})[0], 400)
        self.assertIsNone(self.hub.linuxdo())
        # Save credentials, secret is encrypted on disk and masked in responses.
        status, reply, _, _ = post({"linuxdo": {"client_id": "cid-1", "client_secret": "csec-12345678"}})
        self.assertEqual(status, 200)
        self.assertEqual(reply["oauth"]["linuxdo"], {"client_id": "cid-1", "secret_hint": "cse…5678", "api_base": ""})
        self.assertFalse(reply["oauth"]["enabled"])
        self.assertEqual(reply["oauth"]["callback_url"], "%s/auth/linuxdo/callback" % self.hub.public_url)
        self.assertNotIn(b"csec-12345678", (self.hub.data / "site" / "settings.enc").read_bytes())
        # Blank secret keeps existing value for same Client ID and allows updating api_base; bad api_base is rejected.
        self.assertEqual(post({"linuxdo": {"client_id": "cid-1", "client_secret": "", "api_base": "ftp://bad"}})[0], 400)
        upd = post({"linuxdo": {"client_id": "cid-1", "client_secret": "", "api_base": "https://studia.example/linuxdo-proxy/"}})
        self.assertEqual((upd[0], upd[1]["oauth"]["linuxdo"]["api_base"]), (200, "https://studia.example/linuxdo-proxy"))
        self.assertEqual(self.hub.linuxdo()["client_secret"], "csec-12345678")
        self.assertEqual(post({"linuxdo": {"client_id": "cid-2", "client_secret": ""}})[0], 400)
        # Master switch controls /api/mode and /api/auth/me without clearing credentials.
        self.assertEqual(post({"enabled": True})[1]["oauth"]["enabled"], True)
        self.assertEqual(self.request("GET", "/api/mode")[1]["oauth"], {"enabled": True, "linuxdo": True})
        self.assertEqual(self.request("GET", "/api/auth/me", cookie=token)[1]["oauth"], {"enabled": True, "linuxdo": True})
        self.assertEqual(post({"enabled": False})[1]["oauth"]["enabled"], False)
        self.assertEqual(self.request("GET", "/api/mode")[1]["oauth"], {"enabled": False, "linuxdo": False})
        self.assertIsNotNone(self.hub.linuxdo())
        # Clearing Linux DO turns off the master switch automatically.
        post({"enabled": True})
        cleared = post({"linuxdo": None})[1]["oauth"]
        self.assertEqual((cleared["enabled"], cleared["linuxdo"]), (False, None))
        # Regular members cannot change OAuth settings.
        self.hub.accounts.create_user("bob", "bob-password")
        bob_token, bob_csrf = self.login("bob", "bob-password")
        self.assertEqual(self.request("POST", "/api/admin/settings", {"oauth": {"enabled": True}},
                                      cookie=bob_token, csrf=bob_csrf)[0], 403)

    def test_linuxdo_auto_creates_passwordless_account_independent_of_registration_rules(self):
        token, csrf, _ = self._enable_linuxdo()
        # Close standard registration completely: Linux DO still works independently.
        self.registration(token, csrf, open=False)
        # Create an existing user with the same username to test collision suffixing.
        self.hub.accounts.create_user("neo", "existing-password")

        status, _, headers = self.http_call("GET", "/auth/linuxdo/start")
        self.assertEqual(status, 302)
        location = headers.get("Location")
        self.assertIn("https://connect.linux.do/oauth2/authorize?", location)
        self.assertIn("client_id=ld-client-id", location)
        self.assertIn("scope=user", location)
        state = re.search(r"state=([^&]+)", location)[1]
        oauth_cookie = self._cookies_from(headers)[web.hosting.OAUTH_STATE_COOKIE]
        self.assertEqual(oauth_cookie, state)

        profile = {"id": 4242, "username": "neo", "name": "Neo", "trust_level": 2, "active": True, "silenced": False}
        with patch("web.hosting.linuxdo_exchange", return_value=profile) as exchanged:
            cb_status, _, cb_headers = self.http_call(
                "GET", "/auth/linuxdo/callback?code=auth-code-1&state=%s" % state,
                cookies={web.hosting.OAUTH_STATE_COOKIE: oauth_cookie},
            )
        self.assertEqual(cb_status, 302)
        self.assertEqual(cb_headers.get("Location"), self.hub.public_url + "/")
        exchanged.assert_called_once()
        cb_cookies = self._cookies_from(cb_headers)
        self.assertEqual(cb_cookies[web.hosting.OAUTH_STATE_COOKIE], "")
        session_cookie = cb_cookies[COOKIE]
        self.assertTrue(session_cookie)

        me = self.request("GET", "/api/auth/me", cookie=session_cookie)[1]
        user = me["user"]
        self.assertEqual(user["username"], "neo_2")
        self.assertIsNone(user["email"])
        self.assertFalse(user["has_password"])
        self.assertEqual(user["linuxdo"], {"id": "4242", "username": "neo", "name": "Neo", "trust_level": 2})

        # Password login never works for an OAuth-only account, even with the internal sentinel.
        for guess in ("", "!", "existing-password"):
            self.assertEqual(self.request("POST", "/api/auth/login", {"username": "neo_2", "password": guess})[0], 401)
        # Cannot unbind Linux DO while passwordless (would lock the account out).
        self.assertEqual(self.request("POST", "/api/auth/linuxdo/unbind", {}, cookie=session_cookie, csrf=me["csrf"])[0], 400)

        # Signing in again with the same Linux DO id reuses the same user and updates trust_level/username.
        _, _, h2 = self.http_call("GET", "/auth/linuxdo/start")
        s2 = self._cookies_from(h2)[web.hosting.OAUTH_STATE_COOKIE]
        updated = dict(profile, username="neo_new", trust_level=3)
        with patch("web.hosting.linuxdo_exchange", return_value=updated):
            st2, _, cbh2 = self.http_call("GET", "/auth/linuxdo/callback?code=c2&state=%s" % s2,
                                          cookies={web.hosting.OAUTH_STATE_COOKIE: s2})
        self.assertEqual(st2, 302)
        me2 = self.request("GET", "/api/auth/me", cookie=self._cookies_from(cbh2)[COOKIE])[1]["user"]
        self.assertEqual(me2["id"], user["id"])
        self.assertEqual(me2["linuxdo"]["username"], "neo_new")
        self.assertEqual(me2["linuxdo"]["trust_level"], 3)

        # Disabled account is blocked from Linux DO login too.
        self.hub.disable(user["id"])
        _, _, h3 = self.http_call("GET", "/auth/linuxdo/start")
        s3 = self._cookies_from(h3)[web.hosting.OAUTH_STATE_COOKIE]
        with patch("web.hosting.linuxdo_exchange", return_value=updated):
            st3, body3, cbh3 = self.http_call("GET", "/auth/linuxdo/callback?code=c3&state=%s" % s3,
                                              cookies={web.hosting.OAUTH_STATE_COOKIE: s3})
        self.assertEqual(st3, 400)
        self.assertIn("已被停用", body3)
        self.assertNotIn(COOKIE, self._cookies_from(cbh3))

    def test_linuxdo_rejects_bad_state_inactive_silenced_and_disabled_master_switch(self):
        # Master switch off -> start returns 403 HTML page.
        status, body, _ = self.http_call("GET", "/auth/linuxdo/start")
        self.assertEqual(status, 403)
        self.assertIn("还没有开启", body)

        self._enable_linuxdo()
        _, _, h = self.http_call("GET", "/auth/linuxdo/start")
        state = self._cookies_from(h)[web.hosting.OAUTH_STATE_COOKIE]
        # Missing state cookie (Login CSRF defense) fails and consumes the state.
        st_csrf, body_csrf, _ = self.http_call("GET", "/auth/linuxdo/callback?code=x&state=%s" % state)
        self.assertEqual(st_csrf, 400)
        self.assertIn("失效", body_csrf)
        # Replaying the same state even with the right cookie fails.
        st_replay, _, _ = self.http_call("GET", "/auth/linuxdo/callback?code=x&state=%s" % state,
                                         cookies={web.hosting.OAUTH_STATE_COOKIE: state})
        self.assertEqual(st_replay, 400)

        # User cancelled authorization.
        _, _, h2 = self.http_call("GET", "/auth/linuxdo/start")
        s2 = self._cookies_from(h2)[web.hosting.OAUTH_STATE_COOKIE]
        st_cancel, body_cancel, _ = self.http_call("GET", "/auth/linuxdo/callback?error=access_denied&state=%s" % s2,
                                                   cookies={web.hosting.OAUTH_STATE_COOKIE: s2})
        self.assertEqual(st_cancel, 400)
        self.assertIn("取消", body_cancel)

        # Inactive or silenced Linux DO accounts are refused.
        for bad_profile, keyword in (
            ({"id": 7, "username": "dormant", "active": False, "silenced": False}, "未激活"),
            ({"id": 8, "username": "muted", "active": True, "silenced": True}, "禁言"),
        ):
            _, _, hx = self.http_call("GET", "/auth/linuxdo/start")
            sx = self._cookies_from(hx)[web.hosting.OAUTH_STATE_COOKIE]
            with patch("web.hosting.linuxdo_exchange", return_value=bad_profile):
                stx, bodyx, _ = self.http_call("GET", "/auth/linuxdo/callback?code=ok&state=%s" % sx,
                                               cookies={web.hosting.OAUTH_STATE_COOKIE: sx})
            self.assertEqual(stx, 400)
            self.assertIn(keyword, bodyx)

        # Linux DO unreachable: the page keeps the 502 instead of a misleading 400.
        _, _, hy = self.http_call("GET", "/auth/linuxdo/start")
        sy = self._cookies_from(hy)[web.hosting.OAUTH_STATE_COOKIE]
        unreachable = web.hosting.HttpError(502, "连不上 Linux DO，请检查服务器网络或在 OAuth 设置中填写反代地址")
        with patch("web.hosting.linuxdo_exchange", side_effect=unreachable):
            sty, bodyy, _ = self.http_call("GET", "/auth/linuxdo/callback?code=ok&state=%s" % sy,
                                           cookies={web.hosting.OAUTH_STATE_COOKIE: sy})
        self.assertEqual(sty, 502)
        self.assertIn("连不上 Linux DO", bodyy)

    def test_existing_account_can_bind_login_and_unbind_linuxdo(self):
        self._enable_linuxdo()
        alice_id = self.hub.accounts.create_user("alice", "alice-password")
        bob_id = self.hub.accounts.create_user("bob", "bob-password")
        alice_token, alice_csrf = self.login("alice", "alice-password")
        bob_token, bob_csrf = self.login("bob", "bob-password")

        # Start bind (CSRF-protected POST).
        status, reply, headers = self.http_call("POST", "/api/auth/linuxdo/bind", {},
                                                cookies={COOKIE: alice_token}, csrf=alice_csrf)
        self.assertEqual(status, 200)
        self.assertIn("https://connect.linux.do/oauth2/authorize?", reply["url"])
        state = self._cookies_from(headers)[web.hosting.OAUTH_STATE_COOKIE]

        profile = {"id": 9901, "username": "alice_ld", "name": "Alice", "trust_level": 3, "active": True, "silenced": False}
        # Wrong session on callback cannot hijack the bind.
        with patch("web.hosting.linuxdo_exchange", return_value=profile):
            st_wrong, body_wrong, _ = self.http_call(
                "GET", "/auth/linuxdo/callback?code=ok&state=%s" % state,
                cookies={COOKIE: bob_token, web.hosting.OAUTH_STATE_COOKIE: state},
            )
        self.assertEqual(st_wrong, 400)
        self.assertIn("不一致", body_wrong)

        # Re-initiate bind as Alice and complete callback.
        _, reply2, headers2 = self.http_call("POST", "/api/auth/linuxdo/bind", {},
                                             cookies={COOKIE: alice_token}, csrf=alice_csrf)
        state2 = self._cookies_from(headers2)[web.hosting.OAUTH_STATE_COOKIE]
        with patch("web.hosting.linuxdo_exchange", return_value=profile):
            cb_st, _, cb_h = self.http_call(
                "GET", "/auth/linuxdo/callback?code=ok&state=%s" % state2,
                cookies={COOKIE: alice_token, web.hosting.OAUTH_STATE_COOKIE: state2},
            )
        self.assertEqual(cb_st, 302)
        self.assertEqual(cb_h.get("Location"), "%s/?oauth=bound#/profile" % self.hub.public_url)
        self.assertEqual(self.hub.accounts.user(alice_id)["linuxdo"]["id"], "9901")

        # Bob cannot bind the same Linux DO account while Alice holds it.
        _, _, bh = self.http_call("POST", "/api/auth/linuxdo/bind", {}, cookies={COOKIE: bob_token}, csrf=bob_csrf)
        bs = self._cookies_from(bh)[web.hosting.OAUTH_STATE_COOKIE]
        with patch("web.hosting.linuxdo_exchange", return_value=profile):
            bst, bbody, _ = self.http_call("GET", "/auth/linuxdo/callback?code=ok&state=%s" % bs,
                                           cookies={COOKIE: bob_token, web.hosting.OAUTH_STATE_COOKIE: bs})
        self.assertEqual(bst, 400)
        self.assertIn("其他 Studia 账号", bbody)

        # Logging in via Linux DO now signs into Alice's existing account (no duplicate user created).
        _, _, lh = self.http_call("GET", "/auth/linuxdo/start")
        ls = self._cookies_from(lh)[web.hosting.OAUTH_STATE_COOKIE]
        with patch("web.hosting.linuxdo_exchange", return_value=profile):
            lst, _, lcb = self.http_call("GET", "/auth/linuxdo/callback?code=ok&state=%s" % ls,
                                         cookies={web.hosting.OAUTH_STATE_COOKIE: ls})
        self.assertEqual(lst, 302)
        self.assertEqual(self.request("GET", "/api/auth/me", cookie=self._cookies_from(lcb)[COOKIE])[1]["user"]["id"], alice_id)

        # Alice has a password, so she can unbind Linux DO cleanly.
        ust, ureply, _, _ = self.request("POST", "/api/auth/linuxdo/unbind", {}, cookie=alice_token, csrf=alice_csrf)
        self.assertEqual(ust, 200)
        self.assertIsNone(ureply["user"]["linuxdo"])
        self.assertIsNone(self.hub.accounts.user(alice_id)["linuxdo"])

        # After Alice unbinds, Bob can bind the Linux DO account.
        _, _, bh2 = self.http_call("POST", "/api/auth/linuxdo/bind", {}, cookies={COOKIE: bob_token}, csrf=bob_csrf)
        bs2 = self._cookies_from(bh2)[web.hosting.OAUTH_STATE_COOKIE]
        with patch("web.hosting.linuxdo_exchange", return_value=profile):
            bst2, _, _ = self.http_call("GET", "/auth/linuxdo/callback?code=ok&state=%s" % bs2,
                                        cookies={COOKIE: bob_token, web.hosting.OAUTH_STATE_COOKIE: bs2})
        self.assertEqual(bst2, 302)
        self.assertEqual(self.hub.accounts.user(bob_id)["linuxdo"]["id"], "9901")

    def test_linuxdo_exchange_uses_basic_auth_and_bearer_token(self):
        token_resp = Mock(status_code=200, json=Mock(return_value={"access_token": "tok-abc"}))
        user_resp = Mock(status_code=200, json=Mock(return_value={"id": 123, "username": "u", "trust_level": 2}))
        with patch("web.hosting.requests.post", return_value=token_resp) as post, \
             patch("web.hosting.requests.get", return_value=user_resp) as get:
            profile = web.hosting.linuxdo_exchange(
                {"client_id": "cid", "client_secret": "csec"}, "the-code", "https://s.example/auth/linuxdo/callback")
        self.assertEqual(profile["id"], 123)
        self.assertEqual(post.call_args[0][0], web.hosting.LINUXDO_TOKEN_URL)
        self.assertEqual(post.call_args[1]["auth"], ("cid", "csec"))
        self.assertEqual(post.call_args[1]["data"], {
            "grant_type": "authorization_code", "code": "the-code", "redirect_uri": "https://s.example/auth/linuxdo/callback"})
        self.assertEqual(get.call_args[0][0], web.hosting.LINUXDO_USER_URL)
        self.assertEqual(get.call_args[1]["headers"]["Authorization"], "Bearer tok-abc")
        # Custom reverse-proxy api_base rewrites token & userinfo URLs while keeping subpath.
        with patch("web.hosting.requests.post", return_value=token_resp) as post2, \
             patch("web.hosting.requests.get", return_value=user_resp) as get2:
            web.hosting.linuxdo_exchange(
                {"client_id": "cid", "client_secret": "csec", "api_base": "https://studia.example/linuxdo-proxy/"},
                "the-code", "https://s.example/auth/linuxdo/callback",
            )
        self.assertEqual(post2.call_args[0][0], "https://studia.example/linuxdo-proxy/oauth2/token")
        self.assertEqual(get2.call_args[0][0], "https://studia.example/linuxdo-proxy/api/user")

    def test_linuxdo_exchange_retries_only_before_the_request_goes_out(self):
        def dns_down():
            return requests.ConnectionError(urllib3.exceptions.MaxRetryError(
                None, "https://connect.linux.do/oauth2/token",
                urllib3.exceptions.NewConnectionError(None, "Failed to resolve 'connect.linux.do'")))
        dropped = requests.ConnectionError("Connection aborted.")
        token_resp = Mock(status_code=200, json=Mock(return_value={"access_token": "tok"}))
        user_resp = Mock(status_code=200, json=Mock(return_value={"id": 1}))
        exchange = lambda: web.hosting.linuxdo_exchange({"client_id": "cid", "client_secret": "csec"}, "code",
                                                        "https://s.example/auth/linuxdo/callback")
        with patch.object(web.hosting, "LINUXDO_RETRY_DELAYS", (0, 0)):
            # A DNS hiccup on the token request: the code never went out, so it is sent again.
            with patch("web.hosting.requests.post", side_effect=[dns_down(), token_resp]) as post, \
                 patch("web.hosting.requests.get", return_value=user_resp):
                self.assertEqual(exchange()["id"], 1)
            self.assertEqual(post.call_count, 2)
            # A dropped connection may already have spent the code: no retry, and a 502 rather than a 400.
            with patch("web.hosting.requests.post", side_effect=dropped) as post:
                with self.assertRaises(web.hosting.HttpError) as caught:
                    exchange()
            self.assertEqual(post.call_count, 1)
            self.assertEqual(caught.exception.status, 502)
            # GET /api/user is idempotent, so a dropped connection is retried there.
            with patch("web.hosting.requests.post", return_value=token_resp), \
                 patch("web.hosting.requests.get", side_effect=[dropped, user_resp]) as get:
                self.assertEqual(exchange()["id"], 1)
            self.assertEqual(get.call_count, 2)
            # Still unreachable after the retries.
            with patch("web.hosting.requests.post", side_effect=requests.ConnectTimeout("timed out")) as post:
                with self.assertRaises(web.hosting.HttpError) as caught:
                    exchange()
            self.assertEqual(post.call_count, 3)
            self.assertEqual(caught.exception.status, 502)
            self.assertIn("超时", str(caught.exception))

    def test_admin_manages_email_prompt_switch_linked_to_mail(self):
        token, csrf = self.login("admin", "admin-password")
        post = lambda body: self.request("POST", "/api/admin/settings", body, cookie=token, csrf=csrf)
        # Without mail configured, email_prompt is effectively off and cannot be turned on.
        self.assertFalse(self.request("GET", "/api/admin/settings", cookie=token)[1]["email_prompt"])
        self.assertFalse(self.request("GET", "/api/auth/me", cookie=token)[1]["email_prompt"])
        self.assertEqual(post({"email_prompt": "yes"})[0], 400)
        status, reply, _, _ = post({"email_prompt": True})
        self.assertEqual(status, 400)
        self.assertIn("邮件服务", reply["error"])

        # Configuring SMTP turns email_prompt on by default.
        config = {"host": "smtp.qq.com", "security": "ssl", "username": "me@qq.com", "password": "auth-code"}
        with patch("web.hosting.smtp_open"):
            status, saved, _, _ = post({"smtp": config})
        self.assertEqual((status, saved["email_prompt"]), (200, True))
        self.assertTrue(self.request("GET", "/api/auth/me", cookie=token)[1]["email_prompt"])

        # Admin can toggle email_prompt off and back on.
        status, off, _, _ = post({"email_prompt": False})
        self.assertEqual((status, off["email_prompt"]), (200, False))
        self.assertFalse(self.request("GET", "/api/auth/me", cookie=token)[1]["email_prompt"])
        status, on, _, _ = post({"email_prompt": True})
        self.assertEqual((status, on["email_prompt"]), (200, True))
        self.assertTrue(self.request("GET", "/api/auth/me", cookie=token)[1]["email_prompt"])

        # Clearing SMTP is never blocked by email_prompt and turns it off automatically.
        status, cleared, _, _ = post({"smtp": None})
        self.assertEqual((status, cleared["smtp"], cleared["email_prompt"]), (200, None, False))
        self.assertFalse(self.request("GET", "/api/auth/me", cookie=token)[1]["email_prompt"])

    def test_passwordless_linuxdo_account_can_bind_and_replace_email_without_password(self):
        uid, _ = self.hub.accounts.login_oauth("linuxdo", "5501", username="ld_mail", name="LD Mail", trust_level=2)
        token = self.hub.sessions.create(uid)
        csrf = self.request("GET", "/api/auth/me", cookie=token)[1]["csrf"]
        post = lambda path, body: self.request("POST", path, body, cookie=token, csrf=csrf)
        sent = self.mail_ready()

        # First email binding requires only the verification code.
        self.assertEqual(post("/api/auth/email/code", {"email": "first@example.com"})[0], 200)
        code1 = re.search(r"\d{6}", sent[-1].get_body(("plain",)).get_content())[0]
        st1, res1, _, _ = post("/api/auth/email", {"code": code1})
        self.assertEqual((st1, res1["user"]["email"], res1["user"]["has_password"]), (200, "first@example.com", False))

        # Wait out per-user send cooldown by clearing pending timestamp in-memory.
        self.hub.email_codes.clear()
        # Replacing email while still passwordless works without a current password and notifies the old address.
        self.assertEqual(post("/api/auth/email/code", {"email": "second@example.com"})[0], 200)
        code2 = re.search(r"\d{6}", sent[-1].get_body(("plain",)).get_content())[0]
        st2, res2, _, _ = post("/api/auth/email", {"code": code2})
        self.assertEqual((st2, res2["user"]["email"]), (200, "second@example.com"))
        self.assertEqual([m["To"] for m in sent][-1], "first@example.com")

    def test_passwordless_account_can_set_initial_password_directly_but_password_account_cannot(self):
        uid, _ = self.hub.accounts.login_oauth("linuxdo", "5502", username="ld_pw", name="LD PW", trust_level=2)
        token = self.hub.sessions.create(uid)
        csrf = self.request("GET", "/api/auth/me", cookie=token)[1]["csrf"]
        post = lambda path, body: self.request("POST", path, body, cookie=token, csrf=csrf)

        # Too-short password is rejected without modifying the account.
        self.assertEqual(post("/api/auth/password/set", {"password": "short"})[0], 400)
        self.assertFalse(self.hub.accounts.user(uid)["has_password"])

        # Setting initial password succeeds without an email, enables password login and Linux DO unbind.
        st, res, _, _ = post("/api/auth/password/set", {"password": "first-local-pass"})
        self.assertEqual((st, res["user"]["has_password"]), (200, True))
        self.login("ld_pw", "first-local-pass")
        self.assertEqual(post("/api/auth/linuxdo/unbind", {})[0], 200)

        # Once a password exists, /api/auth/password/set refuses to overwrite it directly.
        st_again, err_again, _, _ = post("/api/auth/password/set", {"password": "another-pass"})
        self.assertEqual(st_again, 400)
        self.assertIn("已设置密码", err_again["error"])

        # Regular password account is also refused.
        admin_tok, admin_csrf = self.login("admin", "admin-password")
        st_adm, err_adm, _, _ = self.request(
            "POST", "/api/auth/password/set", {"password": "bypass-attempt"}, cookie=admin_tok, csrf=admin_csrf)
        self.assertEqual(st_adm, 400)
        self.assertIn("已设置密码", err_adm["error"])

    def test_member_submits_report_and_admin_manages_and_toggles_via_http(self):
        from core.issue_check import build_issue_check, make_finding

        alice_id = self.hub.accounts.create_user("alice", "alice-password")
        admin_tok, admin_csrf = self.login("admin", "admin-password")
        alice_tok, alice_csrf = self.login("alice", "alice-password")

        # Default site switch is ON
        status, state_data, _, _ = self.request("GET", "/api/state", cookie=alice_tok)
        self.assertEqual((status, state_data["issue_report"]), (200, True))

        # Seed a finished job with a post-task issue_check in Alice's history
        alice_app = self.hub.app(alice_id)
        job = {
            "id": "jobhttp1",
            "kind": "study",
            "title": "自动学习",
            "course": "c1",
            "course_name": "大学英语",
            "platform": "mooc",
            "state": "done",
            "summary": "学习完成",
            "started": 1.0,
            "ended": 2.0,
            "lines": [],
            "progress": {},
        }
        job["issue_check"] = build_issue_check(
            job,
            findings=[make_finding("unknown_type", name="互动环节", kind="h5_lab", detail="未适配")],
            course_meta={"type": "AI优课", "kind": "mooc", "progress": 50},
        )
        alice_app.history.insert(0, job)
        self.hub.record_run(alice_id, job["issue_check"], {"job_id": job["id"], "platform": "mooc", "course_id": job["course"], "course_name": job["course_name"], "state": "done", "story": {}})

        # Member adds a note to the automatically archived report.
        status, reply, _, _ = self.request(
            "POST", "/api/reports", {"job_id": "jobhttp1", "note": "这里卡住"},
            cookie=alice_tok, csrf=alice_csrf,
        )
        self.assertEqual((status, reply["ok"], reply["reporter_count"]), (200, True, 1))
        rid = reply["id"]

        # Member is forbidden from viewing admin report list
        self.assertEqual(self.request("GET", "/api/admin/reports", cookie=alice_tok)[0], 403)

        # Admin lists, marks resolved, toggles site switch off
        status, listed, _, _ = self.request("GET", "/api/admin/reports", cookie=admin_tok)
        self.assertEqual((status, len(listed["reports"]), listed["enabled"]), (200, 1, True))
        self.assertEqual(listed["reports"][0]["id"], rid)

        status, _, _, _ = self.request(
            "POST", f"/api/admin/reports/{rid}/status", {"status": "resolved"},
            cookie=admin_tok, csrf=admin_csrf,
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/admin/reports", cookie=admin_tok)[1]["reports"][0]["status"], "resolved")

        status, cfg, _, _ = self.request(
            "POST", "/api/admin/settings", {"issue_report": False},
            cookie=admin_tok, csrf=admin_csrf,
        )
        self.assertEqual((status, cfg["issue_report"]), (200, False))
        self.assertEqual(self.request("GET", "/api/state", cookie=alice_tok)[1]["issue_report"], False)
        self.assertEqual(
            self.request("POST", "/api/reports", {"job_id": "jobhttp1"}, cookie=alice_tok, csrf=alice_csrf)[0],
            403,
        )

        status, _, _, _ = self.request(
            "POST", f"/api/admin/reports/{rid}/delete", {},
            cookie=admin_tok, csrf=admin_csrf,
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/admin/reports", cookie=admin_tok)[1]["reports"], [])


class IsolationUnitTest(unittest.TestCase):
    def test_log_lines_go_only_to_the_job_thread_owner(self):
        alice, bob = Studia.__new__(Studia), Studia.__new__(Studia)
        for app in (alice, bob):
            app.lines = []
            app.publish = app.lines.append
        handler = _EventLogHandler()
        record = logging.LogRecord("zhs.main", logging.INFO, __file__, 1, "进度", None, None)
        JOBS["a1"] = alice
        try:
            for name in ("studia-job-a1", "studia-job-a1/study_3", "MainThread", "studia-job-b2"):
                record.threadName = name
                handler.emit(record)
        finally:
            JOBS.pop("a1", None)
        self.assertEqual([line["job"] for line in alice.lines], ["a1", "a1"])
        self.assertEqual(bob.lines, [])

    def test_jobs_beyond_the_personal_limit_wait_their_turn(self):
        app = Studia.__new__(Studia)
        app.lock, app.history, app.last, app.events, app.jobs = threading.RLock(), [], {}, [], {}
        app.store, app.closing = None, False
        app.publish = app.events.append
        app.job_limit = lambda: 1
        gate = threading.Event()

        def job(jid, started):
            app.jobs[jid] = {"id": jid, "kind": "study", "title": jid, "course": jid, "course_name": jid, "platform": "zhs",
                             "state": "queued", "summary": "", "started": started, "ended": None, "lines": [],
                             "cancel": threading.Event()}
            with app.lock:
                app._take_turn(app.jobs[jid])
            return app.jobs[jid]

        first, second = job("a", 1), job("b", 2)
        self.assertEqual((first["state"], second["state"]), ("running", "queued"))
        runners = [threading.Thread(target=app._run_job, args=(first, lambda: gate.wait(5) and "完成", None)),
                   threading.Thread(target=app._run_job, args=(second, lambda: "完成", None))]
        for runner in runners:
            runner.start()
        time.sleep(1.3)
        self.assertEqual(second["state"], "queued")
        gate.set()
        for runner in runners:
            runner.join(5)
        self.assertEqual([(e["id"], e["state"]) for e in app.events], [("a", "done"), ("b", "running"), ("b", "done")])

    def test_throttle_window(self):
        throttle = Throttle(limit=2, window=60)
        throttle.fail("k")
        self.assertEqual(throttle.blocked("k"), 0)
        throttle.fail("k")
        self.assertGreater(throttle.blocked("k"), 0)
        throttle.clear("k")
        self.assertEqual(throttle.blocked("k"), 0)

    def test_an_older_database_gains_unique_emails(self):
        with tempfile.TemporaryDirectory() as directory:
            old = web.accounts.sqlite3.connect(os.path.join(directory, "studia.db"))
            old.executescript("CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                              "password TEXT NOT NULL, role TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created REAL, last_login REAL);"
                              "INSERT INTO users (id, username, password, role) VALUES ('u1', 'old', 'x', 'user'), ('u2', 'other', 'x', 'user');")
            old.close()
            accounts = Accounts(directory)
            self.assertIsNone(accounts.user("u1")["email"])
            accounts.set_email("u1", "Old@Example.com")
            self.assertEqual(accounts.find("old@example.com")["id"], "u1")
            with self.assertRaisesRegex(AccountError, "其他账号"):
                accounts.set_email("u2", "old@example.com")

    def test_accounts_file_is_private(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(web.accounts, "ITERATIONS", 1000):
            accounts = Accounts(directory)
            accounts.create_user("alice", "alice-password")
            self.assertEqual(oct(accounts.path.stat().st_mode & 0o777), "0o600")
            self.assertNotIn(b"alice-password", accounts.path.read_bytes())

    def test_sessions_survive_a_restart_and_json_accounts_migrate(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(web.accounts, "ITERATIONS", 1000):
            legacy = {"users": {"u1": {"username": "alice", "password": web.accounts.hash_password("alice-password"),
                                       "role": "admin", "disabled": False, "created": 1, "last_login": None}},
                      "invites": {"AAAA-BBBB-CCCC": {"created": 1, "created_by": "u1", "expires": 9e9, "used_by": None}}}
            Path(directory, "accounts.json").write_text(json.dumps(legacy))
            accounts = Accounts(directory)
            self.assertEqual(accounts.authenticate("ALICE", "alice-password")["id"], "u1")
            self.assertEqual([i["state"] for i in accounts.invites()], ["open"])
            self.assertTrue(Path(directory, "accounts.json.migrated").exists())
            token = Sessions(accounts).create("u1")
            restarted = Accounts(directory)
            self.assertEqual(Sessions(restarted).get(token)["uid"], "u1")
            with self.assertRaises(AccountError):
                restarted.setup_admin("mallory", "mallory-password")

    def test_encrypted_store_round_trip_and_tamper_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            key = os.urandom(32)
            alice = EncryptedSettingsStore(Path(directory) / "alice", key, "alice")
            alice.set("session_zhs", {"access_token": "secret-cookie"})
            self.assertEqual(alice.session("zhs")["access_token"], "secret-cookie")
            sealed = alice.path.read_text()
            self.assertNotIn("secret-cookie", sealed)
            with self.assertRaises(SettingsError):
                EncryptedSettingsStore(Path(directory) / "alice", os.urandom(32), "alice").session("zhs")
            bob = EncryptedSettingsStore(Path(directory) / "bob", key, "bob")
            bob.path.parent.mkdir()
            bob.path.write_text(sealed)
            with self.assertRaises(SettingsError):
                bob.session("zhs")

    def test_plain_settings_are_migrated_and_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "settings.json").write_text(json.dumps({"version": 1, "concurrency": {"ai": 3, "study": 2}}))
            store = EncryptedSettingsStore(directory, os.urandom(32), "u")
            self.assertEqual(store.concurrency(), {"ai": 3, "study": 2})
            self.assertFalse(Path(directory, "settings.json").exists())
            self.assertTrue(store.path.exists())

    def test_server_refuses_to_start_without_a_valid_key(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"STUDIA_SECRET_KEY": "short"}):
            self.assertEqual(main(["--data", directory]), 1)
        self.assertEqual(len(load_key("A" * 43)), 32)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "keys" / "secret.key"
            first = _key_file(path)
            self.assertEqual((len(load_key(first)), _key_file(path)), (32, first))
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        with self.assertRaises(ValueError):
            load_key("")

    def test_answer_memory_is_shared_and_old_user_files_are_merged(self):
        from zhs.answer import prepare
        from zhs.memory import ZhsAnswerMemory
        question = prepare({"id": 1, "content": "1+1=?", "questionType": 1,
                            "optionVos": [{"id": 1, "content": "1"}, {"id": 2, "content": "2"}]})
        with tempfile.TemporaryDirectory() as directory:
            legacy = ZhsAnswerMemory(Path(directory) / "users" / "u1" / "zhs-answers.json")
            legacy.remember_correct(question, ["2"])
            legacy.save()
            hub = Hub(directory, "http://127.0.0.1:1", key=os.urandom(32))
            self.assertIs(hub.app("u1").memory, hub.app("u2").memory)
            self.assertEqual(hub.app("u2").memory.lookup(question)["correct"], ["2"])
            self.assertFalse(legacy.path.exists())
            self.assertTrue(legacy.path.with_name("zhs-answers.json.merged").exists())

    def test_data_root_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(Path(directory) / "data", "http://127.0.0.1:1", key=os.urandom(32))
            self.assertEqual(oct(hub.data.stat().st_mode & 0o777), "0o700")


if __name__ == "__main__":
    unittest.main()


class LogExportTest(unittest.TestCase):
    def test_only_lines_inside_the_window_and_their_tracebacks(self):
        with tempfile.TemporaryDirectory() as directory:
            day = Path(directory) / "studia-log_2026-11-01.log"
            day.write_text("[2026-11-01 08:00:00,001][1][a.py][line: 1][INFO] :: early\n"
                           "[2026-11-01 09:30:00,001][1][a.py][line: 1][ERROR] :: boom\n"
                           "Traceback (most recent call last):\n"
                           "[2026-11-01 11:00:00,001][1][a.py][line: 1][INFO] :: late\n", encoding="utf-8")
            at = lambda text: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))
            text = export_logs(directory, "app", at("2026-11-01 09:00"), at("2026-11-01 10:00"))
            self.assertEqual(text.splitlines(), ["[2026-11-01 09:30:00,001][1][a.py][line: 1][ERROR] :: boom",
                                                 "Traceback (most recent call last):"])
            Path(directory, "audit.log").write_text(
                json.dumps({"time": "2026-11-01 09:15:00", "action": "login"}) + "\n", encoding="utf-8")
            self.assertIn('"login"', export_logs(directory, "audit", at("2026-11-01 09:00"), at("2026-11-01 10:00")))
            self.assertEqual(export_logs(directory, "app", at("2026-11-02 09:00"), at("2026-11-02 10:00")),
                             "这段时间没有日志。\n")

    def test_export_reads_legacy_and_new_daily_log_files_together(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "icve-ai-assistant-log_2026-11-01.log").write_text(
                "[2026-11-01 09:10:00,001][1][a.py][line: 1][INFO] :: before-upgrade\n", encoding="utf-8")
            Path(directory, "studia-log_2026-11-01.log").write_text(
                "[2026-11-01 09:20:00,001][1][a.py][line: 1][INFO] :: after-upgrade\n", encoding="utf-8")
            at = lambda text: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))
            lines = export_logs(directory, "app", at("2026-11-01 09:00"), at("2026-11-01 10:00")).splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("before-upgrade", lines[0])
            self.assertIn("after-upgrade", lines[1])


class DailyLogFileTest(unittest.TestCase):
    def test_a_long_running_server_writes_each_day_to_its_own_file(self):
        from core.log import DailyFileHandler
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                handler = DailyFileHandler()
                handler.setFormatter(logging.Formatter("%(message)s"))
                today = time.time()
                for when, text in ((today, "today"), (today + 86400, "tomorrow")):
                    record = logging.LogRecord("zhs.api", logging.WARNING, __file__, 1, text, None, None)
                    record.created = when
                    handler.handle(record)
                handler.close()
                day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t))
                self.assertEqual(Path("studia-log_%s.log" % day(today)).read_text().strip(), "today")
                self.assertEqual(Path("studia-log_%s.log" % day(today + 86400)).read_text().strip(), "tomorrow")
            finally:
                os.chdir(cwd)

    def test_export_finds_lines_an_older_server_left_in_the_previous_days_file(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "studia-log_2026-11-01.log").write_text(
                "[2026-11-02 00:01:53,616][1][api.py][line: 1][WARNING] :: 智慧树接口失败：POST x\n", encoding="utf-8")
            at = lambda text: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))
            self.assertIn("智慧树接口失败", export_logs(directory, "app", at("2026-11-02 00:00"), at("2026-11-02 09:00")))


class LogOwnerTest(unittest.TestCase):
    def test_runtime_log_lines_name_the_user_and_job(self):
        import core.log
        from web.server import JOBS
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            log = logging.getLogger("zhs.owner-test")
            log.setLevel(logging.INFO)
            handler = core.log.DailyFileHandler()
            handler.setFormatter(logging.Formatter("[%(levelname)s]%(who)s :: %(message)s"))
            log.addHandler(handler)
            JOBS["ab12cd34"] = Mock(owner="alice")
            try:
                for name in ("studia-job-ab12cd34/study_0", "MainThread"):
                    worker = threading.Thread(target=log.warning, args=("被拦",), name=name)
                    worker.start()
                    worker.join()
            finally:
                log.removeHandler(handler)
                handler.close()
                JOBS.pop("ab12cd34", None)
                os.chdir(cwd)
            lines = next(Path(directory).glob("*.log")).read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["[WARNING][alice/ab12cd34] :: 被拦", "[WARNING] :: 被拦"])
