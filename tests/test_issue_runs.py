"""The site's 时间线 and how a「适配上报」checks a fix.

Every finished task is one run: what it did in words (its story), its log in order (the trail, for AI repair),
and for a run with problems every question of the papers that went wrong. A problem the code once couldn't read
is replayed with the code running now; any other is checked by the next real run of the course."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.issue_check import build_issue_check, format_issue_markdown, make_finding
from core.observability.runs import (MAX_TRAIL, TRAIL_HEAD, build_run, normalize_paper, rerun_check, trail_add,
                                     unit_add)
from core.reporting import Reporter
from core.settings import SettingsStore
from tools.save_fixture import extract, save
from web.accounts import MAX_REPORT_RUNS, RUN_DAYS, Accounts
from web.hosting import HostedAccess, Hub
from web.replay import replay_item, replay_paper, replay_unit
from web.server import JOBS, HttpError, Reply, Studia

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "adaptation"
GOOD = json.loads((FIXTURES / "mooc--qtype1-adc9c4.json").read_text(encoding="utf-8"))["question"]
UNKNOWN = dict(GOOD, id="paper-question-2", typeId=99)
VR_NODE = {"id": "n9", "name": "虚拟仿真实验", "fileType": "vr_lab"}


def paper(questions=(GOOD, UNKNOWN), name="单元测验1"):
    return {"name": name, "kind": "测验", "status": "error", "parser": "mooc", "questions": list(questions)}


def answer_check(job_id="j1", course="c1"):
    return build_issue_check({"id": job_id, "kind": "answer", "title": "AI 答题", "platform": "mooc", "course": course,
                              "course_name": "高等数学", "state": "done", "summary": "处理完成 0/1 份试卷", "lines": []},
                             findings=[make_finding("paper_error", name="单元测验1", detail="第 2 题：暂不支持题型 99",
                                                    evidence={"stage": "parse_question"})])


def study_check(job_id="s1", findings=None):
    return build_issue_check({"id": job_id, "kind": "study", "title": "自动学习", "platform": "mooc", "course": "c1",
                              "course_name": "高等数学", "state": "done", "summary": "学习完成", "lines": []},
                             findings=findings or [
                                 make_finding("unknown_type", name="虚拟仿真实验", kind="vr_lab", detail="未知类型",
                                              evidence={"stage": "study_unit", "unit": {"parser": "mooc.unit", "data": VR_NODE}}),
                                 make_finding("unverified_unit", name="1.3 课件", kind="ppt", detail="回查没完成"),
                                 make_finding("activity_error", name="课程主题讨论", kind="discussion", detail="有 1 个讨论未能完成"),
                             ])


def job(job_id="j1", kind="answer", captures=None, lines=3, state="done", units=(), papers=(), activities=(), findings=()):
    data = {"id": job_id, "kind": kind, "title": "AI 答题" if kind == "answer" else "自动学习", "platform": "mooc",
            "course": "c1", "course_name": "高等数学", "state": state, "summary": "处理完成", "started": 100.0,
            "ended": 160.0, "captures": [paper()] if captures is None else captures, "findings": list(findings),
            "progress": {"overall": {"results": [{"name": n, "status": s} for n, s in papers]}} if papers else {},
            "activities": [{"key": k, "name": "课程讨论" if k == "discussion" else "课程评价", "status": s} for k, s in activities]}
    for i in range(lines):
        trail_add(data, {"t": 100.0 + i, "level": "error" if i == lines - 1 else "", "text": "第 %d 行" % (i + 1)})
    for name, status in units:
        unit_add(data, name, status)
    return data


def run(job_id="j1", **kwargs):
    return build_run(job(job_id, **kwargs))


class StoryTest(unittest.TestCase):
    def test_a_mid_run_diagnostic_survives_in_the_copy_and_the_archived_trail(self):
        data = job(lines=TRAIL_HEAD)
        trail_add(data, {"level": "warn", "text": "第一处异常 token=do-not-copy"})
        for i in range(MAX_TRAIL):
            trail_add(data, {"level": "", "text": "进度 %d" % i})
        data["lines"] = data["trail"][-60:][::-1]
        check = build_issue_check(data, findings=[make_finding("paper_error", name="期末")])
        md = format_issue_markdown(check)
        self.assertIn("第一处异常", md)
        self.assertNotIn("do-not-copy", md)
        stored = build_run(data)["trail"]
        self.assertTrue(any("第一处异常" in row["text"] for row in stored))
        self.assertLessEqual(len(stored), MAX_TRAIL)

    def test_a_long_run_keeps_its_opening_and_its_latest_lines(self):
        data = {}
        for i in range(MAX_TRAIL + 50):
            trail_add(data, {"t": float(i), "level": "", "text": str(i)})
        texts = [entry["text"] for entry in data["trail"]]
        self.assertEqual(len(texts), MAX_TRAIL)
        self.assertEqual(texts[:TRAIL_HEAD], [str(i) for i in range(TRAIL_HEAD)])
        self.assertEqual((texts[TRAIL_HEAD], texts[-1]), (str(TRAIL_HEAD + 50), str(MAX_TRAIL + 49)))
        self.assertEqual(data["trail_cut"], 50)

    def test_long_answer_run_keeps_middle_papers_and_recent_lines(self):
        data = {}
        for i in range(47):
            for j in range(18):
                trail_add(data, {"text": "进度 %d %d" % (i, j)})
            trail_add(data, {"text": "试卷 %d 成绩" % i, "paper_diagnostic": True})
        lines = [entry["text"] for entry in build_run(data)["trail"]]
        self.assertEqual(len(lines), MAX_TRAIL)
        self.assertEqual([line for line in lines if line.startswith("试卷")],
                         ["试卷 %d 成绩" % i for i in range(47)])
        self.assertEqual(lines[-2], "进度 46 17")
        self.assertEqual(data["trail_cut"], 47 * 19 - MAX_TRAIL)

    def test_story_says_what_the_run_did(self):
        built = run(kind="study", captures=[], units=[("视频", "done"), ("视频", "done"), ("虚拟仿真实验", "skipped"),
                                                      ("1.3 课件", "failed")],
                    activities=[("discussion", "failed")],
                    findings=[make_finding("unknown_type", name="虚拟仿真实验", kind="vr_lab", detail="未知类型")])
        story = built["story"]
        self.assertEqual(story["units"], {"done": 2, "skipped": 1, "failed": 1})
        self.assertEqual(story["activities"][0]["name"], "课程讨论")
        self.assertEqual(story["problems"][0]["name"], "虚拟仿真实验")
        self.assertEqual(built["touched"]["units"]["1.3 课件"], "failed")
        self.assertEqual(built["touched"]["activities"], {"discussion": "failed"})

    def test_one_name_on_several_units_keeps_the_worst_outcome(self):
        data = {}
        for status in ("done", "failed", "done"):
            unit_add(data, "视频", status)
        self.assertEqual(data["unit_states"], {"视频": "failed"})

    def test_run_is_redacted(self):
        data = {"id": "j1", "kind": "study", "title": "自动学习", "state": "done", "summary": "学习完成", "started": 1.0}
        trail_add(data, {"t": 1.0, "level": "", "text": "开始 token=abcdef1234567890abcdef"})
        self.assertNotIn("abcdef1234567890abcdef", json.dumps(build_run(data), ensure_ascii=False))

    def test_paper_keeps_every_question_in_paper_order(self):
        clean = normalize_paper(dict(paper(), questions=[GOOD, "坏数据", UNKNOWN]))
        self.assertEqual(len(clean["questions"]), 3)
        self.assertIsNone(clean["questions"][1])

    def test_reporter_activity_reaches_the_job(self):
        got = []
        Reporter(got.append).activity("discussion", "课程讨论", "ok", done=3, failed=0, skipped=1)
        self.assertEqual((got[0].kind, got[0].key, got[0].completed, got[0].skipped), ("activity", "discussion", 3, 1))


class ReplayTest(unittest.TestCase):
    def test_replay_numbers_failures_as_on_the_paper(self):
        result = replay_paper(normalize_paper(dict(paper(), questions=[GOOD, None, UNKNOWN])))
        self.assertEqual((result["total"], result["ok"]), (3, 1))
        self.assertEqual([row["no"] for row in result["failed"]], [2, 3])
        self.assertEqual(result["missing"], 1)
        # Missing evidence on one question cannot hide a real parser failure on another.
        replayed = dict(result, name="单元测验1", failed_then=2)
        self.assertIs(replay_item(answer_check()["items"][0], papers=[replayed]), False)

    def test_unit_and_course_types_replay_with_the_rules_running_now(self):
        self.assertFalse(replay_unit({"parser": "mooc.unit", "data": VR_NODE})[0])
        video = dict(VR_NODE, fileType="视频", fileUrl={"duration": 25})
        self.assertTrue(replay_unit({"parser": "mooc.unit", "data": video})[0])
        self.assertTrue(replay_unit({"parser": "zhs.course", "data": {"kind": "shared"}})[0])
        self.assertFalse(replay_unit({"parser": "zhs.course", "data": {"kind": "新课型"}})[0])
        with patch.dict("mooc.rules.MOOC_UNIT_RULES", {"vr_lab": __import__("mooc.rules").rules._METADATA}):
            self.assertTrue(replay_unit({"parser": "mooc.unit", "data": VR_NODE})[0])

    def test_item_replay_only_for_what_the_code_could_not_read(self):
        items = study_check()["items"]
        units = {(items[0]["code"], items[0]["kind"]): items[0]["evidence"]["unit"]}
        self.assertFalse(replay_item(items[0], units=units))
        self.assertIsNone(replay_item(items[1], units=units))  # the platform's side: a real run tells
        refused = make_finding("paper_error", name="单元测验1", detail="交卷被拒", evidence={"stage": "submit"})
        self.assertIsNone(replay_item(refused, papers=[{"name": "单元测验1", "failed_then": 1, "ok": 2, "total": 2}]))
        parse = answer_check()["items"][0]
        self.assertTrue(replay_item(parse, papers=[{"name": "单元测验1", "failed_then": 1, "ok": 2, "total": 2}]))

    def test_rerun_check_reads_what_the_later_run_touched(self):
        items = {item["code"]: item for item in study_check()["items"]}
        later = run("s2", kind="study", captures=[], units=[("1.3 课件", "done")], activities=[("discussion", "ok")])
        self.assertTrue(rerun_check(items["unverified_unit"], later))
        self.assertTrue(rerun_check(items["activity_error"], later))
        self.assertIsNone(rerun_check(items["unverified_unit"], run("s3", kind="study", captures=[])))
        self.assertTrue(rerun_check(make_finding("paper_unknown", name="单元测验1"),
                                    run("a2", papers=[("单元测验1", "submitted")])))
        self.assertFalse(rerun_check(make_finding("job_error", name="自动学习"), run("s4", state="error")))


class StudiaRunTest(unittest.TestCase):
    def _studia(self, directory, got):
        return Studia(SettingsStore(directory), issue_report=lambda: True,
                      on_run=lambda check, run: got.append((check, run)) or check is not None)

    def _job(self, app, findings=()):
        data = {"id": "job%d" % len(JOBS), "kind": "study", "title": "自动学习", "course": "c1", "course_name": "大学英语",
                "platform": "mooc", "cancel": threading.Event(), "state": "running", "summary": "", "started": 100.0,
                "ended": None, "lines": [], "progress": {}, "findings": list(findings)}
        app.jobs[data["id"]] = data
        JOBS[data["id"]] = app
        return data

    def test_every_job_reaches_the_timeline_with_its_story(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            data = self._job(app)

            def target():
                for i in range(70):  # more than the 60 lines the page keeps
                    app.publish({"type": "log", "text": "第 %d 个资源" % i, "level": "", "job": data["id"]})
                    app.publish({"type": "progress", "kind": "unit", "key": str(i), "name": "资源%d" % i,
                                 "status": "done", "job": data["id"]})
                app.publish({"type": "progress", "kind": "activity", "key": "discussion", "name": "课程讨论",
                             "status": "ok", "completed": 2, "failed": 0, "skipped": 0, "job": data["id"]})
                return "学习完成"

            app._run_job(data, target, None)
            check, filed = got[0]
            self.assertIsNone(check)  # nothing went wrong: no report, still a run
            self.assertEqual(len(filed["trail"]), 70)
            self.assertEqual(filed["story"]["units"], {"done": 70, "skipped": 0, "failed": 0})
            self.assertEqual(filed["story"]["activities"][0]["done"], 2)
            for key in ("trail", "unit_states", "unit_counts", "activities"):
                self.assertNotIn(key, data)  # the history keeps the job without them

    def test_a_job_with_problems_hands_its_check_too(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            data = self._job(app, findings=[make_finding("unknown_type", name="互动实验", kind="vr_lab")])
            app._run_job(data, lambda: "学习完成", None)
            check, filed = got[0]
            self.assertEqual(check["items"][0]["name"], "互动实验")
            self.assertEqual(filed["story"]["problems"][0]["name"], "互动实验")
            self.assertEqual((check["job_state"], filed["state"]), ("partial", "partial"))
            self.assertTrue(data["issue_check"]["filed"])

    def test_study_result_cannot_silently_turn_into_done_or_a_new_report(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            for status in ("partial", "error"):
                data = self._job(app)

                def target():
                    progress = Reporter(app.progress_of(data))
                    progress.begin("学习管理", 1, "门课程")
                    progress.result("课程", status)
                    return "学习完成"

                app._run_job(data, target, None)
                self.assertEqual(data["state"], status)
                self.assertNotEqual(data["summary"], "学习完成")
                self.assertNotIn("时长", data["summary"])
                self.assertIsNone(got[-1][0])

    def test_zjy_skips_are_visible_without_filing_an_issue(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            data = self._job(app)
            platform = app.platforms["mooc"]
            site = platform.client = Mock(study_pace=None)
            site.clone.return_value = site
            site.study_nodes.return_value = [{"id": "1", "fileType": "其他", "name": "附录"},
                                            {"id": "2", "fileType": "全景", "name": "演示"}]
            site.cell_info.return_value = {"fileUrl": {"url": "example"}}
            site.study_record.return_value = {"code": 500, "msg": "该资源类型无法学习"}
            row = {"_site": "zjy", "courseInfoId": "ci", "classId": "c", "courseName": "语文"}
            app._run_job(data, lambda: app._study(platform, row, 0, data), None)
            site.cell_info.assert_called_once_with("2", "c")
            site.study_record.assert_called_once()
            check, run = got[0]
            self.assertIsNone(check)
            self.assertEqual(run["story"]["units"], {"done": 0, "skipped": 2, "failed": 0})
            self.assertEqual(data["summary"], "本次课件全部跳过")

    def test_daily_review_does_not_claim_success_after_a_failure_or_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            for status, state in (("error", "error"), ("skipped", "partial")):
                data = self._job(app)
                data.update(kind="review", platform="zhs", title="每日复习")

                def target():
                    progress = Reporter(app.progress_of(data))
                    progress.begin("智慧树学习", 1, "门课程")
                    progress.result("课程", status)
                    return "今日复习完成"

                app._run_job(data, target, None)
                self.assertEqual(data["state"], state)
                self.assertNotIn("复习完成", data["summary"])
                self.assertIsNone(got[-1][0])

    def test_whole_course_skipped_does_not_claim_new_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            for mark in ("skipped", "done"):
                data = self._job(app)

                def target():
                    progress = Reporter(app.progress_of(data))
                    progress.begin("学习管理", 1, "门课程")
                    progress.unit("id", "课件", mark)
                    progress.result("课程", "skipped")
                    return "学习完成"

                app._run_job(data, target, None)
                self.assertEqual(data["summary"], "本次课件全部跳过" if mark == "skipped" else "课件已全部完成")
                self.assertIsNone(got[-1][0])

    def test_unknown_file_handled_by_fallback_keeps_its_success(self):
        with tempfile.TemporaryDirectory() as directory:
            got = []
            app = self._studia(directory, got)
            for parser in ("mooc.unit", "zjy.unit"):
                finding = make_finding("unknown_type", name="附件", kind="file",
                                       evidence={"unit": {"parser": parser, "data": {"id": 42}}})
                data = self._job(app, [finding])
                app.publish({"type": "progress", "kind": "unit", "name": "附件", "key": "42",
                             "status": "done", "job": data["id"]})
                app._run_job(data, lambda: "学习完成", None)
                self.assertEqual((data["state"], data["summary"]), ("done", "学习完成"))
                self.assertEqual(got[-1][0]["items"][0]["code"], "unknown_type")

    def test_same_named_files_have_independent_completion_states(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._studia(directory, [])
            data = self._job(app, [make_finding("unknown_type", name="附件", kind="file",
                                               evidence={"unit": {"parser": "zjy.unit", "data": {"id": uid}}})
                                   for uid in (42, 43)])
            for uid, status in (("42", "done"), ("43", "skipped")):
                app.publish({"type": "progress", "kind": "unit", "name": "附件", "key": uid,
                             "status": status, "job": data["id"]})
            app._run_job(data, lambda: "学习完成", None)
            self.assertEqual(data["state"], "partial")
            self.assertIn("1 项需人工处理", data["summary"])

    def test_resumed_study_only_counts_problems_still_present(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._studia(directory, [])
            data = self._job(app)
            attempts = iter(["旧资源", "新资源"])

            def target():
                name = next(attempts)
                data["findings"].append(make_finding("skipped_unit", name=name))
                if name == "旧资源":
                    data["hold"] = "queue"
                    data["cancel"].set()
                return "学习完成"

            app._run_job(data, target, None)
            self.assertEqual(data["state"], "partial")
            self.assertIn("1 项需人工处理", data["summary"])
            self.assertIn("新资源", data["summary"])

    def test_answer_captures_only_the_papers_that_reach_a_report(self):
        from core.ai_config import AIConfig

        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platform("mooc")
            platform.client = Mock(access_token="tok")
            app._ai = Mock(return_value=Mock(session=Mock(), config=AIConfig("https://api.example.com/v1", "m", "sk-x")))
            course = {"courseId": "c1", "courseName": "高等数学"}
            selected = [(course, {"id": "p%d" % i, "name": "试卷%d" % i, "typeId": 1}, 3) for i in (1, 2, 3)]
            data = {"id": "ans1", "kind": "answer", "title": "AI 答题", "course": "c1", "course_name": "高等数学",
                    "platform": "mooc", "cancel": threading.Event(), "lines": [], "findings": []}
            runner = Mock()
            outcomes = iter([
                ({"status": "error", "message": "暂不支持题型 99"}, [GOOD, UNKNOWN]),
                ({"status": "submitted", "message": "已交卷"}, [GOOD]),
                ({"status": "skipped", "message": "已截止", "failure_class": "eligibility"}, [GOOD]),
            ])

            def run_paper(*_):
                result, questions = next(outcomes)
                runner.capture = {"parser": "mooc", "questions": questions}
                return result

            runner.run_paper.side_effect = run_paper
            with patch("web.server.AnswerRunner", return_value=runner):
                app._answer(platform, selected, True, data)
            self.assertEqual([(c["name"], len(c["questions"])) for c in data["captures"]], [("试卷1", 2)])


class AccountsRunTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.accounts = Accounts(temporary.name)

    def test_retry_includes_only_the_same_members_previous_submission_evidence(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        for uid, job_id in [("u1", "first"), ("u1", "second"), ("u2", "other")]:
            data = job(job_id, papers=[("测验", "submitted")])
            trail_add(data, {"text": job_id + " 成绩", "paper_diagnostic": "submission"})
            trail_add(data, {"text": "无关日志"})
            self.accounts.add_run(build_run(data), uid=uid, username="同名", report_id=report_id)
        self.accounts.add_run(run("retry"), uid="u1", username="同名", report_id=report_id)
        latest = self.accounts.issue_runs(report_id)[0]
        self.assertEqual([entry["text"] for entry in latest["previous_submission"]["trail"]], ["second 成绩"])

    def test_legacy_submission_uses_the_paper_summary_instead_of_copying_raw_responses(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        data = job("old", papers=[("测验甲", "submitted"), ("测验乙", "needs_review")])
        trail_add(data, {"text": "资源库交卷响应：private-legacy-response"})
        self.accounts.add_run(build_run(data), uid="u1", username="alice", report_id=report_id)
        self.accounts.add_run(run("new"), uid="u1", username="alice", report_id=report_id)
        previous = self.accounts.issue_runs(report_id)[0]["previous_submission"]
        self.assertIn("测验甲", str(previous))
        self.assertNotIn("测验乙", str(previous))
        self.assertNotIn("private", str(previous))

    def test_each_job_is_one_row_and_only_report_runs_keep_their_detail(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        first = self.accounts.add_run(run("j0"), uid="u1", username="alice", report_id=report_id, problems=1)
        self.assertEqual(self.accounts.add_run(run("j0"), uid="u1", username="alice", report_id=report_id), first)
        for i in range(1, MAX_REPORT_RUNS + 2):
            self.accounts.add_run(run("j%d" % i), uid="u2", username="bob", report_id=report_id, problems=1)
        self.accounts.add_run(run("clean"), uid="u3", username="carol")  # no problems: no log kept
        kept = [r for r in self.accounts.issue_runs(report_id) if r["trail"]]
        self.assertEqual(len(kept), MAX_REPORT_RUNS)
        self.assertEqual(len(self.accounts.issue_runs(report_id)), MAX_REPORT_RUNS + 2)
        timeline = self.accounts.timeline_runs(0)
        self.assertEqual(len(timeline), MAX_REPORT_RUNS + 3)
        self.assertEqual((timeline[0]["username"], timeline[0]["report_id"]), ("carol", ""))
        self.assertNotIn("trail", timeline[0])

    def test_old_runs_leave_the_timeline_but_a_reports_latest_stay(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        old = time.time() - (RUN_DAYS + 1) * 86400
        self.accounts.add_run(run("kept"), uid="u1", username="alice", report_id=report_id, at=old)
        self.accounts.add_run(run("gone"), uid="u1", username="alice", at=old)
        self.accounts.add_run(run("new"), uid="u1", username="alice")
        ids = {r["id"] for r in self.accounts.timeline_runs(0)}
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(self.accounts.issue_runs(report_id)), 1)

    def test_deleting_a_report_keeps_its_runs_in_the_timeline(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        self.accounts.add_run(run(), uid="u1", username="alice", report_id=report_id, problems=1)
        self.accounts.delete_issue_report(report_id)
        self.assertEqual(self.accounts.issue_runs(report_id), [])
        self.assertEqual(self.accounts.timeline_runs(0)[0]["report_id"], "")

    def test_member_view_has_no_runs_who_or_replay_lines(self):
        report_id = self.accounts.submit_issue_report(answer_check(), uid="u1", username="alice", source="auto")["id"]
        self.accounts.set_issue_report_status(report_id, "fixing", by="admin")
        self.accounts.add_report_event(report_id, "replay_passed", note="单元测验1")
        admin_view = self.accounts.issue_reports()[0]["timeline"]
        self.assertEqual([e.get("event") or e.get("by") for e in admin_view], ["found", "admin", "replay_passed"])
        mine = self.accounts.member_issue_reports("u1")[0]["timeline"]
        self.assertEqual([e["status"] for e in mine], ["open", "fixing"])
        self.assertNotIn("admin", json.dumps(mine))


class HostedRunTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hub = Hub(temporary.name, "http://127.0.0.1:8080", key=os.urandom(32))
        self.access = HostedAccess(self.hub, 8080)
        self.req = Mock(headers={}, client_address=("127.0.0.1", 12345))
        admin_id = self.hub.accounts.create_user("admin", "admin-password", role="admin")
        self.alice = self.hub.accounts.create_user("alice", "alice-password")
        self.bob = self.hub.accounts.create_user("bob", "bob-password")
        self.ctx_admin = {"app": self.hub.app(admin_id), "user": self.hub.accounts.user(admin_id), "session": {"csrf": "c"}, "token": "t"}
        self.ctx_alice = {"app": self.hub.app(self.alice), "user": self.hub.accounts.user(self.alice), "session": {"csrf": "c"}, "token": "t"}

    def get(self, path, ctx=None):
        return self.access.private(self.req, "GET", path, {}, {}, ctx or self.ctx_admin)

    def items(self):
        report = self.get("/api/admin/reports")["reports"][0]
        return report, {item["name"]: item["check"] for item in report["payload"]["items"]}

    def test_clean_runs_reach_the_timeline_without_a_report(self):
        self.assertFalse(self.hub.record_run(self.alice, None, run("clean", kind="study", captures=[], units=[("视频", "done")])))
        events = self.get("/api/admin/timeline")["events"]
        self.assertEqual((events[0]["type"], events[0]["username"], events[0]["problems"]), ("run", "alice", 0))
        self.assertEqual(events[0]["story"]["units"]["done"], 1)
        self.assertEqual(self.get("/api/admin/reports")["reports"], [])

    def test_a_later_run_checks_what_replay_cannot(self):
        self.assertTrue(self.hub.record_run(self.alice, study_check("s1"), run("s1", kind="study", captures=[])))
        report, checks = self.items()
        self.assertEqual(checks["虚拟仿真实验"], {"how": "replay", "state": "fail"})
        self.assertEqual(checks["1.3 课件"], {"how": "rerun", "state": "wait"})
        self.assertFalse(report["verified"])

        # bob's run gets the courseware and the discussion through; the lab type is still unknown to the code.
        again = study_check("s2", findings=[study_check()["items"][0]])
        self.hub.record_run(self.bob, again, run("s2", kind="study", captures=[], units=[("1.3 课件", "done")],
                                                 activities=[("discussion", "ok")]))
        report, checks = self.items()
        self.assertEqual(checks["1.3 课件"], {"how": "rerun", "state": "pass"})
        self.assertEqual(checks["课程主题讨论"], {"how": "rerun", "state": "pass"})
        self.assertEqual(checks["虚拟仿真实验"], {"how": "replay", "state": "again"})
        timeline = self.get("/api/admin/timeline")["events"]
        latest = next(e for e in timeline if e["type"] == "run")
        self.assertEqual((latest["username"], sorted(latest["checks"]["pass"])), ("bob", ["1.3 课件", "课程主题讨论"]))

        # The fix is deployed (a restart): the lab replays, and nothing else is waiting.
        self.hub.started_at = time.time() + 1
        self.hub.replays.clear()
        with patch.dict("mooc.rules.MOOC_UNIT_RULES", {"vr_lab": __import__("mooc.rules").rules._METADATA}):
            report, checks = self.items()
        self.assertEqual(checks["虚拟仿真实验"], {"how": "replay", "state": "pass"})
        self.assertTrue(report["verified"])

    def test_replay_passed_is_written_once_after_a_deploy(self):
        self.hub.record_run(self.alice, study_check("s1"), run("s1", kind="study", captures=[]))
        with patch.dict("mooc.rules.MOOC_UNIT_RULES", {"vr_lab": __import__("mooc.rules").rules._METADATA}):
            self.hub.check_replays()
            self.hub.replays_checked = False  # another restart
            self.hub.check_replays()
        lines = [e for e in self.get("/api/admin/timeline")["events"] if e["type"] == "report"]
        self.assertEqual([e["event"] for e in lines], ["replay_passed", "found"])
        self.assertEqual(lines[0]["note"], "虚拟仿真实验")

    def test_run_event_has_the_reports_current_status(self):
        self.hub.record_run(self.alice, answer_check(), run())
        report_id = self.get("/api/admin/reports")["reports"][0]["id"]

        def run_event():
            return next(event for event in self.get("/api/admin/timeline")["events"] if event["type"] == "run")

        self.assertEqual(run_event()["report_status"], "open")
        self.access.private(self.req, "POST", "/api/admin/reports/%s/status" % report_id, {},
                            {"status": "fixing"}, self.ctx_admin)
        self.assertEqual(run_event()["report_status"], "fixing")
        self.access.private(self.req, "POST", "/api/admin/reports/%s/delete" % report_id, {}, {}, self.ctx_admin)
        self.assertEqual(run_event()["report_status"], "")

    def test_status_changes_show_who_made_them(self):
        self.hub.record_run(self.alice, answer_check(), run())
        report_id = self.get("/api/admin/reports")["reports"][0]["id"]
        self.access.private(self.req, "POST", "/api/admin/reports/%s/status" % report_id, {}, {"status": "fixing"}, self.ctx_admin)
        line = next(e for e in self.get("/api/admin/timeline")["events"] if e["type"] == "report")
        self.assertEqual((line["status"], line["by"], line["course_name"]), ("fixing", "admin", "高等数学"))

    def test_admin_sees_papers_replay_and_downloads_the_questions(self):
        self.assertTrue(self.hub.record_run(self.alice, answer_check(), run()))
        report = self.get("/api/admin/reports")["reports"][0]
        self.assertEqual((report["replay"]["total"], report["replay"]["ok"]), (2, 1))
        self.assertEqual(report["runs"][0]["papers"][0]["failed_then"], 1)
        self.assertEqual(report["payload"]["items"][0]["check"], {"how": "replay", "state": "fail"})
        runs = self.get("/api/admin/reports/%s/runs" % report["id"])["runs"]
        self.assertEqual(len(runs[0]["trail"]), 3)
        self.assertNotIn("questions", runs[0]["papers"][0])
        reply = self.get("/api/admin/reports/%s/questions" % report["id"])
        self.assertIsInstance(reply, Reply)
        with tempfile.TemporaryDirectory() as out:
            (fx,) = extract(reply.body.decode("utf-8"))
            path, clean = save(fx, out)
            self.assertTrue(path.name.startswith("mooc--paper2-"))
            self.assertEqual(replay_paper(clean)["ok"], 1)
            self.assertNotIn("乐器", path.read_text(encoding="utf-8"))  # words neutralized for the public repo

    def test_admin_copy_recovers_related_failures_from_the_exact_archived_job(self):
        data = job(captures=[paper([UNKNOWN, GOOD, dict(UNKNOWN, id="last")])])
        check = answer_check()
        check["items"] = [make_finding("paper_error", name="单元测验1", kind="测验", reason_key="bad",
                                       evidence={"stage": "parse_question", "question_no": "1、3",
                                                 "fixture": {"parser": "mooc", "question": UNKNOWN}})]
        self.hub.record_run(self.alice, check, build_run(data))
        report, _ = self.items()
        fixtures = extract(format_issue_markdown(report["payload"]))
        self.assertEqual([fx["question"]["id"] for fx in fixtures], [UNKNOWN["id"], "last"])
        self.hub.record_run(self.bob, dict(check, job_id="j2"), run("j2", captures=[]))
        report, _ = self.items()
        self.assertEqual(len(extract(format_issue_markdown(report["payload"]))), 1)

    def test_a_paper_that_always_read_fine_proves_no_fix(self):
        refused = build_issue_check({"id": "j1", "kind": "answer", "platform": "mooc", "course": "c1", "course_name": "高等数学"},
                                    findings=[make_finding("paper_error", name="交卷被拒的卷子", detail="交卷被拒",
                                                           evidence={"stage": "submit"})])
        self.hub.record_run(self.alice, refused, run(captures=[paper(questions=[GOOD], name="交卷被拒的卷子")]))
        report, checks = self.items()
        self.assertEqual(checks["交卷被拒的卷子"], {"how": "rerun", "state": "wait"})
        self.assertEqual(report["replay"]["ok"], report["replay"]["total"])

    def test_members_cannot_read_the_timeline_or_runs(self):
        self.hub.record_run(self.alice, answer_check(), run())
        report_id = self.hub.accounts.issue_reports()[0]["id"]
        for path in ("/api/admin/timeline", "/api/admin/reports/%s/runs" % report_id,
                     "/api/admin/reports/%s/questions" % report_id):
            with self.assertRaises(HttpError) as denied:
                self.get(path, self.ctx_alice)
            self.assertEqual(denied.exception.status, 403)


if __name__ == "__main__":
    unittest.main()
