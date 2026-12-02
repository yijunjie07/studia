import unittest
from unittest.mock import Mock, patch

from mooc.main import AIMoocHandler


class CourseSelectionTests(unittest.TestCase):
    def setUp(self):
        self.courses = [
            {"id": "a", "courseInfoId": "a", "courseName": "音乐", "courseInfoName": "第1期"},
            {"id": "b", "courseInfoId": "b", "courseName": "音乐", "courseInfoName": "第2期"},
        ]

    def test_both_handlers_process_only_selected_rows_without_refetch(self):
        for cls in (AIMoocHandler,):
            with self.subTest(handler=cls.__name__):
                client = Mock()
                with patch.object(cls, 'process_course') as process:
                    cls(client=client, course_rows=[self.courses[1]])
                    process.assert_called_once_with(self.courses[1])
                    client.my_course_list.assert_not_called()
                with patch.object(cls, 'process_course') as process:
                    cls(client=client, course_rows=[])
                    process.assert_not_called()
                    client.my_course_list.assert_not_called()
