import hashlib
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock

from core.issue_check import build_issue_check, make_finding
from web.accounts import Accounts
from web.hosting import HostedAccess, Hub
from web.server import JOBS, HttpError


def make_check(job_id="j1", course="c1", kind="study", code="unknown_type", name="互动实验"):
    return build_issue_check(
        {
            "id": job_id,
            "kind": kind,
            "title": "AI 答题" if kind == "answer" else "自动学习",
            "platform": "mooc",
            "course": course,
            "course_name": "课程 " + course,
            "state": "done",
            "summary": "完成",
            "lines": [],
        },
        findings=[make_finding(code, name=name, kind="vr_lab", detail=name + "未完成")],
    )


def run_for(check):
    """The run record a finished job hands the hub alongside its check (core/observability/runs.build_run)."""
    return {"job_id": check.get("job_id"), "job_kind": check.get("job_kind"), "platform": check.get("platform"),
            "course_id": check.get("course_id"), "course_name": check.get("course_name"),
            "state": check.get("job_state") or "done", "story": {}, "touched": {}}


def raw_row(accounts, report_id):
    return accounts._one("SELECT * FROM issue_reports WHERE id = ?", report_id)


class IssueReportPerCourseTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.accounts = Accounts(temporary.name)

    def test_different_problems_from_one_course_share_a_row_and_merge_items(self):
        first = self.accounts.submit_issue_report(make_check("j1", name="实验甲"), uid="u1", username="alice")
        second = self.accounts.submit_issue_report(
            make_check("j2", code="unverified_unit", name="实验乙"), uid="u2", username="bob"
        )
        self.assertEqual(first["id"], second["id"])
        reports = self.accounts.issue_reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["report_count"], 2)
        self.assertEqual([item["name"] for item in reports[0]["payload"]["items"]], ["实验乙", "实验甲"])
        expected = hashlib.sha256("course|mooc|c1".encode()).hexdigest()[:16]
        self.assertEqual(reports[0]["fingerprint"], expected)

    def test_repeated_job_does_not_increment_count(self):
        check = make_check("same-job")
        self.accounts.submit_issue_report(check, uid="u1", username="alice")
        self.accounts.submit_issue_report(check, uid="u1", username="alice")
        self.accounts.submit_issue_report(check, uid="u2", username="bob")
        row = self.accounts.issue_reports()[0]
        self.assertEqual(row["report_count"], 1)
        self.assertEqual(row["reporters"][0]["count"], 1)
        self.assertEqual(len(row["reporters"]), 2)

    def test_study_and_answer_share_row_and_use_generic_headline(self):
        self.accounts.submit_issue_report(make_check("s1", kind="study"), uid="u1", username="alice")
        row_id = self.accounts.submit_issue_report(
            make_check("a1", kind="answer", code="paper_error", name="期末试卷"),
            uid="u1", username="alice",
        )["id"]
        self.accounts.submit_issue_report(
            make_check("a2", kind="answer", code="paper_error", name="补考试卷"),
            uid="u1", username="alice",
        )
        row = self.accounts.issue_reports()[0]
        self.assertEqual(row["id"], row_id)
        self.assertEqual(row["headline"], "有 3 项未能自动完成的课程内容")
        self.assertEqual(row["job_kind"], "answer")

    def test_same_job_kind_headline_uses_all_merged_items(self):
        self.accounts.submit_issue_report(make_check("j1", name="甲"), uid="u1", username="alice")
        self.accounts.submit_issue_report(
            make_check("j2", code="unverified_unit", name="乙"), uid="u1", username="alice"
        )
        row = self.accounts.issue_reports()[0]
        self.assertEqual(row["payload"]["counts"]["total"], 2)
        self.assertEqual(row["headline"], "发现 2 项未适配或提交后仍未完成的内容")

    def test_member_notes_stay_private_and_do_not_replace_the_ignored_explanation(self):
        self.accounts.submit_issue_report(make_check("j1"), uid="u1", username="alice")
        self.accounts.submit_issue_report(make_check("j2"), uid="u2", username="bob")
        row_id = self.accounts.issue_reports()[0]["id"]
        self.accounts.set_issue_report_status(row_id, "ignored", "请到平台手动完成")
        self.accounts.add_issue_note(make_check("j1"), uid="u1", username="alice", note="alice 的补充")
        row = self.accounts.issue_reports()[0]
        reporter = next(entry for entry in row["reporters"] if entry["username"] == "alice")
        self.assertEqual(reporter["note"], "alice 的补充")
        self.assertNotIn("alice 的补充", json.dumps(row["timeline"], ensure_ascii=False))
        for uid in ("u1", "u2"):
            member = self.accounts.member_issue_reports(uid)[0]
            self.assertEqual(member["note"], "请到平台手动完成")
            self.assertNotIn("alice 的补充", json.dumps(member, ensure_ascii=False))
        raw = raw_row(self.accounts, row_id)
        legacy = json.loads(raw["timeline_json"])
        legacy.append({"status": "ignored", "at": 9999999999.0, "event": "note", "note": "旧版成员说明"})
        self.accounts.db.execute("UPDATE issue_reports SET timeline_json = ? WHERE id = ?",
                                 (json.dumps(legacy, ensure_ascii=False), row_id))
        for uid in ("u1", "u2"):
            member = self.accounts.member_issue_reports(uid)[0]
            self.assertEqual(member["note"], "请到平台手动完成")
            self.assertNotIn("旧版成员说明", json.dumps(member, ensure_ascii=False))

    def test_resolved_reopens_and_ignored_only_reopens_for_new_items(self):
        rid = self.accounts.submit_issue_report(make_check("j1"), uid="u1", username="alice")["id"]
        self.accounts.set_issue_report_status(rid, "resolved")
        self.accounts.submit_issue_report(make_check("j2"), uid="u1", username="alice")
        row = self.accounts.issue_reports()[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["timeline"][-1]["event"], "regressed")

        self.accounts.set_issue_report_status(rid, "ignored", "请到平台完成")
        self.accounts.submit_issue_report(make_check("j3"), uid="u1", username="alice")
        self.assertEqual(self.accounts.issue_reports()[0]["status"], "ignored")
        self.accounts.submit_issue_report(
            make_check("j4", code="unverified_unit", name="新实验"), uid="u1", username="alice"
        )
        self.assertEqual(self.accounts.issue_reports()[0]["status"], "open")

        self.accounts.set_issue_report_status(rid, "fixing")
        self.accounts.submit_issue_report(make_check("j5", name="又一个实验"), uid="u1", username="alice")
        self.assertEqual(self.accounts.issue_reports()[0]["status"], "fixing")


class IssueReportNoteApiTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hub = Hub(temporary.name, "http://127.0.0.1:8080", key=os.urandom(32))
        self.access = HostedAccess(self.hub, 8080)
        self.uid = self.hub.accounts.create_user("alice", "alice-password")
        self.app = self.hub.app(self.uid)
        self.request = Mock(headers={}, client_address=("127.0.0.1", 12345))
        self.ctx = {
            "app": self.app,
            "user": self.hub.accounts.user(self.uid),
            "session": {"csrf": "c"},
            "token": "t",
        }

    def post(self, body):
        return self.access.private(self.request, "POST", "/api/reports", {}, body, self.ctx)

    def add_job(self, job_id="j1"):
        check = make_check(job_id)
        self.app.history.insert(0, {"id": job_id, "issue_check": check})
        self.hub.record_run(self.uid, check, run_for(check))
        return check

    def test_note_does_not_count_or_create_a_row(self):
        self.add_job()
        result = self.post({"job_id": "j1", "note": "这里需要补充"})
        self.assertTrue(result["ok"])
        row = self.hub.accounts.issue_reports()[0]
        self.assertEqual(row["report_count"], 1)
        self.assertEqual(row["source"], "auto")
        self.assertEqual(row["reporters"][0]["note"], "这里需要补充")
        self.assertNotIn("note", row["timeline"][-1])
        self.assertNotIn("这里需要补充", json.dumps(row["timeline"], ensure_ascii=False))
        self.post({"job_id": "j1", "note": "最新说明"})
        row = self.hub.accounts.issue_reports()[0]
        self.assertEqual(row["report_count"], 1)
        self.assertEqual(row["reporters"][0]["note"], "最新说明")
        self.assertNotIn("reported", self.app.issue_check_for("j1"))

    def test_missing_row_and_empty_note_are_rejected(self):
        check = make_check("j1")
        self.app.history.insert(0, {"id": "j1", "issue_check": check})
        with self.assertRaises(HttpError) as missing:
            self.post({"job_id": "j1", "note": "补充"})
        self.assertEqual(missing.exception.status, 404)
        self.assertEqual(str(missing.exception), "这次的问题还没有上报")
        self.hub.record_run(self.uid, check, run_for(check))
        with self.assertRaises(HttpError) as blank:
            self.post({"job_id": "j1", "note": "  "})
        self.assertEqual(blank.exception.status, 400)
        self.assertEqual(self.hub.accounts.issue_reports()[0]["report_count"], 1)
    def test_only_an_existing_reporter_can_add_a_note(self):
        self.add_job()
        other_uid = self.hub.accounts.create_user("bob", "bob-password")
        other_ctx = {"app": self.hub.app(other_uid), "user": self.hub.accounts.user(other_uid),
                     "session": {"csrf": "c"}, "token": "t"}
        check = make_check("bob-job")
        other_ctx["app"].history.insert(0, {"id": "bob-job", "issue_check": check})
        with self.assertRaises(HttpError) as missing:
            self.access.private(self.request, "POST", "/api/reports", {},
                                {"job_id": "bob-job", "note": "我也遇到了"}, other_ctx)
        self.assertEqual(missing.exception.status, 404)
        row = self.hub.accounts.issue_reports()[0]
        self.assertEqual(row["report_count"], 1)
        self.assertEqual(row["reporter_count"], 1)
        self.assertEqual(self.hub.accounts.member_issue_reports(other_uid), [])

    def test_long_course_id_uses_the_same_key_as_archiving(self):
        check = make_check("long", course="c" * 200)
        self.app.history.insert(0, {"id": "long", "issue_check": check})
        self.hub.record_run(self.uid, check, run_for(check))
        self.assertTrue(self.post({"job_id": "long", "note": "补充"})["ok"])


