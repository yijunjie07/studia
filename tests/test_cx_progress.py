"""学习通's course list has no progress (seen 2026-12-11 on a real account): Studia works it out from task points."""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from core.auth import PlatformUnavailable
from core.settings import SettingsStore
from web.platforms import CACHE_TTL
from web.server import Studia


class Client:
    access_token = "cookies"
    session = None

    def my_course_list(self):
        # The real row: name, teacher, ids; no progress anywhere on the page.
        return [{"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "大学中庸精读",
                 "teacher": "刘老师", "studySpeed": None}]

    def chapters(self, course):
        return [{"name": "第一章", "chapters": [{"id": "8001", "name": "节", "jobCount": 4, "available": True}]}]

    def cards_for(self, course, chapter):
        pending = {"type": "video", "job": True, "objectId": "o", "property": {"name": "v.mp4"}}
        done = {"type": "document", "property": {"name": "d.pdf"}}  # the platform drops "job" once done
        return ({"knowledgeid": "8001"}, [dict(pending, jobid="1"), dict(pending, jobid="2"),
                                          dict(pending, jobid="3"), dict(done, jobid="4")])

    def close(self):
        pass


class CourseProgressTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        self.app.platforms["cx"].client = Client()

    def test_progress_comes_from_finished_task_points_and_sticks_to_the_list(self):
        (course,) = self.app.courses.list("cx")["courses"]
        self.assertIsNone(course["progress"])  # unknown is not 0%
        self.assertEqual(course["type"], "刘老师")  # not 「学习通 / 学习通」
        units = self.app.courses.units("cx", course["id"])
        self.assertEqual(units["progress"], 25)  # 1 of 4 task points
        (again,) = self.app.courses.list("cx")["courses"]
        self.assertEqual(again["progress"], 25)

    def test_refresh_reads_new_cards_and_both_views_share_the_new_catalog(self):
        client = self.app.platforms["cx"].client
        courses = self.app.courses
        cid = "101:202"
        self.assertEqual(courses.units("cx", cid)["progress"], 25)
        self.assertEqual(courses.tasks("cx", cid)["tasks"], [])
        quiz = {"type": "workid", "jobid": "work-11", "job": True, "title": "新测验"}
        done = {"type": "document", "jobid": "4", "name": "文档"}
        client.cards_for = Mock(return_value=({}, [done, quiz]))
        self.assertEqual(courses.units("cx", cid, fresh=True)["progress"], 100)
        self.assertEqual(courses.tasks("cx", cid)["tasks"][0]["name"], "新测验")
        self.assertEqual(client.cards_for.call_count, 1)
        client.cards_for.return_value = ({}, [dict(done, job=True)])
        self.assertEqual(courses.tasks("cx", cid, fresh=True)["tasks"], [])
        self.assertEqual(courses.units("cx", cid)["progress"], 0)
        self.assertEqual(client.cards_for.call_count, 2)

    def test_expired_catalog_progress_is_not_extended_by_a_grid_cache_hit(self):
        platform = self.app.platforms["cx"]
        courses = self.app.courses
        cid = "101:202"
        courses.units("cx", cid)
        key = ("units", cid)
        timestamp, chapters = platform.cache[key]
        platform.cache[key] = (timestamp - CACHE_TTL + 30, chapters)
        self.assertEqual(courses.units("cx", cid)["progress"], 25)
        self.assertEqual(platform.cache[("progress", cid)][0], platform.cache[key][0])
        platform.cache[("progress", cid)] = (timestamp - CACHE_TTL, 25)
        self.assertIsNone(courses.list("cx")["courses"][0]["progress"])

    def test_forget_and_failed_refresh_remove_only_the_old_progress(self):
        platform = self.app.platforms["cx"]
        courses = self.app.courses
        cid = "101:202"
        courses.units("cx", cid)
        courses.forget(platform, cid)
        self.assertIsNone(courses.list("cx")["courses"][0]["progress"])
        self.assertEqual(courses.units("cx", cid)["progress"], 25)
        platform.client.cards_for = Mock(side_effect=PlatformUnavailable("暂时不可用"))
        with self.assertRaises(PlatformUnavailable):
            courses.tasks("cx", cid, fresh=True)
        self.assertIsNone(courses.list("cx")["courses"][0]["progress"])

    def test_failed_refresh_can_retry_and_does_not_evict_another_class(self):
        platform = self.app.platforms["cx"]
        client = platform.client
        platform.rows = client.my_course_list()
        platform.rows.append(dict(platform.rows[0], clazzId="404"))
        courses = self.app.courses
        courses.units("cx", "101:202")
        courses.units("cx", "101:404")
        client.cards_for = Mock(side_effect=[PlatformUnavailable("暂时不可用"), ({}, [])])
        with self.assertRaises(PlatformUnavailable):
            courses.units("cx", "101:202", fresh=True)
        self.assertIsNone(courses.units("cx", "101:202")["progress"])
        courses.forget(platform, "101:202")
        platform.cache.pop(("units", "101:404"))
        self.assertEqual(courses.units("cx", "101:404")["progress"], 25)
        self.assertEqual(client.cards_for.call_count, 2)

    def test_slow_read_cannot_overwrite_a_newer_refresh_or_list_progress(self):
        platform = self.app.platforms["cx"]
        courses = self.app.courses
        client = platform.client
        started, release = threading.Event(), threading.Event()
        old_read = client.cards_for

        def slow_read(course, chapter):
            started.set()
            self.assertTrue(release.wait(5))
            return old_read(course, chapter)

        client.cards_for = slow_read
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(courses.units, "cx", "101:202")
            try:
                self.assertTrue(started.wait(5))
                client.cards_for = Mock(return_value=({}, [{"type": "document", "jobid": "4"}]))
                self.assertEqual(courses.units("cx", "101:202", fresh=True)["progress"], 100)
            finally:
                release.set()
            first.result()
        self.assertEqual(platform.rows[0]["studySpeed"], 100)
        self.assertEqual(courses.list("cx")["courses"][0]["progress"], 100)
        self.assertEqual(courses.units("cx", "101:202")["progress"], 100)

    def test_concurrent_study_and_quiz_preview_share_one_card_read(self):
        courses = self.app.courses
        client = self.app.platforms["cx"].client
        started, release, joined = threading.Event(), threading.Event(), threading.Event()
        read = client.cards_for

        class Catalog(dict):
            def get(self, key):
                if started.is_set():
                    joined.set()
                return super().get(key)

        def slow_read(course, chapter):
            started.set()
            self.assertTrue(release.wait(5))
            return read(course, chapter)

        client._catalog_cache = Catalog()
        client.cards_for = Mock(side_effect=slow_read)
        with ThreadPoolExecutor(2) as pool:
            grid = pool.submit(courses.units, "cx", "101:202")
            try:
                self.assertTrue(started.wait(5))
                quiz = pool.submit(courses.tasks, "cx", "101:202")
                self.assertTrue(joined.wait(5))
            finally:
                release.set()
            self.assertEqual(quiz.result()["tasks"], [])
            self.assertEqual(grid.result()["progress"], 25)
        self.assertEqual(client.cards_for.call_count, 1)

    def test_other_platforms_keep_their_own_progress(self):
        from web.courses import _course
        self.assertEqual(_course("zhs", {"courseName": "x", "courseInfoName": "共享课", "teacher": "t",
                                         "zhs": {"progress": 40}})["type"], "共享课")
        self.assertEqual(_course("mooc", {"courseName": "x", "teacher": "t", "studySpeed": 10})["type"], "")
