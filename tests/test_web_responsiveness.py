"""Exercise the real browser UI with slow and failing platform responses."""
import json
import queue
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "web" / "static"
PLATFORMS = [
    {"id": "mooc", "name": "MOOC", "short": "MOOC", "login": "browser", "logged_in": True,
     "features": {"answer": False}},
    {"id": "zhs", "name": "智慧树", "short": "智慧树", "login": "qr", "logged_in": True,
     "features": {"answer": False, "qa": True}},
]
COURSE = {"id": "shared-1", "name": "课程", "type": "共享课", "kind": "shared", "progress": 0,
          "features": {"qa": True}, "shares": {"interactive": 10}}
CX_PLATFORM = {"id": "cx", "name": "学习通", "short": "学习通", "login": "qr", "logged_in": True,
               "features": {"answer": True, "study": True}}
CX_COURSE = {"id": "cx-1", "name": "学习通课程", "type": "课程", "kind": "cx", "progress": 0,
             "features": {"answer": False, "study": True}}
HIKE_COURSE = {"id": "hike-1", "name": "翻转课堂", "type": "翻转课", "kind": "hike", "progress": 20,
               "features": {"answer": False, "study": False, "qa": False}}


class Fixture(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            return super().do_GET()
        if path == "/api/events":
            if self.server.events is None:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    event = self.server.events.get(timeout=5)
                    if event is None:
                        break
                    self.wfile.write(("data: %s\n\n" % json.dumps(event)).encode())
                    self.wfile.flush()
            except (queue.Empty, BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if path == "/api/platforms/mooc/courses":
            self.server.course_requested.set()
            self.server.release_courses.wait(10)
        if path == "/api/platforms/cx/tasks":
            self.server.task_gets.append(self.path)
        if path.endswith("/units") and self.server.units_handler is not None:
            status, data = self.server.units_handler(self.path)
            self.send_response(status)
        elif path.endswith("/score"):
            self.server.score_requests += 1
            self.server.score_requested.set()
            self.server.release_score.wait(10)
            if self.server.score_reply is None:
                self.send_response(503)
                data = {"error": "成绩暂不可用"}
            else:
                self.send_response(200)
                data = self.server.score_reply
        else:
            self.send_response(200)
            data = {"/api/mode": {"mode": "hosted" if self.server.admin else "local"},
                    "/api/auth/me": {"user": self.server.auth_user, "csrf": "c", "mail": False},
                    "/api/settings": {"models": [], "concurrency": {"ai": 1, "study": 1}},
                    "/api/state": {"platforms": self.server.platforms, "jobs": self.server.own_jobs, "history": self.server.history,
                                   **({"site_jobs": self.server.site_jobs} if self.server.admin else {})},
                    "/api/platforms/mooc/courses": {"courses": []},
                    "/api/platforms/zhs/courses": {"courses": self.server.zhs_courses},
                    "/api/platforms/cx/courses": {"courses": self.server.cx_courses},
                    "/api/platforms/cx/tasks": {"tasks": self.server.cx_tasks},
                    "/api/platforms/zhs/tasks": {"tasks": self.server.zhs_tasks},
                    "/api/platforms/zhs/qa": {"posts": [], "room": {"ask": 1, "answer": 1, "posted": {}}, "peers": False},
                    "/api/platforms/zhs/units": {"chapters": []}}.get(path, {})
        body = json.dumps(data).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser may navigate away while the delayed request is pending

    def do_POST(self):
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        body = json.loads(raw.decode() or "{}")
        if path == "/api/platforms/cx/homework-preview":
            self.server.preview_bodies.append(body)
            self.server.preview_types.append(self.headers.get("Content-Type"))
            status, data = self.server.preview_handler(body) if self.server.preview_handler else (200, {"questions": []})
        elif path == "/api/platforms/cx/homework-save":
            self.server.save_bodies.append(body)
            status, data = self.server.save_handler(body) if self.server.save_handler else (503, {"error": "未配置暂存"})
        elif path == "/api/platforms/cx/homework-submit":
            self.server.submit_bodies.append(body)
            status, data = self.server.submit_handler(body) if self.server.submit_handler else (503, {"error": "未配置交卷"})
        else:
            status, data = 404, {"error": "未找到接口"}
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


class WebResponsivenessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        if not Path(cls.playwright.chromium.executable_path).exists():
            cls.playwright.stop()
            raise unittest.SkipTest("Playwright Chromium is not installed")
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.server.course_requested = threading.Event()
        self.server.release_courses = threading.Event()
        self.server.score_requested = threading.Event()
        self.server.release_score = threading.Event()
        self.server.release_score.set()
        self.server.score_requests = 0
        self.server.zhs_courses = [COURSE]
        self.server.cx_courses = []
        self.server.cx_tasks = []
        self.server.zhs_tasks = []
        self.server.preview_handler = None
        self.server.preview_bodies = []
        self.server.preview_types = []
        self.server.save_handler = None
        self.server.save_bodies = []
        self.server.submit_handler = None
        self.server.submit_bodies = []
        self.server.task_gets = []
        self.server.platforms = PLATFORMS
        self.server.auth_user = {"id": "a1", "username": "admin", "role": "admin"}
        self.server.units_handler = None
        self.server.unit_gates = []
        self.server.score_reply = None
        self.server.admin = False
        self.server.own_jobs = []
        self.server.history = []
        self.server.site_jobs = 0
        self.server.events = None
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.page = self.browser.new_page()
        self.base = "http://127.0.0.1:%d/?t=test" % self.server.server_port

    def tearDown(self):
        self.server.release_courses.set()
        self.server.release_score.set()
        for gate in self.server.unit_gates:
            gate.set()
        if self.server.events is not None:
            self.server.events.put(None)
        self.page.close()
        self.server.shutdown()
        self.server.server_close()

    def test_settings_opens_while_another_platform_is_slow(self):
        self.page.goto(self.base + "#/settings/account", wait_until="domcontentloaded")
        self.assertTrue(self.server.course_requested.wait(3))
        self.page.get_by_role("heading", name="设置").wait_for(timeout=1500)

    def test_first_visit_shows_loading_page_while_current_platform_is_slow(self):
        self.page.goto(self.base + "#/settings/account", wait_until="domcontentloaded")
        self.assertTrue(self.server.course_requested.wait(3))
        self.page.evaluate("localStorage.setItem('studia-platform', JSON.stringify('mooc'))")
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="课程").wait_for(timeout=1500)
        self.page.get_by_text("正在读取课程…").first.wait_for(timeout=1500)

    def test_slow_start_does_not_replace_a_page_the_user_already_opened(self):
        self.page.add_init_script("localStorage.setItem('studia-platform', JSON.stringify('mooc'))")
        self.page.goto(self.base, wait_until="domcontentloaded")
        self.assertTrue(self.server.course_requested.wait(3))
        self.page.get_by_text("正在读取课程…").first.wait_for(timeout=1500)
        self.page.evaluate("location.hash = '#/settings/account'")
        heading = self.page.get_by_role("heading", name="设置").element_handle(timeout=1500)
        self.server.release_courses.set()
        self.page.wait_for_timeout(600)
        self.assertTrue(heading.evaluate("el => el.isConnected"))

    def test_failed_score_does_not_loop_and_retries_on_revisit(self):
        self.server.release_courses.set()
        self.page.goto(self.base + "#/course/zhs/shared-1/qa", wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="已发布").wait_for(timeout=3000)
        self.page.wait_for_timeout(1200)
        self.assertEqual(self.server.score_requests, 1)
        self.page.evaluate("location.hash = '#/home'")
        self.page.evaluate("location.hash = '#/course/zhs/shared-1/qa'")
        self.page.wait_for_timeout(700)
        self.assertEqual(self.server.score_requests, 2)

    def test_reentering_while_score_is_loading_retries_a_later_failure(self):
        self.server.release_courses.set()
        self.server.release_score.clear()
        self.page.goto(self.base + "#/course/zhs/shared-1/qa", wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="已发布").wait_for(timeout=3000)
        self.assertTrue(self.server.score_requested.wait(3))
        self.page.evaluate("location.hash = '#/home'")
        self.page.get_by_role("heading", name="课程").wait_for(timeout=1500)
        self.page.evaluate("location.hash = '#/course/zhs/shared-1/qa'")
        self.page.get_by_role("heading", name="已发布").wait_for(timeout=1500)
        self.server.release_score.set()
        self.page.wait_for_timeout(900)
        self.assertEqual(self.server.score_requests, 2)

    def test_admin_nav_shows_site_wide_job_count_and_updates_from_events(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.site_jobs = 2
        self.server.own_jobs = [{"id": "j1", "kind": "study", "title": "自动学习", "course": "shared-1",
                                 "course_name": "课程", "platform": "zhs", "state": "running", "summary": "",
                                 "started": 1, "ended": None, "lines": []}]
        self.server.events = queue.Queue()
        self.page.goto("http://127.0.0.1:%d/#/home" % self.server.server_port, wait_until="domcontentloaded")
        nav_jobs = self.page.locator('.nav .nav_item[data-go="#/jobs"]')
        mobile_badge = self.page.locator('.mtabs .mtab[data-go="#/jobs"] .badge')
        nav_jobs.locator(".live", has_text="3 个进行中").wait_for(timeout=3000)
        self.assertEqual(mobile_badge.text_content(), "3")

        self.server.site_jobs = 4
        self.server.events.put({"type": "site_jobs", "count": 4})
        nav_jobs.locator(".live", has_text="5 个进行中").wait_for(timeout=3000)
        self.assertEqual(mobile_badge.text_content(), "5")

        nav_jobs.click()
        self.page.locator('.tab[data-go="#/jobs/all"] .n', has_text="4").wait_for(timeout=3000)
        self.page.locator('.tab[data-go="#/jobs"] .n', has_text="1").wait_for(timeout=3000)

        self.server.own_jobs = []
        self.server.site_jobs = 0
        self.server.events.put({"type": "job", "id": "j1", "kind": "study", "title": "自动学习",
                                "course": "shared-1", "course_name": "课程", "platform": "zhs",
                                "state": "done", "summary": "完成", "started": 1, "ended": 2})
        self.server.events.put({"type": "site_jobs", "count": 0})
        self.page.wait_for_function('() => !document.querySelector(\'.nav .nav_item[data-go="#/jobs"] .live\')', timeout=3000)
        self.assertEqual(mobile_badge.count(), 0)

    def test_partial_study_shows_manual_work_without_a_verification_retry(self):
        self.server.release_courses.set()
        self.server.events = queue.Queue()
        self.page.goto(self.base + "#/jobs", wait_until="domcontentloaded")
        self.server.events.put({"type": "job", "id": "j1", "kind": "study", "title": "自动学习",
                                "course": "shared-1", "course_name": "课程", "platform": "zhs",
                                "state": "partial", "summary": "1 项需人工处理", "started": 1, "ended": 2})
        row = self.page.locator('[data-history="0"]')
        row.locator(".state.partial", has_text="部分完成").wait_for(timeout=3000)
        self.assertIn("需人工处理", row.text_content())
        self.assertEqual(row.locator("[data-retry]").count(), 0)

    def test_replay_waiting_history_explains_that_new_capture_is_needed(self):
        self.server.history = [{"id": "replay-1", "kind": "answer", "title": "回放 · AI 答题",
                                "course": "shared-1", "course_name": "课程", "platform": "zhs",
                                "state": "waiting", "summary": "1/2 份试卷答完，等待重新采集",
                                "started": 1, "ended": 2, "replay_of": "report-1", "lines": []}]
        self.page.goto(self.base + "#/jobs", wait_until="domcontentloaded")
        row = self.page.locator('[data-history="0"]')
        row.locator(".state.waiting").wait_for(timeout=3000)
        self.assertIn("等待重新采集", row.locator(".state").text_content())
        self.assertNotIn("等你操作", row.locator(".state").text_content())

    def test_qa_clock_renders_dial_and_ticks_live(self):
        self.page.goto("http://127.0.0.1:%d/?mock#/course/zhs/shared-1/qa" % self.server.server_port,
                       wait_until="domcontentloaded")
        clock = self.page.locator('.qa_clock[data-qa-clock="zhs"]')
        clock.wait_for(timeout=3000)
        self.assertEqual(clock.locator("svg.qa_dial").count(), 1)
        first = clock.locator("[data-qa-clock-num]").text_content()
        self.assertRegex(first, r"^\d{2}:\d{2}:\d{2}$")
        self.page.wait_for_function(
            "(prev) => document.querySelector('[data-qa-clock-num]')?.textContent !== prev",
            arg=first, timeout=3000,
        )

        self.page.goto("http://127.0.0.1:%d/?mock&rescan#/course/zhs/shared-1/qa" % self.server.server_port,
                       wait_until="domcontentloaded")
        lapsed = self.page.locator('.qa_clock.lapsed[data-qa-clock="zhs"]')
        lapsed.wait_for(timeout=3000)
        self.assertEqual(lapsed.locator("[data-qa-clock-num]").text_content(), "00:00:00")

    def test_course_hero_and_qa_do_not_overflow_on_360px_phone(self):
        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.goto("http://127.0.0.1:%d/?mock#/course/zhs/shared-1/qa" % self.server.server_port,
                       wait_until="domcontentloaded")
        self.page.locator(".qa_clock").wait_for(timeout=3000)
        overflow = self.page.evaluate("""() => {
            const hero = document.querySelector('.hero');
            const hr = hero.getBoundingClientRect();
            const out = [...hero.querySelectorAll('.hero_stat')].filter((el) => el.getBoundingClientRect().right > hr.right + 1).length;
            return { scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth, heroOut: out };
        }""")
        self.assertLessEqual(overflow["scrollW"], overflow["innerW"])
        self.assertEqual(overflow["heroOut"], 0)

    def test_profile_tab_oauth_admin_and_passwordless_linuxdo_ui(self):
        import os
        import tempfile
        from unittest.mock import patch
        import web.accounts
        from web.hosting import COOKIE, HostedAccess, Hub
        from web.server import StudiaServer, make_handler

        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        with tempfile.TemporaryDirectory() as directory, patch.object(web.accounts, "ITERATIONS", 1000):
            srv = StudiaServer(("127.0.0.1", 0), None)
            port = srv.server_address[1]
            hub = Hub(directory, "http://127.0.0.1:%d" % port, key=os.urandom(32))
            hub.accounts.create_user("admin", "admin-password", role="admin")
            hub.site_store.set("smtp", {"host": "smtp.example.com", "port": 465, "security": "ssl",
                                        "username": "a@example.com", "password": "pw",
                                        "sender": "a@example.com", "sender_name": "Studia"})
            srv.RequestHandlerClass = make_handler(HostedAccess(hub, port))
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            base = "http://127.0.0.1:%d" % port
            try:
                # 1. Login page hides Linux DO entry while OAuth master switch is off.
                self.page.goto(base + "/", wait_until="domcontentloaded")
                self.page.get_by_role("heading", name="登录").wait_for(timeout=3000)
                self.assertEqual(self.page.locator(".auth_oauth").count(), 0)

                # 2. Sign in as admin (password account without email sees email-prompt), dismiss it, then configure OAuth.
                self.page.locator('input[name="username"]').fill("admin")
                self.page.locator('input[name="password"]').fill("admin-password")
                self.page.locator(".auth_submit").click()
                self.page.wait_for_function("() => !document.body.classList.contains('signed-out')", timeout=3000)
                self.page.locator('dialog[aria-labelledby="email-prompt"] [data-later]').click()
                self.page.wait_for_function("() => !document.querySelector('dialog[open]')", timeout=3000)
                self.page.goto(base + "/#/admin/oauth", wait_until="domcontentloaded")
                self.page.get_by_role("heading", name="OAuth 总开关").wait_for(timeout=3000)
                self.assertTrue(self.page.locator('[data-oauth-enabled="1"]').is_disabled())
                self.assertIn(base + "/auth/linuxdo/callback", self.page.content())
                self.page.locator("[data-linuxdo-edit]").click()
                self.page.locator('dialog input[name="client_id"]').fill("demo-client-id")
                self.page.locator('dialog input[name="client_secret"]').fill("demo-secret-9999")
                self.page.locator("dialog button.primary").click()
                self.page.locator(".pill.blue", has_text="已配置").wait_for(timeout=3000)
                self.page.locator('[data-oauth-enabled="1"]').click()
                self.page.locator('[data-oauth-enabled="1"][aria-pressed="true"]').wait_for(timeout=3000)

                # 3. 个人资料 is a full profile page (hero + stats + 学习平台 + 账号与安全); 设置 only has AI 模型 & 偏好.
                self.page.locator("[data-me]").click()
                self.page.locator('.me_menu [data-go="#/profile"]').wait_for(timeout=3000)
                self.page.locator('.me_menu [data-go="#/settings"]').wait_for(timeout=3000)
                self.page.locator('.me_menu [data-go="#/profile"]').click()
                self.page.locator(".profile_hero").wait_for(timeout=3000)
                self.assertEqual(self.page.locator(".profile_stats .pstat").count(), 3)
                self.page.get_by_role("heading", name="学习平台").wait_for(timeout=3000)
                self.page.get_by_role("heading", name="账号与安全").wait_for(timeout=3000)
                self.page.locator("[data-linuxdo-bind]").wait_for(timeout=3000)
                self.assertGreater(self.page.get_by_text("邮箱", exact=True).count(), 0)
                self.assertGreater(self.page.get_by_text("密码", exact=True).count(), 0)

                self.page.goto(base + "/#/settings", wait_until="domcontentloaded")
                tabs = self.page.locator('.tabs [role="tab"]').all_text_contents()
                self.assertEqual(tabs, ["AI 模型", "偏好"])

                # 4. Sign out: login page now displays the Linux DO OAuth button.
                self.page.context.clear_cookies()
                self.page.goto(base + "/", wait_until="domcontentloaded")
                oauth_link = self.page.locator('a.auth_oauth[href="/auth/linuxdo/start"]')
                oauth_link.wait_for(timeout=3000)
                self.assertEqual(oauth_link.text_content().strip(), "使用 Linux DO 登录")

                # 5. Passwordless Linux DO user gets the email prompt when switch is ON, and sees all three
                #    independent rows (Linux DO, 邮箱, 密码) in 个人资料, including setting an initial password.
                uid, _ = hub.accounts.login_oauth("linuxdo", "777", username="ld_user", name="LD", trust_level=2)
                tok = hub.sessions.create(uid)
                self.page.context.add_cookies([{"name": COOKIE, "value": tok, "url": base}])
                self.page.goto("about:blank")
                self.page.goto(base + "/#/profile", wait_until="domcontentloaded")
                self.page.locator('dialog[aria-labelledby="email-prompt"]').wait_for(timeout=3000)
                self.page.locator('dialog[aria-labelledby="email-prompt"] [data-skip]').click()
                self.page.wait_for_function("() => !document.querySelector('dialog[open]')", timeout=3000)
                self.page.locator(".profile_hero").wait_for(timeout=3000)
                self.page.get_by_text("@ld_user · 2 级").first.wait_for(timeout=3000)
                self.page.get_by_text("主登录方式").wait_for(timeout=3000)
                self.assertEqual(self.page.locator("[data-linuxdo-unbind]").count(), 0)
                self.assertEqual(self.page.locator('[data-account-edit="email"]').text_content().strip(), "绑定")
                self.assertEqual(self.page.locator('[data-account-edit="password"]').text_content().strip(), "设置密码")

                # Passwordless account with bound email can open 更换邮箱 without a current-password field.
                hub.accounts.set_email(uid, "ld@example.com")
                self.page.reload(wait_until="domcontentloaded")
                self.page.locator('[data-account-edit="email"]').wait_for(timeout=3000)
                self.assertEqual(self.page.locator('[data-account-edit="email"]').text_content().strip(), "更换")
                self.page.locator('[data-account-edit="email"]').click()
                self.page.locator('dialog[aria-labelledby="email-modal-title"]').wait_for(timeout=3000)
                self.assertEqual(self.page.locator('dialog input[name="password"]').count(), 0)
                self.page.locator("dialog [data-cancel]").click()
                self.page.wait_for_function("() => !document.querySelector('dialog[open]')", timeout=3000)

                # Setting a local password unlocks 修改密码 and Linux DO 解绑.
                self.page.locator('[data-account-edit="password"]').click()
                self.page.locator('dialog[aria-labelledby="set-password-modal-title"]').wait_for(timeout=3000)
                self.page.locator('dialog input[name="password"]').fill("local-pass-123")
                self.page.locator('dialog input[name="confirm"]').fill("local-pass-123")
                self.page.locator("dialog button.primary").click()
                self.page.wait_for_function("() => !document.querySelector('dialog[open]')", timeout=3000)
                self.page.locator("[data-linuxdo-unbind]").wait_for(timeout=3000)
                self.assertEqual(self.page.locator('[data-account-edit="password"]').text_content().strip(), "修改密码")

                # 6. Admin toggles 绑定邮箱提醒 OFF in 站点 → 邮件服务; another email-less Linux DO user gets no popup.
                admin_id = hub.accounts.find("admin")["id"]
                admin_tok = hub.sessions.create(admin_id)
                self.page.context.clear_cookies()
                self.page.context.add_cookies([{"name": COOKIE, "value": admin_tok, "url": base}])
                self.page.goto("about:blank")
                self.page.goto(base + "/#/admin/site", wait_until="domcontentloaded")
                self.page.locator('[data-email-prompt="1"][aria-pressed="true"]').wait_for(timeout=3000)
                self.page.locator('[data-email-prompt="0"]').click()
                self.page.locator('[data-email-prompt="0"][aria-pressed="true"]').wait_for(timeout=3000)

                uid2, _ = hub.accounts.login_oauth("linuxdo", "888", username="ld_quiet", name="LD2", trust_level=1)
                tok2 = hub.sessions.create(uid2)
                self.page.context.clear_cookies()
                self.page.context.add_cookies([{"name": COOKIE, "value": tok2, "url": base}])
                self.page.goto("about:blank")
                self.page.goto(base + "/#/profile", wait_until="domcontentloaded")
                self.page.locator(".profile_hero").wait_for(timeout=3000)
                self.page.wait_for_timeout(300)
                self.assertEqual(self.page.locator('dialog[aria-labelledby="email-prompt"]').count(), 0)
                self.assertEqual(self.page.locator('[data-account-edit="email"]').text_content().strip(), "绑定")
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(errors, [])

    def test_knowledge_share_course_renders_and_switches_after_score_loads(self):
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        course_a = {"id": "shared-a", "name": "普通共享课", "type": "共享课", "kind": "shared", "progress": 50,
                    "features": {"qa": False}, "shares": {"progress": 40, "test": 20, "final": 40}}
        course_b = {"id": "shared-b", "name": "含掌握度共享课", "type": "共享课", "kind": "shared", "progress": 80,
                    "features": {"qa": True},
                    "shares": {"progress": 20, "habit": 0, "interactive": 10, "knowledge": 15, "test": 15, "meet": 10, "final": 30}}
        self.server.zhs_courses = [course_a, course_b]
        # Shape returned by ZHSApi.score_earned() when the course earns knowledge points (ssd.bbsScore).
        self.server.score_reply = {
            "earned": {"progress": 20, "habit": 0, "interactive": 6.5, "knowledge": 12, "test": 12.5, "meet": 0, "final": 0,
                       "usual": 51, "total": 51, "qa": {"answers": 0, "questions": 0, "received": 0, "qualified": None}}
        }
        self.server.release_courses.set()

        # 1. Visit the knowledge-share course; score loads and renders earned knowledge fill & title.
        self.page.goto(self.base + "#/course/zhs/shared-b", wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="含掌握度共享课").wait_for(timeout=3000)
        self.page.locator(".score_note", has_text="当前 51/100 分").wait_for(timeout=3000)
        shares = self.page.evaluate("""() => [...document.querySelectorAll('.fp .share')].map((el) => ({
            text: el.textContent.trim(),
            title: el.getAttribute('title'),
            fill: el.style.getPropertyValue('--fill'),
        }))""")
        by_name = {s["text"]: s for s in shares}
        self.assertEqual(by_name["掌握度"], {"text": "掌握度", "title": "掌握度 12 / 15 分", "fill": "80%"})
        self.assertEqual(by_name["学习"], {"text": "学习", "title": "学习 20 / 20 分", "fill": "100%"})
        self.assertEqual(by_name["见面课"], {"text": "见面课", "title": "见面课 未开始 / 10 分", "fill": "0%"})

        # 2. Switch to another course and back after state.earned is cached: main DOM and theme color update cleanly.
        self.page.evaluate("location.hash = '#/course/zhs/shared-a'")
        self.page.get_by_role("heading", name="普通共享课").wait_for(timeout=3000)
        self.page.evaluate("location.hash = '#/course/zhs/shared-b'")
        self.page.get_by_role("heading", name="含掌握度共享课").wait_for(timeout=3000)
        accent = self.page.evaluate("() => document.querySelector('.page').style.getPropertyValue('--c')")
        self.assertTrue(accent.startswith("#"), f"expected course accent color, got {accent!r}")

        # 3. Missing numeric fields (knowledge / total / interactive) in earned degrade cleanly without throwing or NaN%.
        self.server.score_reply = {"earned": {"progress": 10}}
        self.page.goto("about:blank")
        self.page.goto(self.base + "#/course/zhs/shared-b/qa", wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="含掌握度共享课").wait_for(timeout=3000)
        self.page.wait_for_function("() => document.querySelector('.fp .share')?.getAttribute('title') === '学习 10 / 20 分'", timeout=3000)
        degraded = self.page.evaluate("""() => [...document.querySelectorAll('.fp .share')].map((el) => ({
            text: el.textContent.trim(),
            title: el.getAttribute('title'),
            fill: el.style.getPropertyValue('--fill'),
        }))""")
        self.assertEqual({s["text"]: s for s in degraded}["掌握度"],
                         {"text": "掌握度", "title": "掌握度 15 分", "fill": "0%"})
        self.page.locator(".qa_score", has_text="—/10 分").wait_for(timeout=3000)
        self.assertEqual(self.page.locator(".score_note").text_content().strip(), "")
        self.assertEqual(errors, [])

    def _units_payload(self, *names, progress=None):
        chapters = [{"name": name, "units": [{"id": "%s-%d" % (name, i), "name": name,
                                              "kind": "video", "state": "done"}]} for i, name in enumerate(names)]
        data = {"chapters": chapters}
        if progress is not None:
            data["progress"] = progress
        return 200, data

    def _gate(self):
        gate = threading.Event()
        self.server.unit_gates.append(gate)
        return gate

    def test_units_refresh_scope_waiting_and_mobile_layout(self):
        self.server.release_courses.set()
        self.server.platforms = PLATFORMS + [CX_PLATFORM]
        self.server.cx_courses = [CX_COURSE]
        self.server.zhs_courses = [COURSE, HIKE_COURSE]
        fresh_gate = self._gate()
        fresh_started = threading.Event()
        nonfresh_cx, hike_fresh = [], []

        def units(raw_path):
            query = parse_qs(urlsplit(raw_path).query)
            cid, fresh = query["course"][0], query.get("fresh") == ["1"]
            if cid == "hike-1":
                if fresh:
                    hike_fresh.append(raw_path)
                    return self._units_payload("翻转新课")
                return self._units_payload("翻转旧课")
            if cid != "cx-1":
                return self._units_payload()
            if not fresh:
                nonfresh_cx.append(raw_path)
                return self._units_payload("第一章")
            fresh_started.set()
            fresh_gate.wait(10)
            return self._units_payload("平台新加的第二章")

        self.server.units_handler = units
        self.page.goto(self.base + "#/course/cx/cx-1", wait_until="domcontentloaded")
        button = self.page.locator("[data-units-fresh]")
        button.wait_for(timeout=3000)
        self.assertEqual(button.count(), 1)
        self.assertEqual(button.text_content().strip(), "刷新目录")
        self.page.locator(".chapter .name", has_text="第一章").wait_for(timeout=3000)

        self.page.evaluate("location.hash = '#/course/zhs/hike-1'")
        self.page.get_by_role("heading", name="翻转课堂").wait_for(timeout=3000)
        self.assertEqual(self.page.locator("[data-units-fresh]").count(), 1)
        self.page.get_by_text("请在智慧树学习", exact=True).wait_for(timeout=1500)

        self.page.evaluate("location.hash = '#/course/zhs/shared-1'")
        self.page.get_by_role("heading", name="课程", exact=True).wait_for(timeout=3000)
        self.assertEqual(self.page.locator("[data-units-fresh]").count(), 0)

        self.page.evaluate("location.hash = '#/course/cx/cx-1'")
        button = self.page.locator("[data-units-fresh]")
        button.wait_for(timeout=3000)
        button.click()
        self.assertTrue(fresh_started.wait(3))
        self.page.wait_for_function(
            "() => { const b = document.querySelector('[data-units-fresh]'); return b?.disabled && b.textContent.includes('正在刷新'); }",
            timeout=1500,
        )
        fresh_gate.set()
        self.page.locator(".chapter .name", has_text="平台新加的第二章").wait_for(timeout=3000)
        self.assertEqual(len(nonfresh_cx), 1)

        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.wait_for_timeout(300)
        layout = self.page.evaluate("""() => {
            const b = document.querySelector('[data-units-fresh]');
            const r = b.getBoundingClientRect();
            return { visible: !!(r.width && r.height), right: r.right, width: window.innerWidth,
                     scrollW: document.documentElement.scrollWidth };
        }""")
        self.assertTrue(layout["visible"])
        self.assertLessEqual(layout["right"], layout["width"])
        self.assertLessEqual(layout["scrollW"], layout["width"])

        self.page.evaluate("location.hash = '#/course/zhs/hike-1'")
        self.page.locator("[data-units-fresh]").wait_for(timeout=3000)
        self.page.locator("[data-units-fresh]").click()
        self.page.locator(".chapter .name", has_text="翻转新课").wait_for(timeout=3000)
        self.assertEqual(len(hike_fresh), 1)
        self.page.get_by_text("请在智慧树学习", exact=True).wait_for(timeout=1500)
        self.assertLessEqual(self.page.evaluate("() => document.documentElement.scrollWidth"), 360)

    def test_forced_units_refresh_is_not_swallowed_by_initial_read(self):
        self.server.release_courses.set()
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [CX_COURSE]
        initial_gate = self._gate()
        initial_started = threading.Event()
        flags = []

        def units(raw_path):
            query = parse_qs(urlsplit(raw_path).query)
            if query["course"][0] != "cx-1":
                return self._units_payload()
            fresh = query.get("fresh") == ["1"]
            flags.append(fresh)
            if not fresh:
                initial_started.set()
                initial_gate.wait(10)
                return self._units_payload("初始旧目录")
            return self._units_payload("强制最新目录")

        self.server.units_handler = units
        self.page.goto(self.base + "#/course/cx/cx-1", wait_until="domcontentloaded")
        button = self.page.locator("[data-units-fresh]")
        button.wait_for(timeout=3000)
        self.assertTrue(initial_started.wait(3))
        button.click()

        self.page.locator(".chapter .name", has_text="强制最新目录").wait_for(timeout=3000)
        self.assertIn(True, flags)
        initial_gate.set()
        self.page.wait_for_timeout(500)
        self.assertEqual(self.page.locator(".chapter .name").all_text_contents(), ["强制最新目录"])

    def test_units_refresh_failure_keeps_catalog_and_retry_works(self):
        self.server.release_courses.set()
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [CX_COURSE]
        fail_gate = self._gate()
        fail_started = threading.Event()
        fresh_calls = []

        def units(raw_path):
            query = parse_qs(urlsplit(raw_path).query)
            if query["course"][0] != "cx-1":
                return self._units_payload()
            if query.get("fresh") != ["1"]:
                return self._units_payload("保留目录")
            fresh_calls.append(1)
            if len(fresh_calls) == 1:
                fail_started.set()
                fail_gate.wait(10)
                return 503, {"error": "目录服务暂不可用"}
            return self._units_payload("重试后目录")

        self.server.units_handler = units
        self.page.goto(self.base + "#/course/cx/cx-1", wait_until="domcontentloaded")
        self.page.locator(".chapter .name", has_text="保留目录").wait_for(timeout=3000)
        button = self.page.locator("[data-units-fresh]")
        button.click()
        self.assertTrue(fail_started.wait(3))
        self.page.wait_for_function("() => document.querySelector('[data-units-fresh]')?.disabled", timeout=1500)
        fail_gate.set()

        self.page.locator(".toast.show", has_text="目录服务暂不可用").wait_for(timeout=3000)
        self.page.wait_for_function(
            "() => { const b = document.querySelector('[data-units-fresh]'); return b && !b.disabled && b.textContent.trim() === '刷新目录'; }",
            timeout=3000,
        )
        self.assertEqual(self.page.locator(".chapter .name").all_text_contents(), ["保留目录"])
        self.assertEqual(self.page.locator("[data-units-retry]").count(), 0)

        button.click()
        self.page.locator(".chapter .name", has_text="重试后目录").wait_for(timeout=3000)
        self.assertEqual(len(fresh_calls), 2)

    def test_older_forced_units_response_cannot_overwrite_newer_one(self):
        self.server.release_courses.set()
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [CX_COURSE]
        self.server.units_handler = lambda path: (
            self._units_payload("初始目录") if "fresh=1" not in path else self._units_payload("服务器旧目录")
        )
        self.page.goto(self.base + "#/course/cx/cx-1", wait_until="domcontentloaded")
        self.page.locator(".chapter .name", has_text="初始目录").wait_for(timeout=3000)

        pending = []
        self.page.route("**/api/platforms/cx/units?*fresh=1*", lambda route: pending.append(route))
        self.page.evaluate("""async () => {
            const { loadUnits } = await import('/app/units.js');
            loadUnits('cx', 'cx-1', true);
            loadUnits('cx', 'cx-1', true);
        }""")
        for _ in range(60):
            if len(pending) == 2:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(pending), 2)

        pending[1].fulfill(status=200, content_type="application/json", json=self._units_payload("较新刷新")[1])
        self.page.locator(".chapter .name", has_text="较新刷新").wait_for(timeout=3000)
        self.page.wait_for_function("() => !document.querySelector('[data-units-fresh]')?.disabled", timeout=1500)
        pending[0].fulfill(status=200, content_type="application/json", json=self._units_payload("较早刷新")[1])
        self.page.wait_for_timeout(500)
        self.assertEqual(self.page.locator(".chapter .name").all_text_contents(), ["较新刷新"])

    def test_units_inflight_result_from_previous_user_is_dropped(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [CX_COURSE]
        old_gate = self._gate()
        old_started = threading.Event()

        def units(raw_path):
            query = parse_qs(urlsplit(raw_path).query)
            if query["course"][0] != "cx-1":
                return self._units_payload()
            if query.get("fresh") == ["1"]:
                return self._units_payload("新账号目录", progress=66)
            old_started.set()
            old_gate.wait(10)
            return self._units_payload("旧账号目录", progress=10)

        self.server.units_handler = units
        self.page.goto(self.base + "#/course/cx/cx-1", wait_until="domcontentloaded")
        button = self.page.locator("[data-units-fresh]")
        button.wait_for(timeout=3000)
        self.assertTrue(old_started.wait(3))

        self.server.auth_user = {"id": "b2", "username": "second", "role": "member"}
        self.page.evaluate("import('/app/router.js').then((m) => m.loadMe())")
        self.assertEqual(self.page.evaluate("import('/app/api.js').then((m) => m.session.user.id)"), "b2")

        button.click()
        self.page.locator(".chapter .name", has_text="新账号目录").wait_for(timeout=3000)
        old_gate.set()
        self.page.wait_for_timeout(500)
        self.assertEqual(self.page.locator(".chapter .name").all_text_contents(), ["新账号目录"])
        progress = self.page.evaluate(
            "import('/app/api.js').then((m) => m.state.courses.cx.find((c) => c.id === 'cx-1').progress)"
        )
        self.assertEqual(progress, 66)

    def test_cx_homework_draft_preview_is_readonly_escaped_and_adaptive(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM, {"id": "zhs", "name": "智慧树", "short": "智慧树", "login": "qr",
                                              "logged_in": True, "features": {"answer": True}}]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.zhs_courses = [{"id": "zhs-hw", "name": "智慧树课程", "kind": "shared", "progress": 0,
                                    "features": {"answer": True, "qa": False}}]
        staged = {"id": "homework-123", "name": "第二次<独立>作业", "category": "独立作业", "status": "暂存",
                  "preview": True, "available": False, "done": False}
        self.server.cx_tasks = [
            staged,
            {"id": "homework-124", "name": "未开放预览", "category": "独立作业", "status": "暂存", "preview": False,
             "available": False, "done": False},
            {"id": "homework-125", "name": "已提交作业", "category": "独立作业", "status": "已提交", "preview": True,
             "available": False, "done": True},
            {"id": "work-1", "name": "章节测验草稿", "category": "章节测验", "status": "暂存", "preview": True,
             "available": False, "done": False},
        ]
        self.server.zhs_tasks = [dict(staged, id="homework-zhs")]
        reply = {"questions": [
            {"title": "1. 下面哪个是<script>window.__xss=1</script>正确的？", "options": ["A. <b>甲</b>", "B. 乙"],
             "answer": "B", "note": "答对可得分"},
            {"title": "2. 简述过程", "options": ["要点一", "要点二"], "answer": "", "note": "主观题请到学习通查看"},
        ]}
        self.server.preview_handler = lambda body: (200, reply)
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))

        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        self.page.locator('[data-hw-preview="homework-123"]').wait_for(timeout=3000)
        self.assertEqual(self.page.locator("[data-hw-preview]").count(), 1)
        self.assertEqual(self.page.locator("[data-hw-preview]").text_content().strip(), "预览草稿")
        self.assertTrue(self.page.locator('[data-hw-preview="homework-123"]').evaluate("el => el.classList.contains('link')"))
        self.assertEqual(self.server.preview_bodies, [])

        self.page.locator('[data-hw-preview="homework-123"]').click()
        dialog = self.page.locator("dialog.modal.draft_preview[open]")
        dialog.wait_for(timeout=3000)
        self.page.locator(".draft_q").nth(1).wait_for(timeout=3000)
        self.assertEqual(self.server.preview_bodies, [{"course": "cx-1", "task": "homework-123"}])
        self.assertEqual(self.server.preview_types, ["application/json"])
        self.assertIn("第二次<独立>作业", dialog.text_content())
        self.assertIn("1. 下面哪个是<script>window.__xss=1</script>正确的？", dialog.locator(".draft_qtitle").nth(0).text_content())
        self.assertEqual(dialog.locator(".draft_opts li").all_text_contents()[:2], ["A. <b>甲</b>", "B. 乙"])
        self.assertEqual(dialog.locator(".draft_ans").nth(0).text_content(), "暂存答案：B")
        self.assertIn("主观题请到学习通查看", dialog.locator(".draft_ans.note").text_content())
        self.assertEqual(dialog.locator("script").count(), 0)
        self.assertIsNone(self.page.evaluate("() => window.__xss"))
        self.assertEqual(self.page.locator('button.paper[data-paper="homework-123"]').count(), 0)

        # Answers stay out of browser storage and global state; no answer job or selection starts.
        stored = self.page.evaluate("() => JSON.stringify(localStorage) + JSON.stringify(sessionStorage)")
        self.assertNotIn("主观题请到学习通查看", stored)
        selected = self.page.evaluate("import('/app/api.js').then((m) => [...m.selectedOf('cx:cx-1')])")
        self.assertEqual(selected, [])
        self.assertEqual(self.page.evaluate("import('/app/api.js').then((m) => m.state.jobs.length)"), 0)

        for theme in ("", "night"):
            self.page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            self.assertGreaterEqual(self._contrast_ratio(".draft_qtitle"), 4.5)
            self.assertGreaterEqual(self._contrast_ratio(".draft_ans"), 4.5)
            self.assertGreaterEqual(self._contrast_ratio(".draft_ans.note"), 4.5)

        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.wait_for_timeout(300)
        box = dialog.bounding_box()
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 361)
        self.assertLessEqual(self.page.evaluate("() => document.documentElement.scrollWidth"), 360)

        dialog.locator("[data-cancel]").click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        self.assertNotIn("主观题请到学习通查看", self.page.content())

        # Non-cx courses never offer the preview button even for the same task shape.
        self.page.goto(self.base + "#/course/zhs/zhs-hw/answer", wait_until="domcontentloaded")
        self.page.get_by_text("第二次<独立>作业").wait_for(timeout=3000)
        self.assertEqual(self.page.locator("[data-hw-preview]").count(), 0)
        self.assertEqual(errors, [])

    def test_cx_homework_compound_preview_is_readonly(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.cx_tasks = [{"id": "homework-123", "name": "综合作业", "category": "独立作业", "status": "暂存",
                                 "preview": True, "available": False, "done": False}]
        material = "第一段材料<script>window.__xss=1</script>\n第二段换行"
        long_item = "A. " + "很长未断行选项" * 30
        reply = {"version": "ver-compound", "questions": [
            {"kind": "single", "title": "1. 阅读材料", "material": material,
             "options": ["A. 共用甲", "B. 共用乙"],
             "parts": [{"title": "（1）子题一", "options": ["A. 子甲", "B. 子乙"], "savedAnswer": "AB"},
                       {"title": "（2）子题二", "options": ["A. 子丙", "B. 子丁"], "savedAnswer": "对"}],
             "answer": "private-raw-answer", "note": "暂存答案请在学习通核对"},
            {"kind": "single", "title": "2. 连线题", "groups": [["1. 春", "2. 秋"], [long_item, "B. 暖"]],
             "answer": "", "note": "暂存答案请在学习通核对"},
            {"kind": "single", "title": "3. 普通单选", "options": ["A. 对", "B. 错"], "answer": "B", "note": ""},
        ]}
        self.server.preview_handler = lambda body: (200, reply)
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        self.page.locator('[data-hw-preview="homework-123"]').wait_for(timeout=3000)
        self.page.locator('[data-hw-preview="homework-123"]').click()
        dialog = self.page.locator("dialog.modal.draft_preview[open]")
        dialog.locator(".draft_q").nth(2).wait_for(timeout=3000)

        # Any compound question forces the whole draft read-only despite kind/version.
        self.assertEqual(dialog.locator("input, [data-draft-opt], [data-hw-save], [data-hw-submit]").count(), 0)
        self.assertIn("暂存答案：B", dialog.locator(".draft_q").nth(2).text_content())
        self.assertEqual(self.server.save_bodies, [])
        self.assertEqual(self.server.submit_bodies, [])

        q0 = dialog.locator(".draft_q").nth(0)
        mat = q0.locator(".draft_material")
        self.assertEqual(mat.count(), 1)
        self.assertEqual(mat.text_content(), material)
        self.assertEqual(mat.evaluate("el => getComputedStyle(el).whiteSpace"), "pre-wrap")
        self.assertNotIn("private-raw-answer", q0.text_content())
        self.assertEqual(dialog.text_content().count("请在学习通核对"), 1)
        self.assertIn("只读", dialog.locator(".draft_ans.note").text_content())
        # Shared options appear once before parts; each part shows its own stem and options in order.
        self.assertEqual(q0.locator(":scope > .draft_opts > li").all_text_contents(), ["A. 共用甲", "B. 共用乙"])
        parts = q0.locator(".draft_part")
        self.assertEqual(parts.count(), 2)
        self.assertIn("（1）子题一", parts.nth(0).locator(".draft_qtitle").text_content())
        self.assertEqual(parts.nth(0).locator(".draft_opts li").all_text_contents(), ["A. 子甲", "B. 子乙"])
        self.assertIn("（2）子题二", parts.nth(1).locator(".draft_qtitle").text_content())
        self.assertEqual(parts.nth(1).locator(".draft_opts li").all_text_contents(), ["A. 子丙", "B. 子丁"])
        self.assertEqual(parts.nth(0).locator(".draft_ans").text_content(), "暂存答案：AB")
        self.assertEqual(parts.nth(1).locator(".draft_ans").text_content(), "暂存答案：对")
        pos = q0.evaluate("""el => {
            const shared = el.querySelector(":scope > .draft_opts");
            const first = el.querySelector(".draft_part");
            return shared.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING;
        }""")
        self.assertTrue(pos)

        # Matching groups are labeled and stacked, never paired side by side.
        q1 = dialog.locator(".draft_q").nth(1)
        labels = q1.locator(".draft_grouptitle").all_text_contents()
        self.assertEqual(labels, ["第 1 组", "第 2 组"])
        groups = q1.locator(".draft_group")
        self.assertEqual(groups.nth(0).locator("li").all_text_contents(), ["1. 春", "2. 秋"])
        self.assertEqual(groups.nth(1).locator("li").all_text_contents(), [long_item, "B. 暖"])
        g1 = groups.nth(0).bounding_box()
        g2 = groups.nth(1).bounding_box()
        self.assertGreaterEqual(g2["y"], g1["y"] + g1["height"] - 1)

        self.assertEqual(dialog.locator("script").count(), 0)
        self.assertIsNone(self.page.evaluate("() => window.__xss"))
        self.assertNotIn("第一段材料", self.page.evaluate("() => JSON.stringify(localStorage) + JSON.stringify(sessionStorage)"))
        for theme in ("", "night"):
            self.page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            self.assertGreaterEqual(self._contrast_ratio(".draft_material"), 4.5)
            self.assertGreaterEqual(self._contrast_ratio(".draft_grouptitle"), 4.5)

        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.wait_for_timeout(300)
        box = dialog.bounding_box()
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 361)
        self.assertLessEqual(self.page.evaluate("() => document.documentElement.scrollWidth"), 360)
        overflow = self.page.evaluate("() => [...document.querySelectorAll('.draft_body, .draft_material, .draft_opts')]"
                                     ".some((el) => el.scrollWidth > el.clientWidth + 1)")
        self.assertFalse(overflow)
        self.assertEqual(len(self.server.preview_bodies), 1)
        self.assertEqual(errors, [])

    def test_cx_homework_draft_formula_only_readonly_and_part_saved_answer_filter(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.cx_tasks = [{"id": "homework-123", "name": "公式与阅读草稿", "category": "独立作业", "status": "暂存",
                                 "preview": True, "available": False, "done": False}]
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        button = self.page.locator('[data-hw-preview="homework-123"]')
        button.wait_for(timeout=3000)
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))

        formula = {"kind": "single", "hasFormula": True, "title": "1. 已知 [公式：x<y] 求值",
                   "options": ["A. [公式：x+y]", "B. 2"], "answer": "B"}
        self.server.preview_handler = lambda body: (200, {"version": "v", "questions": [formula]})
        button.click()
        dialog = self.page.locator("dialog.draft_preview[open]")
        dialog.locator(".draft_q").wait_for(timeout=3000)
        self.assertEqual(dialog.locator("input, [data-hw-save], [data-hw-submit]").count(), 0)
        self.assertIn("只读", dialog.locator(".draft_ans.note").text_content())
        self.assertIn("[公式：x<y]", dialog.locator(".draft_qtitle").text_content())
        self.assertIn("暂存答案：B", dialog.locator(".draft_q").text_content())
        dialog.locator("[data-cancel]").click()

        # Only allow saved choice letters present in the part and boolean labels.
        bad = [None, 123, "123", "AA", "C", "ID", '{"answer":"A"}', "<img src=x>"]
        parts = [{"title": "判断", "options": [], "savedAnswer": "错"}]
        parts.extend({"title": "单选", "options": ["A. 甲", "B. 乙"], "savedAnswer": value,
                      "answer": "RAW_PART"} for value in bad)
        reply = {"version": "v", "questions": [{"kind": "single", "title": "阅读", "parts": parts}]}
        self.server.preview_handler = lambda body: (200, reply)
        button.click()
        dialog.locator(".draft_part").first.wait_for(timeout=3000)
        self.assertEqual(dialog.locator(".draft_part .draft_ans").all_text_contents(), ["暂存答案：错"])
        self.assertNotIn("RAW_PART", dialog.text_content())
        self.assertEqual(dialog.locator("img, script, input, [data-hw-save], [data-hw-submit]").count(), 0)
        self.assertEqual(self.server.save_bodies, [])
        self.assertEqual(self.server.submit_bodies, [])
        self.assertEqual(errors, [])

    def test_cx_homework_draft_preview_handles_loading_errors_and_stale_contexts(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.cx_tasks = [{"id": "homework-123", "name": "实践作业", "category": "独立作业", "status": "暂存",
                                 "preview": True, "available": False, "done": False}]
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        button = self.page.locator('[data-hw-preview="homework-123"]')
        button.wait_for(timeout=3000)
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))

        # Close during loading: a late response must not write into the page or storage.
        gate1, started1 = self._gate(), threading.Event()

        def slow_one(body):
            started1.set()
            gate1.wait(10)
            return 200, {"questions": [{"title": "1. 旧草稿", "options": [], "answer": "LATE_ANSWER_ONE", "note": ""}]}

        self.server.preview_handler = slow_one
        button.click()
        dialog = self.page.locator("dialog.modal.draft_preview[open]")
        dialog.wait_for(timeout=3000)
        self.assertTrue(started1.wait(3))
        self.assertIn("正在读取", dialog.text_content())
        dialog.locator("[data-cancel]").click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        gate1.set()
        self.page.wait_for_timeout(400)
        self.assertNotIn("LATE_ANSWER_ONE", self.page.content())

        # Server error shows inside the dialog; a fresh click can succeed and Escape closes it.
        fail_once = [True]

        def flaky(body):
            if fail_once[0]:
                fail_once[0] = False
                return 503, {"error": "草稿读取失败，稍后再试"}
            return 200, {"questions": [{"title": "1. 重试成功", "options": ["A. 对"], "answer": "A", "note": ""}]}

        self.server.preview_handler = flaky
        button.click()
        self.page.locator("dialog.draft_preview .form_msg", has_text="草稿读取失败").wait_for(timeout=3000)
        self.page.locator("dialog.draft_preview [data-cancel]").click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        button.click()
        self.page.locator("dialog.draft_preview .draft_q", has_text="重试成功").wait_for(timeout=3000)
        self.page.keyboard.press("Escape")
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)

        # Route switch closes the modal and drops the pending response.
        gate2, started2 = self._gate(), threading.Event()

        def slow_route(body):
            started2.set()
            gate2.wait(10)
            return 200, {"questions": [{"title": "1. 路由外", "options": [], "answer": "LATE_ROUTE_ANSWER", "note": ""}]}

        self.server.preview_handler = slow_route
        button.click()
        self.assertTrue(started2.wait(3))
        dialog.wait_for(timeout=3000)
        self.page.evaluate("location.hash = '#/settings/account'")
        self.page.get_by_role("heading", name="设置").wait_for(timeout=3000)
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        gate2.set()
        self.page.wait_for_timeout(400)
        self.assertNotIn("LATE_ROUTE_ANSWER", self.page.content())

        # Switching accounts while a read is pending must never show the previous user's draft.
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        button = self.page.locator('[data-hw-preview="homework-123"]')
        button.wait_for(timeout=3000)
        gate3, started3 = self._gate(), threading.Event()

        def slow_user(body):
            started3.set()
            gate3.wait(10)
            return 200, {"questions": [{"title": "1. 账号A", "options": [], "answer": "ACCOUNT_A_SECRET", "note": ""}]}

        self.server.preview_handler = slow_user
        button.click()
        self.assertTrue(started3.wait(3))
        dialog.wait_for(timeout=3000)
        self.server.auth_user = {"id": "b2", "username": "second", "role": "member"}
        self.page.evaluate("import('/app/router.js').then((m) => m.loadMe())")
        self.assertEqual(self.page.evaluate("import('/app/api.js').then((m) => m.session.user.id)"), "b2")
        gate3.set()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview[open]')", timeout=3000)
        self.page.wait_for_timeout(300)
        self.assertNotIn("ACCOUNT_A_SECRET", self.page.content())
        self.assertNotIn("ACCOUNT_A_SECRET", self.page.evaluate("() => JSON.stringify(localStorage)"))
        self.assertEqual(errors, [])

    def test_cx_homework_draft_manual_edit_save_and_confirm_submit(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.cx_tasks = [{"id": "homework-123", "name": "章节作业", "category": "独立作业", "status": "暂存",
                                 "preview": True, "available": False, "done": False}]

        def preview(version, multi="AC", single="B", judge="对"):
            return {"version": version, "questions": [
                {"kind": "multiple", "title": "多选题", "options": ["C. 四", "A. 二", "B. 一"], "answer": multi, "note": ""},
                {"kind": "single", "title": "单选题", "options": ["B. 乙", "A. 甲"], "answer": single, "note": ""},
                {"kind": "judge", "title": "判断题", "options": [], "answer": judge, "note": ""},
            ]}

        self.server.preview_handler = lambda body: (200, preview("draft-ver-1"))
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        button = self.page.locator('[data-hw-preview="homework-123"]')
        button.wait_for(timeout=3000)
        button.click()
        dialog = self.page.locator("dialog.modal.draft_preview[open]")
        dialog.locator("input[type='checkbox']").nth(0).wait_for(timeout=3000)

        boxes = dialog.locator("input[type='checkbox']")
        self.assertEqual([boxes.nth(i).get_attribute("value") for i in range(3)], ["C", "A", "B"])
        self.assertTrue(boxes.nth(0).is_checked() and boxes.nth(1).is_checked() and not boxes.nth(2).is_checked())
        save = dialog.locator("[data-hw-save]")
        submit = dialog.locator("[data-hw-submit]")
        self.assertTrue(save.is_disabled())
        self.assertTrue(submit.is_visible())

        # Uncheck A, then tick B: checked DOM order is C,B so answers must be sorted by letter.
        boxes.nth(1).click()
        boxes.nth(2).click()
        self.assertTrue(save.is_enabled())
        self.assertEqual(submit.count(), 0)

        # In-flight save shows its action, disables controls and cannot be re-entered.
        save_gate, save_started = self._gate(), threading.Event()

        def slow_save(body):
            save_started.set()
            save_gate.wait(10)
            return 200, preview("draft-ver-2", multi=body["answers"][0])

        self.server.save_handler = slow_save
        save.click()
        self.assertTrue(save_started.wait(3))
        self.assertTrue(save.is_disabled())
        self.assertIn("暂存中", save.text_content())
        self.assertTrue(boxes.nth(0).is_disabled())
        save.dispatch_event("click")
        self.assertEqual(self.server.save_bodies, [{"course": "cx-1", "task": "homework-123",
                                                  "version": "draft-ver-1", "answers": ["BC", "B", "对"]}])
        save_gate.set()
        dialog.locator("[data-hw-submit]:not([disabled])").wait_for(timeout=3000)
        self.assertTrue(save.is_disabled())
        for theme in ("", "night"):
            self.page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            self.assertGreaterEqual(self._contrast_ratio(".draft_choice"), 4.5)
        stored = self.page.evaluate("() => JSON.stringify(localStorage) + JSON.stringify(sessionStorage)")
        self.assertNotIn("draft-ver-2", stored)

        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.wait_for_timeout(200)
        box = dialog.bounding_box()
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 361)
        self.assertLessEqual(self.page.evaluate("() => document.documentElement.scrollWidth"), 360)

        # data-confirm arms on the first press and only submits on the second.
        submit.click()
        self.assertEqual(self.server.submit_bodies, [])
        self.assertTrue(submit.evaluate("el => el.classList.contains('armed')"))
        self.assertIn("确认交卷", submit.text_content())
        self.server.submit_handler = lambda body: (200, {"submitted": True})
        submit.click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        self.assertEqual(self.server.submit_bodies, [{"course": "cx-1", "task": "homework-123",
                                                    "version": "draft-ver-2", "confirmed": True}])
        self.page.locator(".toast.show", has_text="已交卷").wait_for(timeout=3000)
        self.page.wait_for_timeout(300)
        self.assertTrue(any("course=cx-1" in p and "fresh=1" in p for p in self.server.task_gets), self.server.task_gets)
        self.assertEqual(errors, [])

    def test_cx_homework_draft_save_failure_locks_retry_and_non_editable_stays_readonly(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [CX_PLATFORM]
        self.server.cx_courses = [dict(CX_COURSE, features={"answer": True, "study": True})]
        self.server.cx_tasks = [{"id": "homework-123", "name": "实践作业", "category": "独立作业", "status": "暂存",
                                 "preview": True, "available": False, "done": False}]
        reply = {"version": "ver-fail", "questions": [
            {"kind": "judge", "title": "判断", "options": [], "answer": "对", "note": ""},
            {"kind": "single", "title": "单选", "options": ["A. 是", "B. 否"], "answer": "", "note": ""},
        ]}
        self.server.preview_handler = lambda body: (200, reply)
        self.server.save_handler = lambda body: (503, {"error": "草稿版本已变化"})
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.page.goto(self.base + "#/course/cx/cx-1/answer", wait_until="domcontentloaded")
        button = self.page.locator('[data-hw-preview="homework-123"]')
        button.wait_for(timeout=3000)
        button.click()
        dialog = self.page.locator("dialog.modal.draft_preview[open]")
        dialog.locator("input").first.wait_for(timeout=3000)

        # An incomplete saved draft has no submit entry; once complete and dirty it still waits for staging.
        self.assertEqual(dialog.locator("[data-hw-submit]").count(), 0)
        save = dialog.locator("[data-hw-save]")
        self.assertTrue(save.is_disabled())
        dialog.locator("input[value='B']").check()
        self.assertTrue(save.is_enabled())
        self.assertEqual(dialog.locator("[data-hw-submit]").count(), 0)

        # A failed write disables both actions until the dialog is closed and reloaded.
        save.click()
        dialog.locator('.form_msg[role="alert"]', has_text="草稿版本已变化").wait_for(timeout=3000)
        self.assertTrue(save.is_disabled())
        save.dispatch_event("click")
        self.assertEqual(len(self.server.save_bodies), 1)
        dialog.locator("[data-cancel]").click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)

        # Empty version or any non-choice question kind stays read-only.
        for variant in (
            {"version": "", "questions": [{"kind": "single", "title": "只读一", "options": ["A. 甲"], "answer": "A", "note": ""}]},
            {"version": "ver-blank", "questions": [
                {"kind": "judge", "title": "判断", "options": [], "answer": "对", "note": ""},
                {"kind": "blank", "title": "填空", "options": [], "answer": "答案", "note": ""},
            ]},
        ):
            self.server.preview_handler = lambda body, v=variant: (200, v)
            button.click()
            dialog.locator(".draft_q").first.wait_for(timeout=3000)
            self.assertEqual(dialog.locator("input").count(), 0)
            self.assertEqual(dialog.locator("[data-hw-save], [data-hw-submit]").count(), 0)
            dialog.locator("[data-cancel]").click()
            self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)

        # Closing during a pending save drops its late response and never reports success.
        gate, started = self._gate(), threading.Event()

        def late_save(body):
            started.set()
            gate.wait(10)
            return 200, reply

        self.server.preview_handler = lambda body: (200, {
            "version": "ver-late", "questions": [{"kind": "judge", "title": "判断", "options": [], "answer": "对", "note": ""}]})
        self.server.save_handler = late_save
        button.click()
        dialog.locator("input[value='错']").wait_for(timeout=3000)
        dialog.locator("input[value='错']").check()
        dialog.locator("[data-hw-save]").click()
        self.assertTrue(started.wait(3))
        dialog.locator("[data-cancel]").click()
        self.page.wait_for_function("() => !document.querySelector('dialog.draft_preview')", timeout=3000)
        gate.set()
        self.page.wait_for_timeout(400)
        self.assertNotIn("已暂存", self.page.locator(".toast").text_content())
        self.assertEqual(errors, [])

    def _hike_payload(self, done=(), doc_done=True):
        # Unfinished hike videos come back as kind=video, state=skipped (zhs/main.py).
        vids = [("v1", "第一节视频"), ("v2", "第二节视频")]
        units = [{"id": uid, "name": name, "kind": "video", "state": "done" if uid in done else "skipped"}
                 for uid, name in vids]
        units.append({"id": "d1", "name": "课程资料", "kind": "doc", "state": "done" if doc_done else "skipped"})
        return {"chapters": [{"name": "翻转第一章", "units": units}]}

    def _shorten_sync_interval(self):
        self.page.add_init_script("""
            const __origTimeout = window.setTimeout.bind(window);
            window.__syncIntervals = [];
            window.setTimeout = function (fn, ms) {
                if (ms === 60000) { window.__syncIntervals.push(ms); ms = 200; }
                return __origTimeout.apply(window, [fn, ms].concat([].slice.call(arguments, 2)));
            };
        """)

    def test_hike_progress_sync_lifecycle_scope_and_mobile(self):
        self.server.release_courses.set()
        self.server.platforms = [PLATFORMS[1]]
        self.server.zhs_courses = [HIKE_COURSE, COURSE]
        import time
        state = {"payload": self._hike_payload(), "fresh": 0, "active": 0, "peak": 0, "lock": threading.Lock()}

        def units(raw_path):
            with state["lock"]:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                if "fresh=1" in raw_path:
                    state["fresh"] += 1
            time.sleep(0.06)
            with state["lock"]:
                state["active"] -= 1
            return 200, state["payload"]

        self.server.units_handler = units
        self._shorten_sync_interval()
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.page.goto(self.base + "#/course/zhs/hike-1", wait_until="domcontentloaded")
        self.page.get_by_role("heading", name="翻转课堂").wait_for(timeout=3000)

        # Only an unfinished doc and finished videos: no sync entry; manual refresh kept.
        state["payload"] = self._hike_payload(done=("v1", "v2"), doc_done=False)
        self.page.evaluate("import('/app/units.js').then((m) => m.loadUnits('zhs', 'hike-1', true))")
        self.page.locator(".chapter .name", has_text="翻转第一章").wait_for(timeout=3000)
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.locator("[data-units-sync]").count(), 0)
        self.assertEqual(self.page.locator("[data-units-fresh]").count(), 1)

        # Unfinished video appears -> sync entry shows up.
        state["payload"] = self._hike_payload()
        self.page.evaluate("import('/app/units.js').then((m) => m.loadUnits('zhs', 'hike-1', true))")
        sync_btn = self.page.locator("[data-units-sync]")
        sync_btn.wait_for(timeout=3000)
        self.assertEqual(sync_btn.text_content().strip(), "同步进度")
        base_fresh = state["fresh"]
        self.assertEqual(state["active"], 0)
        state["peak"] = 0

        # Click -> immediate fresh read, button becomes 停止同步, next read after ~60s interval (shortened here).
        sync_btn.click()
        self.page.wait_for_function("() => document.querySelector('[data-units-sync]')?.textContent.trim() === '停止同步'")
        self.page.wait_for_function("() => window.__syncIntervals.length >= 1", timeout=3000)
        self.assertEqual(self.page.evaluate("() => window.__syncIntervals[0]"), 60000)
        self.assertGreaterEqual(state["fresh"], base_fresh + 1)
        self.page.wait_for_function("() => window.__syncIntervals.length >= 3", timeout=3000)
        self.assertEqual(state["peak"], 1)  # serial: never two catalog reads at once

        # Manual refresh still works while sync is running.
        self.page.locator("[data-units-fresh]").click()
        self.page.wait_for_timeout(400)

        # All videos done -> stops on its own, removes the sync entry, stops further reads.
        state["payload"] = self._hike_payload(done=("v1", "v2"))
        self.page.wait_for_function("() => !document.querySelector('[data-units-sync]')", timeout=3000)
        settled = state["fresh"]
        self.page.wait_for_timeout(700)
        self.assertEqual(state["fresh"], settled)

        # Non-hike zhs course with unfinished videos never gets the sync entry.
        state["payload"] = self._hike_payload()
        self.page.evaluate("location.hash = '#/course/zhs/shared-1'")
        self.page.get_by_role("heading", name="课程", exact=True).wait_for(timeout=3000)
        self.page.wait_for_timeout(400)
        self.assertEqual(self.page.locator("[data-units-sync]").count(), 0)

        # 360px phone: sync entry and manual refresh fit without horizontal overflow.
        self.page.evaluate("location.hash = '#/course/zhs/hike-1'")
        self.page.evaluate("import('/app/units.js').then((m) => m.loadUnits('zhs', 'hike-1', true))")
        sync_btn.wait_for(timeout=3000)
        self.page.set_viewport_size({"width": 360, "height": 780})
        self.page.wait_for_timeout(300)
        layout = self.page.evaluate("""() => {
            const b = document.querySelector('[data-units-sync]'), r = b.getBoundingClientRect();
            return { right: r.right, width: window.innerWidth, scrollW: document.documentElement.scrollWidth };
        }""")
        self.assertLessEqual(layout["right"], layout["width"])
        self.assertLessEqual(layout["scrollW"], layout["width"])
        self.assertEqual(errors, [])

    def test_hike_progress_sync_stops_on_manual_stop_failure_and_navigation(self):
        self.server.release_courses.set()
        self.server.platforms = [PLATFORMS[1]]
        self.server.zhs_courses = [HIKE_COURSE]
        self.server.units_handler = lambda path: (200, self._hike_payload(done=("v2",)))
        self._shorten_sync_interval()
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.page.goto(self.base + "#/course/zhs/hike-1", wait_until="domcontentloaded")
        self.page.evaluate("import('/app/units.js').then((m) => m.loadUnits('zhs', 'hike-1', true))")
        sync_btn = self.page.locator("[data-units-sync]")
        sync_btn.wait_for(timeout=3000)
        self.page.locator(".chapter .name", has_text="翻转第一章").wait_for(timeout=3000)

        # 1. Stop while a poll is in flight: late response must not overwrite the grid.
        pending = []
        self.page.route("**/api/platforms/zhs/units?*", lambda route: pending.append(route))
        sync_btn.click()
        for _ in range(60):
            if pending:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(pending), 1)
        self.page.locator("[data-units-sync]", has_text="停止同步").click()
        self.page.wait_for_function("() => document.querySelector('[data-units-sync]')?.textContent.trim() === '同步进度'")
        late = self._hike_payload(done=("v1", "v2"))
        late["chapters"][0]["name"] = "晚到的目录"
        try:
            pending[0].fulfill(status=200, content_type="application/json", json=late)
        except Exception:
            pass  # fetch may already be aborted by the browser
        self.page.unroute("**/api/platforms/zhs/units?*")
        self.page.wait_for_timeout(600)
        self.assertNotIn("晚到的目录", self.page.content())
        self.assertNotIn("晚到的目录", self.page.evaluate(
            "import('/app/api.js').then((m) => JSON.stringify(m.state.units))"))
        self.assertEqual(self.page.locator("[data-units-sync]").text_content().strip(), "同步进度")

        # 2. Captcha / rate-limit style failure on a later poll: stops and keeps the error visible, no more polls.
        calls = {"n": 0, "fresh": 0}

        def failing(raw_path):
            if "fresh=1" in raw_path:
                calls["fresh"] += 1
                if calls["fresh"] == 1:
                    return 200, self._hike_payload()
                return 409, {"error": "请到智慧树网页完成验证，再刷新翻转课目录"}
            return 200, self._hike_payload()

        self.server.units_handler = failing
        sync_btn.click()
        self.page.locator(".form_msg[role='alert']", has_text="完成验证").wait_for(timeout=3000)
        self.page.wait_for_function("() => document.querySelector('[data-units-sync]')?.textContent.trim() === '同步进度'")
        failed_at = calls["fresh"]
        self.page.wait_for_timeout(900)
        self.assertEqual(calls["fresh"], failed_at)
        self.assertIn("完成验证", self.page.locator(".form_msg[role='alert']").text_content())

        # Rate-limit failure on the very first click read also stops immediately with its message.
        limited = {"calls": 0}

        def rate_limited(raw_path):
            if "fresh=1" in raw_path:
                limited["calls"] += 1
            return (429, {"error": "操作太频繁，请稍后再试"}) if "fresh=1" in raw_path else (200, self._hike_payload())

        self.server.units_handler = rate_limited
        sync_btn.click()
        self.page.locator(".form_msg[role='alert']", has_text="操作太频繁").wait_for(timeout=3000)
        self.page.wait_for_timeout(500)
        self.assertEqual(limited["calls"], 1)

        # 3. Navigating away stops sync and a late response cannot write back.
        self.server.units_handler = lambda path: (200, self._hike_payload())
        self.page.locator("[data-units-fresh]").click()
        self.page.locator(".chapter .name", has_text="翻转第一章").wait_for(timeout=3000)
        pending2 = []
        self.page.route("**/api/platforms/zhs/units?*", lambda route: pending2.append(route))
        sync_btn.click()
        for _ in range(60):
            if pending2:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(pending2), 1)
        self.page.evaluate("location.hash = '#/settings/account'")
        self.page.get_by_role("heading", name="设置").wait_for(timeout=3000)
        try:
            pending2[0].fulfill(status=200, content_type="application/json", json=late)
        except Exception:
            pass
        self.page.unroute("**/api/platforms/zhs/units?*")
        self.page.evaluate("location.hash = '#/course/zhs/hike-1'")
        self.page.get_by_role("heading", name="翻转课堂").wait_for(timeout=3000)
        back = self.page.locator("[data-units-sync]")
        back.wait_for(timeout=3000)
        self.assertEqual(back.text_content().strip(), "同步进度")
        self.assertEqual(errors, [])

    def test_hike_progress_sync_stops_on_account_switch_and_signout(self):
        self.server.release_courses.set()
        self.server.admin = True
        self.server.platforms = [PLATFORMS[1]]
        self.server.zhs_courses = [HIKE_COURSE]
        self.server.units_handler = lambda path: (200, self._hike_payload())
        self._shorten_sync_interval()
        self.page.goto(self.base + "#/course/zhs/hike-1", wait_until="domcontentloaded")
        self.page.evaluate("import('/app/units.js').then((m) => m.loadUnits('zhs', 'hike-1', true))")
        sync_btn = self.page.locator("[data-units-sync]")
        sync_btn.wait_for(timeout=3000)
        sync_btn.click()
        self.page.locator("[data-units-sync]", has_text="停止同步").wait_for(timeout=2000)

        # Switching account stops sync without starting a fresh loop for the new account.
        self.server.auth_user = {"id": "b2", "username": "second", "role": "member"}
        self.page.evaluate("import('/app/router.js').then((m) => m.loadMe())")
        self.page.wait_for_function("() => import('/app/api.js').then((m) => m.session.user.id === 'b2')", timeout=3000)
        self.page.evaluate("import('/app/jobs.js').then((m) => m.repaint())")
        self.page.wait_for_function("() => document.querySelector('[data-units-sync]')?.textContent.trim() === '同步进度'", timeout=3000)

        # Starting again and signing out stops sync and never auto-resumes after reload.
        self.page.locator("[data-units-sync]", has_text="同步进度").click()
        self.page.locator("[data-units-sync]", has_text="停止同步").wait_for(timeout=2000)
        self.page.locator("[data-me]").first.click()
        # Sign-out awaits the logout request before reloading. Wait for the next document's event.
        with self.page.expect_event("domcontentloaded", timeout=5000):
            self.page.locator("[data-signout]").first.click()
        self.page.locator("[data-units-sync]", has_text="同步进度").wait_for(timeout=3000)
        settled = self.page.evaluate("() => window.__syncIntervals.length")
        self.page.wait_for_timeout(700)
        self.assertEqual(self.page.evaluate("() => window.__syncIntervals.length"), settled)

    def _contrast_ratio(self, selector):
        return self.page.evaluate("""(sel) => {
            const parse = (s) => {
                const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
                return m ? [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]] : [0, 0, 0, 0];
            };
            const blend = (fg, bg) => {
                const a = fg[3];
                return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
            };
            const lum = ([r, g, b]) => {
                const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
                return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
            };
            const el = document.querySelector(sel);
            for (let n = el; n; n = n.parentElement) n.getAnimations?.().forEach((a) => a.finish());
            const layers = [];
            for (let n = el; n; n = n.parentElement) layers.push(parse(getComputedStyle(n).backgroundColor));
            let bg = [255, 255, 255, 1];
            for (const layer of layers.reverse()) bg = blend(layer, bg);
            const fg = blend(parse(getComputedStyle(el).color), bg);
            const l1 = lum(fg), l2 = lum(bg);
            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        }""", selector)

    def test_github_tag_in_desktop_sidebar_and_mobile_me(self):
        repo = "https://github.com/yijunjie07/studia"
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        self.server.release_courses.set()

        # Desktop: quiet icon button in .side_top .brand beside search; .side_foot stays single-row.
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(self.base + "#/jobs", wait_until="domcontentloaded")
        self.page.locator(".side_foot .me").wait_for(timeout=3000)

        self.assertEqual(self.page.locator(f'.side_foot a[href="{repo}"]').count(), 0)
        tag = self.page.locator(f'.side_top .brand a.icon_btn[href="{repo}"]')
        self.assertEqual(tag.count(), 1)
        self.assertTrue(tag.is_visible())
        self.assertEqual(tag.get_attribute("aria-label"), "GitHub")
        self.assertEqual(tag.get_attribute("title"), "GitHub")
        self.assertEqual(tag.get_attribute("target"), "_blank")
        self.assertTrue({"noopener", "noreferrer"}.issubset(set((tag.get_attribute("rel") or "").split())))

        find_box = self.page.locator(".side_top .brand [data-find]").bounding_box()
        tag_box = tag.bounding_box()
        self.assertLessEqual(tag_box["x"] + tag_box["width"], find_box["x"])
        self.assertAlmostEqual(tag_box["y"], find_box["y"], delta=1)
        self.assertEqual(tag_box["width"], find_box["width"])
        self.assertEqual(tag_box["height"], find_box["height"])

        for theme in ("", "night"):
            self.page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            ratio = self._contrast_ratio(f'.side_top .brand a.icon_btn[href="{repo}"]')
            self.assertGreaterEqual(ratio, 4.5, f"brand GitHub icon contrast {ratio:.2f} too low in theme={theme!r}")
        self.page.evaluate("() => { document.documentElement.dataset.theme = ''; }")

        # Account menu still opens cleanly above .me.
        me_box = self.page.locator(".side_foot .me").bounding_box()
        self.page.locator(".side_foot .me").click()
        menu = self.page.locator(".me_menu")
        menu.wait_for(timeout=1500)
        menu_box = menu.bounding_box()
        self.assertLessEqual(menu_box["y"] + menu_box["height"], me_box["y"] + 4)

        # Mobile: hidden everywhere (sidebar is hidden and 我的 page adds no GitHub row).
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(self.base + "#/me", wait_until="domcontentloaded")
        self.page.locator(".me_card").wait_for(timeout=3000)
        self.assertEqual(self.page.locator(f'a[href="{repo}"]:visible').count(), 0)
        self.assertEqual(self.page.locator(f'.page a[href="{repo}"]').count(), 0)
        self.assertEqual(errors, [])

    def test_github_tag_on_hosted_auth_page(self):
        repo = "https://github.com/yijunjie07/studia"
        errors = []
        self.page.on("pageerror", lambda err: errors.append(str(err)))
        auth_url = f"http://127.0.0.1:{self.server.server_port}/?mock&auth=login"

        # Desktop auth page: exactly one visible GitHub link, in .auth_foot, not inside aria-hidden.
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(auth_url, wait_until="domcontentloaded")
        self.page.locator(".auth_card").wait_for(timeout=3000)

        desktop_links = self.page.locator(f'a[href="{repo}"]:visible')
        self.assertEqual(desktop_links.count(), 1)
        foot_link = self.page.locator(f'.auth_foot a[href="{repo}"]')
        self.assertTrue(foot_link.is_visible())
        self.assertEqual(foot_link.text_content().strip(), "GitHub")
        self.assertEqual(foot_link.get_attribute("target"), "_blank")
        self.assertTrue({"noopener", "noreferrer"}.issubset(set((foot_link.get_attribute("rel") or "").split())))
        self.assertIsNone(foot_link.evaluate('el => el.closest(\'[aria-hidden="true"]\')'))

        for theme in ("", "night"):
            self.page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            for sel in (".auth_foot", f'.auth_foot a[href="{repo}"]'):
                ratio = self._contrast_ratio(sel)
                self.assertGreaterEqual(ratio, 4.5, f"{sel} contrast {ratio:.2f} too low in theme={theme!r}")
        self.page.evaluate("() => { document.documentElement.dataset.theme = ''; }")

        # Mobile auth page: .auth_foot hidden and no GitHub link shown.
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assertFalse(self.page.locator(".auth_foot").is_visible())
        self.assertEqual(self.page.locator(f'a[href="{repo}"]:visible').count(), 0)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