class IssueReportMigrationTest(unittest.TestCase):
    def insert(self, accounts, **values):
        now = 1000.0
        row = {
            "id": "r1", "fingerprint": "old-1", "platform": "mooc", "course_id": "c1",
            "course_name": "大学英语", "course_type": "", "course_kind": "mooc", "job_kind": "study",
            "headline": "旧标题", "status": "open", "source": "auto", "report_count": 1,
            "reporters": [{"uid": "u1", "username": "alice", "job_id": "j1", "job_ids": ["j1"],
                           "count": 1, "at": 100.0, "note": "", "source": "auto"}],
            "payload": {"items": [{"code": "unknown_type", "kind": "vr", "reason_key": "", "name": "甲"}]},
            "timeline": [{"status": "open", "at": 100.0}], "created": 100.0, "updated": 300.0,
        }
        row.update(values)
        payload = dict(row)
        payload["reporters_json"] = json.dumps(payload.pop("reporters"), ensure_ascii=False)
        payload["payload_json"] = json.dumps(payload.pop("payload"), ensure_ascii=False)
        payload["timeline_json"] = json.dumps(payload.pop("timeline"), ensure_ascii=False)
        columns = ", ".join(payload)
        accounts.db.execute(
            "INSERT INTO issue_reports (%s) VALUES (%s)" % (columns, ",".join("?" for _ in payload)),
            tuple(payload.values()),
        )

    def seed(self, directory):
        accounts = Accounts(directory)
        self.insert(accounts)
        self.insert(
            accounts, id="r2", fingerprint="old-2", report_count=2, status="resolved", source="manual",
            reporters=[
                {"uid": "u1", "username": "alice", "job_id": "j2", "job_ids": ["j2"], "count": 1,
                 "at": 200.0, "note": "", "source": "auto"},
                {"uid": "u2", "username": "bob", "job_id": "j3", "job_ids": ["j3"], "count": 1,
                 "at": 210.0, "note": "旧说明", "source": "manual"},
            ],
            payload={"items": [{"code": "paper_error", "kind": "exam", "reason_key": "q9", "name": "乙"}]},
            timeline=[{"status": "resolved", "at": 200.0}], created=200.0, updated=200.0, job_kind="answer",
        )
        self.insert(
            accounts, id="r3", fingerprint="old-3", report_count=3, status="ignored",
            reporters=[{"uid": "u1", "username": "alice", "job_id": "j4", "job_ids": ["j4"], "count": 1,
                        "at": 400.0, "note": "最新说明", "source": "manual"}],
            payload={"items": [{"code": "unknown_type", "kind": "vr", "reason_key": "", "name": "甲", "detail": "新"},
                               {"code": "unverified_unit", "kind": "vr", "reason_key": "", "name": "丙"}]},
            timeline=[{"status": "ignored", "at": 300.0, "note": "请到平台完成"}],
            created=300.0, updated=400.0,
        )
        self.insert(accounts, id="other", fingerprint="other-fp", course_id="c2", created=50.0, updated=50.0)
        accounts.db.execute("DELETE FROM settings WHERE key = 'issue_reports_per_course_v1'")
        accounts.db.close()

    def test_legacy_rows_merge_once_by_course(self):
        with tempfile.TemporaryDirectory() as directory:
            self.seed(directory)
            accounts = Accounts(directory)
            rows = accounts.issue_reports()
            self.assertEqual(len(rows), 2)
            merged = next(row for row in rows if row["course_id"] == "c1")
            self.assertEqual(merged["id"], "r3")
            self.assertEqual(merged["report_count"], 6)
            self.assertEqual(merged["status"], "open")
            self.assertEqual(merged["created"], 100.0)
            self.assertEqual(merged["updated"], 400.0)
            self.assertEqual([item["name"] for item in merged["payload"]["items"]], ["甲", "丙", "乙"])
            self.assertEqual(merged["payload"]["items"][0]["detail"], "新")
            reporters = {entry["username"]: entry for entry in merged["reporters"]}
            self.assertEqual(reporters["alice"]["count"], 3)
            self.assertEqual(reporters["alice"]["note"], "最新说明")
            self.assertEqual(reporters["bob"]["note"], "旧说明")
            self.assertEqual([entry["at"] for entry in merged["timeline"] if entry.get("at")], [100.0, 100.0, 200.0, 300.0])
            raw = raw_row(accounts, "r3")
            self.assertIn("请到平台完成", raw["timeline_json"])
            snapshot = accounts.db.execute("SELECT * FROM issue_reports ORDER BY id").fetchall()
            before = [tuple(row) for row in snapshot]
            accounts._migrate_issue_report_courses()
            after = [tuple(row) for row in accounts.db.execute("SELECT * FROM issue_reports ORDER BY id")]
            self.assertEqual(after, before)

    def test_an_unknown_status_merges_as_open(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            self.insert(accounts, status="weird")
            self.insert(accounts, id="r2", fingerprint="old-2", status="weird", updated=500.0)
            accounts.db.execute("DELETE FROM settings WHERE key = 'issue_reports_per_course_v1'")
            accounts.db.close()
            rows = Accounts(directory).issue_reports()
            self.assertEqual([(row["id"], row["status"]) for row in rows], [("r2", "open")])

    def test_status_uses_open_then_fixing_then_the_latest_row(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            self.insert(accounts, status="resolved", updated=150.0)
            self.insert(accounts, id="r2", fingerprint="old-2", status="ignored", updated=200.0,
                        timeline=[{"status": "ignored", "at": 200.0, "note": "请到平台手动完成"}])
            accounts.db.execute("DELETE FROM settings WHERE key = 'issue_reports_per_course_v1'")
            accounts.db.close()
            accounts = Accounts(directory)
            merged = accounts.issue_reports()[0]
            self.assertEqual(merged["status"], "ignored")
            self.assertEqual(accounts.member_issue_reports("u1")[0]["note"], "请到平台手动完成")

    def test_a_truncated_timeline_keeps_the_latest_ignored_explanation(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            ignored = [{"status": "fixing", "at": 100.0 + i} for i in range(29)] + [
                {"status": "ignored", "at": 200.0, "note": "请到平台手动完成"}]
            resolved = [{"status": "fixing", "at": 300.0 + i} for i in range(30)]
            self.insert(accounts, status="ignored", timeline=ignored, updated=200.0)
            self.insert(accounts, id="r2", fingerprint="old-2", status="ignored",
                        timeline=resolved, updated=400.0)
            accounts.db.execute("DELETE FROM settings WHERE key = 'issue_reports_per_course_v1'")
            accounts.db.close()
            accounts = Accounts(directory)
            merged = accounts.issue_reports()[0]
            self.assertLessEqual(len(json.loads(raw_row(accounts, merged["id"])["timeline_json"])), 30)
            self.assertIn({"status": "ignored", "at": 200.0, "note": "请到平台手动完成"}, merged["timeline"])
            self.assertEqual(accounts.member_issue_reports("u1")[0]["note"], "请到平台手动完成")

    def test_a_failing_merge_does_not_stop_start_up_and_is_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            self.seed(directory)
            from unittest.mock import patch
            with patch.object(Accounts, "_merged_payload", side_effect=RuntimeError("坏数据")), \
                    self.assertLogs("web.accounts", level="ERROR"):
                accounts = Accounts(directory)
            self.assertEqual(len(accounts.issue_reports()), 4)  # rolled back, nothing half-merged
            self.assertFalse(accounts.setting("issue_reports_per_course_v1", False))
            accounts.db.close()
            self.assertEqual(len(Accounts(directory).issue_reports()), 2)  # the next start merges


class HostedFiledEventTest(unittest.TestCase):
    def _run_stub_job(self, app, target):
        events = []
        original = app.publish
        app.publish = lambda event: (events.append(event), original(event))
        job = {
            "id": "filed1", "kind": "study", "title": "自动学习", "course": "c1", "course_name": "课程 c1",
            "platform": "mooc", "cancel": threading.Event(), "state": "running", "summary": "", "started": 100.0,
            "ended": None, "lines": [], "progress": {}, "findings": [make_finding("unknown_type", name="互动实验")],
        }
        app.jobs[job["id"]] = job
        JOBS[job["id"]] = app
        app._run_job(job, target, None)
        return job, events

    def test_hosted_end_event_and_saved_job_only_get_filed_after_archiving(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            uid = hub.accounts.create_user("alice", "alice-password")
            app = hub.app(uid)
            job, events = self._run_stub_job(app, lambda: "学习完成")
            final = [e for e in events if e.get("type") == "job"][-1]
            self.assertTrue(job["issue_check"]["filed"])
            self.assertTrue(final["issue_check"]["filed"])
            saved = app._saved()["history"][0]
            self.assertTrue(saved["issue_check"]["filed"])
            self.assertTrue(hub.record_run(uid, job["issue_check"], run_for(job["issue_check"])))

    def test_admin_notification_failure_does_not_undo_a_successful_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            uid = hub.accounts.create_user("alice", "alice-password")
            app = hub.app(uid)
            with unittest.mock.patch.object(hub, "notify_open_reports", side_effect=RuntimeError("通知失败")), \
                    self.assertLogs("web.hosting", level="ERROR"):
                job, events = self._run_stub_job(app, lambda: "学习完成")
                self.assertTrue(hub.record_run(uid, job["issue_check"], run_for(job["issue_check"])))
            self.assertTrue(job["issue_check"]["filed"])
            final = [e for e in events if e.get("type") == "job"][-1]
            self.assertTrue(final["issue_check"]["filed"])

    def test_a_failing_archiver_leaves_filed_off(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            uid = hub.accounts.create_user("alice", "alice-password")
            app = hub.app(uid)
            original = hub.record_run
            with unittest.mock.patch.object(hub, "record_run", side_effect=RuntimeError("坏库")):
                job, events = self._run_stub_job(app, lambda: "学习完成")
            self.assertNotIn("filed", job["issue_check"])
            final = [e for e in events if e.get("type") == "job"][-1]
            self.assertNotIn("filed", final["issue_check"])
            hub.accounts.set_setting("issue_report", False)
            self.assertFalse(original(uid, job["issue_check"], run_for(job["issue_check"])))


if __name__ == "__main__":
    unittest.main()
