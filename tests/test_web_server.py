import http.client
import json
import queue
import tempfile
import threading
import time
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from cx.api import CxCaptchaRequired
from core.exam_errors import ExamError
from core.reporting import ProgressEvent
from core.settings import SettingsStore
from web.icve import SITES
from web.platforms import PLATFORMS, course_features
from web.courses import _course
from web.server import STATIC, HttpError, LocalAccess, Studia, StudiaServer, _new_job, make_handler, static_build


class WebServerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        self.server = StudiaServer(("127.0.0.1", 0), None)
        self.port = self.server.server_address[1]
        self.server.RequestHandlerClass = make_handler(LocalAccess(self.app, self.port))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, *, token=True, host=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Host": host or "127.0.0.1:%d" % self.port}
        if token:
            headers["X-Studia-Token"] = self.app.token
        data = None
        if body is not None:
            data = json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()

    def test_api_requires_token_and_own_host(self):
        self.assertEqual(self.request("GET", "/api/state", token=False)[0], 403)
        self.assertEqual(self.request("GET", "/api/state", host="evil.example")[0], 403)
        self.assertEqual(self.request("GET", "/", host="evil.example")[0], 403)
        status, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertEqual([p["id"] for p in state["platforms"]], ["mooc", "zhs", "cx"])
        self.assertFalse(any(p["logged_in"] for p in state["platforms"]))
        self.assertEqual(state["jobs"], [])

    def test_event_stream_asks_proxies_not_to_buffer(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/events?t=" + self.app.token, headers={"Host": "127.0.0.1:%d" % self.port})
        self.assertEqual(conn.getresponse().getheader("X-Accel-Buffering"), "no")

    def test_a_tab_that_fell_behind_is_told_to_catch_up(self):
        full = queue.Queue(maxsize=1)
        self.app.subscribers.add(full)
        self.app.publish({"type": "account"})
        self.app.publish({"type": "account"})  # the tab stopped reading: this one is dropped
        self.assertTrue(full.missed)
        self.app.subscribers.discard(full)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/events?t=" + self.app.token, headers={"Host": "127.0.0.1:%d" % self.port})
        response = conn.getresponse()
        deadline = time.monotonic() + 5
        while not self.app.subscribers and time.monotonic() < deadline:
            time.sleep(0.01)
        tab = next(iter(self.app.subscribers))
        self.assertFalse(tab.missed)
        tab.missed = True
        self.app.publish({"type": "account"})
        said = []
        while len(said) < 2:
            line = response.readline()
            if line.startswith(b"data: "):
                said.append(json.loads(line[6:]))
        self.assertEqual(said, [{"type": "account"}, {"type": "missed"}])
        self.assertFalse(tab.missed)  # told once

    def test_static_files_stay_inside_the_bundle(self):
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/../settings.py")[0], 404)
        self.assertEqual(self.request("GET", "/%2e%2e/settings.py")[0], 404)
        self.assertEqual(self.request("GET", "/mock.js")[0], 404)

    def test_one_connection_serves_many_requests_and_static_files_revalidate(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/studia.js")
        response = conn.getresponse()
        response.read()
        etag, sock = response.getheader("ETag"), conn.sock
        self.assertEqual(response.getheader("Cache-Control"), "no-cache")
        conn.request("GET", "/studia.js", headers={"If-None-Match": etag})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 304)
        conn.request("GET", "/api/state", headers={"X-Studia-Token": self.app.token})
        response = conn.getresponse()
        self.assertEqual((response.status, response.getheader("Cache-Control")), (200, "no-store"))
        response.read()
        self.assertIs(conn.sock, sock)

    def test_page_names_its_build_so_an_open_page_notices_an_update(self):
        build = json.loads(self.request("GET", "/api/state")[1])["build"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/")
        response = conn.getresponse()
        page = response.read().decode()
        self.assertIn('src="studia.js?v=%s"' % build, page)
        self.assertIn('href="studia.css?v=%s"' % build, page)
        self.assertEqual(response.getheader("ETag"), '"%s"' % build)
        self.assertEqual(self.request("GET", "/studia.js?v=" + build)[0], 200)
        with patch("web.server.static_build", return_value="newer"):  # a file it loads changed: no 304 for the old page
            conn.request("GET", "/", headers={"If-None-Match": '"%s"' % build})
            self.assertIn('src="studia.js?v=newer"', conn.getresponse().read().decode())

    def test_static_files_are_gzipped_for_browsers_that_ask(self):
        import gzip
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/studia.js", headers={"Accept-Encoding": "gzip, deflate, br"})
        response = conn.getresponse()
        packed = response.read()
        self.assertEqual(response.getheader("Content-Encoding"), "gzip")
        self.assertEqual(response.getheader("Vary"), "Accept-Encoding")
        self.assertEqual(gzip.decompress(packed), (STATIC / "studia.js").read_bytes())
        self.assertLess(len(packed), len(gzip.decompress(packed)) // 2)
        etag = response.getheader("ETag")
        self.assertTrue(etag.endswith('-gz"'))
        conn.request("GET", "/studia.js", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 304)
        conn.request("GET", "/studia.js")  # no gzip asked: the plain file, under its own tag
        response = conn.getresponse()
        self.assertEqual((response.getheader("Content-Encoding"), response.read()), (None, (STATIC / "studia.js").read_bytes()))
        self.assertNotEqual(response.getheader("ETag"), etag)

    def test_versioned_assets_are_cached_for_good_and_stale_ones_revalidate(self):
        build = json.loads(self.request("GET", "/api/state")[1])["build"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/")
        self.assertIn('src="theme.js?v=%s"' % build, conn.getresponse().read().decode())
        for name in ("studia.js", "studia.css", "theme.js"):
            conn.request("GET", "/%s?v=%s" % (name, build))
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.getheader("Cache-Control"), "public, max-age=31536000, immutable", name)
        conn.request("GET", "/studia.js?v=000000000000")
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.getheader("Cache-Control"), "no-cache")
        conn.request("GET", "/")
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.getheader("Cache-Control"), "no-cache")  # the page itself always revalidates

    def test_modules_load_from_one_build_and_are_cached_for_good(self):
        build = json.loads(self.request("GET", "/api/state")[1])["build"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)

        def get(path):
            conn.request("GET", path)
            response = conn.getresponse()
            return response, response.read().decode()

        _, entry = get("/studia.js?v=%s" % build)
        self.assertIn('import "./app/base.js?v=%s";' % build, entry)  # the entry hands its build to every module
        response, module = get("/app/api.js?v=%s" % build)
        self.assertEqual(response.getheader("Cache-Control"), "public, max-age=31536000, immutable")
        self.assertIn('from "./base.js?v=%s";' % build, module)
        self.assertNotIn('from "./base.js";', module)
        # Asked for without a build, a module is the file as it is, revalidated each time.
        response, plain = get("/app/api.js")
        self.assertEqual((response.getheader("Cache-Control"), plain),
                         ("no-cache", (STATIC / "app" / "api.js").read_text(encoding="utf-8")))
        tags = {get("/app/api.js?v=%s" % v)[0].getheader("ETag") for v in (build, "000000000000")}
        self.assertEqual(len(tags), 2)  # each build's copy is its own representation
        # The build is written into the script, so only a plain name is; anything else leaves the imports alone.
        _, odd = get("/studia.js?v=%22%3Balert(1)%2F%2F")
        self.assertEqual(odd, (STATIC / "studia.js").read_text(encoding="utf-8"))

    def test_the_build_follows_the_modules_too(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "app").mkdir()
            module = Path(directory) / "app" / "x.js"
            module.write_text("export const x = 1;\n", encoding="utf-8")
            with patch("web.server.STATIC", Path(directory)):
                before = static_build()
                module.write_text("export const x = 22;\n", encoding="utf-8")
                self.assertNotEqual(static_build(), before)

    def test_server_header_does_not_name_the_python_version(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/")
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.getheader("Server"), "Studia")

    def test_answer_pace_is_the_persons_own_choice_locally(self):
        self.assertEqual(json.loads(self.request("GET", "/api/settings")[1])["pace_locked"], False)
        self.assertEqual(self.request("POST", "/api/settings/pace", body={"pace": "fast"})[0], 200)
        self.assertEqual(self.app.answer_pace(), "fast")

    def test_courses_need_login_and_jobs_validate_input(self):
        self.assertEqual(self.request("GET", "/api/platforms/zhs/courses")[0], 401)
        self.assertEqual(self.request("GET", "/api/platforms/nope/courses")[0], 404)
        self.assertEqual(self.request("POST", "/api/jobs", body={"platform": "zhs", "type": "rm", "course": "x"})[0], 400)
        self.assertEqual(self.request("POST", "/api/jobs", body={"platform": "mooc", "type": "review", "course": "x"})[0], 400)
        self.assertEqual(self.request("GET", "/api/platforms/mooc/tasks?course=x")[0], 401)

    def test_jobs_run_in_parallel_except_on_the_same_course_or_zhs_video(self):
        self.app.platforms["zhs"].rows = [{"courseName": "课", "zhs": {"kind": "shared", "courseId": 1}}]
        running = {"id": "a1", "kind": "study", "title": "自动学习", "platform": "zhs", "course": "shared-1",
                   "course_name": "网络课", "started": 0, "cancel": threading.Event()}
        self.app.jobs = {"a1": running}
        status, body = self.request("POST", "/api/jobs", body={"platform": "zhs", "type": "review", "course": "shared-1"})
        self.assertEqual(status, 409)
        self.assertIn("正在自动学习", json.loads(body)["error"])
        check = self.app._check_conflicts
        with self.assertRaisesRegex(Exception, "只能播放一个视频"):
            check("zhs", "shared-2", "study")
        check("zhs", "shared-1", "answer")       # answering the same course is fine
        self.app.zhs_parallel = lambda: True     # the admin switch: other courses may study too
        check("zhs", "shared-2", "study")
        with self.assertRaisesRegex(Exception, "正在自动学习"):
            check("zhs", "shared-1", "review")   # but never two in the same course
        self.app.zhs_parallel = lambda: False
        check("mooc", "m1", "study")             # other platforms are independent
        self.app.jobs = {"a1": dict(running, platform="mooc", course="m1")}
        check("mooc", "m2", "study")             # MOOC courses study side by side
        with self.assertRaisesRegex(Exception, "正在自动学习"):
            check("mooc", "m1", "study")
        self.app.jobs = {str(i): dict(running, id=str(i), platform="mooc", course=str(i)) for i in range(20)}
        with self.assertRaisesRegex(Exception, "排队的任务已有"):
            check("mooc", "m99", "answer")

    def test_finished_job_lands_in_history_with_its_lines(self):
        platform = self.app.platforms["zhs"]
        platform.rows = [{"courseName": "网络课", "zhs": {"kind": "ai", "courseId": "c1"}}]
        platform.client = Mock()
        platform.spec = dict(platform.spec, handler=lambda **kwargs: kwargs["on_progress"](
            ProgressEvent("result", "第一节", status="success")))
        status, body = self.request("POST", "/api/jobs", body={"platform": "zhs", "type": "study", "course": "ai-c1"})
        self.assertEqual(status, 200)
        # The page shows the job from the reply when a proxy holds the event stream back.
        started = json.loads(body)["job"]
        self.assertEqual((started["id"], started["course"]), (json.loads(body)["id"], "ai-c1"))
        for _ in range(50):
            if not self.app.jobs:
                break
            time.sleep(0.02)
        history = json.loads(self.request("GET", "/api/jobs")[1])["history"]
        self.assertEqual(history[0]["state"], "done")
        self.assertEqual((history[0]["platform"], history[0]["course_name"]), ("zhs", "网络课"))
        self.assertEqual(history[0]["lines"][0]["text"], "第一节 · 完成")

    def test_live_cookies_are_saved_back_and_logout_stays_out(self):
        platform = self.app.platforms["zhs"]
        self.app.store.save_session("zhs", Mock(access_token="from-sign-in"))
        platform.client = Mock(access_token="renewed-while-running")
        self.app.shutdown()
        self.assertEqual(self.app.store.session("zhs")["access_token"], "renewed-while-running")
        self.app.login.logout("zhs")
        self.app.save_sessions()
        self.assertIsNone(self.app.store.session("zhs"))

    def test_job_progress_survives_a_page_opened_mid_run(self):
        job = {"id": "j1", "lines": [], "progress": {}}
        self.app.jobs["j1"] = job
        report = self.app.progress_of(job)
        report(ProgressEvent("begin", "智慧树学习", 2, unit="门课程"))
        report(ProgressEvent("unit", "第二节", status="running", key="u2"))
        report(ProgressEvent("result", "网络课", status="success"))
        report(ProgressEvent("resources", "网络课", 616, unit="项资源", completed=165))
        self.assertEqual(job["progress"], {
            "overall": {"name": "智慧树学习", "total": 2, "done": 1, "unit": "门课程"},
            "unit": {"name": "第二节", "key": "u2"},
            "sub": {"name": "网络课", "done": 165, "total": 616, "unit": "项"}})

    def test_captcha_leaves_the_job_waiting_for_the_user(self):
        from zhs.api import CaptchaRequired
        platform = self.app.platforms["zhs"]
        platform.rows = [{"courseName": "网络课", "zhs": {"kind": "ai", "courseId": "c1"}}]
        platform.client = Mock()
        platform.spec = dict(platform.spec, handler=lambda **kwargs: Mock(blocked=CaptchaRequired("请先完成滑块验证")),
                             units=lambda client, row: [{"name": "第一章", "units": []}])
        status, body = self.request("GET", "/api/platforms/zhs/units?course=ai-c1")
        self.assertEqual((status, json.loads(body)["chapters"][0]["name"]), (200, "第一章"))
        self.assertEqual(self.request("POST", "/api/jobs", body={"platform": "zhs", "type": "study", "course": "ai-c1"})[0], 200)
        for _ in range(50):
            if not self.app.jobs:
                break
            time.sleep(0.02)
        job = json.loads(self.request("GET", "/api/jobs")[1])["history"][0]
        self.assertEqual((job["state"], job["summary"]), ("waiting", "请先完成滑块验证"))

    def test_model_test_records_health_and_default_model_cannot_be_deleted(self):
        from core.ai_config import AIConfig
        store = self.app.store
        store.ensure_default_model(AIConfig("https://mochif.com/v1", "gemini-3.8-flash", "test-shared-key"))
        profile_id = store.save_ai_profile(AIConfig("https://api.example.com/v1", "m", "sk-secret-value-1234"))
        with unittest.mock.patch("web.preferences.AIClient") as client:
            client.return_value.check_connection.side_effect = __import__("ai.client", fromlist=["AIError"]).AIError("401")
            status, body = self.request("POST", "/api/settings/models/%s/test" % profile_id)
        self.assertEqual((status, json.loads(body)["health"]), (200, "error"))
        models = {m["id"]: m for m in json.loads(self.request("GET", "/api/settings")[1])["models"]}
        self.assertEqual(models[profile_id]["health"], "error")
        default = next(m for m in models.values() if not m["deletable"])
        self.assertEqual(self.request("POST", "/api/settings/models/%s/delete" % default["id"])[0], 400)
        self.assertEqual(self.request("POST", "/api/settings/models/%s/delete" % profile_id)[0], 200)

    def test_mooc_tasks_are_listed_by_type_with_scores(self):
        platform = self.app.platforms["mooc"]
        row = {"courseName": "英语", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        entries = [(row, {"id": "e/1", "name": "第一单元作业", "score": 92, "_completion_status": "submitted"}, 1),
                   (row, {"id": "q2", "title": "随堂测验", "score": None, "_completion_status": "not_started"}, 3)]
        with unittest.mock.patch("web.courses._mooc_catalog", return_value=entries):
            status, body = self.request("GET", "/api/platforms/mooc/tasks?course=c1")
        tasks = json.loads(body)["tasks"]
        self.assertEqual(status, 200)
        self.assertEqual([(t["id"], t["category"], t["score"]) for t in tasks], [("1-e_1", "作业", "92"), ("3-q2", "测验", None)])
        self.assertEqual(tasks[0]["status"], "已提交")
        self.assertIn("1-e_1", platform.entries["c1"])

    def test_zyk_refresh_logs_the_source_and_display_of_zero_pending_and_missing_scores(self):
        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseName": "网络", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        entries = [(row, dict(item, _completion_status="submitted", studentId="private"), 3)
                   for item in ({"id": "zero", "status": 3, "score": 0},
                                {"id": "pending", "status": 1, "score": None},
                                {"id": "missing", "status": 2})]
        with patch("web.courses._mooc_catalog", return_value=entries), self.assertLogs("web.courses", "DEBUG") as logs:
            status, body = self.request("GET", "/api/platforms/mooc/tasks?course=c1&fresh=1")
        self.assertEqual(status, 200)
        self.assertEqual([row["score"] for row in json.loads(body)["tasks"]], ["0", "待批", None])
        text = "\n".join(logs.output)
        self.assertIn("exam_id=zero · status=3 score=0 · 显示 0", text)
        self.assertIn("exam_id=pending · status=1 score=空 · 显示 待批", text)
        self.assertIn("exam_id=missing · status=2 score=缺失 · 显示 —", text)
        self.assertNotIn("private", text)

    def _fake_exam_api(self, by_category, statuses):
        api = Mock()
        api.catalog.side_effect = lambda row, category: by_category.get(category, [])
        api.completion_status.side_effect = lambda exam_id: statuses.get(exam_id, "unknown")
        return api

    def test_zyk_submitted_papers_are_unselectable_in_list_and_jobs_api(self):
        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseName": "资源库课", "courseId": "czyk", "courseInfoId": "info1"}
        platform.rows, platform.client = [row], Mock()
        items = [
            {"id": "hist-zero", "name": "历史零分", "status": 2, "score": 0},
            {"id": "score-zero", "name": "成绩兜底零分", "status": 2, "score": 0},
            {"id": "pending", "name": "待批测验", "status": 1, "score": None},
            {"id": "open", "name": "未交测验", "status": 0},
            {"id": "custom-off", "name": "禁考已交", "status": 2, "score": 10,
             "_unavailable": ("禁止考试", "老师已禁用")},
        ]
        api = self._fake_exam_api({3: items}, {
            "hist-zero": "submitted", "score-zero": "not_started",
            "pending": "unknown", "open": "not_started", "custom-off": "submitted",
        })
        with patch.dict(SITES["zyk"], {"exams": Mock(return_value=api)}), \
                patch.object(self.app, "_go", side_effect=lambda job, target, p: {"ok": True, "id": job["id"]}):
            status, body = self.request("GET", "/api/platforms/mooc/tasks?course=czyk")
            self.assertEqual(status, 200)
            by_id = {t["id"]: t for t in json.loads(body)["tasks"]}
            for tid in ("3-hist-zero", "3-score-zero", "3-pending"):
                self.assertEqual((by_id[tid]["available"], by_id[tid]["done"], by_id[tid]["status"]),
                                 (False, True, "已提交"), tid)
            self.assertEqual(by_id["3-hist-zero"]["score"], "0")
            self.assertEqual(by_id["3-score-zero"]["score"], "0")
            self.assertEqual(by_id["3-pending"]["score"], "待批")
            self.assertTrue(by_id["3-open"]["available"])
            self.assertFalse(by_id["3-open"]["done"])
            # An existing unavailable reason is kept rather than overwritten.
            self.assertFalse(by_id["3-custom-off"]["available"])
            self.assertEqual(by_id["3-custom-off"]["reason"], "老师已禁用")
            api.paper.assert_not_called()

            for chosen in (["3-hist-zero"], ["3-score-zero"], ["3-pending"], ["3-open", "3-hist-zero"]):
                status, body = self.request("POST", "/api/jobs", body={
                    "platform": "mooc", "type": "answer", "course": "czyk", "tasks": chosen, "auto_submit": True})
                self.assertEqual(status, 400, (chosen, body))
                self.assertIn("刷新", json.loads(body)["error"])
            self.assertEqual(self.app.jobs_state()["jobs"], [])

    @patch.dict("web.server.JOBS")  # _go is mocked, so no worker will retire these jobs.
    def test_zyk_draft_redo_and_other_sites_keep_original_selection(self):
        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseName": "资源库课", "courseId": "czyk"}
        platform.rows, platform.client = [row], Mock()
        api = self._fake_exam_api({3: [
            {"id": "draft", "name": "草稿", "status": 0},
            {"id": "redo", "name": "可重做", "status": 2, "score": 5, "_redo": True},
            {"id": "open", "name": "未交测验", "status": 0},
        ]}, {"draft": "draft", "redo": "submitted", "open": "not_started"})
        with patch.dict(SITES["zyk"], {"exams": Mock(return_value=api)}), \
                patch.object(self.app, "_go", side_effect=lambda job, target, p: {"ok": True, "id": job["id"]}):
            tasks = {t["id"]: t for t in json.loads(self.request("GET", "/api/platforms/mooc/tasks?course=czyk")[1])["tasks"]}
            for tid in ("3-draft", "3-redo", "3-open"):
                self.assertTrue(tasks[tid]["available"], tid)
                self.assertFalse(tasks[tid]["done"], tid)
            for chosen in (["3-draft"], ["3-redo"], ["3-draft", "3-redo", "3-open"]):
                status, body = self.request("POST", "/api/jobs", body={
                    "platform": "mooc", "type": "answer", "course": "czyk", "tasks": chosen, "auto_submit": True})
                self.assertEqual(status, 200, (chosen, body))
                self.app.jobs.clear()

        # MOOC (non-zyk site) keeps its old behavior: score=0 submitted paper is not marked unavailable here.
        mooc_row = {"courseName": "MOOC课", "courseId": "cmooc"}
        platform.rows = [row, mooc_row]
        mooc_api = self._fake_exam_api({1: [{"id": "m1", "name": "MOOC作业", "score": 0}]}, {"m1": "submitted"})
        with patch.dict(SITES["mooc"], {"exams": Mock(return_value=mooc_api)}), \
                patch.object(self.app, "_go", side_effect=lambda job, target, p: {"ok": True, "id": job["id"]}):
            tasks = json.loads(self.request("GET", "/api/platforms/mooc/tasks?course=cmooc")[1])["tasks"]
            self.assertTrue(tasks[0]["available"])
            status, _ = self.request("POST", "/api/jobs", body={
                "platform": "mooc", "type": "answer", "course": "cmooc", "tasks": ["1-m1"], "auto_submit": True})
            self.assertEqual(status, 200)
            self.app.jobs.clear()

        # _selected on another platform still accepts listed entries regardless of availability.
        zhs = self.app.platforms["zhs"]
        zrow = {"courseName": "智慧树课"}
        zhs.entries["shared-9"] = {"2-1": (zrow, {"id": "1", "_unavailable": ("已提交", "已提交")}, 2)}
        self.assertEqual(len(self.app._selected(zhs, "shared-9", ["2-1"])), 1)

    def test_zyk_refresh_explains_only_unambiguous_zero_grades_read_only(self):
        from tests.test_zyk_attempts import FakeSession
        from zyk.exam_api import ZykExamAPI

        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseId": "c1", "id": "enrollment", "courseInfoId": "info"}
        platform.rows, platform.client = [row], Mock(user_id="student", access_token="", default_base_url="https://example")
        items = [{"id": key, "score": 0, "status": 2} for key in ("zero", "conflict", "ambiguous", "failed")]
        details = []

        def handler(method, url, kwargs):
            params = kwargs["params"]
            if url.endswith("/answeredExamList"):
                return {"code": 200, "rows": items if params["categoryId"] == "3" else []}
            exam = params["examId"]
            if url.endswith("/record/list"):
                records = [{"id": "private-" + exam, "status": "2", "score": "0.0"}]
                if exam == "ambiguous":
                    records.append({"id": "other", "status": "2", "score": 80})
                return {"code": 200, "rows": records}
            if url.endswith("/examRecordPaperList"):
                details.append((params["courseInfoId"], params["taskId"]))
                if exam == "failed":
                    return {"code": 400}
                return {"code": 200, "data": [{"score": 0 if exam == "zero" else 5, "fraction": 0,
                                               "stuAnswer": "private-answer", "isRight": 1}]}
            raise AssertionError(url)

        session = FakeSession(handler)
        factory = lambda client: ZykExamAPI(client, session=session)
        with patch.dict(SITES["zyk"], {"exams": factory}), self.assertLogs("zyk.exam_api") as logs:
            path = "/api/platforms/mooc/tasks?course=c1"
            self.assertEqual(self.request("GET", path)[0], 200)
            self.assertEqual(details, [])
            status, body = self.request("GET", path + "&fresh=1")
        self.assertEqual(status, 200)
        self.assertTrue(all(method == "GET" for method, _, _ in session.calls))
        self.assertCountEqual(details, [("info", "private-" + key) for key in ("zero", "conflict", "failed")])
        self.assertNotIn("private", str(logs.output))
        tasks = {t["id"]: t for t in json.loads(body)["tasks"]}
        self.assertTrue(all(t["done"] and not t["available"] and t["score"] == "0" for t in tasks.values()))
        self.assertIn("分值均为 0", tasks["3-zero"]["reason"])
        self.assertIn("判对 1 题", tasks["3-conflict"]["reason"])
        self.assertNotIn("判对", tasks["3-ambiguous"]["reason"])
        self.assertNotIn("判对", tasks["3-failed"]["reason"])

    def test_each_handed_in_paper_drops_the_paper_list_before_the_page_hears_of_it(self):
        # The page rereads the papers on a "submitted" result; a list cached before it would still say 0 points.
        platform = self.app.platforms["mooc"]
        row = {"courseName": "英语", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        self.app._ai, self.app.mooc_memory = Mock(), Mock()
        cached = []

        def run_paper(course, item, category):
            platform.cache[("tasks", "c1")] = (time.time(), ({}, [{"id": item["id"], "score": "0"}]))
            return {"status": "submitted"}

        def publish(event):
            if event.get("kind") == "result":
                cached.append(("tasks", "c1") in platform.cache)

        job = {"id": "j1", "course": "c1", "cancel": threading.Event()}
        selected = [(row, {"id": "e1", "name": "第一单元作业"}, 1), (row, {"id": "e2", "name": "第二单元作业"}, 1)]
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}), \
                patch.object(self.app, "publish", side_effect=publish):
            runner.return_value.run_paper.side_effect = run_paper
            self.assertEqual(self.app._answer(platform, selected, True, job), "处理完成 2/2 份试卷")
        self.assertEqual(cached, [False, False])

    def test_an_old_unconfirmed_paper_is_passed_over_but_a_fresh_one_stops_the_queue(self):
        # 石油加工生产技术 2026-12-09: one stuck paper used to end every later job at 0/9.
        platform = self.app.platforms["mooc"]
        row = {"courseName": "石油加工生产技术", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        self.app._ai, self.app.mooc_memory = Mock(), Mock()
        selected = [(row, {"id": "e1", "name": "第一次作业"}, 1), (row, {"id": "e2", "name": "第二次作业"}, 1)]
        job = {"id": "j1", "course": "c1", "cancel": threading.Event()}
        old = {"status": "submission_unknown", "message": "交卷超时", "failure_class": "transient", "reused": True}
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}):
            runner.return_value.run_paper.side_effect = [old, {"status": "submitted"}]
            self.assertEqual(self.app._answer(platform, selected, True, job), "处理完成 1/2 份试卷")
            self.assertIs(runner.call_args.kwargs["cancel_event"], job["cancel"])
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}):
            runner.return_value.run_paper.side_effect = [dict(old, reused=False), {"status": "submitted"}]
            self.assertEqual(self.app._answer(platform, selected, True, job), "处理完成 0/2 份试卷")
            self.assertEqual(runner.return_value.run_paper.call_count, 1)

    def test_a_mooc_paper_report_shows_its_minimum_submit_time(self):
        # The field list is cut after 24 names: the teacher's 最短交卷时间 must be among the named ones.
        platform = self.app.platforms["mooc"]
        row = {"courseName": "石油加工生产技术", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        self.app._ai, self.app.mooc_memory = Mock(), Mock()
        extras = {"k%02d" % n: n for n in range(40)}
        item = dict(extras, id="e1", name="第一次作业", categoryId=1, minSubmitDuration=5)
        job = {"id": "j1", "course": "c1", "cancel": threading.Event()}
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}):
            runner.return_value.run_paper.return_value = {"status": "error", "message": "平台拒绝交卷",
                                                          "failure_class": "protocol"}
            self.app._answer(platform, [(row, item, 1)], True, job)
        self.assertIn("minSubmitDuration=5", job["findings"][0]["fields"])

    def test_finished_answer_job_tells_failed_partial_and_successful_batches_apart(self):
        platform = self.app.platforms["mooc"]
        for statuses, expected_state, expected_summary in (
                (["error", "needs_review"], "error", "未完成 2 份"),
                (["error", "error"], "error", "未完成 2 份"),
                (["submitted", "error"], "partial", "已交卷 1 份"),
                (["preview", "saved"], "done", "已保存答案 1 份，已生成答案 1 份"),
                (["submission_unknown"], "error", "未开始 1 份")):
            with self.subTest(statuses=statuses):
                papers = ["甲卷", "乙卷"]
                selected = [({}, {"name": name, "id": name}, 1) for name in papers]
                job = _new_job("answer", "AI 答题", "mooc", "c1", "课程", papers=papers)
                self.app.jobs[job["id"]] = job
                runner = Mock()
                runner.run_paper.side_effect = [
                    {"status": status, "failure_class": "eligibility" if status == "error" else "adaptation"}
                    for status in statuses]
                self.app._run_job(job, lambda: self.app._answer_papers(platform, runner, selected, None, job), None)
                self.assertEqual(job["state"], expected_state)
                self.assertIn(expected_summary, job["summary"])
                if statuses == ["error", "error"]:
                    self.assertNotIn("issue_check", job)
                if "needs_review" in statuses:
                    self.assertEqual(len(job["issue_check"]["items"]), 1)

    def test_answer_job_with_no_result_events_is_not_reported_as_success(self):
        job = _new_job("answer", "AI 答题", "mooc", "c1", "课程", papers=["甲卷"] * 47)
        self.app.jobs[job["id"]] = job

        def target():
            self.app.progress_event(job, "begin", "AI 答题", total=47, unit="份试卷",
                                   papers=[{"id": str(i), "name": "甲卷"} for i in range(47)])
            return "处理完成 0/47 份试卷"

        self.app._run_job(job, target, None)
        self.assertEqual(job["state"], "error")
        self.assertIn("未开始 47 份", job["summary"])

    def test_a_zyk_paper_is_answered_under_its_course_info_id(self):
        # The shared runner takes course["id"] as courseInfoId; a 资源库 course row's id may be the enrollment.
        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseName": "资源库课", "courseId": "c1", "id": "enrollment", "courseInfoId": "info"}
        platform.rows, platform.client = [row], Mock()
        self.app._ai, self.app.mooc_memory = Mock(), Mock()
        job = {"id": "j1", "course": "c1", "cancel": threading.Event()}
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["zyk"], {"exams": Mock()}):
            runner.return_value.run_paper.return_value = {"status": "submitted"}
            self.app._answer(platform, [(row, {"id": "e1", "name": "作业一"}, 1)], True, job)
        course = runner.return_value.run_paper.call_args.args[0]
        self.assertEqual((course["id"], course["courseInfoId"]), ("info", "info"))
        self.assertEqual(row["id"], "enrollment")

    def test_zero_grade_filed_after_confirmed_hand_in_even_on_last_paper(self):
        for names in (["甲卷", "乙卷"], ["甲卷"]):
            with self.subTest(names=names):
                platform = self.app.platforms["mooc"]
                row = {"_site": "zyk", "courseId": "c1", "courseInfoId": "info"}
                selected = [(row, {"name": name, "id": name}, 3) for name in names]
                platform.entries["c1"] = {"3-甲卷": selected[0]}
                job = _new_job("answer", "AI 答题", "mooc", "c1", "课程", papers=names)
                self.app.jobs[job["id"]] = job
                runner = Mock()
                runner.capture = {"questions": [{"title": "private"}]}
                runner.run_paper.return_value = {
                    "status": "submitted", "stop_queue": True, "failure_class": "protocol",
                    "message": "已交卷，平台返回 0 分",
                    "findings": [{"code": "paper_grade", "name": "甲卷", "kind": "测验",
                                  "reason_key": "zero_grade", "detail": "判对 3 题，总分 0 分"}],
                }
                self.app.on_run = Mock(return_value=True)
                self.app._run_job(job, lambda: self.app._answer_papers(platform, runner, selected, None, job), None)
                self.assertEqual(runner.run_paper.call_count, 1)
                self.assertEqual(job["state"], "partial")
                self.assertIn("已交卷 1 份", job["summary"])
                self.assertIn("成绩异常", job["summary"])
                self.assertEqual(job["issue_check"]["items"][0]["reason_key"], "zero_grade")
                self.assertEqual(job["issue_check"]["counts"]["unverified"], 1)
                check, run = self.app.on_run.call_args.args
                self.assertEqual(check["items"][0]["code"], "paper_grade")
                self.assertNotIn("private", json.dumps([check, run]))
                self.assertNotIn("3-甲卷", platform.entries.get("c1", {}))

    def test_unverified_zero_stays_visible_without_filing_a_report(self):
        platform = self.app.platforms["mooc"]
        selected = [({"_site": "zyk", "courseId": "c1"}, {"id": "e1", "name": "测验"}, 3)]
        job = _new_job("answer", "AI 答题", "mooc", "c1", "课程", papers=["测验"])
        self.app.jobs[job["id"]] = job
        runner = Mock()
        runner.run_paper.return_value = {"status": "submitted", "stop_queue": True,
                                         "grade_pending": True, "message": "平台返回 0 分，明细不全"}
        self.app._run_job(job, lambda: self.app._answer_papers(platform, runner, selected, None, job), None)
        self.assertEqual(job["state"], "partial")
        self.assertIn("已交卷 1 份", job["summary"])
        self.assertIn("成绩待核对", job["summary"])
        self.assertNotIn("issue_check", job)

    def test_answer_propagates_cancel_and_handles_ai_service_error(self):
        from ai.client import AIServiceError

        platform = self.app.platforms["mooc"]
        row = {"courseName": "英语", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        self.app._ai, self.app.mooc_memory = Mock(), Mock()
        selected = [(row, {"id": "e1", "name": "第一单元作业"}, 1), (row, {"id": "e2", "name": "第二单元作业"}, 1)]

        job = {"id": "j1", "course": "c1", "cancel": threading.Event()}
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}):
            runner.return_value.run_paper.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.app._answer(platform, selected, True, job)

        events = []
        with patch("web.server.AnswerRunner") as runner, patch.dict(SITES["mooc"], {"exams": Mock()}), \
                patch.object(self.app, "publish", side_effect=events.append), \
                patch.object(self.app.store, "save_ai_health") as save_health:
            runner.return_value.run_paper.side_effect = AIServiceError("AI 服务 401")
            summary = self.app._answer(platform, selected, True, job)
        self.assertEqual(summary, "处理完成 0/2 份试卷")
        self.assertEqual(runner.return_value.run_paper.call_count, 1)
        save_health.assert_called_once()
        self.assertTrue(any(e.get("kind") == "result" and e.get("status") == "ai_error" for e in events))

    def test_a_list_with_an_exam_to_open_on_the_platform_is_kept_only_briefly(self):
        # 智慧树's exams open on the platform: coming back after opening one must not find the old list for 10 min.
        platform = self.app.platforms["mooc"]
        row = {"courseName": "英语", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        waiting = {"id": "e1", "name": "期末考试", "_completion_status": "not_started",
                   "_unavailable": ("未开考", "先在平台网页上开考，回到这里会自动刷新。"), "_waiting": True}
        reads = []

        def catalog(client, course, *, review_grades=False):
            reads.append(1)
            return [(row, dict(waiting) if len(reads) == 1 else {"id": "e1", "name": "期末考试"}, 2)]

        with unittest.mock.patch("web.courses._mooc_catalog", side_effect=catalog):
            first = json.loads(self.request("GET", "/api/platforms/mooc/tasks?course=c1")[1])["tasks"][0]
            self.assertEqual((first["available"], first["waiting"]), (False, True))
            self.request("GET", "/api/platforms/mooc/tasks?course=c1")
            self.assertEqual(len(reads), 1)  # within the short wait the list is still reused
            stamp, value = platform.cache[("tasks", "c1")]
            platform.cache[("tasks", "c1")] = (stamp - 31, value)
            again = json.loads(self.request("GET", "/api/platforms/mooc/tasks?course=c1")[1])["tasks"][0]
        self.assertEqual(len(reads), 2)
        self.assertEqual((again["available"], again["waiting"]), (True, False))

    def _exam_with_captcha(self):
        platform = self.app.platforms["zhs"]
        row = {"courseName": "导论", "zhs": {"kind": "shared", "courseId": 3, "recruitId": 9}}
        exam = {"id": "sex-5XxWlDWz-wM3vWWJ5", "name": "期末考试", "_captcha": True, "_start": True,
                "_entry": {"start": True, "remain": 1, "parentId": None, "reviewType": 0},
                "zhs": {"kind": "shared_exam", "recruitId": 9, "courseId": 3, "stuExamId": "5XxWlDWz", "examId": "wM3vWWJ5"}}
        homework = {"id": "shw-1-2", "name": "作业", "zhs": {"kind": "shared_homework", "stuExamId": 1, "examId": 2}}
        platform.rows, platform.client = [row], Mock()
        platform.entries["shared-3"] = {"2-sex-5XxWlDWz-wM3vWWJ5": (row, exam, 2), "1-shw-1-2": (row, homework, 1)}
        platform.client.shared_exam_captcha.side_effect = [(b"\x89PNG-1", "k1"), (b"GIF89a-2", "k2"), (b"\x89PNG-3", "k3")]
        return platform

    def test_an_exam_picture_code_is_read_and_checked_with_the_accounts_login(self):
        from zhs.answer import EntryCheck
        platform = self._exam_with_captcha()
        checks = patch("web.exam_entry.exam_entry_check", return_value=EntryCheck()).start()
        self.addCleanup(patch.stopall)
        status, body = self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual(status, 200)
        got = json.loads(body)
        self.assertEqual(got["step"], "captcha")
        self.assertTrue(got["image"].startswith("data:image/png;base64,"))
        self.assertEqual((got["start"], got["remain"], got["warning"]), (True, 1, ""))
        self.assertEqual(platform.captcha, {"2-sex-5XxWlDWz-wM3vWWJ5": "k1"})
        self.assertEqual(checks.call_count, 1)

        platform.client.shared_exam_captcha_check.return_value = False
        status, body = self.request("POST", "/api/platforms/zhs/exam-captcha",
                                    body={"course": "shared-3", "task": "2-sex-5XxWlDWz-wM3vWWJ5", "code": "ab12"})
        wrong = json.loads(body)
        self.assertEqual((status, wrong["ok"]), (200, False))
        self.assertTrue(wrong["image"].startswith("data:image/gif;base64,"))  # a new picture to try
        platform.client.shared_exam_captcha_check.assert_called_with("ab12", "k1", "5XxWlDWz")

        platform.client.shared_exam_captcha_check.return_value = True
        status, body = self.request("POST", "/api/platforms/zhs/exam-captcha",
                                    body={"course": "shared-3", "task": "2-sex-5XxWlDWz-wM3vWWJ5", "code": " cd34 "})
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        platform.client.shared_exam_captcha_check.assert_called_with("cd34", "k2", "5XxWlDWz")
        self.assertEqual(platform.captcha, {})
        self.assertEqual(checks.call_count, 1)  # the new picture after the wrong code did not walk them again
        self.assertEqual(platform.entry_checked, {})  # the next entry does

        # Each picture is good for one try: sending again without a new one asks for one.
        status, _ = self.request("POST", "/api/platforms/zhs/exam-captcha",
                                 body={"course": "shared-3", "task": "2-sex-5XxWlDWz-wM3vWWJ5", "code": "cd34"})
        self.assertEqual(status, 409)

    def test_an_exam_requiring_location_serves_qr_polls_and_moves_on_to_captcha(self):
        from zhs.answer import EntryCheck
        platform = self._exam_with_captcha()
        platform.client.shared_location_qr.side_effect = [b"\x89PNG-loc1", b"\x89PNG-loc2"]
        with patch("web.exam_entry.exam_entry_check", return_value=EntryCheck(warning="注意异常", location=True)):
            status, body = self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual(status, 200)
        got = json.loads(body)
        self.assertEqual(got["step"], "location")
        self.assertTrue(got["qr"].startswith("data:image/png;base64,"))
        self.assertEqual(got["warning"], "注意异常")
        platform.client.shared_location_qr.assert_called_with(3, "wM3vWWJ5")
        platform.client.shared_exam_captcha.assert_not_called()
        self.assertEqual(platform.entry_checked, {})

        # Polling before and after the phone scan, plus manual QR refresh.
        platform.client.shared_location_passed.side_effect = [False, True]
        status, body = self.request("GET", "/api/platforms/zhs/exam-location?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual((status, json.loads(body)), (200, {"passed": False}))
        status, body = self.request("POST", "/api/platforms/zhs/exam-location",
                                    body={"course": "shared-3", "task": "2-sex-5XxWlDWz-wM3vWWJ5"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["qr"].startswith("data:image/png;base64,"))
        status, body = self.request("GET", "/api/platforms/zhs/exam-location?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual((status, json.loads(body)), (200, {"passed": True}))

        # Once location passed, the next exam-captcha call proceeds to the picture code.
        with patch("web.exam_entry.exam_entry_check", return_value=EntryCheck()):
            status, body = self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["step"], "captcha")

    def test_an_exam_the_platform_page_must_enter_says_why_instead_of_a_code(self):
        from zhs.answer import EntryCheck
        platform = self._exam_with_captcha()
        with patch("web.exam_entry.exam_entry_check", return_value=EntryCheck(blocked="学校开了人脸识别，只能到平台网页开考。")):
            status, body = self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")
        self.assertEqual(status, 409)
        self.assertIn("人脸识别", json.loads(body)["error"])
        platform.client.shared_exam_captcha.assert_not_called()
        self.assertEqual((platform.captcha, platform.entry_checked), ({}, {}))
        with patch("web.exam_entry.exam_entry_check", return_value=EntryCheck(warning="智慧树检测到这场考试有异常行为")):
            got = json.loads(self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=2-sex-5XxWlDWz-wM3vWWJ5")[1])
        self.assertIn("异常行为", got["warning"])

    def test_only_exams_entered_with_a_picture_code_have_one(self):
        self._exam_with_captcha()
        self.assertEqual(self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=1-shw-1-2")[0], 404)
        self.assertEqual(self.request("GET", "/api/platforms/zhs/exam-captcha?course=shared-3&task=nope")[0], 404)

    def test_fresh_reads_the_paper_list_past_the_cache(self):
        platform = self.app.platforms["mooc"]
        row = {"courseName": "英语", "courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        reads = []

        def catalog(client, course, *, review_grades=False):
            reads.append(review_grades)
            return [(row, {"id": "e%d" % len(reads), "name": "作业"}, 1)]

        with unittest.mock.patch("web.courses._mooc_catalog", side_effect=catalog):
            self.request("GET", "/api/platforms/mooc/tasks?course=c1")
            self.request("GET", "/api/platforms/mooc/tasks?course=c1")
            self.assertEqual(len(reads), 1)
            self.request("GET", "/api/platforms/mooc/tasks?course=c1&fresh=1")
        self.assertEqual(reads, [False, True])

    def test_a_list_read_under_way_when_a_paper_is_handed_in_is_not_kept(self):
        platform = self.app.platforms["mooc"]
        entered, release = threading.Event(), threading.Event()

        def before_the_paper():
            entered.set()
            self.assertTrue(release.wait(3))
            return "0 分"

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.app.courses.cached, platform, ("tasks", "c1"), False, before_the_paper)
            self.assertTrue(entered.wait(2))
            self.app.courses.forget(platform, "c1")
            release.set()
            self.assertEqual(pending.result(), "0 分")
        self.assertNotIn(("tasks", "c1"), platform.cache)
        self.assertEqual(self.app.courses.cached(platform, ("tasks", "c1"), False, lambda: "92 分"), "92 分")
        self.assertEqual(platform.cache[("tasks", "c1")][1], "92 分")

    def test_slow_paper_list_cannot_replace_newer_choices_after_refresh(self):
        platform = self.app.platforms["mooc"]
        row = {"courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        entered, release = threading.Event(), threading.Event()

        def catalog(client, course, *, review_grades):
            if not review_grades:
                entered.set()
                self.assertTrue(release.wait(5))
            return [(row, {"id": "new" if review_grades else "old"}, 1)]

        read = self.app.courses.tasks
        with patch("web.courses._mooc_catalog", side_effect=catalog), ThreadPoolExecutor(1) as pool:
            slow = pool.submit(read, "mooc", "c1")
            try:
                self.assertTrue(entered.wait(2))
                read("mooc", "c1", fresh=True)
            finally:
                release.set()
            slow.result()
        self.assertEqual(list(platform.entries["c1"]), ["1-new"])
        self.assertEqual(read("mooc", "c1")["tasks"][0]["id"], "1-new")

    def test_old_choices_retire_on_failed_refresh_and_after_a_job(self):
        platform = self.app.platforms["zhs"]
        row = {"zhs": {"kind": "ai", "courseId": 1, "classId": 2}}
        platform.rows, platform.client = [row], Mock()
        valid = [(row, {"id": "old"}, 1)]
        with patch("web.courses.catalog", side_effect=[valid, PlatformUnavailable("超时"), valid]) as catalog:
            self.app.courses.tasks("zhs", "ai-1")
            with self.assertRaises(PlatformUnavailable):
                self.app.courses.tasks("zhs", "ai-1", fresh=True)
            with self.assertRaises(HttpError):
                self.app._selected(platform, "ai-1", ["old"])
            self.app.courses.tasks("zhs", "ai-1")
            self.assertEqual(catalog.call_count, 3)
            self.app.courses.forget(platform, "ai-1")
            with self.assertRaises(HttpError):
                self.app._selected(platform, "ai-1", ["old"])

    def test_duplicate_or_stale_task_ids_cannot_start_a_partial_or_repeated_batch(self):
        platform = self.app.platforms["mooc"]
        row = {"courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        platform.entries["c1"] = {"1-a": (row, {"id": "a"}, 1)}
        with patch.object(self.app, "_go", return_value={}) as launch:
            for selection in (["1-a", "1-a"], ["1-a", "1-b"], {"1-a": True}):
                with self.subTest(selection=selection):
                    status, body = self.request("POST", "/api/jobs", body={
                        "platform": "mooc", "type": "answer", "course": "c1", "tasks": selection})
                    self.assertEqual(status, 400, body)
                    self.assertIn("刷新", json.loads(body)["error"])
            launch.assert_not_called()
        self.assertFalse(self.app.jobs)

    def test_paper_list_cannot_silently_switch_between_colliding_ids(self):
        platform = self.app.platforms["mooc"]
        row = {"courseId": "c1"}
        platform.rows, platform.client = [row], Mock()
        entries = [(row, {"id": eid, "name": eid}, 1) for eid in ("e/1", "e_1")]
        with patch("web.courses._mooc_catalog", return_value=entries), self.assertRaises(HttpError) as caught:
            self.app.courses.tasks("mooc", "c1")
        self.assertEqual(caught.exception.status, 502)
        self.assertNotIn("c1", platform.entries)

    def test_finishing_another_course_during_a_list_read_keeps_the_new_choices(self):
        platform = self.app.platforms["mooc"]
        row = {"courseId": "c1"}
        platform.rows, platform.client = [row], Mock()

        def catalog(client, course, *, review_grades):
            self.app.courses.forget(platform, "another")
            return [(row, {"id": "a"}, 1)]

        with patch("web.courses._mooc_catalog", side_effect=catalog):
            self.app.courses.tasks("mooc", "c1")
        self.assertEqual(list(platform.entries["c1"]), ["1-a"])

    def test_paper_read_finishing_after_logout_is_discarded(self):
        platform = self.app.platforms["mooc"]
        row = {"courseId": "c1"}
        platform.rows, platform.client = [row], Mock()

        def catalog(client, course, *, review_grades):
            self.app.drop(platform)
            return [(row, {"id": "a"}, 1)]

        with patch("web.courses._mooc_catalog", side_effect=catalog), self.assertRaises(HttpError) as caught:
            self.app.courses.tasks("mooc", "c1")
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(platform.entries)
        self.assertFalse(platform.cache)

    def test_settings_never_return_full_api_key(self):
        from core.ai_config import AIConfig
        store = self.app.store
        store.activate_ai_profile(store.save_ai_profile(
            AIConfig("https://api.example.com/v1", "m", "sk-secret-value-1234")))
        status, body = self.request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertNotIn("secret-value", body.decode())
        self.assertIn("sk-…1234", body.decode())

    def test_course_mapping(self):
        row = {"courseName": "导论", "courseInfoName": "共享课", "studySpeed": "99.6",
               "zhs": {"kind": "shared", "courseId": 7}}
        self.assertEqual(_course("zhs", row), {"id": "shared-7", "platform": "zhs", "name": "导论", "type": "共享课",
                                               "kind": "shared", "progress": 100,
                                               "features": {"study": True, "answer": True, "review": True, "qa": True}, "shares": None})
        self.assertEqual(_course("mooc", {"courseName": "高数", "courseId": "a/b"})["id"], "a_b")
        self.assertIsNone(_course("zhs", {"zhs": {"kind": "ai", "courseId": 8}})["progress"])

    def test_qr_login_completion_saves_session(self):
        client = Mock()
        client.login_qr_status.return_value = {"status": 1, "oncePassword": "once"}
        sso = threading.Event()
        client.shared_exam_sso.side_effect = lambda: sso.wait(5)
        self.app.platforms["zhs"].qr = {"a": {"client": client, "qr": "q", "refreshes": 0}}
        self.app.store.save_session = Mock()
        # The page is told while the exam sign-on still runs: its redirects kept people watching the code.
        self.assertEqual(self.app.login.status("zhs", "a")["status"], "done")
        client.finish_qr_login.assert_called_once_with("once")
        self.app.store.save_session.assert_called_once_with("zhs", client)
        self.assertIs(self.app.platforms["zhs"].client, client)
        sso.set()
        for _ in range(500):  # then the cookies are saved again, so a restart still finds the exam session
            if self.app.store.save_session.call_count == 2:
                break
            time.sleep(0.01)
        self.assertEqual(self.app.store.save_session.call_count, 2)

    def test_each_page_keeps_its_own_qr_code(self):
        codes = iter(range(10))
        from web.platforms import PLATFORMS
        original = PLATFORMS["zhs"]["api"]
        PLATFORMS["zhs"]["api"] = lambda: Mock(
            login_qr=Mock(return_value=("q%d" % next(codes), b"png")),
            login_qr_status=Mock(return_value={"status": -1}))
        self.addCleanup(lambda: PLATFORMS["zhs"].__setitem__("api", original))
        first = self.app.login.start("zhs")["id"]
        second = self.app.login.start("zhs")["id"]  # a second tab opens the login page
        platform = self.app.platforms["zhs"]
        platform.qr[first]["client"].login_qr_status.return_value = {"status": 1, "oncePassword": "o"}
        self.app.store.save_session = Mock()
        # Scanning the code the first tab shows still signs in, though the second tab asked later.
        self.assertEqual(self.app.login.status("zhs", first)["status"], "done")
        self.assertEqual(self.app.login.status("zhs", second)["status"], "failed")
        self.assertEqual(platform.qr, {})

    def test_a_failed_qr_handover_is_reported_not_left_spinning(self):
        client = Mock()
        client.login_qr_status.return_value = {"status": 1, "oncePassword": "once"}
        client.finish_qr_login.side_effect = PlatformUnavailable("暂时无法连接智慧树")
        self.app.platforms["zhs"].qr = {"a": {"client": client, "qr": "q", "refreshes": 0}}
        result = self.app.login.status("zhs", "a")
        self.assertEqual(result["status"], "failed")
        self.assertIn("暂时无法连接智慧树", result["message"])
        self.assertIsNone(self.app.platforms["zhs"].client)

    def test_sign_in_events_reach_the_log_file(self):
        import logging
        from web import server
        self.assertTrue(any(isinstance(h, logging.FileHandler) for h in server.logger.handlers))

    def test_browser_login_runs_in_background_and_reports_failure(self):
        self.assertEqual(self.app.login.start("mooc")["status"], "waiting")
        for _ in range(50):
            if self.app.platforms["mooc"].login["status"] != "waiting":
                break
            time.sleep(0.02)
        result = self.app.login.status("mooc")
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(self.app.platforms["mooc"].login)

    def test_a_login_result_nobody_read_is_not_reported_after_signing_out(self):
        # A phone back from the SSO page lands signed in and goes home without reading the result. Opening the
        # login page after a logout (or an expired login) must not announce that old login as a new one.
        client = Mock(access_token="cookies")
        client.my_course_list.return_value = {"rows": []}
        app = Studia(self.app.store, oauth_url=lambda pid, here=False: "https://sso.example/")
        with patch.dict(PLATFORMS["mooc"], {"api": lambda **kw: client}):
            app.login.start("mooc")
            app.login.finish_browser("mooc", "token")
        app.login.logout("mooc")
        with self.assertRaises(HttpError) as caught:
            app.login.status("mooc")
        self.assertEqual(caught.exception.status, 409)

    def test_failed_record_read_shows_read_failed_not_not_started(self):
        platform = self.app.platforms["mooc"]
        row = {"_site": "zyk", "courseName": "数据结构", "courseId": "c1", "courseInfoId": "ci1"}
        platform.rows, platform.client = [row], Mock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        fake_api = Mock()
        fake_api.catalog.side_effect = lambda r, cat: [{"id": "e1", "name": "第一次作业"}] if cat == 1 else []
        fake_api.completion_status.side_effect = ExamError("作答记录读取失败")
        with patch.dict(SITES["zyk"], {"exams": Mock(return_value=fake_api)}):
            status, body = self.request("GET", "/api/platforms/zyk/tasks?course=c1")
        self.assertEqual(status, 200)
        tasks = json.loads(body)["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "读取失败")

    def _cx_platform(self, client):
        row = {"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课程"}
        platform = self.app.platforms["cx"]
        platform.rows = [row]
        platform.client = client
        platform.cache.clear()
        platform.entries.clear()
        return platform

    def test_hike_course_is_read_only_and_rejects_tasks_and_papers(self):
        row = {"courseName": "翻转课堂", "courseInfoName": "翻转课",
               "zhs": {"kind": "hike", "courseId": 1}}
        course = _course("zhs", row)
        self.assertEqual(course["id"], "hike-1")
        self.assertEqual(course["kind"], "hike")
        self.assertIsNone(course["progress"])
        self.assertEqual(course["features"], {"study": False, "answer": False, "review": False, "qa": False})
        self.assertEqual(course_features("zhs", row), {"study": False, "answer": False, "review": False, "qa": False})

        platform = self.app.platforms["zhs"]
        platform.rows = [row]
        platform.client = Mock()
        platform.cache.clear()
        platform.entries.clear()

        status, body = self.request("GET", "/api/platforms/zhs/tasks?course=hike-1")
        self.assertEqual(status, 400)
        message = json.loads(body)["error"]
        self.assertIn("请在智慧树学习", message)
        self.assertNotIn("快速课", message)
        self.assertNotIn("还没学过", message)

        for kind in ("study", "review", "answer", "qa", "ask"):
            status, body = self.request("POST", "/api/jobs", body={
                "platform": "zhs", "course": "hike-1", "type": kind, "tasks": [], "auto_submit": True})
            self.assertEqual(status, 400, kind)
            message = json.loads(body)["error"]
            self.assertIn("请在智慧树学习", message)
            self.assertNotIn("快速课", message)
        self.assertEqual(self.app.jobs_state()["jobs"], [])
        self.assertNotIn("hike-1", platform.entries)

        status, body = self.request("GET", "/api/platforms/zhs/score?course=hike-1")
        self.assertEqual(status, 400)
        self.assertNotIn("快速课", json.loads(body)["error"])

        # The read-only catalog still reaches the study grid.
        platform.client.hike_resources.return_value = [
            {"id": 1, "name": "第一章", "childList": [{"id": 11, "name": "视频", "dataType": 3}]}]
        status, body = self.request("GET", "/api/platforms/zhs/units?course=hike-1")
        self.assertEqual(status, 200)
        chapters = json.loads(body)["chapters"]
        self.assertEqual(chapters[0]["name"], "第一章")
        self.assertEqual(chapters[0]["units"][0]["id"], "11")

    def test_cx_homework_coexists_with_chapter_quizzes_and_stays_read_only(self):
        client = _CxCatalogClient(lambda row: [
            {"id": "101", "name": "实践作业", "status": "待完成", "deadline": "2026-01-02 23:59"},
            {"id": "102", "name": "读书报告", "status": "已提交"},
            {"id": "103", "name": "实验报告", "status": "待批阅"},
        ])
        platform = self._cx_platform(client)
        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 200)
        tasks = json.loads(body)["tasks"]
        by_id = {task["id"]: task for task in tasks}

        self.assertIn("work-9", by_id)
        self.assertEqual(by_id["work-9"]["category"], "章节测验")
        self.assertTrue(by_id["work-9"]["available"])

        first = by_id["homework-101"]
        self.assertEqual(first["name"], "实践作业")
        self.assertEqual(first["category"], "独立作业")
        self.assertEqual(first["status"], "待完成")
        self.assertEqual(first["deadline"], "2026-01-02 23:59")
        self.assertFalse(first["available"])
        self.assertIn("学习通", first["reason"])
        second = by_id["homework-102"]
        self.assertEqual(second["status"], "已提交")
        self.assertFalse(second["available"])
        self.assertTrue(by_id["homework-103"]["done"])
        self.assertFalse(by_id["homework-103"]["available"])

        entries = platform.entries["101:202"]
        self.assertIn("work-9", entries)
        self.assertNotIn("homework-101", entries)
        self.assertNotIn("homework-102", entries)

        # A read-only homework id cannot be chosen or handed in, and creates no job.
        status, body = self.request("POST", "/api/jobs", body={
            "platform": "cx", "course": "101:202", "type": "answer",
            "tasks": ["homework-101"], "auto_submit": True})
        self.assertEqual(status, 400)
        self.assertIn("请先选择试卷", json.loads(body)["error"])
        self.assertEqual(self.app.jobs_state()["jobs"], [])

    def test_cx_class_quizzes_are_summaries_not_homework_drafts_or_answer_tasks(self):
        client = _CxCatalogClient(lambda row: [{"id": "9", "name": "作业", "status": "暂存", "preview": True}])
        client.class_quizzes = Mock(return_value=[
            {"id": "9", "name": "课堂练习", "status": "已保存", "deadline": "剩余 5 分钟",
             "preview": True, "available": True, "questionlist": ["private"]},
            {"id": "10", "name": "第二次练习", "status": "已提交"},
            {"id": "11", "name": "第三次练习", "status": "已结束"},
        ])
        platform = self._cx_platform(client)
        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 200)
        rows = {item["id"]: item for item in json.loads(body)["tasks"]}
        self.assertIn("class-quiz-9", rows)
        quiz = rows["class-quiz-9"]
        self.assertEqual((quiz["category"], quiz["name"], quiz["status"], quiz["deadline"]),
                         ("随堂测验", "课堂练习", "已保存", "剩余 5 分钟"))
        self.assertFalse(quiz.get("preview"))
        self.assertFalse(quiz["available"])
        self.assertFalse(quiz["done"])
        self.assertTrue(rows["class-quiz-10"]["done"])
        self.assertFalse(rows["class-quiz-11"]["done"])
        self.assertTrue(rows["homework-9"]["preview"])
        self.assertNotIn("private", str(rows))
        self.assertNotIn("private", str(platform.cache))
        self.assertEqual(set(platform.entries["101:202"]), {"work-9"})
        for action, data in (("preview", {}), ("save", {"version": "v", "answers": []}),
                             ("submit", {"version": "v", "confirmed": True})):
            params = {"course": "101:202", "task": "class-quiz-9", **data}
            self.assertEqual(self.request("POST", "/api/platforms/cx/homework-" + action, body=params)[0], 400)
        params = {"platform": "cx", "course": "101:202", "type": "answer", "auto_submit": True,
                  "tasks": ["class-quiz-9"]}
        self.assertEqual(self.request("POST", "/api/jobs", body=params)[0], 400)
        self.assertEqual(self.app.jobs_state()["jobs"], [])

    def test_cx_mixed_selection_cannot_silently_launch_a_different_batch(self):
        platform = self._cx_platform(_CxOldClient())
        self.app.courses.tasks("cx", "101:202")
        with self.assertRaises(HttpError) as caught:
            self.app._selected(platform, "101:202", ["work-9", "class-quiz-9"])
        self.assertEqual(caught.exception.status, 400)

    def test_cx_summary_failures_are_independent_and_can_be_retried(self):
        homework = {"id": "9", "name": "作业", "status": "已提交"}
        quiz = {"id": "8", "name": "课堂练习", "status": "已保存"}
        client = _CxCatalogClient(Mock(side_effect=[PlatformUnavailable("超时"), [homework], [homework]]))
        client.class_quizzes = Mock(side_effect=[PlatformUnavailable("超时"), [dict(quiz, status="读取失败")],
                                                 [quiz], PlatformUnavailable("超时"), [dict(quiz, status="已提交")]])
        platform = self._cx_platform(client)

        def read(fresh=False):
            return self.app.courses.tasks("cx", "101:202", fresh=fresh)

        failed = read()
        self.assertEqual(len(failed["notices"]), 2)
        self.assertIn("随堂测验", failed["notices"][1])
        self.assertEqual([item["id"] for item in failed["tasks"]], ["work-9"])
        self.assertEqual(read()["tasks"][-1]["status"], "读取失败")
        self.assertEqual(read()["tasks"][-1]["status"], "已保存")
        self.assertEqual(read()["tasks"][-1]["status"], "已保存")
        refreshed = read(fresh=True)
        self.assertEqual([item["id"] for item in refreshed["tasks"]], ["work-9", "homework-9"])
        self.assertEqual(read()["tasks"][-1]["status"], "已提交")
        self.app.courses.forget(platform, "101:202")
        self.assertNotIn(("class_quizzes", "101:202"), platform.cache)

    def test_cx_quiz_read_cannot_restore_an_old_status_after_refresh(self):
        client = _CxOldClient()
        quiz = {"id": "7", "name": "课堂练习", "status": "进行中"}
        started, release = threading.Event(), threading.Event()

        def slow(row):
            started.set()
            self.assertTrue(release.wait(5))
            return [quiz]

        client.class_quizzes = slow
        self._cx_platform(client)
        read = self.app.courses.tasks
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(read, "cx", "101:202")
            try:
                self.assertTrue(started.wait(2))
                client.class_quizzes = lambda row: [dict(quiz, status="已提交")]
                self.assertTrue(read("cx", "101:202", fresh=True)["tasks"][-1]["done"])
            finally:
                release.set()
            first.result()
        self.assertTrue(read("cx", "101:202")["tasks"][-1]["done"])

    def test_cx_quiz_read_stops_when_the_account_changes_during_homework_read(self):
        def switch(row):
            self.app.drop(platform)
            platform.client = _CxOldClient()
            return []

        client = _CxCatalogClient(switch)
        client.close = Mock()
        client.class_quizzes = Mock(return_value=[{"id": "9", "name": "旧账号", "status": "已保存"}])
        platform = self._cx_platform(client)
        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 409)
        self.assertNotIn("旧账号", str(json.loads(body)))
        self.assertEqual(platform.cache, {})
        client.class_quizzes.assert_not_called()

    def test_cx_draft_preview_is_on_demand_and_never_becomes_an_answer_task(self):
        client = _CxCatalogClient(lambda row: [
            {"id": "101", "name": "练习", "status": "暂存", "preview": True},
            {"id": "102", "name": "测验", "status": "已提交", "preview": True},
        ])
        draft = {"questions": [{"title": "题目", "options": [], "answer": "草稿内容", "note": ""}]}
        client.homework_preview = Mock(return_value=draft)
        platform = self._cx_platform(client)
        _, page = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        rows = json.loads(page)["tasks"]
        self.assertTrue(rows[1]["preview"])
        self.assertFalse(rows[1]["available"])
        self.assertFalse(rows[2].get("preview"))
        client.homework_preview.assert_not_called()
        route = "/api/platforms/cx/homework-preview"
        params = {"course": "101:202", "task": "homework-101"}
        for request, expected in ((dict(params, course="101:203"), 404), (dict(params, course=[]), 400),
                                  (dict(params, task="work-9"), 400), (dict(params, task="homework-102"), 409),
                                  (dict(params, task=101), 400), (dict(params, url="other"), 400)):
            self.assertEqual(self.request("POST", route, body=request)[0], expected)
        client.homework_preview.assert_not_called()
        status, body = self.request("POST", route, body=params)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), draft)
        client.homework_preview.assert_called_once_with(platform.rows[0], "101")
        self.assertNotIn("草稿内容", repr(platform.cache))
        self.assertNotIn("homework-101", platform.entries["101:202"])
        for error, expected in ((CxCaptchaRequired("验证"), 409), (RequestRateLimited("限流"), 503),
                                (PlatformUnavailable("读取失败"), 502), (AuthenticationExpired("登录过期"), 503)):
            client.signed_in = Mock(return_value=None)
            client.homework_preview.side_effect = error
            self.assertEqual(self.request("POST", route, body=params)[0], expected)

        def switched(*args):
            platform.client = Mock()
            return draft
        client.homework_preview.side_effect = switched
        status, body = self.request("POST", route, body=params)
        self.assertEqual(status, 409)
        self.assertNotIn("草稿内容", str(json.loads(body)))

    def test_manual_homework_routes_require_version_and_separate_confirmation(self):
        client = _CxCatalogClient(lambda row: [{"id": "101", "name": "练习", "status": "暂存", "preview": True}])
        platform = self._cx_platform(client)
        self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        client.homework_submit = Mock(return_value={"submitted": True})
        client.homework_save = Mock(return_value={"version": "v2", "questions": []})
        version = {"course": "101:202", "task": "homework-101", "version": "v1"}
        save = "/api/platforms/cx/homework-save"
        submit = "/api/platforms/cx/homework-submit"
        for data in (version, dict(version, confirmed=1), dict(version, confirmed=True, answers=["A"]),
                     dict(version, confirmed=True, version=""), dict(version, confirmed=True, token="secret")):
            self.assertEqual(self.request("POST", submit, body=data)[0], 400)
        client.homework_submit.assert_not_called()
        self.assertEqual(self.request("POST", save, body=dict(version, confirmed=True))[0], 400)
        status, body = self.request("POST", save, body=dict(version, answers=["A"]))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["version"], "v2")
        client.homework_save.assert_called_once_with(platform.rows[0], "101", "v1", ["A"])
        client.homework_submit.assert_not_called()
        client.homework_submit.side_effect = [ValueError("过期"), {"submitted": True}]
        self.assertEqual(self.request("POST", submit, body=dict(version, confirmed=True))[0], 409)
        status, body = self.request("POST", submit, body=dict(version, version="v2", confirmed=True))
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["submitted"])
        client.homework_submit.assert_called_with(platform.rows[0], "101", "v2", confirmed=True)
        self.assertNotIn(("homeworks", "101:202"), platform.cache)

    def test_cx_client_without_homeworks_still_lists_chapter_quizzes(self):
        platform = self._cx_platform(_CxOldClient())
        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([task["id"] for task in data["tasks"]], ["work-9"])
        self.assertNotIn("notices", data)

    def test_cx_homework_read_failure_is_visible_not_cached_and_quizzes_survive(self):
        outcomes = [PlatformUnavailable("独立作业接口超时"), [
            {"id": "101", "name": "实践作业", "status": "待完成"}]]

        def homeworks(row):
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        client = _CxCatalogClient(homeworks)
        platform = self._cx_platform(client)

        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([task["id"] for task in data["tasks"]], ["work-9"])
        self.assertTrue(data["notices"])
        self.assertIn("独立作业", data["notices"][0])
        self.assertIn("超时", data["notices"][0])
        self.assertNotIn(("homeworks", "101:202"), platform.cache)

        # The failure was not cached: the next read retries and brings the homework back.
        status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([task["id"] for task in data["tasks"]], ["work-9", "homework-101"])
        self.assertNotIn("notices", data)
        self.assertEqual(client.homework_calls, 2)
        self.assertIn(("homeworks", "101:202"), platform.cache)

        # A successful read is cached for the usual while.
        self.request("GET", "/api/platforms/cx/tasks?course=101:202")
        self.assertEqual(client.homework_calls, 2)

    def test_cx_homework_other_failures_propagate(self):
        for error, expected in ((CxCaptchaRequired("学习通需要验证码"), 409),
                                (RequestRateLimited("平台请求过于频繁，请稍后重试"), 503),
                                (AuthenticationExpired("学习通登录已失效，请重新扫码登录"), 503)):
            with self.subTest(error=type(error).__name__):
                def homeworks(row, error=error):
                    raise error
                client = _CxCatalogClient(homeworks)
                client.signed_in = Mock(return_value=None)
                platform = self._cx_platform(client)
                status, body = self.request("GET", "/api/platforms/cx/tasks?course=101:202")
                self.assertEqual(status, expected)
                self.assertNotIn("notices", json.loads(body))
                platform.cache.clear()


class _CxCatalogClient:
    """Just enough of CxApi for the chapter-work catalog and the read-only homework list."""

    def __init__(self, homeworks):
        self.session = Mock()
        self._homeworks = homeworks
        self.homework_calls = 0

    def chapters(self, course):
        return [{"name": "第一章", "chapters": [{"id": "8001", "name": "第一节", "available": True}]}]

    def cards_for(self, course, chapter):
        return ({"knowledgeid": "8001", "ktoken": "kt", "token": "t"}, [
            {"type": "workid", "jobid": "work-9", "job": True,
             "property": {"workid": "9", "name": "章节测验"}},
            {"type": "video", "jobid": "video-1", "objectId": "v1"},
        ])

    def homeworks(self, row):
        self.homework_calls += 1
        return self._homeworks(row)


class _CxOldClient:
    """A client from before the homework read existed: no homeworks() method at all."""

    def __init__(self):
        self.session = Mock()

    def chapters(self, course):
        return _CxCatalogClient(lambda row: []).chapters(course)

    def cards_for(self, course, chapter):
        return _CxCatalogClient(lambda row: []).cards_for(course, chapter)


if __name__ == "__main__":
    unittest.main()
