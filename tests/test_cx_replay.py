"""学习通 M3 回放: kept cx.work papers and cx.unit cards run again on a stand-in platform.

The answer replay drives the real AnswerRunner through a fake CxExamAPI-shaped client; the study replay drives
the real CxHandler through a fake CxApi-shaped client. Neither may touch the network, a video never waits out
its real duration, and the outcome is only a replay_ok / replay_failed line on the report. Offline checks
(hosting.report_checks) judge a kept card by whether cx/rules.py knows its type now.
"""
import os
import secrets
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from core.ai_config import AIConfig
from core.issue_check import build_issue_check, make_finding
from core.observability.runs import build_run
from web.hosting import HostedAccess, Hub
from web.replay import replay_item, replay_unit
from web.server import JOBS


def question(qid="q1", type_id=0, title="哪项是水果？"):
    """A raw cx.work question, the shape cx/questions.decode_work_page keeps as a fixture."""
    options = [{"label": label, "value": label, "text": text}
               for label, text in (("A", "苹果"), ("B", "桌子"), ("C", "汽车"), ("D", "石头"))]
    return {"id": qid, "cxQuestionId": qid, "typeId": type_id, "title": title,
            "raw_html": "", "options": options if type_id in (0, 1, 7) else [], "error": ""}


GOOD = question()
GOOD_TOO = question("q2", 1, "哪些项是家具？")
UNKNOWN = question("q3", 7, "读不懂的题型")

VIDEO = {"type": "video", "jobid": "video-1", "objectId": "obj-1", "duration": 3600, "playTime": 0,
         "property": {"name": "第一章视频", "jobid": "video-1"}}
DOCUMENT = {"type": "document", "jobid": "doc-1", "jtoken": "jt-1",
            "property": {"name": "第一章课件", "jobid": "doc-1"}}
UNKNOWN_CARD = {"type": "vr", "jobid": "vr-1", "property": {"name": "虚拟仿真", "jobid": "vr-1"}}
LIVE_CARD = {"type": "live", "jobid": "live-1", "property": {"name": "直播", "jobid": "live-1"}}


def fake_ai():
    ai = Mock(config=AIConfig("https://api.example.com/v1", "replay-model", "sk-test", api_format="chat_completions"))

    def reply(q, images=None, guess=False):
        answer = True if q.get("type_id") == 3 else (["A"] if "多选" in str(q.get("type")) else "A")
        return {"answer": answer, "explanation": "回放"}

    ai.answer.side_effect = reply
    ai.guess.side_effect = reply
    return ai


def paper(questions, name="第一章测验"):
    # failed_then: the filing run couldn't read one of them (web/hosting.py sets it from its own replay).
    return {"name": name, "kind": "章节测验", "status": "error", "parser": "cx.work", "failed_then": 1,
            "questions": list(questions)}


def unit_finding(card, code="unknown_type"):
    return make_finding(code, name=card["property"]["name"], kind=card["type"], detail="读不懂",
                        evidence={"stage": "study_unit", "unit": {"parser": "cx.unit", "data": card}})


