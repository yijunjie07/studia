"""MOOC papers out of attempts, their order, and a running job's grid surviving a page reload."""
import tempfile
import unittest
from unittest.mock import Mock

from mooc.exam_api import ExamAPI, paper_number
from core.settings import SettingsStore
from core.task_capabilities import task_availability
from web.server import Studia, _track


class PapersTest(unittest.TestCase):
    def test_no_attempt_left_closes_every_kind_of_paper(self):
        for category in (1, 2, 3):
            availability = task_availability({"answerCount": -1, "status": 2}, category)
            self.assertFalse(availability.available)
            self.assertEqual(availability.label, "次数用完")
        self.assertTrue(task_availability({"answerCount": 1, "status": 0}, 1).available)

    def test_papers_follow_the_number_in_their_name(self):
        names = ["专题五 测验", "专题二 测验", "期末汇总", "专题四 测验", "专题十 测验", "专题一 测验"]
        api = ExamAPI.__new__(ExamAPI)
        api.request = Mock(return_value={"code": 200, "data": [{"id": n, "name": n} for n in names]})
        listed = [x["name"] for x in api.catalog({"id": "i", "courseId": "c"}, 1)]
        self.assertEqual(listed, ["专题一 测验", "专题二 测验", "专题四 测验", "专题五 测验", "专题十 测验", "期末汇总"])
        self.assertEqual(paper_number({"name": "第二十三次"}), 23)


class GridTest(unittest.TestCase):
    def test_finished_units_reach_the_grid_and_leave_the_bar(self):
        app = Studia(SettingsStore(tempfile.mkdtemp()), oauth=Mock(return_value=None))
        grid = [{"name": "第一章", "units": [{"id": "u1", "state": "queued"}, {"id": "u2", "state": "queued"}]}]
        job = {"id": "j", "platform": "mooc", "course": "c", "lines": []}
        app.jobs["j"] = job
        for status in ("running", "done"):
            app.publish({"type": "progress", "kind": "unit", "job": "j", "key": "u1", "name": "视频", "status": status})
        self.assertEqual([u["state"] for u in app.courses.with_marks("mooc", "c", grid)[0]["units"]], ["done", "queued"])
        self.assertEqual(grid[0]["units"][0]["state"], "queued")  # the platform's read stays as it was read
        self.assertIs(app.courses.with_marks("mooc", "other", grid), grid)
        self.assertNotIn("unit", job["progress"])  # the bar now shows what comes next, not the last unit

    def test_a_grid_read_again_mid_run_keeps_what_the_job_finished(self):
        # 2026-12-11: after a night of 学习通 study the page showed 4/94 while the bar said 88/94. The marks lived in
        # the cached grid only; once it was read again (10-minute expiry, another task's end), they were gone.
        app = Studia(SettingsStore(tempfile.mkdtemp()), oauth=Mock(return_value=None))
        platform = app.platforms["cx"]
        platform.client = Mock()
        reads = []

        def read(client, row):  # what the platform (or 学习通's kept chapter cards) says: older than the job's work
            reads.append(row)
            return [{"name": "第一章", "units": [{"id": "u1", "state": "queued"}, {"id": "u2", "state": "done"},
                                               {"id": "u3", "state": "queued"}]}]
        platform.spec = dict(platform.spec, units=read)
        app.courses.find_row = Mock(return_value={"id": "c"})
        states = lambda **kw: [u["state"] for u in app.courses.units("cx", "c", **kw)["chapters"][0]["units"]]
        self.assertEqual(states(), ["queued", "done", "queued"])
        app.jobs["j"] = {"id": "j", "platform": "cx", "course": "c", "lines": []}
        app.publish({"type": "progress", "kind": "unit", "job": "j", "key": "u1", "name": "视频", "status": "done"})
        app.publish({"type": "progress", "kind": "unit", "job": "j", "key": "u2", "name": "文档", "status": "failed"})
        self.assertEqual(states(), ["done", "done", "queued"])  # the cached read; the platform's done stays done
        self.assertEqual(states(fresh=True), ["done", "done", "queued"])  # read again
        self.assertEqual(len(reads), 2)
        del app.jobs["j"]  # once the task is over the platform's word is the grid again (its end reads afresh)
        self.assertEqual(states(), ["queued", "done", "queued"])

    def test_a_running_unit_stays_on_the_bar(self):
        progress = {}
        _track(progress, {"kind": "unit", "key": "u1", "name": "视频", "status": "running"})
        _track(progress, {"kind": "unit", "key": "u0", "name": "旧", "status": "done"})
        self.assertEqual(progress["unit"]["key"], "u1")

    def test_answer_sheet_keeps_the_papers_and_how_each_ended(self):
        progress = {}
        _track(progress, {"kind": "begin", "name": "AI 答题", "total": 2, "unit": "份试卷",
                          "papers": [{"id": "1", "name": "第一章"}, {"id": "2", "name": "第二章"}]})
        _track(progress, {"kind": "questions", "name": "第 3 题 · AI 生成", "completed": 9, "total": 10, "unit": "题"})
        _track(progress, {"kind": "result", "name": "第一章", "status": "submitted"})
        overall = progress["overall"]
        self.assertEqual([p["id"] for p in overall["papers"]], ["1", "2"])
        self.assertEqual(overall["results"], [{"name": "第一章", "status": "submitted", "done": 9, "total": 10}])
        self.assertNotIn("sub", progress)


if __name__ == "__main__":
    unittest.main()
