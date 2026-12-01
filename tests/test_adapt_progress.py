"""「适配进度」: report statuses with a timeline, and each member's own view of the problems they hit."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock

from core.issue_check import build_issue_check, make_finding
from tests.test_issue_reports import StudiaJobCheckAndHostedFlowTest
from web.accounts import AccountError, Accounts
from web.hosting import HostedAccess, Hub
from web.server import HttpError

run_stub_job = StudiaJobCheckAndHostedFlowTest._run_stub_job


def check(course="c1", job_id="j1"):
    finding = make_finding("paper_error", name="期末考试", kind="考试", detail="第 67 题：暂不支持题型 9", reason_key="qtype:9",
                           evidence={"stage": "parse_question", "snapshot": {"id": 1}})
    return build_issue_check({"id": job_id, "kind": "answer", "platform": "zhs", "course": course, "course_name": "军事理论",
                              "state": "done", "lines": [{"time": "13:14", "text": "第 67 题解析失败"}]}, findings=[finding])


class ReportTimelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.accounts = Accounts(temp.name)

    def test_status_changes_are_kept_in_order_and_a_failure_after_a_fix_reopens_it(self):
        rid = self.accounts.submit_issue_report(check(job_id="j1"), uid="u1", username="alice", source="auto")["id"]
        self.accounts.set_issue_report_status(rid, "fixing")
        self.accounts.set_issue_report_status(rid, "fixing")
        self.accounts.set_issue_report_status(rid, "resolved")
        self.accounts.submit_issue_report(check(job_id="j2"), uid="u1", username="alice", source="auto")
        report = self.accounts.issue_reports()[0]
        self.assertEqual(report["status"], "open")
        self.assertEqual([(e["status"], e.get("event")) for e in report["timeline"]],
                         [("open", "found"), ("fixing", None), ("resolved", None), ("open", "regressed")])
        self.accounts.set_issue_report_status(rid, "fixing")
        self.accounts.submit_issue_report(check(job_id="j3"), uid="u2", username="bob", source="auto")
        self.assertEqual(self.accounts.issue_reports()[0]["status"], "fixing")  # someone is on it: a repeat keeps it there
        with self.assertRaises(AccountError):
            self.accounts.set_issue_report_status(rid, "done")

    def test_members_see_only_their_own_reports_and_nothing_about_anyone_else(self):
        a = self.accounts.submit_issue_report(check(job_id="j1"), uid="u1", username="alice", note="第三章卡住")["id"]
        self.accounts.submit_issue_report(check(job_id="j2"), uid="u2", username="bob", source="auto")
        b = self.accounts.submit_issue_report(check(course="c2", job_id="j3"), uid="u2", username="bob", source="auto")["id"]
        alice = self.accounts.member_issue_reports("u1")
        self.assertEqual([r["id"] for r in alice], [a])
        self.assertTrue(alice[0]["reported"])
        self.assertEqual(alice[0]["items"], [{"label": "试卷未能完成", "name": "期末考试", "kind": "考试",
                                              "detail": "第 67 题：暂不支持题型 9"}])
        text = json.dumps(alice, ensure_ascii=False)
        for hidden in ("bob", "第三章卡住", "解析失败", "snapshot", "evidence", "reporters"):
            self.assertNotIn(hidden, text)
        bob = self.accounts.member_issue_reports("u2")
        self.assertEqual(sorted(r["id"] for r in bob), sorted([a, b]))
        self.assertFalse(any(r["reported"] for r in bob))
        self.assertEqual(self.accounts.member_issue_reports(""), [])

    def test_not_supported_needs_a_note_that_members_see_and_that_can_be_edited(self):
        rid = self.accounts.submit_issue_report(check(), uid="u1", username="alice", source="auto")["id"]
        with self.assertRaises(AccountError):
            self.accounts.set_issue_report_status(rid, "ignored")
        with self.assertRaises(AccountError):
            self.accounts.set_issue_report_status(rid, "ignored", "   ")
        self.accounts.set_issue_report_status(rid, "ignored", "附件作业需要在平台上传文件")
        self.accounts.set_issue_report_status(rid, "ignored", "附件作业需要在平台上传文件")  # unchanged: no new entry
        self.accounts.set_issue_report_status(rid, "ignored", "请在平台的「作业」页上传附件")
        [mine] = self.accounts.member_issue_reports("u1")
        self.assertEqual((mine["status"], mine["note"]), ("ignored", "请在平台的「作业」页上传附件"))
        self.assertEqual([(e["status"], e.get("note")) for e in mine["timeline"]],
                         [("open", None), ("ignored", "附件作业需要在平台上传文件"), ("ignored", "请在平台的「作业」页上传附件")])
        self.accounts.set_issue_report_status(rid, "fixing", "不会记下")
        [mine] = self.accounts.member_issue_reports("u1")
        self.assertEqual((mine["status"], mine["note"]), ("fixing", ""))
        self.assertNotIn("不会记下", json.dumps(mine, ensure_ascii=False))

class MemberProgressTest(unittest.TestCase):
    def test_my_reports_lists_own_problems_with_how_to_retry_and_remembers_the_notice(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            access = HostedAccess(hub, 8080)
            req = Mock(headers={}, client_address=("127.0.0.1", 12345))
            alice_id = hub.accounts.create_user("alice", "alice-password")
            bob_id = hub.accounts.create_user("bob", "bob-password")
            admin_id = hub.accounts.create_user("admin", "admin-password", role="admin")
            alice_app = hub.app(alice_id)
            finding = make_finding("unknown_type", name="互动实验", kind="vr_lab", detail="未适配")
            run_stub_job(self, alice_app, lambda: "学习完成", findings=[finding])  # collected automatically
            ctx = {"app": alice_app, "user": hub.accounts.user(alice_id), "session": {"csrf": "c"}, "token": "t"}
            mine = access.private(req, "GET", "/api/my/reports", {}, {}, ctx)
            self.assertEqual((mine["enabled"], mine["seen_at"]), (True, 0))
            [report] = mine["reports"]
            self.assertEqual((report["status"], report["reported"], report["course_name"]), ("open", False, "大学英语"))

            ctx_admin = {"app": hub.app(admin_id), "user": hub.accounts.user(admin_id), "session": {"csrf": "c"}, "token": "t"}
            with self.assertRaises(HttpError) as missing:
                access.private(req, "POST", "/api/admin/reports/%s/status" % report["id"], {}, {"status": "ignored"}, ctx_admin)
            self.assertEqual(missing.exception.status, 400)
            for status in ("fixing", "resolved"):
                access.private(req, "POST", "/api/admin/reports/%s/status" % report["id"], {}, {"status": status}, ctx_admin)
            fixed = access.private(req, "GET", "/api/my/reports", {}, {}, ctx)["reports"][0]
            self.assertEqual([e["status"] for e in fixed["timeline"]], ["open", "fixing", "resolved"])
            access.private(req, "POST", "/api/my/reports/seen", {}, {}, ctx)
            self.assertGreaterEqual(access.private(req, "GET", "/api/my/reports", {}, {}, ctx)["seen_at"], fixed["timeline"][-1]["at"])

            ctx_bob = {"app": hub.app(bob_id), "user": hub.accounts.user(bob_id), "session": {"csrf": "c"}, "token": "t"}
            self.assertEqual(access.private(req, "GET", "/api/my/reports", {}, {}, ctx_bob)["reports"], [])
            access.private(req, "POST", "/api/admin/settings", {}, {"issue_report": False}, ctx_admin)
            self.assertEqual(access.private(req, "GET", "/api/my/reports", {}, {}, ctx),
                             {"enabled": False, "reports": [], "seen_at": 0})


if __name__ == "__main__":
    unittest.main()
