"""Offline UI and orchestration integration checks. Never access a real account."""
import unittest
from unittest.mock import Mock, patch


from core.reporting import Reporter
from mooc.main import AIMoocHandler


class RenderingTests(unittest.TestCase):
    def test_observer_failures_do_not_escape(self):
        observer = Reporter(Mock(side_effect=RuntimeError("render failed")))
        observer.begin("任务", 1)
        observer.result("任务", "success")


class ObservationTests(unittest.TestCase):

    def test_study_observer_preserves_calls_and_partial_failure(self):
        for cls, module, kind in [(AIMoocHandler, "mooc.main", "ppt")]:
            for callback_fails in (False, True):
                with self.subTest(cls=cls, callback_fails=callback_fails):
                    api = Mock()
                    course = {"id": "ci", "courseInfoId": "ci", "courseId": "c", "courseName": "课程"}
                    nodes = [{"id": "a", "courseId": "c", "courseInfoId": "ci", "parentId": "p", "fileType": kind, "name": "第一节"},
                             {"id": "b", "courseId": "c", "courseInfoId": "ci", "parentId": "p", "fileType": kind, "name": "第二节"}]
                    api.study_design_list.return_value = [{"id": "p"}] if cls is AIMoocHandler else nodes
                    api.study_record_list.return_value = []
                    api.get_cell_list.return_value = nodes
                    api.course_content.return_value = {}
                    api.study_record.side_effect = [{"msg": "ok"}, RuntimeError("failed")]
                    events = []
                    callback = Mock(side_effect=RuntimeError()) if callback_fails else events.append
                    with patch(module + ".time.sleep"), patch(module + ".random.randint", return_value=1), patch(module + ".random.uniform", return_value=1):
                        cls(client=api, course_rows=[course], on_progress=callback)
                    self.assertEqual(api.study_record.call_count, 2)
                    if not callback_fails:
                        self.assertEqual([e.status for e in events if e.kind == "result"], ["error"])


if __name__ == '__main__':
    unittest.main()
