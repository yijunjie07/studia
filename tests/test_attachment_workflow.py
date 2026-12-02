"""Unsupported attachment homework stays visible but cannot start an attempt."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


from mooc.answer import AnswerRunner
from mooc.exam_api import ExamError


COURSE = {'id': 'ci', 'courseId': 'c', 'courseName': '课程'}
ATTACHMENT = {'id': 'attachment', 'name': '项目计划书', 'typeId': 3}
NORMAL = {'id': 'normal', 'name': '普通作业', 'typeId': 1}


class AttachmentWorkflowTests(unittest.TestCase):
    def test_direct_runner_rejects_attachment_before_any_platform_or_ai_call(self):
        with tempfile.TemporaryDirectory() as directory:
            api, ai = Mock(), Mock()
            runner = AnswerRunner(api, ai, directory)
            with self.assertRaisesRegex(ExamError, '附件作业'):
                runner.run_paper(COURSE, ATTACHMENT, 1)
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertEqual(api.mock_calls, [])
            ai.answer.assert_not_called()