class CxReplayTest(unittest.TestCase):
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
        self.ctx = {"app": self.app, "user": self.hub.accounts.user(self.admin), "session": {"csrf": "c"}, "token": "t"}
        self.addCleanup(self.app.stop_job)

    def file(self, findings, captures=(), kind="answer", course="101:202"):
        data = {"id": secrets.token_hex(4), "kind": kind, "title": "AI 答题" if kind == "answer" else "自动学习",
                "platform": "cx", "course": course, "course_name": "大学物理", "state": "done", "summary": "",
                "started": 100.0, "ended": 160.0, "lines": [], "captures": list(captures), "findings": list(findings)}
        self.assertTrue(self.hub.record_run(self.alice, build_issue_check(data, findings=findings), build_run(data)))
        return self.hub.accounts.issue_reports()[0]["id"]

    def file_paper(self, questions, course="101:202"):
        return self.file([make_finding("paper_error", name="第一章测验", kind="章节测验", detail="暂不支持题型 7",
                                       evidence={"stage": "parse_question"})], [paper(questions)], course=course)

    def file_units(self, cards, code="unknown_type", course="101:202"):
        return self.file([unit_finding(card, code) for card in cards], kind="study", course=course)

    def replay(self, report_id, kind):
        started = self.access.private(self.req, "POST", "/api/admin/reports/%s/replay" % report_id, {},
                                      {"kind": kind}, self.ctx)
        deadline = time.time() + 30
        while started["id"] in JOBS or started["id"] in self.app.jobs:
            if time.time() > deadline:
                self.fail("回放没有结束")
            time.sleep(0.05)
        return next(job for job in self.app.history if job["id"] == started["id"])

    def lines(self, report_id):
        return [e for e in self.hub.accounts.issue_report(report_id)["timeline"] if e.get("event", "").startswith("replay_")]

    def test_replay_unit_judges_a_card_by_its_type(self):
        self.assertTrue(replay_unit({"parser": "cx.unit", "data": VIDEO})[0])
        self.assertTrue(replay_unit({"parser": "cx.unit", "data": DOCUMENT})[0])
        self.assertFalse(replay_unit({"parser": "cx.unit", "data": UNKNOWN_CARD})[0])
        # A live card is read fine but deliberately skipped: not something a replay can call fixed.
        self.assertFalse(replay_unit({"parser": "cx.unit", "data": LIVE_CARD})[0])
        self.assertFalse(replay_unit({"parser": "cx.unit", "data": None})[0])

    def test_a_kept_cx_paper_is_answered_and_handed_in_by_the_real_runner(self):
        report_id = self.file_paper([GOOD, GOOD_TOO])
        report = self.access.private(self.req, "GET", "/api/admin/reports", {}, {}, self.ctx)["reports"][0]
        self.assertEqual(report["replayable"], {"answer": 1, "study": 0})
        with patch("requests.Session.request") as request:
            job = self.replay(report_id, "answer")
            request.assert_not_called()
        self.assertEqual((job["state"], job["summary"], job["title"], job["course_name"]),
                         ("done", "1/1 份试卷答完", "回放 · AI 答题", "大学物理"))
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["submitted"])
        self.assertEqual(self.ai.answer.call_count, 2)
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"], line["by"]), ("replay_ok", "1/1 份试卷答完", "admin"))
        self.assertEqual(self.hub.accounts.issue_report(report_id)["report_count"], 1)
        self.assertEqual(len(self.hub.accounts.timeline_runs(0)), 1)  # only alice's filed run

    def test_a_cx_question_the_code_cannot_read_fails_the_replay(self):
        report_id = self.file_paper([GOOD, UNKNOWN])
        with patch("requests.Session.request") as request:
            job = self.replay(report_id, "answer")
            request.assert_not_called()
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]], ["needs_review"])
        self.assertEqual(job["state"], "error")
        (line,) = self.lines(report_id)
        self.assertEqual(line["event"], "replay_failed")
        self.assertIn("暂不支持题型", line["note"])

    def test_old_encrypted_sample_and_service_failure_both_appear_in_the_replay_note(self):
        from ai.client import AIServiceError
        encrypted = dict(GOOD, error="字体加密，暂无法读题", cxFont={"unreadable": "巈"})
        papers = [paper([GOOD], "第一卷"), paper([encrypted, GOOD_TOO], "第二卷"),
                  paper([GOOD_TOO], "第三卷"), paper([GOOD], "第四卷"), paper([GOOD], "第五卷")]
        report_id = self.file([make_finding("paper_error", name="第二卷", detail="字体加密，暂无法读题")], papers)
        self.ai.answer.side_effect = [{"answer": "A", "explanation": ""}, AIServiceError("单题重试 2 次后仍失败：AI 读取超时")]
        job = self.replay(report_id, "answer")
        self.assertEqual([r["status"] for r in job["progress"]["overall"]["results"]],
                         ["submitted", "skipped", "ai_error"])
        self.assertEqual(self.ai.answer.call_count, 2)
        self.assertEqual(job["state"], "error")
        line = self.lines(report_id)[-1]
        self.assertEqual(line["event"], "replay_failed")
        self.assertEqual(line["note"], job["summary"])
        for text in ("1/5 份试卷答完", "第二卷", "第 1 题", "缺少字形", "第三卷", "AI 读取超时", "未开始 2 份"):
            self.assertIn(text, line["note"])

    def test_kept_cx_units_are_studied_without_network_or_real_waits(self):
        report_id = self.file_units([VIDEO, DOCUMENT])
        with patch("requests.Session.request") as request:
            started = time.monotonic()
            job = self.replay(report_id, "study")
            request.assert_not_called()
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((job["state"], job["summary"]), ("done", "2/2 个资源处理完"))
        chapters = self.app.courses.units("cx", job["course"])["chapters"]
        self.assertEqual([(u["name"], u["state"]) for u in chapters[0]["units"]],
                         [("第一章视频", "done"), ("第一章课件", "done")])
        (line,) = self.lines(report_id)
        self.assertEqual((line["event"], line["note"]), ("replay_ok", "2/2 个资源处理完"))

    def test_an_unknown_cx_card_fails_the_study_replay(self):
        report_id = self.file_units([VIDEO, UNKNOWN_CARD])
        with patch("requests.Session.request") as request:
            job = self.replay(report_id, "study")
            request.assert_not_called()
        self.assertEqual(job["state"], "error")
        (line,) = self.lines(report_id)
        self.assertEqual(line["event"], "replay_failed")
        self.assertTrue(line["note"].startswith("「虚拟仿真」"), line["note"])

    def test_a_replay_course_without_a_sandbox_never_reads_the_real_platform(self):
        with patch.object(self.app, "client", wraps=self.app.client) as client:
            self.assertEqual(self.app.courses.units("cx", "replay-missing"), {"chapters": []})
            client.assert_not_called()

    def test_hosted_checks_judge_cx_items_offline(self):
        unknown = self.file_units([UNKNOWN_CARD], course="c-unknown")
        known = self.file_units([VIDEO, DOCUMENT], course="c-known")
        unreadable = self.file_paper([GOOD, UNKNOWN], course="c-paper")

        def check(report_id):
            # issue_reports() carries the runs; issue_report() alone doesn't, and report_replay needs them.
            report = next(r for r in self.hub.accounts.issue_reports() if r["id"] == report_id)
            report["replay"] = self.hub.report_replay(report)
            self.hub.report_checks(report)
            return [item["check"] for item in report["payload"]["items"]]

        self.assertEqual(check(unknown), [{"how": "replay", "state": "fail"}])
        self.assertEqual(check(known), [{"how": "replay", "state": "pass"}] * 2)
        self.assertEqual(check(unreadable), [{"how": "replay", "state": "fail"}])
        # A deploy teaches the parser the new question type; the same kept paper now reads.
        with patch.dict("cx.questions.TYPE_IDS", {7: 1}), patch.dict("cx.questions.TYPE_NAMES", {7: "单选"}):
            self.hub.replays.clear()  # a restart clears the replay cache
            self.assertEqual(check(unreadable), [{"how": "replay", "state": "pass"}])

    def test_an_unverified_write_is_left_for_a_real_rerun(self):
        # The card was readable; the platform just never confirmed it. A replay cannot prove that fixed.
        report_id = self.file_units([VIDEO], code="unverified_unit")
        item = self.hub.accounts.issue_report(report_id)["payload"]["items"][0]
        self.assertIsNone(replay_item(item))
        report = self.hub.accounts.issue_report(report_id)
        report["replay"] = self.hub.report_replay(report)
        self.hub.report_checks(report)
        self.assertEqual(report["payload"]["items"][0]["check"], {"how": "rerun", "state": "wait"})


if __name__ == "__main__":
    unittest.main()
