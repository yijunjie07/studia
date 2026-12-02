"""Catalog time windows are checked without opening an attempt."""
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from core import task_capabilities as capability
from mooc.answer import AnswerRunner, report_path, write_report
from mooc.exam_api import ExamError
from tests.test_ai import FakeClock, question

NOW=datetime(2026,10,10,15,tzinfo=timezone(timedelta(hours=8)))
COURSE={'id':'course-info','courseId':'course','courseName':'课程'}
FUTURE={'id':'future','name':'拓展测试1','typeId':'1','status':-1,
        'startTime':'2026-12-28 00:00:00','endTime':'2026-12-31 23:59:59'}
CLOSED={'id':'closed','name':'已截止考试','status':'-2'}
OPEN={'id':'open','name':'可答测验','typeId':1,'status':0}


class AvailabilityTests(unittest.TestCase):
    def check(self,item,now=NOW):
        self.assertTrue(hasattr(capability,'task_availability'), 'catalog availability is not implemented')
        return capability.task_availability(item,2,now=now)

    def test_server_status_is_authoritative_even_without_dates(self):
        for value,label in ((-1,'未开始'),('-1','未开始'),(-2,'已截止'),('-2','已截止')):
            state=self.check({'status':value})
            self.assertFalse(state.available)
            self.assertEqual(state.label,label)

    def test_future_window_has_exact_opening_time_and_timezone(self):
        state=self.check(dict(FUTURE,status=0))
        self.assertFalse(state.available)
        self.assertEqual(state.label,'未开始')
        self.assertIn('2026-12-28 00:00:00',state.reason)
        self.assertIn('北京时间',state.reason)

    def test_dates_enforce_start_inclusive_end_inclusive_independent_of_host_timezone(self):
        item={'startTime':'2026-10-10 15:00:00','endTime':'2026-10-10 16:00:00'}
        for offset,allowed in ((-1,False),(0,True),(3600,True),(3601,False)):
            with self.subTest(offset=offset):
                instant=(NOW+timedelta(seconds=offset)).astimezone(timezone.utc)
                self.assertEqual(self.check(item,instant).available,allowed)

    def test_explicit_offsets_are_respected(self):
        self.assertTrue(self.check({'startTime':'2026-10-10T07:00:00Z'}).available)
        self.assertFalse(self.check({'startTime':'2026-10-10T08:00:00+00:00'}).available)

    def test_missing_dates_keep_existing_behavior_but_malformed_window_is_not_opened(self):
        for item in ({},{'startTime':None,'endTime':''},{'status':3}):
            self.assertTrue(self.check(item).available)
        for item in ({'startTime':'not-a-date'},{'endTime':True},
                     {'startTime':'2026-12-31','endTime':'2026-01-01'}):
            self.assertFalse(self.check(item).available)
            self.assertEqual(self.check(item).label,'时间未知')

    def test_attachment_precedes_time_restriction_and_unknown_status_does_not_guess(self):
        self.assertEqual(self.check(dict(FUTURE,typeId=3)).label,'暂不支持')
        self.assertTrue(self.check({'status':205}).available)

    def test_failure_class_distinguishes_adaptation_eligibility_and_risk(self):
        self.assertEqual(capability.TaskAvailability(False,'自定义','原因').failure_class,'')
        self.assertEqual(self.check(OPEN).failure_class,'')
        for item in (dict(OPEN,typeId=3),dict(OPEN,typeId='3'),{'startTime':'not-a-date'},
                     {'startTime':'2026-12-31','endTime':'2026-01-01'},
                     {'_unavailable':('状态未知','未知')},{'_unavailable':('新状态','未知')}):
            with self.subTest(adaptation=item):
                state=self.check(item)
                self.assertFalse(state.available)
                self.assertEqual(state.failure_class,'adaptation')
        for item in (FUTURE,CLOSED,dict(OPEN,status=-1),dict(OPEN,status=-2),dict(OPEN,answerCount=-1),
                     {'startTime':'2026-12-28 00:00:00'},{'endTime':'2026-10-01 00:00:00'},
                     {'_unavailable':('已满分','满分')},{'_unavailable':('无重做次数','用完')},
                     {'_unavailable':('无剩余次数','用完')},{'_unavailable':('已提交','已交')},
                     {'_unavailable':('禁止考试','禁止')}):
            with self.subTest(eligibility=item):
                state=self.check(item)
                self.assertFalse(state.available)
                self.assertEqual(state.failure_class,'eligibility')
        risk_state=self.check({'_unavailable':('需要验证','去网页验证')})
        self.assertFalse(risk_state.available)
        self.assertEqual(risk_state.failure_class,'risk')

    def test_task_unavailable_error_defaults_and_propagates_failure_class(self):
        from mooc.exam_api import TaskUnavailableError
        self.assertEqual(TaskUnavailableError('默认').failure_class,'eligibility')
        with tempfile.TemporaryDirectory() as directory:
            runner=AnswerRunner(Mock(),Mock(),directory)
            for item,expected in ((dict(OPEN,typeId=3),'adaptation'),(FUTURE,'eligibility'),(CLOSED,'eligibility')):
                with self.subTest(expected=expected):
                    with self.assertRaises(TaskUnavailableError) as ctx:
                        runner.run_paper(COURSE,item,2)
                    self.assertEqual(ctx.exception.failure_class,expected)


