"""回放: an administrator runs what a「适配上报」kept as a task of their own and watches whether it gets through.

The real runners answer the kept papers and study the kept units on a stand-in platform (web/sandbox.py) that
never sends a request; how it went becomes a line in the report's timeline (replay_ok / replay_failed) that
members don't see. A replay files no report and is no member's run in the 时间线."""
import base64
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ai.client import AIServiceError
from core.ai_config import AIConfig
from core.issue_check import build_issue_check, make_finding
from core.observability.runs import build_run
from core.settings import SettingsStore
from mooc.answer import AnswerRunner
from web.hosting import HostedAccess, Hub
from web.replay import replay_unit
from web.server import JOBS, REPLAY_KEEP, HttpError, Studia

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "adaptation"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["question"]


GOOD = fixture("mooc--qtype1-adc9c4.json")
GOOD_TOO = dict(GOOD, id="paper-question-2", title="哪项是家具？")
UNKNOWN = dict(GOOD, id="paper-question-2", typeId=99)
VR_NODE = {"id": "n9", "name": "虚拟仿真实验", "fileType": "vr_lab", "courseId": "c1", "courseInfoId": "c1"}
STUDY_RULES = {"vr_lab": __import__("mooc.rules").rules._METADATA}  # the fix a deploy would bring


def fake_ai():
    """The administrator's model: picks A, or [A] on a multiple choice."""
    ai = Mock(config=AIConfig("https://api.example.com/v1", "replay-model", "sk-test", api_format="chat_completions"))
    reply = lambda q, images=None, guess=False: {"answer": ["A"] if "多选" in str(q.get("type")) else "A", "explanation": "回放"}
    ai.answer.side_effect = reply
    ai.guess.side_effect = reply
    return ai


def paper(questions, name="单元测验1", parser="mooc", kind="测验", **extra):
    return dict({"name": name, "kind": kind, "status": "error", "parser": parser, "questions": list(questions)}, **extra)


class ReplayTaskTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hub = Hub(temporary.name, "http://127.0.0.1:8080", key=os.urandom(32))
        self.access = HostedAccess(self.hub, 8080)
        self.req = Mock(headers={}, client_address=("127.0.0.1", 12345))
        self.admin = self.hub.accounts.create_user("admin", "admin-password", role="admin")
        self.alice = self.hub.accounts.create_user("alice", "alice-password")
        self.app = self.hub.app(self.admin)
        self.app.store.save_concurrency(1, 1)
        self.ai = fake_ai()
        self.app._ai = Mock(return_value=self.ai)
        self.ctx_admin = {"app": self.app, "user": self.hub.accounts.user(self.admin), "session": {"csrf": "c"}, "token": "t"}
        self.ctx_alice = {"app": self.hub.app(self.alice), "user": self.hub.accounts.user(self.alice),
                          "session": {"csrf": "c"}, "token": "t"}
        self.addCleanup(self.app.stop_job)

    def file(self, findings, captures=(), platform="mooc", kind="answer"):
        """alice's run files a report on 高等数学; returns its id."""
        data = {"id": secrets.token_hex(4), "kind": kind, "title": "AI 答题" if kind == "answer" else "自动学习",
                "platform": platform, "course": "c1", "course_name": "高等数学", "state": "done", "summary": "",
                "started": 100.0, "ended": 160.0, "lines": [], "captures": list(captures), "findings": list(findings)}
        self.assertTrue(self.hub.record_run(self.alice, build_issue_check(data, findings=findings), build_run(data)))
        return self.hub.accounts.issue_reports()[0]["id"]

    def file_paper(self, questions, platform="mooc"):
        return self.file([make_finding("paper_error", name="单元测验1", kind="测验", detail="第 2 题：暂不支持题型 99",
                                       evidence={"stage": "parse_question"})], [paper(questions)], platform)

    def file_unit(self, node=VR_NODE):
        return self.file([make_finding("unknown_type", name=node["name"], kind=node["fileType"], detail="未知类型",
                                       evidence={"stage": "study_unit", "unit": {"parser": "mooc.unit", "data": node}})],
                         kind="study")

    def post(self, path, body, ctx=None):
        return self.access.private(self.req, "POST", path, {}, body, ctx or self.ctx_admin)

    def replay(self, report_id, kind):
        """Start a 回放 as the administrator and wait for it to end; returns the job as the history keeps it."""
        started = self.post("/api/admin/reports/%s/replay" % report_id, {"kind": kind})
        deadline = time.time() + 30
        while started["id"] in JOBS or started["id"] in self.app.jobs:
            if time.time() > deadline:
                self.fail("回放没有结束")
            time.sleep(0.05)
        return next(job for job in self.app.history if job["id"] == started["id"])

    def lines(self, report_id):
        return [e for e in self.hub.accounts.issue_report(report_id)["timeline"] if e.get("event", "").startswith("replay_")]

    def test_replay_cannot_confirm_media_by_inventing_a_duration(self):
        for kind in ("视频", "音频"):
            with self.subTest(kind=kind), patch("core.util.requests.get") as download:
                node = dict(VR_NODE, fileType=kind, fileUrl={"ossOriUrl": "https://example.invalid/sample.mp3"})
                report_id = self.file_unit(node)
                job = self.replay(report_id, "study")
                self.assertEqual(job["state"], "error")
                self.assertEqual(self.lines(report_id)[-1]["event"], "replay_failed")
                download.assert_not_called()

    def test_the_real_runner_answers_a_kept_mooc_paper_and_hands_it_in(self):
        report_id = self.file_paper([GOOD, GOOD_TOO])
        report = self.access.private(self.req, "GET", "/api/admin/reports", {}, {}, self.ctx_admin)["reports"][0]
        self.assertEqual(report["replayable"], {"answer": 1, "study": 0})
        runs, made = len(self.hub.accounts.timeline_runs(0)), []
        with patch("web.server.AnswerRunner", side_effect=lambda *a, **k: made.append(k) or AnswerRunner(*a, **k)):
            job = self.replay(report_id, "answer")

        self.assertEqual((job["state"], job["summary"], job["title"], job["course_name"], job["replay_of"]),
                         ("done", "1/1 份试卷答完", "回放 · AI 答题", "高等数学", report_id))
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["submitted"])
        self.assertEqual(self.ai.answer.call_count, 2)
        # Its reports, lock and answer memory are its own, gone with it: nothing of the site's or the admin's.
        self.assertIsNot(made[0]["memory"], self.hub.mooc_memory)
        self.assertFalse(Path(made[0]["output_dir"]).exists())
        self.assertFalse(Path(self.app.reports_dir).exists())
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"], line["by"]), ("replay_ok", "1/1 份试卷答完", "admin"))
        # No report filed, no run in the 时间线, no course of the admin's marked as run.
        self.assertEqual(len(self.hub.accounts.timeline_runs(0)), runs)
        self.assertEqual(self.hub.accounts.issue_report(report_id)["report_count"], 1)
        self.assertNotIn("issue_check", job)
        self.assertFalse(any(key.startswith("mooc:replay") for key in self.app.last))

    def test_a_paper_the_code_still_cannot_read_is_a_replay_that_did_not_get_through(self):
        report_id = self.file_paper([GOOD, UNKNOWN])
        items = self.hub.accounts.issue_report(report_id)["payload"]["items"]
        job = self.replay(report_id, "answer")
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["needs_review"])
        # The task page says it didn't get through, and why.
        self.assertEqual((job["state"], job["summary"]), ("error", "第 2 题：暂不支持题型 99"))
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_failed", "第 2 题：暂不支持题型 99"))
        report = self.hub.accounts.issue_report(report_id)
        self.assertEqual((report["payload"]["items"], report["report_count"]), (items, 1))
        self.assertEqual(len(self.hub.accounts.issue_reports()), 1)
        self.assertEqual(len(self.hub.accounts.timeline_runs(0)), 1)

    def test_a_truncated_capture_waits_for_recollection_without_calling_the_model(self):
        missing = dict(GOOD_TOO, typeId=9, dataJson='[[{"Content":"word"…')
        finding = make_finding("paper_error", name="旧卷", detail="旧题型", evidence={"stage": "parse_question"})
        report_id = self.file([finding], [paper([GOOD, missing], name="旧卷"), paper([GOOD_TOO])])
        report = self.hub.reports()[0]
        self.assertEqual(report["payload"]["items"][0]["check"], {"how": "rerun", "state": "wait"})
        self.assertIn("截断", report["replay"]["papers"][0]["failed"][0]["error"])
        job = self.replay(report_id, "answer")
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["skipped", "submitted"])
        self.assertEqual(self.ai.answer.call_count, 1)
        self.assertEqual(job["state"], "waiting")
        self.assertIn("1/2 份试卷答完", job["summary"])
        self.assertIn("旧卷", job["summary"])
        self.assertIn("第 2 题", job["summary"])
        self.assertIn("截断", job["summary"])
        self.assertEqual(self.lines(report_id)[-1]["event"], "replay_wait")
        self.assertEqual(self.hub.accounts.issue_report(report_id)["report_count"], 1)

    def test_no_model_check_when_no_complete_paper_was_kept(self):
        report_id = self.file_paper([GOOD, None])
        job = self.replay(report_id, "answer")
        self.app._ai.assert_not_called()
        self.assertEqual(job["state"], "waiting")
        self.assertIn("第 2 题", job["summary"])
        self.assertIn("未保留", job["summary"])

    def test_a_parse_failure_does_not_hide_a_later_model_failure(self):
        finding = make_finding("paper_error", name="旧题型", evidence={"stage": "parse_question"})
        report_id = self.file([finding], [paper([UNKNOWN], "旧题型"), paper([GOOD], "第二卷"),
                                          paper([GOOD_TOO], "第三卷")])
        self.ai.answer.side_effect = AIServiceError("AI 读取超时")
        job = self.replay(report_id, "answer")
        self.assertEqual(job["state"], "error")
        for text in ("旧题型", "暂不支持题型", "第二卷」第 1 题", "AI 读取超时", "未开始 1 份"):
            self.assertIn(text, job["summary"])
        self.assertEqual(self.lines(report_id)[-1]["note"], job["summary"])

    def test_all_short_failure_reasons_fit_in_the_timeline(self):
        finding = make_finding("paper_error", name="卷一", evidence={"stage": "parse_question"})
        report_id = self.file([finding], [paper([GOOD, None], name) for name in ("卷一", "卷二", "卷三")])
        job = self.replay(report_id, "answer")
        for name in ("卷一", "卷二", "卷三"):
            self.assertIn(name, job["summary"])
        self.assertEqual(self.lines(report_id)[-1]["note"], job["summary"])

    def test_a_kept_unit_is_studied_and_the_task_page_draws_it(self):
        report_id = self.file_unit()
        with patch.dict("mooc.rules.MOOC_UNIT_RULES", STUDY_RULES):
            job = self.replay(report_id, "study")
            chapters = self.app.courses.units("mooc", job["course"])["chapters"]
        self.assertEqual((job["state"], job["title"]), ("done", "回放 · 自动学习"))
        self.assertEqual([(u["name"], u["state"]) for u in chapters[0]["units"]], [("虚拟仿真实验", "done")])
        self.app._ai.assert_not_called()  # no discussions, no course rating
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_ok", "1/1 个资源处理完"))

    def test_a_running_or_queued_replay_keeps_its_sandbox_past_the_finished_limit(self):
        release, entered = threading.Event(), threading.Event()
        original = self.app._study_replay
        started = []

        def hold_first(course, job):
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    self.fail("第一个回放没有等到检查")
            return original(course, job)

        def drain_jobs():
            release.set()
            deadline = time.time() + 30
            while any(job_id in self.app.jobs for job_id in started):
                if time.time() > deadline:
                    self.fail("回放没有结束")
                time.sleep(0.05)

        self.addCleanup(drain_jobs)
        report_id = self.file_unit()
        self.hub.check_replays()
        with patch.object(self.app, "_study_replay", side_effect=hold_first):
            first = self.post("/api/admin/reports/%s/replay" % report_id, {"kind": "study"})
            started.append(first["id"])
            self.assertTrue(entered.wait(10), "第一个回放没有开始")
            for index in range(REPLAY_KEEP):
                node = dict(VR_NODE, id="queued-%d" % index, name="排队资源 %d" % index)
                started.append(self.app.start_replay({
                    "report_id": "queued-%d" % index, "kind": "study", "platform": "mooc",
                    "course_name": "高等数学", "nodes": [node],
                })["id"])
            course_id = self.app.jobs[first["id"]]["course"]
            for job_id in started:
                job = self.app.jobs[job_id]
                self.assertIn((job["platform"], job["course"]), self.app.sandboxes)
            chapters = self.app.courses.units("mooc", course_id)["chapters"]
            self.assertEqual(chapters[0]["units"][0]["name"], "虚拟仿真实验")

    def test_a_replay_course_without_a_sandbox_never_reads_the_real_platform(self):
        with patch.object(self.app, "client", wraps=self.app.client) as client:
            self.assertEqual(self.app.courses.units("mooc", "replay-missing"), {"chapters": []})
            client.assert_not_called()

    def test_an_answered_unit_passes_both_offline_and_study_replay(self):
        node = dict(VR_NODE, id="homework-1", name="第一章作业", fileType="作业")
        report_id = self.file_unit(node)
        items = self.hub.accounts.issue_report(report_id)["payload"]["items"]
        self.assertTrue(replay_unit(items[0]["evidence"]["unit"])[0])
        job = self.replay(report_id, "study")
        self.assertEqual((job["state"], job["summary"]), ("done", "1/1 个资源处理完"))
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_ok", "1/1 个资源处理完"))

    def test_kept_pictures_that_are_not_task_points_pass_the_study_replay(self):
        # 2026-12-13: 形势与政策's report kept only mind-map pictures (insertimage); once the code reads them as
        # page content there is nothing to study, which is the fix working, not 「未读取到课程章节或任务点」.
        card = {"aid": 1, "jobid": "1765", "begins": 0, "ends": 0, "mid": "m", "otherInfo": "o",
                "name": "专题一.png", "property": {"module": "insertimage", "name": "专题一.png", "objectid": "obj"}}
        report_id = self.file([make_finding("unknown_type", name="专题一.png", kind="unknown", detail="未知类型",
                                            evidence={"stage": "read_units", "unit": {"parser": "cx.unit", "data": card}})],
                              platform="cx", kind="study")
        job = self.replay(report_id, "study")
        self.assertEqual((job["state"], job["summary"]), ("done", "1/1 个资源处理完（1 个不是任务点）"))
        self.assertFalse(job.get("findings"))
        (line,) = self.lines(report_id)
        self.assertEqual(line["event"], "replay_ok")

    def test_a_unit_type_the_code_still_does_not_know_fails_the_replay(self):
        report_id = self.file_unit()
        job = self.replay(report_id, "study")
        self.assertEqual(job["state"], "error")
        (line,) = self.lines(report_id)
        self.assertEqual(line["event"], "replay_failed")
        self.assertTrue(line["note"].startswith("「虚拟仿真实验」"), line["note"])
        self.assertEqual(len(self.hub.accounts.issue_reports()), 1)

    def test_zhs_papers_replay_on_the_stand_in(self):
        exam = paper([fixture("zhs.exam--qtype2-5d681b.json")], name="第一章测试", parser="zhs.exam", kind="考试")
        homework = paper([fixture("zhs.exam--qtype2-5d681b.json")], name="第二章作业", parser="zhs.exam", kind="作业",
                         allow_images=True)
        shared = paper([fixture("zhs.shared--qtype1-7e211c.json")], name="共享课作业", parser="zhs.shared", kind="作业")
        report_id = self.file([make_finding("paper_error", name="第一章测试", detail="暂不支持", evidence={"stage": "parse_question"})],
                              [exam, homework, shared], platform="zhs")
        job = self.replay(report_id, "answer")
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["submitted"] * 3)
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_ok", "3/3 份试卷答完"))

    def test_zhs_replay_sends_both_imported_formula_formats_to_the_model(self):
        questions = [fixture("zhs.exam--qtype1-152b61.json"), fixture("zhs.exam--qtype1-d48996.json")]
        exam = paper(questions, parser="zhs.exam", kind="考试")
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
                               "AQUBAScY42YAAAAASUVORK5CYII=")
        response = Mock(status_code=200, headers={"Content-Type": "image/png"})
        response.iter_content.return_value = [png]
        with patch("requests.Session.request", return_value=response) as request:
            report_id = self.file([make_finding("paper_error", name=exam["name"], detail="公式")], [exam], "zhs")
            self.assertEqual(self.hub.reports()[0]["replay"]["ok"], 2)
            request.assert_not_called()
            job = self.replay(report_id, "answer")
        self.assertEqual((job["state"], job["summary"]), ("done", "1/1 份试卷答完"))
        self.assertEqual([len(c.kwargs["images"]) for c in self.ai.answer.call_args_list], [8, 10])
        self.assertEqual(request.call_count, 18)
        for call in request.call_args_list:
            self.assertEqual(call.args[0].upper(), "GET")
            self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(response.close.call_count, 18)

    def test_zhs_replay_aborts_on_unavailable_formula_and_never_follows_a_redirect(self):
        exam = paper([fixture("zhs.exam--qtype1-d48996.json")], parser="zhs.exam", kind="考试")
        report_id = self.file([make_finding("paper_error", name=exam["name"], detail="公式")], [exam], "zhs")
        with patch("requests.Session.request", return_value=Mock(status_code=302, headers={})) as request:
            job = self.replay(report_id, "answer")
        request.assert_called_once()
        self.assertFalse(request.call_args.kwargs["allow_redirects"])
        self.assertEqual(job["state"], "error")
        self.assertIn("公式图片", job["summary"])
        self.ai.answer.assert_not_called()

    def test_zhs_replay_never_fetches_arbitrary_homework_images(self):
        raw = fixture("zhs.exam--qtype1-d48996.json")
        raw["content"] = '<img src="https://example.invalid/other.png">'
        work = paper([raw], parser="zhs.exam", kind="作业", allow_images=True)
        report_id = self.file([make_finding("paper_error", name=work["name"], detail="图片")], [work], "zhs")
        with patch("requests.Session.request") as request:
            job = self.replay(report_id, "answer")
        request.assert_not_called()
        self.assertEqual(job["state"], "error")
        self.ai.answer.assert_not_called()

    def test_known_model_format_goes_straight_to_the_first_replay_question(self):
        report_id = self.file_paper([GOOD])
        del self.app._ai
        with patch.object(self.app.store, "ai_config", return_value=self.ai.config), \
                patch("web.server.AIClient", return_value=self.ai):
            job = self.replay(report_id, "answer")
        self.ai.check_connection.assert_not_called()
        self.assertEqual(job["state"], "done")
        self.assertEqual(self.ai.answer.call_count, 1)

    def test_without_a_model_it_fails_like_any_answering_task(self):
        report_id = self.file_paper([GOOD])
        del self.app._ai  # the real one: this administrator has no model
        with patch.object(self.app.store, "ai_config", return_value=None):
            job = self.replay(report_id, "answer")
        self.assertEqual((job["state"], job["summary"]), ("error", "请先在设置里添加 AI 模型"))
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_failed", "请先在设置里添加 AI 模型"))

    def test_only_what_was_kept_can_be_replayed(self):
        report_id = self.file_unit()
        for kind, message in (("answer", "这条上报没有能回放的试卷"), ("qa", "回放只能是答题或学习")):
            with self.assertRaises(HttpError) as refused:
                self.post("/api/admin/reports/%s/replay" % report_id, {"kind": kind})
            self.assertEqual((refused.exception.status, str(refused.exception)), (400, message))

    def test_members_cannot_start_a_replay_nor_see_how_it_went(self):
        report_id = self.file_paper([GOOD])
        with self.assertRaises(HttpError) as denied:
            self.post("/api/admin/reports/%s/replay" % report_id, {"kind": "answer"}, self.ctx_alice)
        self.assertEqual(denied.exception.status, 403)
        self.replay(report_id, "answer")
        mine = self.hub.member_reports(self.alice)["reports"][0]["timeline"]
        self.assertEqual([e["event"] for e in mine if "event" in e], ["found"])
        self.assertNotIn("admin", json.dumps(mine))
        site = [e for e in self.hub.timeline()["events"] if e["type"] == "report" and e["event"] == "replay_ok"]
        self.assertEqual(site[0]["by"], "admin")


class ReplayJobTest(unittest.TestCase):
    def test_a_replay_left_running_by_a_restart_is_not_started_again(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            for job_id, replay_of in (("real", None), ("again", "r1")):
                app.jobs[job_id] = {"id": job_id, "kind": "study", "title": "自动学习", "course": "c-" + job_id,
                                    "course_name": "课程", "platform": "mooc", "state": "running", "started": 1.0,
                                    "running_since": time.time(), "cancel": threading.Event(), "replay_of": replay_of}
            with app.lock:
                app._save()
            self.assertEqual([entry["course"] for entry in app._saved()["active"]], ["c-real"])


if __name__ == "__main__":
    unittest.main()
