import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from core.issue_check import (
    FAILURE_CLASSES,
    REPORTABLE_FAILURE_CLASSES,
    _fingerprint,
    build_issue_check,
    format_issue_markdown,
    make_finding,
    should_report_failure,
    summarize_issue_gaps,
)
from core.settings import SettingsError, SettingsStore
from mooc.answer import AnswerRunner
from mooc.main import AIMoocHandler
from tests.test_zyk_attempts import FakeClock, FakeSession, paper as zyk_paper, question as zyk_question
from web.accounts import AccountError, Accounts
from web.hosting import HostedAccess, Hub
from web.server import JOBS, HttpError, Studia, _new_job
from zhs.api import CaptchaRequired
from zhs.main import ZHSHandler
from zyk.exam_api import ZykExamAPI


class IssueCheckCoreTest(unittest.TestCase):
    def test_build_issue_check_returns_none_when_no_findings(self):
        job = {
            "id": "j1",
            "kind": "study",
            "title": "自动学习",
            "platform": "mooc",
            "course": "c1",
            "course_name": "大学英语",
            "state": "done",
            "summary": "学习完成",
            "lines": [],
        }
        self.assertIsNone(build_issue_check(job, findings=[]))

    def test_build_issue_check_redacts_secrets_and_computes_stable_fingerprint(self):
        job = {
            "id": "j1",
            "kind": "study",
            "title": "自动学习",
            "platform": "mooc",
            "course": "c1",
            "course_name": "人工智能导论",
            "state": "done",
            "summary": "学习完成",
            "lines": [
                {"text": "Bearer secret-jwt-token failed", "level": "error", "time": "10:01"},
                {"text": "正常日志", "level": "", "time": "10:00"},
            ],
        }
        f1 = make_finding(
            "unknown_type",
            name="互动实验",
            kind="h5_lab",
            detail="Authorization: Bearer top-secret-value 不支持",
            fields="id=u1, fileType=h5_lab, token=abc",
        )
        f2 = make_finding(
            "unverified_unit",
            name="互动实验",
            kind="h5_lab",
            detail="提交后平台未标记完成",
            fields="id=u1, fileType=h5_lab",
        )
        check_a = build_issue_check(
            job,
            findings=[f1, f2],
            course_meta={"type": "AI优课", "kind": "mooc", "progress": 75, "shares": None},
        )
        check_b = build_issue_check(
            dict(job, id="j2"),
            findings=[f2, f1],
            course_meta={"type": "AI优课", "kind": "mooc", "progress": 80, "shares": None},
        )
        self.assertIsNotNone(check_a)
        self.assertEqual(check_a["fingerprint"], check_b["fingerprint"])
        self.assertEqual(check_a["counts"]["unknown"], 1)
        self.assertEqual(check_a["counts"]["unverified"], 1)
        self.assertNotIn("top-secret-value", check_a["items"][0]["detail"])
        self.assertNotIn("secret-jwt-token", check_a["logs"][0]["text"])
        md = format_issue_markdown(check_a, note="第三章卡住了")
        self.assertIn("人工智能导论", md)
        self.assertIn("h5_lab", md)
        self.assertIn("第三章卡住了", md)
        self.assertNotIn("top-secret-value", md)

    def test_summarize_issue_gaps_aggregates_open_reports_across_courses(self):
        reports = [
            {
                "id": "r1",
                "platform": "mooc",
                "course_id": "m1",
                "course_name": "大学英语（二）",
                "status": "open",
                "source": "manual",
                "report_count": 3,
                "reporter_count": 2,
                "reporters": [{"username": "alice"}, {"username": "bob"}],
                "updated": 100.0,
                "payload": {
                    "items": [
                        {"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "kind": "vr_lab"},
                        {"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "kind": "vr_lab"},
                    ]
                },
            },
            {
                "id": "r2",
                "platform": "mooc",
                "course_id": "m2",
                "course_name": "智能制造导论",
                "status": "open",
                "source": "auto",
                "report_count": 2,
                "reporter_count": 2,
                "reporters": [{"username": "bob"}, {"username": "carol"}],
                "updated": 200.0,
                "payload": {
                    "items": [
                        {"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "kind": "vr_lab"},
                    ]
                },
            },
            {
                "id": "r3",
                "platform": "zhs",
                "course_id": "z1",
                "course_name": "人工智能智慧课",
                "status": "open",
                "source": "auto",
                "report_count": 4,
                "reporter_count": 1,
                "reporters": [{"username": "dave"}],
                "updated": 300.0,
                "payload": {
                    "items": [
                        {"code": "unverified_unit", "bucket": "unverified", "label": "提交后平台未标记完成", "kind": "9/7"},
                    ]
                },
            },
            {
                "id": "r4",
                "platform": "mooc",
                "course_id": "m3",
                "course_name": "已解决课程",
                "status": "resolved",
                "source": "manual",
                "report_count": 10,
                "reporter_count": 9,
                "reporters": [{"username": "eve"}],
                "updated": 400.0,
                "payload": {
                    "items": [
                        {"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "kind": "vr_lab"},
                    ]
                },
            },
        ]
        gaps = summarize_issue_gaps(reports)
        self.assertEqual([g["key"] for g in gaps], ["mooc|unknown_type|vr_lab", "zhs|unverified_unit|9/7"])
        top = gaps[0]
        self.assertEqual(top["course_count"], 2)
        self.assertEqual(top["report_count"], 2)
        self.assertEqual(top["user_count"], 3)
        self.assertEqual(top["hit_count"], 5)
        self.assertEqual(top["manual_count"], 1)
        self.assertEqual(top["auto_count"], 1)
        self.assertEqual(top["sample_course"], "智能制造导论")

    def test_failure_class_taxonomy_and_should_report_failure(self):
        self.assertEqual(FAILURE_CLASSES, ("adaptation", "protocol", "transient", "risk", "eligibility", "ai"))
        self.assertEqual(REPORTABLE_FAILURE_CLASSES, frozenset({"adaptation", "protocol"}))
        self.assertTrue(should_report_failure("adaptation"))
        self.assertTrue(should_report_failure("protocol"))
        self.assertTrue(should_report_failure(None))
        self.assertTrue(should_report_failure(""))
        for non_reportable in ("transient", "risk", "eligibility", "ai"):
            self.assertFalse(should_report_failure(non_reportable))

    def test_make_finding_preserves_reason_key_and_evidence_and_renders_markdown(self):
        from core.observability import normalize_evidence
        from core.observability.findings import make_finding as obs_make_finding

        long_title = "<p>阅读材料：" + ("测试文本" * 30) + "</p>"
        f = obs_make_finding(
            "paper_error",
            name="期末考试",
            kind="考试",
            detail="第 67 题：暂不支持题型 9",
            reason_key="qtype:9",
            evidence={
                "stage": "parse_question",
                "question_no": "67",
                "type_id": 9,
                "type_name": "阅读理解（选择）/完型填空",
                "title": "材料题",
                "endpoint": "https://api.example.test/exam/get?token=secret-tok",
                "http_status": 200,
                "biz_code": 0,
                "ignored_secret": "do-not-keep",
                "snapshot": {"questionType": {"id": 9}, "cookie": "secret-cookie"},
            },
        )
        self.assertEqual(f["reason_key"], "qtype:9")
        ev = f["evidence"]
        self.assertEqual(ev["stage"], "parse_question")
        self.assertEqual(ev["question_no"], "67")
        self.assertEqual(ev["type_id"], 9)
        self.assertEqual(ev["type_name"], "阅读理解（选择）/完型填空")
        self.assertEqual(ev["title"], "材料题")
        self.assertEqual(ev["http_status"], 200)
        self.assertEqual(ev["biz_code"], 0)
        self.assertNotIn("ignored_secret", ev)
        self.assertNotIn("secret-tok", ev["endpoint"])
        self.assertEqual(ev["snapshot"]["questionType"], {"id": 9})
        self.assertEqual(ev["snapshot"]["cookie"], "[hidden]")

        # Verify HTML stripping & length cap on title <= 80, other text <= 120
        norm_long = normalize_evidence({"title": long_title, "stage": "x" * 200})
        self.assertNotIn("<p>", norm_long["title"])
        self.assertLessEqual(len(norm_long["title"]), 80)
        self.assertLessEqual(len(norm_long["stage"]), 120)

        # Legacy finding without evidence/reason_key omits empty evidence key
        plain = make_finding("unknown_type", name="旧项", kind="h5")
        self.assertNotIn("evidence", plain)

        job = {
            "id": "j9",
            "kind": "answer",
            "title": "AI 答题",
            "platform": "zhs",
            "course": "shared-1",
            "course_name": "军事理论",
            "state": "error",
            "summary": "发现未适配题型",
            "lines": [],
        }
        check = build_issue_check(job, findings=[f])
        md = format_issue_markdown(check)
        self.assertIn("证据：", md)
        self.assertIn("parse_question", md)
        self.assertIn("67", md)
        self.assertIn("阅读理解（选择）/完型填空", md)
        self.assertIn("材料题", md)
        self.assertIn("```json", md)
        self.assertIn('"questionType"', md)
        self.assertNotIn("secret-cookie", md)

    def test_fingerprint_splits_by_reason_key_and_preserves_legacy_when_empty(self):
        f_q9 = make_finding("paper_error", name="期末考试", kind="考试", detail="第 67 题", reason_key="qtype:9")
        f_q10 = make_finding("paper_error", name="期末考试", kind="考试", detail="第 68 题", reason_key="qtype:10")
        fp_q9 = _fingerprint("zhs", "shared", "c1", "answer", [f_q9])
        fp_q10 = _fingerprint("zhs", "shared", "c1", "answer", [f_q10])
        self.assertNotEqual(fp_q9, fp_q10)

        legacy_item = {"code": "unknown_type", "kind": "vr_lab"}
        empty_rk_item = make_finding("unknown_type", name="互动实验", kind="vr_lab", reason_key="")
        self.assertEqual(
            _fingerprint("mooc", "mooc", "c1", "study", [legacy_item]),
            _fingerprint("mooc", "mooc", "c1", "study", [empty_rk_item]),
        )

    def test_summarize_issue_gaps_splits_by_reason_key_and_supports_legacy(self):
        reports = [
            {
                "id": "r1",
                "platform": "zhs",
                "course_id": "c1",
                "course_name": "课程A",
                "status": "open",
                "source": "auto",
                "report_count": 2,
                "reporter_count": 2,
                "reporters": [{"username": "alice"}, {"username": "bob"}],
                "updated": 100.0,
                "payload": {
                    "items": [
                        {"code": "paper_error", "bucket": "failed", "label": "试卷未能完成", "kind": "考试", "reason_key": "qtype:9"},
                    ]
                },
            },
            {
                "id": "r2",
                "platform": "zhs",
                "course_id": "c1",
                "course_name": "课程A",
                "status": "open",
                "source": "manual",
                "report_count": 1,
                "reporter_count": 1,
                "reporters": [{"username": "carol"}],
                "updated": 200.0,
                "payload": {
                    "items": [
                        {"code": "paper_error", "bucket": "failed", "label": "试卷未能完成", "kind": "考试", "reason_key": "qtype:10"},
                    ]
                },
            },
            {
                "id": "r3",
                "platform": "mooc",
                "course_id": "c2",
                "course_name": "旧版课程",
                "status": "open",
                "source": "manual",
                "report_count": 1,
                "reporter_count": 1,
                "reporters": [{"username": "dave"}],
                "updated": 50.0,
                "payload": {
                    "items": [
                        {"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "kind": "vr_lab"},
                    ]
                },
            },
        ]
        gaps = summarize_issue_gaps(reports)
        by_key = {g["key"]: g for g in gaps}
        self.assertIn("zhs|paper_error|考试|qtype:9", by_key)
        self.assertIn("zhs|paper_error|考试|qtype:10", by_key)
        self.assertIn("mooc|unknown_type|vr_lab", by_key)
        self.assertEqual(by_key["zhs|paper_error|考试|qtype:9"]["reason_key"], "qtype:9")
        self.assertEqual(by_key["zhs|paper_error|考试|qtype:10"]["reason_key"], "qtype:10")
        self.assertEqual(by_key["mooc|unknown_type|vr_lab"]["reason_key"], "")

    def test_format_issue_markdown_legacy_check_omits_empty_evidence_and_json_blocks(self):
        legacy_check = {
            "platform": "mooc",
            "platform_name": "MOOC",
            "course_id": "c1",
            "course_name": "旧版课程",
            "course_kind": "mooc",
            "job_title": "自动学习",
            "job_state": "done",
            "items": [
                {
                    "code": "unknown_type",
                    "bucket": "unknown",
                    "label": "未适配资源类型",
                    "name": "老节点",
                    "kind": "h5",
                    "detail": "暂不支持",
                    "fields": "id=u1",
                }
            ],
            "logs": [],
        }
        md = format_issue_markdown(legacy_check)
        self.assertIn("老节点", md)
        self.assertNotIn("证据", md)
        self.assertNotIn("```json", md)

    def test_build_issue_check_preserves_pre_snapshotted_evidence(self):
        from core.observability import make_finding as obs_make_finding, snapshot

        raw = {
            "id": 999,
            "eid": "d0D6cRJGwAnp95Hel4+MoA==",
            "questionType": {"id": 9, "name": "阅读理解"},
            "questionChildrens": [
                {"id": 1001, "eid": "c1-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"}},
                {"id": 1002, "eid": "c2-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"}},
                {"id": 1003, "eid": "c3-encrypted-token-value", "questionType": {"id": 2, "name": "多选题"}},
            ],
        }
        for i in range(25):
            raw["extra_field_%02d" % i] = i

        expected_snap = snapshot(raw)
        self.assertEqual(expected_snap["eid"], "str(len=24)")
        self.assertEqual(expected_snap["questionChildrens"]["_list"], 3)
        self.assertGreater(expected_snap["_more_keys"], 0)

        finding = obs_make_finding(
            "paper_error",
            name="期末考试",
            kind="考试",
            detail="第 67 题：暂不支持题型 9",
            reason_key="qtype:9",
            evidence={"stage": "parse_question", "snapshot": expected_snap},
        )
        self.assertEqual(finding["evidence"]["snapshot"], expected_snap)

        job = {
            "id": "j-snap",
            "kind": "answer",
            "title": "AI 答题",
            "platform": "zhs",
            "course": "shared-1",
            "course_name": "军事理论",
            "state": "error",
            "summary": "发现未适配题型",
            "lines": [],
        }
        check = build_issue_check(job, findings=[finding])
        self.assertIsNotNone(check)
        actual_snap = check["items"][0]["evidence"]["snapshot"]
        self.assertEqual(actual_snap, expected_snap)
        self.assertEqual(actual_snap["eid"], "str(len=24)")
        self.assertEqual(actual_snap["questionChildrens"]["_list"], 3)
        self.assertEqual(actual_snap["questionChildrens"]["sample"], expected_snap["questionChildrens"]["sample"])
        self.assertEqual(actual_snap["_more_keys"], expected_snap["_more_keys"])


class MoocStudyCheckTest(unittest.TestCase):
    def _client(self, cells, done_before, done_after=None, study_resp=None):
        client = Mock()
        client.study_design_list.return_value = [{"id": "ch1", "name": "第一章"}]
        done_calls = [list(done_before), list(done_before if done_after is None else done_after)]
        client.study_record_list.side_effect = lambda *a, **kw: done_calls.pop(0) if done_calls else list(done_before if done_after is None else done_after)
        client.get_cell_list.return_value = cells
        client.study_record.return_value = study_resp if study_resp is not None else {"code": 200, "msg": "ok"}
        client.clone.side_effect = lambda: client
        return client

    def test_mooc_records_unknown_skipped_and_unverified_but_ignores_normal_done_and_homework(self):
        cells = [
            {"id": "done1", "name": "已学视频", "fileType": "video", "courseId": "c1", "courseInfoId": "ci1"},
            {"id": "hw1", "name": "第一单元作业", "fileType": "作业", "courseId": "c1", "courseInfoId": "ci1"},
            {"id": "fold1", "name": "未展开文件夹", "fileType": "文件夹", "courseId": "c1", "courseInfoId": "ci1"},
            {"id": "h51", "name": "虚拟仿真实验", "fileType": "vr_lab", "courseId": "c1", "courseInfoId": "ci1"},
            {"id": "ok1", "name": "普通课件", "fileType": "ppt", "courseId": "c1", "courseInfoId": "ci1"},
        ]
        # After studying, ok1 is confirmed done, but h51 did NOT show up in study_record_list.
        client = self._client(cells, done_before=["done1"], done_after=["done1", "ok1"])
        course = {"id": "ci1", "courseId": "c1", "courseName": "智能制造导论", "studySpeed": 40}

        with unittest.mock.patch("mooc.main.time.sleep", return_value=None):
            handler = AIMoocHandler(client=client, course_rows=[course], max_workers=1)

        codes = {(f["code"], f["name"]) for f in handler.findings}
        self.assertIn(("skipped_unit", "未展开文件夹"), codes)
        self.assertIn(("unknown_type", "虚拟仿真实验"), codes)
        self.assertIn(("unverified_unit", "虚拟仿真实验"), codes)
        self.assertNotIn(("skipped_unit", "已学视频"), codes)
        self.assertNotIn(("skipped_unit", "第一单元作业"), codes)
        self.assertNotIn(("unverified_unit", "普通课件"), codes)

    def test_mooc_clean_course_produces_no_findings(self):
        cells = [
            {"id": "ok1", "name": "普通课件", "fileType": "ppt", "courseId": "c1", "courseInfoId": "ci1"},
            {"id": "hw1", "name": "单元测试", "fileType": "测验", "courseId": "c1", "courseInfoId": "ci1"},
        ]
        client = self._client(cells, done_before=[], done_after=["ok1"])
        course = {"id": "ci1", "courseId": "c1", "courseName": "干净课程", "studySpeed": 50}

        with unittest.mock.patch("mooc.main.time.sleep", return_value=None):
            handler = AIMoocHandler(client=client, course_rows=[course], max_workers=1)

        self.assertEqual(handler.findings, [])


class ZhsStudyCheckTest(unittest.TestCase):
    def test_zhs_ai_records_unverified_resource_when_study_status_stays_zero(self):
        client = Mock()
        client.ai_course_basic.return_value = {
            "cakeThemeList": [{"knowledgeList": [{"knowledgeId": 10, "knowledgeName": "知识点1"}]}]
        }
        # First call (during study) and second call (post-check): r2 stays studyStatus=0 despite ai_complete returning ok!
        r1 = {
            "studyStatus": 0,
            "resourcesDetail": {"resourcesUid": "u1", "resourcesName": "阅读文档", "resourcesType": 3, "resourcesDistributeType": 1},
        }
        r2 = {
            "studyStatus": 0,
            "resourcesDetail": {"resourcesUid": "u2", "resourcesName": "互动图谱", "resourcesType": 9, "resourcesDistributeType": 7},
        }
        r1_done = dict(r1, studyStatus=1)
        calls = [[r1, r2], [r1_done, r2]]
        client.ai_resources.side_effect = lambda *a, **kw: calls.pop(0)
        client.ai_complete.return_value = {"code": 200}

        row = {"courseName": "人工智能智慧课", "studySpeed": 20, "zhs": {"kind": "ai", "courseId": 1, "classId": 2}}
        handler = ZHSHandler(client=client, course_rows=[row], sleep=lambda _s: None)

        self.assertEqual(len(handler.findings), 1)
        finding = handler.findings[0]
        self.assertEqual(finding["code"], "unverified_unit")
        self.assertEqual(finding["name"], "互动图谱")
        self.assertEqual(finding["kind"], "9/7")
        self.assertIn("resourcesType=9", finding["fields"])

    def test_zhs_unsupported_course_kind_records_finding(self):
        client = Mock()
        row = {"courseName": "未知课型课程", "studySpeed": 10, "zhs": {"kind": "flipped"}}
        handler = ZHSHandler(client=client, course_rows=[row], sleep=lambda _s: None)
        self.assertEqual([f["code"] for f in handler.findings], ["unsupported_course"])


class IssueReportStorageAndSettingsTest(unittest.TestCase):
    def _sample_check(self, *, job_id="j1", course_id="c1", course_name="人工智能导论", kind="vr_lab"):
        return build_issue_check(
            {
                "id": job_id,
                "kind": "study",
                "title": "自动学习",
                "platform": "mooc",
                "course": course_id,
                "course_name": course_name,
                "state": "done",
                "summary": "学习完成",
                "lines": [{"text": "发现未适配资源", "level": "warn", "time": "12:00"}],
            },
            findings=[make_finding("unknown_type", name="虚拟仿真", kind=kind, detail="未适配")],
            course_meta={"type": "AI优课", "kind": "mooc", "progress": 60, "shares": None},
        )

    def test_settings_store_issue_report_toggle_defaults_true_and_validates(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(directory)
            self.assertTrue(store.issue_report())
            store.save_issue_report(False)
            self.assertFalse(store.issue_report())
            store.save_issue_report(True)
            self.assertTrue(store.issue_report())
            with self.assertRaises(SettingsError):
                store.save_issue_report("yes")

    def test_accounts_issue_reports_group_by_fingerprint_and_manage_status(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            check1 = self._sample_check(job_id="j1")
            res1 = accounts.submit_issue_report(check1, uid="u1", username="alice", note="第三章卡住")
            self.assertFalse(res1["already_reported"])
            self.assertEqual(res1["report_count"], 1)
            self.assertEqual(res1["reporter_count"], 1)

            # Same user + same job is idempotent
            res_dup = accounts.submit_issue_report(check1, uid="u1", username="alice", note="补充说明")
            self.assertTrue(res_dup["already_reported"])
            self.assertEqual(res_dup["report_count"], 1)

            # Another user hitting the same issue merges into the same row
            check2 = self._sample_check(job_id="j2")
            res2 = accounts.submit_issue_report(check2, uid="u2", username="bob", note="我也卡这里")
            self.assertFalse(res2["already_reported"])
            self.assertEqual(res2["id"], res1["id"])
            self.assertEqual(res2["report_count"], 2)
            self.assertEqual(res2["reporter_count"], 2)

            # Mark resolved, then a third user reports again -> reopens to open
            accounts.set_issue_report_status(res1["id"], "resolved")
            self.assertEqual(accounts.issue_reports()[0]["status"], "resolved")
            check3 = self._sample_check(job_id="j3")
            accounts.submit_issue_report(check3, uid="u3", username="carol")
            rows = accounts.issue_reports()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "open")
            self.assertEqual(rows[0]["reporter_count"], 3)

            # Ignored stays ignored when reported again
            accounts.set_issue_report_status(res1["id"], "ignored", "需要在平台手动完成")
            accounts.submit_issue_report(self._sample_check(job_id="j4"), uid="u4", username="dave")
            self.assertEqual(accounts.issue_reports()[0]["status"], "ignored")

            with self.assertRaises(AccountError):
                accounts.set_issue_report_status(res1["id"], "bogus")
            accounts.delete_issue_report(res1["id"])
            self.assertEqual(accounts.issue_reports(), [])
            with self.assertRaises(AccountError):
                accounts.delete_issue_report(res1["id"])

    def test_accounts_auto_collection_upgrades_to_manual_without_double_counting(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            check1 = self._sample_check(job_id="j1")

            auto1 = accounts.submit_issue_report(check1, uid="u1", username="alice", source="auto")
            self.assertFalse(auto1["already_reported"])
            self.assertEqual(auto1["source"], "auto")
            self.assertEqual(auto1["report_count"], 1)
            row = accounts.issue_reports()[0]
            self.assertEqual(row["source"], "auto")
            self.assertEqual(row["manual_count"], 0)
            self.assertEqual(row["reporters"][0]["source"], "auto")

            # The same job can only add a note now; it never creates or counts a manual report.
            manual1 = accounts.submit_issue_report(check1, uid="u1", username="alice", note="第三章白屏", source="manual")
            self.assertTrue(manual1["already_reported"])
            self.assertEqual(manual1["source"], "auto")
            self.assertEqual(manual1["report_count"], 1)
            row = accounts.issue_reports()[0]
            self.assertEqual(row["source"], "auto")
            self.assertEqual(row["manual_count"], 1)
            self.assertEqual(row["reporters"][0]["note"], "第三章白屏")
            self.assertEqual(row["reporters"][0]["source"], "manual")

            # Re-submitting manually on the same job is idempotent
            manual_dup = accounts.submit_issue_report(check1, uid="u1", username="alice", note="更新备注", source="manual")
            self.assertTrue(manual_dup["already_reported"])
            self.assertEqual(manual_dup["report_count"], 1)

            # Another user retries 3 times automatically -> hit count increments, reporters list stays compact
            for jid in ("j2", "j3", "j4"):
                accounts.submit_issue_report(self._sample_check(job_id=jid), uid="u2", username="bob", source="auto")
            row = accounts.issue_reports()[0]
            self.assertEqual(row["report_count"], 4)
            self.assertEqual(row["reporter_count"], 2)
            self.assertEqual(len(row["reporters"]), 2)
            self.assertEqual({r["username"]: r["source"] for r in row["reporters"]}, {"alice": "manual", "bob": "auto"})

            # Resolved issue hit again automatically reopens; ignored stays ignored
            accounts.set_issue_report_status(auto1["id"], "resolved")
            accounts.submit_issue_report(self._sample_check(job_id="j5"), uid="u3", username="carol", source="auto")
            self.assertEqual(accounts.issue_reports()[0]["status"], "open")

            accounts.set_issue_report_status(auto1["id"], "ignored", "需要在平台手动完成")
            accounts.submit_issue_report(self._sample_check(job_id="j6"), uid="u4", username="dave", source="auto")
            self.assertEqual(accounts.issue_reports()[0]["status"], "ignored")

    def test_same_user_retries_and_repeated_manual_reports_collapse_into_one_reporter_row(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            # Replay: Suiyue runs 3 failing jobs, clicks manual report on the first two; cc runs 1 failing job.
            accounts.submit_issue_report(self._sample_check(job_id="j1"), uid="u1", username="Suiyue", source="auto")
            accounts.submit_issue_report(self._sample_check(job_id="j1"), uid="u1", username="Suiyue", note="第67题报错", source="manual")
            accounts.submit_issue_report(self._sample_check(job_id="j2"), uid="u1", username="Suiyue", source="auto")
            dup_manual = accounts.submit_issue_report(self._sample_check(job_id="j2"), uid="u1", username="Suiyue", note="", source="manual")
            self.assertTrue(dup_manual["already_reported"])
            accounts.submit_issue_report(self._sample_check(job_id="j3"), uid="u1", username="Suiyue", source="auto")
            accounts.submit_issue_report(self._sample_check(job_id="j4"), uid="u2", username="cc", source="auto")

            row = accounts.issue_reports()[0]
            self.assertEqual(row["report_count"], 4)
            self.assertEqual(row["reporter_count"], 2)
            self.assertEqual(row["manual_count"], 1)
            self.assertEqual(len(row["reporters"]), 2)
            by_name = {r["username"]: r for r in row["reporters"]}
            self.assertEqual(by_name["Suiyue"]["source"], "manual")
            self.assertEqual(by_name["Suiyue"]["count"], 3)
            self.assertEqual(by_name["Suiyue"]["note"], "第67题报错")
            self.assertEqual(by_name["cc"]["source"], "auto")
            self.assertEqual(by_name["cc"]["count"], 1)

    def test_legacy_duplicate_reporters_in_db_merge_on_read(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            created = accounts.submit_issue_report(self._sample_check(job_id="j1"), uid="u1", username="Suiyue", source="auto")
            legacy = [
                {"uid": "u2", "username": "cc", "job_id": "j4", "at": 400.0, "note": "", "source": "auto"},
                {"uid": "u1", "username": "Suiyue", "job_id": "j3", "at": 300.0, "note": "", "source": "auto"},
                {"uid": "u1", "username": "Suiyue", "job_id": "j2", "at": 200.0, "note": "旧备注", "source": "manual"},
                {"uid": "u1", "username": "Suiyue", "job_id": "j1", "at": 100.0, "note": "", "source": "manual"},
            ]
            with accounts.transaction():
                accounts.db.execute(
                    "UPDATE issue_reports SET report_count = 4, source = 'manual', reporters_json = ? WHERE id = ?",
                    (json.dumps(legacy, ensure_ascii=False), created["id"]),
                )
            row = accounts.issue_reports()[0]
            self.assertEqual(row["report_count"], 4)
            self.assertEqual(row["reporter_count"], 2)
            self.assertEqual(len(row["reporters"]), 2)
            self.assertEqual(row["reporters"][0]["username"], "cc")
            self.assertEqual(row["reporters"][0]["count"], 1)
            self.assertEqual(row["reporters"][1]["username"], "Suiyue")
            self.assertEqual(row["reporters"][1]["source"], "manual")
            self.assertEqual(row["reporters"][1]["count"], 3)
            self.assertEqual(row["reporters"][1]["at"], 300.0)
            self.assertEqual(row["reporters"][1]["note"], "旧备注")


class StudiaJobCheckAndHostedFlowTest(unittest.TestCase):
    def _run_stub_job(self, app, target, *, findings=None, state_cancel=False):
        events = []
        orig_publish = app.publish
        app.publish = lambda ev: (events.append(ev), orig_publish(ev))
        job = {
            "id": "job001",
            "kind": "study",
            "title": "自动学习",
            "course": "c1",
            "course_name": "大学英语",
            "platform": "mooc",
            "cancel": threading.Event(),
            "state": "running",
            "summary": "",
            "started": 100.0,
            "ended": None,
            "lines": [],
            "progress": {},
            "findings": list(findings or []),
            "_course_meta": {"type": "AI优课", "kind": "mooc", "progress": 55, "shares": None},
        }
        if state_cancel:
            job["cancel"].set()
        app.jobs[job["id"]] = job
        JOBS[job["id"]] = app
        app._run_job(job, target, None)
        return job, events

    def test_run_job_attaches_issue_check_only_when_enabled_and_relevant(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(directory)
            app = Studia(store)
            finding = make_finding("unknown_type", name="互动环节", kind="h5", detail="未适配")

            job, events = self._run_stub_job(app, lambda: "学习完成", findings=[finding])
            self.assertIsNotNone(job.get("issue_check"))
            self.assertEqual(job["issue_check"]["counts"]["unknown"], 1)
            final_ev = [e for e in events if e.get("type") == "job"][-1]
            self.assertEqual(final_ev["issue_check"]["fingerprint"], job["issue_check"]["fingerprint"])

            # Waiting (captcha) must not produce an adaptation check popup
            def raise_captcha():
                raise CaptchaRequired("需要滑块验证")

            job_wait, _ = self._run_stub_job(app, raise_captcha, findings=[finding])
            self.assertIsNone(job_wait.get("issue_check"))

            # Stopped (cancelled) must not produce an adaptation check popup
            job_stop, _ = self._run_stub_job(app, lambda: "学习完成", findings=[finding], state_cancel=True)
            self.assertIsNone(job_stop.get("issue_check"))

            # Turned off via toggle -> no issue_check attached
            app.preferences.save_issue_report({"enabled": False})
            self.assertFalse(app.state()["issue_report"])
            self.assertFalse(app.preferences.public()["issue_report"])
            job_off, _ = self._run_stub_job(app, lambda: "学习完成", findings=[finding])
            self.assertIsNone(job_off.get("issue_check"))

    def test_hosted_issue_report_lifecycle_and_admin_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            access = HostedAccess(hub, 8080)
            req = Mock(headers={}, client_address=("127.0.0.1", 12345))

            admin_id = hub.accounts.create_user("admin", "admin-password", role="admin")
            alice_id = hub.accounts.create_user("alice", "alice-password")
            bob_id = hub.accounts.create_user("bob", "bob-password")
            admin_user = hub.accounts.user(admin_id)
            alice_user = hub.accounts.user(alice_id)
            bob_user = hub.accounts.user(bob_id)

            # Default toggle is ON
            self.assertTrue(hub.site_settings()["issue_report"])
            self.assertTrue(hub.app(alice_id).state()["issue_report"])

            # Hosted user cannot change site-locked toggle via /api/settings/issue-report
            alice_app = hub.app(alice_id)
            self.assertTrue(alice_app.preferences.public()["issue_report_locked"])
            with self.assertRaises(HttpError) as ctx_err:
                alice_app.preferences.save_issue_report({"enabled": False})
            self.assertEqual(ctx_err.exception.status, 403)

            # Alice finishes a job with an unhandled resource and submits report
            finding = make_finding("unknown_type", name="互动实验", kind="vr_lab", detail="未适配")
            alice_job, _ = self._run_stub_job(alice_app, lambda: "学习完成", findings=[finding])
            ctx_alice = {"app": alice_app, "user": alice_user, "session": {"csrf": "c"}, "token": "t"}
            res = access.private(req, "POST", "/api/reports", {}, {"job_id": alice_job["id"], "note": "进不去"}, ctx_alice)
            self.assertTrue(res["ok"])
            self.assertEqual(res["reporter_count"], 1)
            self.assertNotIn("reported", alice_app.issue_check_for(alice_job["id"]))

            # Bob hits the same course issue and reports -> merged
            bob_app = hub.app(bob_id)
            bob_job, _ = self._run_stub_job(bob_app, lambda: "学习完成", findings=[finding])
            ctx_bob = {"app": bob_app, "user": bob_user, "session": {"csrf": "c"}, "token": "t"}
            res2 = access.private(req, "POST", "/api/reports", {}, {"job_id": bob_job["id"], "note": "同卡"}, ctx_bob)
            self.assertEqual(res2["id"], res["id"])
            self.assertEqual(res2["reporter_count"], 2)

            # Member cannot read admin reports
            with self.assertRaises(HttpError) as forbidden:
                access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_alice)
            self.assertEqual(forbidden.exception.status, 403)

            # Admin reads, marks resolved, deletes
            ctx_admin = {"app": hub.app(admin_id), "user": admin_user, "session": {"csrf": "c"}, "token": "t"}
            listed = access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)
            self.assertEqual(len(listed["reports"]), 1)
            self.assertEqual(listed["reports"][0]["reporter_count"], 2)

            access.private(req, "POST", "/api/admin/reports/%s/status" % res["id"], {}, {"status": "resolved"}, ctx_admin)
            self.assertEqual(access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)["reports"][0]["status"], "resolved")

            # Admin turns OFF the switch -> state updates and new reports are rejected with 403
            updated = access.private(req, "POST", "/api/admin/settings", {}, {"issue_report": False}, ctx_admin)
            self.assertFalse(updated["issue_report"])
            self.assertFalse(alice_app.state()["issue_report"])
            with self.assertRaises(HttpError) as disabled_err:
                access.private(req, "POST", "/api/reports", {}, {"job_id": alice_job["id"]}, ctx_alice)
            self.assertEqual(disabled_err.exception.status, 403)

            access.private(req, "POST", "/api/admin/reports/%s/delete" % res["id"], {}, {}, ctx_admin)
            self.assertEqual(access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)["reports"], [])

    def test_hosted_silent_auto_collection_and_cross_course_radar(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            access = HostedAccess(hub, 8080)
            req = Mock(headers={}, client_address=("127.0.0.1", 12345))

            admin_id = hub.accounts.create_user("admin", "admin-password", role="admin")
            alice_id = hub.accounts.create_user("alice", "alice-password")
            bob_id = hub.accounts.create_user("bob", "bob-password")
            ctx_admin = {"app": hub.app(admin_id), "user": hub.accounts.user(admin_id), "session": {"csrf": "c"}, "token": "t"}
            ctx_alice = {"app": hub.app(alice_id), "user": hub.accounts.user(alice_id), "session": {"csrf": "c"}, "token": "t"}

            finding = make_finding("unknown_type", name="互动实验", kind="vr_lab", detail="未适配")

            # Alice finishes a job on course c1 and NEVER clicks submit -> already aggregated silently
            alice_app = hub.app(alice_id)
            alice_job, _ = self._run_stub_job(alice_app, lambda: "学习完成", findings=[finding])
            self.assertFalse(alice_app.issue_check_for(alice_job["id"]).get("reported"))

            listed = access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)
            self.assertEqual(len(listed["reports"]), 1)
            self.assertEqual(listed["reports"][0]["source"], "auto")
            self.assertEqual(listed["reports"][0]["report_count"], 1)
            self.assertEqual(len(listed["gaps"]), 1)
            self.assertEqual(listed["gaps"][0]["key"], "mooc|unknown_type|vr_lab")
            self.assertEqual(listed["gaps"][0]["course_count"], 1)

            # Bob hits the same vr_lab gap on a DIFFERENT course c2 without clicking submit
            bob_app = hub.app(bob_id)
            bob_job = {
                "id": "job002",
                "kind": "study",
                "title": "自动学习",
                "course": "c2",
                "course_name": "机械制图",
                "platform": "mooc",
                "cancel": threading.Event(),
                "state": "running",
                "summary": "",
                "started": 200.0,
                "ended": None,
                "lines": [],
                "progress": {},
                "findings": [finding],
                "_course_meta": {"type": "第 2 期开课", "kind": "mooc", "progress": 40, "shares": None},
            }
            bob_app.jobs[bob_job["id"]] = bob_job
            JOBS[bob_job["id"]] = bob_app
            bob_app._run_job(bob_job, lambda: "学习完成", None)

            # Alice adds a note to the automatically archived course row.
            submit_res = access.private(req, "POST", "/api/reports", {}, {"job_id": alice_job["id"], "note": "进不去"}, ctx_alice)
            self.assertTrue(submit_res["already_reported"])
            self.assertEqual(submit_res["report_count"], 1)
            self.assertEqual(submit_res["source"], "auto")

            listed2 = access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)
            self.assertEqual(len(listed2["reports"]), 2)
            self.assertEqual(len(listed2["gaps"]), 1)
            gap = listed2["gaps"][0]
            self.assertEqual(gap["course_count"], 2)
            self.assertEqual(gap["user_count"], 2)
            self.assertEqual(gap["hit_count"], 2)
            self.assertEqual(gap["manual_count"], 0)
            self.assertEqual(gap["auto_count"], 2)

            # Admin turns OFF switch -> new jobs do not auto-collect
            access.private(req, "POST", "/api/admin/settings", {}, {"issue_report": False}, ctx_admin)
            job3 = dict(bob_job, id="job003", course="c3", course_name="关闭后课程", cancel=threading.Event(),
                        state="running", lines=[], progress={}, findings=[finding])
            bob_app.jobs[job3["id"]] = job3
            JOBS[job3["id"]] = bob_app
            bob_app._run_job(job3, lambda: "学习完成", None)
            self.assertEqual(len(access.private(req, "GET", "/api/admin/reports", {}, {}, ctx_admin)["reports"]), 2)

    def test_answer_records_paper_error_and_skipped_but_ignores_ai_error(self):
        from core.ai_config import AIConfig

        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platform("mooc")
            platform.client = Mock(access_token="tok")
            fake_ai = Mock(session=Mock(), config=AIConfig("https://api.example.com/v1", "gpt-test", "sk-test"))
            app._ai = Mock(return_value=fake_ai)
            course = {"courseId": "c1", "courseName": "高等数学"}
            selected = [
                (course, {"id": "p1", "name": "附件作业1", "typeId": 3}, 1),
                (course, {"id": "p2", "name": "单元测验2", "typeId": 1}, 3),
                (course, {"id": "p3", "name": "章节作业3", "typeId": 1}, 1),
            ]
            outcomes = [
                {"status": "skipped", "message": "附件作业不支持"},
                {"status": "error", "message": "发现未适配题型：连线题"},
                {"status": "ai_error", "message": "401 密钥无效"},
            ]
            job = {
                "id": "ans1",
                "kind": "answer",
                "title": "AI 答题",
                "course": "c1",
                "course_name": "高等数学",
                "platform": "mooc",
                "cancel": threading.Event(),
                "lines": [],
                "findings": [],
            }
            fake_runner = Mock()
            fake_runner.run_paper.side_effect = outcomes
            with unittest.mock.patch("web.server.AnswerRunner", return_value=fake_runner):
                app._answer(platform, selected, True, job)
            codes = [(f["code"], f["name"]) for f in job["findings"]]
            self.assertEqual(codes, [("paper_skipped", "附件作业1"), ("paper_error", "单元测验2")])


    def _run_answer(self, outcomes, papers=None):
        """Run Studia._answer over MOOC papers with a stub runner; return the job's findings."""
        from core.ai_config import AIConfig

        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platform("mooc")
            platform.client = Mock(access_token="tok")
            fake_ai = Mock(session=Mock(), config=AIConfig("https://api.example.com/v1", "gpt-test", "sk-test"))
            app._ai = Mock(return_value=fake_ai)
            course = {"courseId": "c1", "courseName": "高等数学"}
            selected = [(course, {"id": "p%d" % i, "name": "试卷%d" % i, "typeId": 1}, 3)
                        for i in range(1, len(outcomes) + 1)]
            job = {"id": "ans2", "kind": "answer", "title": "AI 答题", "course": "c1", "course_name": "高等数学",
                   "platform": "mooc", "cancel": threading.Event(), "lines": [], "findings": []}
            fake_runner = Mock()
            fake_runner.run_paper.side_effect = outcomes
            with unittest.mock.patch("web.server.AnswerRunner", return_value=fake_runner):
                app._answer(platform, selected, True, job)
            return job["findings"]

    def test_answer_keeps_transient_eligibility_risk_and_ai_failures_out_of_reports(self):
        findings = self._run_answer([
            {"status": "skipped", "message": "已截止", "failure_class": "eligibility"},
            {"status": "skipped", "message": "需要验证", "failure_class": "risk"},
            {"status": "needs_review", "message": "2 题 AI 没答上", "failure_class": "ai"},
            {"status": "error", "message": "智慧树返回 HTTP 503", "failure_class": "transient"},
            {"status": "submission_unknown", "message": "交卷超时", "failure_class": "transient"},
        ])
        self.assertEqual(findings, [])

    def test_answer_reports_protocol_and_unclassified_results(self):
        findings = self._run_answer([
            {"status": "skipped", "message": "附件作业不支持"},  # legacy runner: no class, still a gap
            {"status": "error", "message": "答题卡格式异常", "failure_class": "protocol"},
        ])
        self.assertEqual([(f["code"], f["name"]) for f in findings],
                         [("paper_skipped", "试卷1"), ("paper_error", "试卷2")])
        self.assertTrue(all(f["fields"] for f in findings))

    def test_answer_passes_runner_findings_through_with_their_evidence(self):
        f67 = make_finding("paper_error", detail="第 67 题：暂不支持题型 9", reason_key="qtype:9",
                           evidence={"stage": "parse_question", "question_no": "67", "type_id": 9,
                                     "snapshot": {"questionType": {"id": 9}, "questionChildrens": [{"id": 1}]}})
        f68 = make_finding("paper_error", name="自带名称", kind="考试", detail="第 68 题：暂不支持题型 10",
                           reason_key="qtype:10", evidence={"stage": "parse_question", "type_id": 10})
        findings = self._run_answer([
            {"status": "error", "message": "2 种题型未适配", "failure_class": "adaptation", "findings": [f67, f68]},
        ])
        self.assertEqual([(f["reason_key"], f["name"]) for f in findings],
                         [("qtype:9", "试卷1"), ("qtype:10", "自带名称")])
        self.assertEqual(findings[0]["evidence"]["snapshot"]["questionType"], {"id": 9})
        self.assertEqual(findings[0]["kind"], "测验")
        self.assertEqual(findings[1]["kind"], "考试")
        self.assertTrue(findings[0]["fields"])
        check = build_issue_check(
            {"id": "ans2", "kind": "answer", "platform": "mooc", "course": "c1", "state": "done"}, findings=findings)
        self.assertEqual([it["reason_key"] for it in check["items"]], ["qtype:9", "qtype:10"])

    def test_answer_classifies_errors_raised_by_the_runner(self):
        from mooc.exam_api import ExamError, ExamServiceError, TaskUnavailableError

        findings = self._run_answer([
            TaskUnavailableError("已截止；截止时间 12-01 00:00"),
            TaskUnavailableError("附件作业请在平台完成。", "adaptation"),
            ExamError("试卷结构异常"),
            ExamServiceError("MOOC 返回 HTTP 502"),
        ])
        self.assertEqual([(f["code"], f["name"]) for f in findings],
                         [("paper_skipped", "试卷2"), ("paper_error", "试卷3")])


    def test_job_level_unreadable_answers_are_reported_but_outages_are_not(self):
        from core.auth import PlatformResponseError, PlatformUnavailable

        def failing(exc):
            def target():
                raise exc
            return target

        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            job, _ = self._run_stub_job(app, failing(PlatformUnavailable("智慧树返回 HTTP 503，请稍后重试")))
            self.assertIsNone(job.get("issue_check"))
            job, _ = self._run_stub_job(app, failing(PlatformResponseError("智慧树课程列表返回格式异常，请稍后重试")))
            self.assertEqual([it["code"] for it in job["issue_check"]["items"]], ["job_error"])

    def _check_zyk_zero_case(self, questions, detail_rows, expected_reports, *, receipt=1):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, "http://127.0.0.1:8080", key=os.urandom(32))
            uid = hub.accounts.create_user("syn-member", "synthetic-password-123")
            app = hub.app(uid)
            platform = app.platform("mooc")
            course = {"id": "syn-info", "_site": "zyk", "courseId": "syn-course", "courseName": "合成课程"}
            rows, opened = [], []

            def handler(method, url, kwargs):
                if url.endswith("/teacher/exam/record/list"):
                    return {"code": 200, "rows": list(rows)}
                if url.endswith("/teacher/exam/paper"):
                    opened.append(kwargs["params"]["id"])
                    return dict(zyk_paper(), questions=questions)
                if method == "POST":
                    rows.append({"id": "syn-rec-%d" % len(rows), "status": 2, "score": 0})
                    return {"code": 200, "data": receipt}
                if url.endswith("/teacher/taskExamProblemRecord/examRecordPaperList"):
                    return {"code": 200, "data": detail_rows}
                raise AssertionError("unexpected request: %s %s" % (method, url))

            client = SimpleNamespace(user_id="syn-user", access_token="syn-token",
                                     default_base_url="https://zyk.invalid/prod-api")
            api = ZykExamAPI(client, session=FakeSession(handler))
            ai = Mock()
            ai.config.model = "synthetic-model"
            ai.answer.return_value = {"answer": "A", "confidence": 0.9, "explanation": "说明"}
            items = [(course, {"id": "syn-exam-%d" % i, "name": "合成测验%d" % i}, 3) for i in (1, 2)]
            job = _new_job("answer", "AI 答题", "mooc", "syn-course", "合成课程",
                           papers=[item["name"] for _, item, _ in items])
            app.jobs[job["id"]] = job
            JOBS[job["id"]] = app

            def target():
                runner = AnswerRunner(api, ai, output_dir=str(Path(directory) / "reports"),
                                      auto_submit=True, output=Mock(), clock_factory=FakeClock,
                                      cancel_event=job["cancel"])
                return app._answer_papers(platform, runner, items, ai, job)

            app._run_job(job, target, platform)

            # The batch must stop after the first paper, never opening the second one.
            self.assertEqual(opened, ["syn-exam-1"])
            reports = hub.accounts.issue_reports()
            self.assertEqual(len(reports), expected_reports)
            if expected_reports:
                self.assertEqual(reports[0]["source"], "auto")
                self.assertEqual([f["code"] for f in job["issue_check"]["items"]], ["paper_grade"])
            else:
                self.assertNotIn("issue_check", job)
                if rows:
                    self.assertIn("成绩待核对", job["summary"])

    def test_zyk_zero_paper_points_not_auto_reported(self):
        self._check_zyk_zero_case([dict(zyk_question(), score="0")], [], 0)

    def test_zyk_missing_grade_detail_not_auto_reported(self):
        self._check_zyk_zero_case(zyk_paper()["questions"], [], 0)

    def test_zyk_right_positive_zero_grade_auto_reported(self):
        detail = [dict(zyk_question(), score=5, stuAnswer="0", isRight=1, fraction=0)]
        self._check_zyk_zero_case(zyk_paper()["questions"], detail, 1)

    def test_zyk_conflicting_receipt_and_record_ids_do_not_trigger_a_grade_report(self):
        detail = [dict(zyk_question(), score=5, stuAnswer="0", isRight=1, fraction=0)]
        self._check_zyk_zero_case(zyk_paper()["questions"], detail, 0, receipt={"id": "other-record"})


def _studia_js_functions(*names):
    """Top-level function declarations from the page's modules (web/static/app), each ending at its column-0 brace."""
    app = Path(__file__).resolve().parent.parent / "web" / "static" / "app"
    src = "\n".join(f.read_text(encoding="utf-8") for f in sorted(app.glob("*.js")))
    parts = [re.search(r"^const %s = .*;$" % name, src, re.M).group(0) for name in ("SHARE_LABEL", "FIXTURE_HEADING")]
    for name in names:
        start = src.index("\nfunction %s(" % name) + 1
        parts.append(src[start:src.index("\n}\n", start) + 2])
    return "\n".join(parts)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class IssueMarkdownParityTest(unittest.TestCase):
    """「复制诊断」is built in the browser; it must say what the Python formatter says."""

    def test_grouped_errors_copy_each_failed_question_and_explain_missing_samples(self):
        from tools.save_fixture import extract
        questions = [{"id": n, "content": "题目 %d" % n, "token": "private-key"} for n in range(1, 11)]
        capture = {"name": "力学", "kind": "考试", "parser": "zhs.exam", "questions": questions}
        finding = make_finding("paper_error", name="力学", kind="考试", reason_key="media",
                               evidence={"stage": "parse_question", "question_no": "7、10",
                                         "fixture": {"parser": "zhs.exam", "question": questions[6]}})
        job = {"platform": "zhs", "captures": [capture]}
        check = build_issue_check(job, findings=[finding])
        md = format_issue_markdown(check)
        self.assertEqual([fx["question"]["id"] for fx in extract(md)], [7, 10])
        self.assertNotIn("private-key", md)
        self.assertEqual(self._js_markdown(check), md)
        questions[9] = None
        incomplete = build_issue_check(job, findings=[finding])
        md = format_issue_markdown(incomplete)
        self.assertIn("第 10 题", md)
        self.assertIn("未保留", md)
        self.assertEqual(self._js_markdown(incomplete), md)

    def test_copy_includes_the_latest_admin_replay_separately_from_static_parsing(self):
        code = _studia_js_functions("lastReplay", "replayMarkdown")
        report = {"replay": {"papers": [{"name": "试卷", "ok": 3, "total": 3}]},
                  "timeline": [{"event": "replay_ok", "at": 100, "note": "旧结果"},
                               {"event": "replay_failed", "at": 200, "note": "AI 读取超时", "job_id": "ab123456"},
                               {"event": "replay_passed", "at": 300, "note": "静态检查"}]}
        script = "const shortTime = String;\n" + code + "\nprocess.stdout.write(replayMarkdown(" + json.dumps(report) + "));"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10, check=True)
        for value in ("3/3 题能解析", "管理员回放", "200", "ab123456", "AI 读取超时"):
            self.assertIn(value, out.stdout)
        self.assertNotIn("旧结果", out.stdout)

    def test_copy_includes_previous_submission_separately_from_the_retry(self):
        code = _studia_js_functions("trailRows", "runMarkdown")
        script = "const STATE_WORD = {}, shortTime = String, clock = String;\n" + code
        run = {"at": 102, "trail": [{"text": "本次未交卷"}],
               "previous_submission": {"at": 101, "trail": [{"text": "本次交卷回查 score=0"}]}}
        out = subprocess.run(["node", "-e", script + "\nprocess.stdout.write(runMarkdown(" + json.dumps([run]) + "));"],
                             capture_output=True, text=True, timeout=10, check=True)
        self.assertIn("本次未交卷", out.stdout)
        self.assertIn("上次交卷", out.stdout)
        self.assertIn("本次交卷回查 score=0", out.stdout)

    def test_a_failed_run_fetch_is_explicit_in_the_copy_and_can_be_retried(self):
        code = _studia_js_functions("loadRuns", "trailRows", "runMarkdown")
        script = """
const reportRuns = new Map(), runsKey = r => r.id, STATE_WORD = {}, shortTime = String, clock = String;
const report = { id: "one", runs: [{ id: "job" }] };
let calls = 0;
const api = async () => {
  if (!calls++) throw new Error("private error");
  return { runs: [{ trail: [{ text: "补齐日志" }] }] };
};
""" + code + """
(async () => {
  console.log(runMarkdown(await loadRuns(report)));
  console.log(runMarkdown(await loadRuns(report)));
})();
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10, check=True)
        self.assertIn("运行日志读取失败", out.stdout)
        self.assertNotIn("private error", out.stdout)
        self.assertIn("补齐日志", out.stdout)

    def _js_markdown(self, check):
        code = _studia_js_functions("issueEvidenceLine", "snapshotJson", "formatIssueMarkdown")
        script = ("const fs = require('fs'); const input = JSON.parse(fs.readFileSync(0, 'utf8'));"
                  "const fmt = new Function(input.code + '\\nreturn formatIssueMarkdown;')();"
                  "process.stdout.write(fmt(input.check));")
        out = subprocess.run(["node", "-e", script], input=json.dumps({"code": code, "check": check}),
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_evidence_and_snapshot_render_identically_and_legacy_items_stay_bare(self):
        items = [
            make_finding("paper_error", name="军事理论期末", kind="考试", detail="第 67、68 题：暂不支持题型 9",
                         fields="id=sex-1", reason_key="qtype:9",
                         evidence={"stage": "parse_question", "question_no": "67、68", "type_id": 9,
                                   "type_name": "阅读理解（选择）/完型填空", "title": "<p>阅读材料，回答问题</p>",
                                   "snapshot": {"questionType": {"name": "完型", "id": 9}, "10": 1, "2": True,
                                                "questionChildrens": [{"questionType": {"id": 1}, "name": "小题 \"一\""},
                                                                      {"questionType": {"id": 2}, "name": None}]}}),
            make_finding("paper_unknown", name="单元测验", detail="交卷回查失败",
                         evidence={"stage": "submit", "endpoint": "ai.icve.com.cn/prod-api/exam/submit",
                                   "http_status": 200, "biz_code": 0}),
            make_finding("paper_skipped", name="旧记录", kind="作业", detail="附件作业不支持"),
            {"code": "paper_error", "label": "试卷未能完成", "name": "空证据", "evidence": {}},
        ]
        check = {"platform": "zhs", "platform_name": "智慧树", "course_type": "共享课", "course_name": "军事理论",
                 "course_id": "shared-1", "course_kind": "shared", "job_title": "AI 答题", "job_state": "done",
                 "job_summary": "处理完成 0/1 份试卷", "progress": 100, "items": items,
                 "logs": [{"time": "13:14", "text": "第 67 题解析失败"}, {"text": "无时间"}]}
        py = format_issue_markdown(check)
        self.assertIn('     {"10":1,"2":true,"questionChildrens":{"_list":2,"sample":[', py)
        self.assertIn("   - 证据：阶段=submit, 接口=ai.icve.com.cn/prod-api/exam/submit HTTP 200 biz=0", py)
        self.assertEqual(self._js_markdown(check), py)
        self.assertNotIn("完整题目结构", py)
        legacy = py.split("3. [")[1].split("4. [")[0]
        self.assertNotIn("证据", legacy)
        self.assertNotIn("```", py.split("4. [")[1])


    def test_replayable_fixture_renders_identically(self):
        fx = {"parser": "zhs.shared", "question": {"eid": "d0D6cRJGwAnp95Hel4+MoA==", "name": "<p>阅读材料 \"引号\"</p>",
                                                    "questionType": {"name": "完型", "id": 9}, "10": 1,
                                                    "questionOptions": [{"id": 201, "content": "甲"}, {"id": 202, "content": None}]}}
        item = make_finding("paper_error", name="期末", detail="第 67 题：暂不支持题型 9", reason_key="qtype:9",
                            evidence={"stage": "parse_question", "fixture": fx})
        check = {"platform": "zhs", "course_name": "军事理论", "items": [item], "logs": []}
        py = format_issue_markdown(check)
        self.assertIn('"questionOptions":[{"content":"甲","id":201},{"content":null,"id":202}]', py)
        self.assertEqual(self._js_markdown(check), py)

if __name__ == "__main__":
    unittest.main()
