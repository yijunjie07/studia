import tempfile
import threading
import unittest
import json
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock, patch

from core.settings import SettingsStore
from core.auth import PlatformUnavailable
from cx.api import CxCaptchaRequired
from web.server import Studia, drain


class Client:
    def __init__(self, cards):
        self.access_token = "cookies"
        self.cards = cards
        self.writes = []

    def my_course_list(self):
        return [{"courseId": "101", "clazzId": "202", "cpi": "303",
                 "courseName": "端到端课", "teacher": "老师"}]

    def chapters(self, course):
        return [{"name": "第一章", "chapters": [
            {"id": "8001", "name": "节", "jobCount": len(self.cards), "available": True}]}]

    def cards_for(self, course, chapter):
        return ({"knowledgeid": "8001", "courseid": "101", "clazzId": "202", "jtoken": "j"}, self.cards)

    def video_status(self, object_id, fid=None, dtype="Video"):
        return {"status": "success", "duration": 1, "dtoken": "d"}

    def video_progress(self, *args):
        self.writes.append(args)
        return {"isPassed": True}

    def complete_document(self, *args):
        self.writes.append(args)
        return {"status": True}

    def unit_passed(self, course, job):
        return True

    def close(self):
        pass


class CxStudyEndToEndTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(drain, 5)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        self.app.courses.forget = Mock()
        self.app.publish = Mock(wraps=self.app.publish)
        self.app.preferences.autostart = True

    def start(self, cards):
        client = Client(cards)
        self.app.platforms["cx"].client = client
        self.app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        for _ in range(500):
            if self.app.history:
                return self.app.history[0], client
            time.sleep(0.02)
        self.fail("学习任务未结束")

    def test_unknown_card_reaches_real_issue_check(self):
        job, _ = self.start([{"type": "experiment", "jobid": "x1",
                              "property": {"name": "实验室任务"}, "job": True}])
        self.assertEqual(job["state"], "partial")
        self.assertIn("1 项需人工处理", job["summary"])
        self.assertIn("实验室任务", job["summary"])
        self.assertEqual(job["issue_check"]["job_state"], "partial")
        codes = [item["code"] for item in job["issue_check"]["items"]]
        self.assertIn("unknown_type", codes)
        self.assertEqual(job["issue_check"]["items"][0]["evidence"]["unit"]["parser"], "cx.unit")

    def test_skipped_task_is_visible_even_with_reports_off(self):
        self.app.preferences.save_issue_report({"enabled": False})
        job, client = self.start([
            {"type": "document", "jobid": "d1", "job": True, "name": "文档"},
            {"type": "live", "jobid": "l1", "job": True, "name": "直播"},
            {"type": "experiment", "jobid": "x1", "job": True, "name": "实验", "isPassed": "false"},
            {"type": "workid", "jobid": "w1", "job": True, "name": "测验"},
            {"type": "vote", "jobid": "v1", "job": False, "name": "仅展示"},
        ])
        self.assertEqual(job["state"], "partial")
        self.assertIn("2 项需人工处理", job["summary"])
        self.assertIn("直播", job["summary"])
        self.assertEqual(len(client.writes), 1)
        self.assertNotIn("issue_check", job)
        with self.app.lock:  # the job is remembered and saved under the same lock
            self.assertEqual(self.app._saved()["history"][0]["state"], "partial")

    def test_explicitly_passed_unsupported_tasks_need_no_action(self):
        job, client = self.start([
            {"type": "live", "jobid": "l1", "job": True, "isPassed": True},
            {"type": "experiment", "jobid": "x1", "job": True, "isPassed": True},
        ])
        self.assertEqual((job["state"], job["summary"]), ("done", "学习完成"))
        self.assertEqual(client.writes, [])
        self.assertNotIn("issue_check", job)

    def test_document_write_is_learned_through_real_runner(self):
        job, client = self.start([{"type": "document", "jobid": "d1", "job": True,
                                   "property": {"name": "文档"}, "isPassed": False}])
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(client.writes), 1)

    def test_locked_course_shows_waiting_in_history_and_no_estimated_percentage(self):
        chapters = [{"name": "目录", "chapters": [{"id": "2", "name": "第二章", "locked": True,
                                                      "available": False, "lock_reason": "前置任务未完成"}]}]
        with patch.object(Client, "chapters", return_value=chapters):
            job, client = self.start([])
            units = self.app.courses.units("cx", "101:202")
        self.assertEqual(job["state"], "waiting")
        self.assertIn("未解锁", job["summary"])
        self.assertIsNone(units["progress"])
        self.assertEqual(units["chapters"][0]["units"][0]["note"], "前置任务未完成")
        self.assertEqual(client.writes, [])

    def test_already_done_unit_is_reported_done_without_a_write(self):
        job, client = self.start([{"type": "document", "jobid": "d1", "job": True,
                                   "property": {"name": "已学文档"}, "isPassed": True}])
        self.assertEqual(job["state"], "done")
        self.assertEqual(client.writes, [])
        self.assertTrue(any(call.args and call.args[0].get("type") == "progress"
                            and call.args[0].get("status") == "done"
                            and call.args[0].get("name") == "已学文档"
                            for call in self.app.publish.call_args_list))

    def test_unverified_write_continues_next_unit_but_job_is_not_success(self):
        cards = [
            {"type": "document", "jobid": "d1", "job": True, "property": {"name": "结果不明"}},
            {"type": "document", "jobid": "d2", "job": True, "property": {"name": "继续学习"}},
        ]
        client = Client(cards)
        client.complete_document = Mock(side_effect=[PlatformUnavailable("响应超时"), {"status": True}])
        # The one recheck does not confirm the first write either, so it stays unverified.
        client.unit_passed = Mock(return_value=False)
        self.app.platforms["cx"].client = client
        self.app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        for _ in range(500):
            if self.app.history:
                job = self.app.history[0]
                break
            time.sleep(0.02)
        self.assertEqual(job["state"], "error")
        self.assertNotEqual(job["summary"], "学习完成")
        self.assertEqual(client.complete_document.call_count, 2)
        self.assertIn("unverified_unit", [item["code"] for item in job["issue_check"]["items"]])

    def test_verification_stops_task_and_does_not_resend(self):
        client = Client([{"type": "experiment", "jobid": "x1", "job": True},
                         {"type": "video", "jobid": "v1", "objectId": "o", "job": True,
                          "duration": 1, "property": {"name": "视频"}}])
        client.video_progress = Mock(side_effect=CxCaptchaRequired("请完成验证码"))
        self.app.platforms["cx"].client = client
        self.app.start_job({"platform": "cx", "type": "study", "course": "101:202"})
        for _ in range(500):
            if self.app.history:
                job = self.app.history[0]
                break
            time.sleep(0.02)
        self.assertEqual(job["state"], "waiting")
        self.assertEqual(client.video_progress.call_count, 1)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxCourseFrontendTest(unittest.TestCase):
    def test_real_course_module_uses_task_point_copy(self):
        stubs = {
            "base.js": 'export const $=()=>null, ICON={play:"",repeat:""}, esc=String, inkOf=()=>"", store={get:()=>0,set:()=>{}};',
            "api.js": 'export const ago=String, api=async()=>({}), blocker=()=>"", key=(...x)=>x.join(":"), runOf=()=>[], selectedOf=()=>new Set(), session={}, state={history:[],papers:{},paperErrors:{},jobs:[],earned:{}}, toast=()=>{};',
            "sidebar.js": 'export const hoursLeft=String, qaClock=()=>"", qaLeft=()=>0, qaSoon=()=>false, rescanLink=()=>"";',
            "motion.js": 'export const LABEL={}, page={style:{setProperty(){}},querySelectorAll:()=>[]}, setPage=()=>{}, setQuiet=()=>{};',
            "units.js": 'export const forgetUnits=()=>{}, refreshingUnits=()=>false, hasUnfinishedVideos=()=>false, unitsSyncState=()=>({}), gridHtml=()=>"", loadUnits=()=>{}, unitsOf=()=>[];',
            "player.js": 'export const PAPER_TONE={}, answerRows=()=>[], cellsHtml=()=>"", isAnswer=()=>false, paperWord=String, questionStates=()=>[];',
            "jobs.js": 'export const examCode=async()=>true, repaint=()=>{}, startJob=async()=>true;',
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            for name, text in stubs.items():
                (root / name).write_text(text, encoding="utf-8")
            shutil.copyfile(Path(__file__).parent.parent / "web/static/app/course.js", root / "course.js")
            (root / "test.mjs").write_text(
                'import { studyActions } from "./course.js";\n'
                'process.stdout.write(JSON.stringify(studyActions({id:"cx",features:{study:true}}, {features:{}})));',
                encoding="utf-8")
            result = subprocess.run(["node", str(root / "test.mjs")], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        actions = json.loads(result.stdout)
        self.assertEqual(actions[0][0], "study")
        self.assertEqual(actions[0][3], "学完任务点")


if __name__ == "__main__":
    unittest.main()