class AvailabilityWorkflowTests(unittest.TestCase):
    def test_runner_blocks_before_files_model_or_platform_calls(self):
        for item in (FUTURE,CLOSED):
            with tempfile.TemporaryDirectory() as directory:
                api,ai=Mock(),Mock()
                runner=AnswerRunner(api,ai,directory)
                with patch.object(runner,'_run_paper',return_value=None):
                    with self.assertRaises(ExamError):runner.run_paper(COURSE,item,2)
                self.assertEqual(list(Path(directory).iterdir()),[])
                self.assertEqual(api.mock_calls,[])
                ai.answer.assert_not_called()

    def test_expiring_during_answer_keeps_report_and_never_submits(self):
        now=[NOW]
        item=dict(OPEN,endTime='2026-10-10 15:00:00')
        api=Mock(user_id='user')
        api.records.return_value=[]
        api.paper.return_value={'questions':[question()], 'taskExamRecord':{'id':'task','status':0}}
        ai=Mock()
        ai.config.model='test'
        def answer(q):
            now[0]+=timedelta(seconds=1)
            return {'answer':'A','confidence':.95,'explanation':'ok'}
        ai.answer.side_effect=answer
        with tempfile.TemporaryDirectory() as directory,patch('core.task_capabilities.datetime') as clock:
            clock.fromisoformat.side_effect=datetime.fromisoformat
            clock.now.side_effect=lambda tz:now[0]
            report=AnswerRunner(api,ai,directory,auto_submit=True,clock_factory=FakeClock,
                                on_log=lambda message:None).run_paper(COURSE,item,3)
            self.assertEqual(report['status'],'skipped')
            self.assertIn('已截止',report['message'])
            self.assertEqual(len(report['answers']),1)
            self.assertTrue(list(Path(directory).rglob('*.json')))
        api.submit.assert_not_called()

    def test_generic_platform_205_remains_an_error_not_a_guessed_time_skip(self):
        api=Mock(user_id='user')
        api.records.return_value=[]
        api.paper.side_effect=ExamError('平台拒绝请求（code=205）')
        ai=Mock()
        ai.config.model='test'
        with tempfile.TemporaryDirectory() as directory:
            report=AnswerRunner(api,ai,directory,on_log=lambda message:None).run_paper(COURSE,OPEN,3)
        self.assertEqual(report['status'],'error')
        ai.answer.assert_not_called()

    def test_expiry_before_opening_preserves_previous_answers_and_report_files(self):
        for status in ('preview','paused','needs_review'):
            with self.subTest(status=status),tempfile.TemporaryDirectory() as directory:
                now=[NOW]
                item=dict(OPEN,endTime='2026-10-10 15:00:00')
                path=report_path(directory,'user',COURSE,item['id'])
                write_report(path,{'paper':'可答测验','status':status,
                                   'answers':[{'title':'已保存题目','answer':'A'}]})
                before={p.name:p.read_bytes() for p in path.parent.iterdir()}
                api=Mock(user_id='user')
                def records(exam_id):
                    now[0]+=timedelta(seconds=1)
                    return []
                api.records.side_effect=records
                ai=Mock()
                ai.config.model='test'
                with patch('core.task_capabilities.datetime') as clock:
                    clock.fromisoformat.side_effect=datetime.fromisoformat
                    clock.now.side_effect=lambda tz:now[0]
                    report=AnswerRunner(api,ai,directory,on_log=lambda message:None).run_paper(COURSE,item,3)
                self.assertEqual(report['status'],'skipped')
                api.paper.assert_not_called()
                self.assertEqual({p.name:p.read_bytes() for p in path.parent.iterdir()},before)
