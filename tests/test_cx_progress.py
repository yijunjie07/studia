"""学习通's course list has no progress (seen 2026-12-11 on a real account): Studia works it out from task points."""
import tempfile
import unittest
from unittest.mock import Mock

from core.settings import SettingsStore
from web.server import Studia


class Client:
    access_token = "cookies"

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

    def test_other_platforms_keep_their_own_progress(self):
        from web.courses import _course
        self.assertEqual(_course("zhs", {"courseName": "x", "courseInfoName": "共享课", "teacher": "t",
                                         "zhs": {"progress": 40}})["type"], "共享课")
        self.assertEqual(_course("mooc", {"courseName": "x", "teacher": "t", "studySpeed": 10})["type"], "")
