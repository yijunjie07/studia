"""定时暂停: a learning job set to pause itself at a time of day, once."""
import json
import tempfile
import time
import unittest
from unittest.mock import Mock

from core.settings import SettingsStore
from web.server import TIMER_MAX, HttpError, Studia, drain


class TimedPauseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SettingsStore(directory.name)
        self.path = self.store.directory / "jobs.json"

    def app(self):
        app = Studia(self.store, oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        platform.rows = [{"courseName": "网络课", "zhs": {"kind": "ai", "courseId": "c1"}}]
        platform.client = Mock()
        # A study job that plays until it is told to stop.
        platform.spec = dict(platform.spec, handler=lambda **kw: kw["cancel_event"].wait(5))
        self.addCleanup(lambda: (app.stop_job(), drain(5)))
        return app

    def study(self, app):
        job_id = app.start_job({"platform": "zhs", "type": "study", "course": "ai-c1"})["id"]
        return app.jobs[job_id]

    def until(self, check):
        self.assertTrue(any(check() or time.sleep(0.05) for _ in range(100)))

    def test_a_running_job_pauses_itself_when_the_time_comes(self):
        app = self.app()
        job = self.study(app)
        app.act_job("timer", job["id"], {"at": time.time() + 0.3})
        self.assertEqual(app._running()[0]["pause_at"], job["pause_at"])
        self.assertTrue(job["lines"][0]["text"].startswith("定时 "))
        self.until(lambda: job["state"] == "paused")
        self.assertNotIn("pause_at", job)
        self.assertTrue(job["lines"][0]["text"].startswith("定时暂停（"))
        self.assertFalse(app.timers)
        app.continue_job(job["id"])  # carries on as after any pause, with no countdown left
        self.until(lambda: job["state"] == "running")
        self.assertNotIn("pause_at", job)

    def test_called_off_or_paused_by_hand_it_does_not_go_off(self):
        app = self.app()
        job = self.study(app)
        app.time_job(job["id"], time.time() + 0.3)
        app.time_job(job["id"], None)
        self.assertEqual(job["lines"][0]["text"], "取消了定时暂停")
        time.sleep(0.5)
        self.assertEqual(job["state"], "running")

        app.time_job(job["id"], time.time() + 0.3, who="管理员")
        self.assertTrue(job["lines"][0]["text"].startswith("管理员定时 "))
        app.pause_job(job["id"])
        self.until(lambda: job["state"] == "paused")
        self.assertNotIn("pause_at", job)
        app.continue_job(job["id"])
        time.sleep(0.5)
        self.assertEqual(job["state"], "running")

    def test_a_queued_job_can_be_timed_too(self):
        app = self.app()
        app.job_limit, app.zhs_parallel = (lambda: 1), (lambda: True)
        app.platforms["zhs"].rows = [{"courseName": c, "zhs": {"kind": "ai", "courseId": c}} for c in "ab"]
        first = app.start_job({"platform": "zhs", "type": "study", "course": "ai-a"})["id"]
        second = app.jobs[app.start_job({"platform": "zhs", "type": "study", "course": "ai-b"})["id"]]
        self.assertEqual(second["state"], "queued")
        app.time_job(second["id"], time.time() + 0.2)
        self.until(lambda: second["state"] == "paused")
        self.assertEqual(app.jobs[first]["state"], "running")

    def test_only_learning_jobs_within_a_day(self):
        app = self.app()
        job = self.study(app)
        for at in (time.time() - 1, time.time() + TIMER_MAX + 60, "23:00", True, float("nan")):
            with self.assertRaises(HttpError):
                app.time_job(job["id"], at)
        self.assertNotIn("pause_at", job)
        self.assertEqual(app.time_job(job["id"], None), {})  # nothing to call off
        app.pause_job(job["id"])
        self.until(lambda: job["state"] == "paused")
        with self.assertRaises(HttpError):
            app.time_job(job["id"], time.time() + 60)

        answer = {"id": "a1", "kind": "answer", "state": "running"}
        app.jobs["a1"] = answer
        try:
            with self.assertRaises(HttpError):
                app.time_job("a1", time.time() + 60)
        finally:
            app.jobs.pop("a1")

    def test_a_job_that_ends_first_leaves_no_countdown(self):
        app = self.app()
        job = self.study(app)
        app.time_job(job["id"], time.time() + 60)
        app.stop_job(job["id"])
        drain(5)
        self.assertFalse(app.timers)
        self.assertEqual(app.history[0]["state"], "stopped")

    def test_the_time_outlasts_a_restart(self):
        app = self.app()
        job = self.study(app)
        at = time.time() + 3600
        app.time_job(job["id"], at)
        app.shutdown()
        drain(5)
        self.assertEqual(json.loads(self.path.read_text())["active"][0]["pause_at"], at)

        again = self.app()
        again.resume()
        (job,) = again.jobs.values()
        self.assertEqual((job["state"], job["pause_at"]), ("running", at))
        self.assertIn(job["id"], again.timers)

    def test_a_time_that_passed_while_the_service_was_down_comes_back_paused(self):
        # Down for two hours: a plain learning job would be left alone, but this one was due to pause meanwhile.
        study = {"platform": "zhs", "type": "study", "course": "ai-c1", "course_name": "网络课", "pause_at": time.time() - 600}
        self.path.write_text(json.dumps({"stopped_at": time.time() - 2 * 3600, "active": [study], "history": []}))
        app = self.app()
        app.resume()
        (job,) = app.jobs.values()
        self.assertEqual(job["state"], "paused")
        self.assertNotIn("pause_at", job)


if __name__ == "__main__":
    unittest.main()
