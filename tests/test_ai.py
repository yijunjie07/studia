import base64
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote

import requests

from ai.client import AIClient, AIError, AIResponseError
from core.ai_config import AIConfig
from mooc.questions import answer_record, prepare_question, question_fingerprint
from mooc.answer import AnswerRunner, AttemptClock, report_path
from mooc.exam_api import ExamAPI, ExamError, ExamServiceError, checked_list


def question(kind=1, qid="paper-question-1"):
    return {"id": qid, "typeId": kind, "title": "哪项是乐器？",
            "dataJson": json.dumps([{"SortOrder": 3, "Content": "钢琴"}, {"SortOrder": 0, "Content": "桌子"}])}


def matching_question():
    return {"id": "match", "typeId": "7", "title": "Match the two blanks: __ and __.",
            "dataJson": json.dumps([{"SortOrder": n, "optionContent": label, "optionSelectContent": ""}
                                    for n, label in enumerate(("morning", "evening"))]),
            "optionAnswer": json.dumps([{"SortOrder": value, "optionAnswerContent": text}
                                        for value, text in ((2, "supper"), (0, "breakfast"), (1, "lunch"))])}


def cloze_question():
    return {"id": "cloze", "typeId": "9", "title": "The __ cat __ home.",
            "dataJson": json.dumps([[{"SortOrder": 4, "Content": "red"}, {"SortOrder": 1, "Content": "read"}],
                                    [{"SortOrder": 1, "Content": "ran"}, {"SortOrder": 4, "Content": "run"}]])}


class ClientTests(unittest.TestCase):
    def test_config_normalizes_url_and_hides_key(self):
        config = AIConfig("https://example.org/v1/", "model-x", "secret-key")
        self.assertEqual(config.endpoint, "https://example.org/v1/chat/completions")
        self.assertNotIn("secret-key", repr(config))

    def test_url_validation(self):
        for url in ("http://remote.example/v1", "https://u:p@example.org", "https://example.org?key=x"):
            with self.assertRaises(ValueError):
                AIConfig(url, "m", "k")
        self.assertEqual(AIConfig("http://localhost:8080/v1", "m", "k").endpoint, "http://localhost:8080/v1/chat/completions")

    def client(self, content, finish="stop"):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
        return AIClient(AIConfig("https://example.org/v1", "m", "secret"), session), session

    def test_only_question_material_sent(self):
        client, session = self.client('{"answer":"A","confidence":0.9,"explanation":"理由"}')
        result = client.answer({"title": "题干", "type": "单选", "options": [], "platform_token": "private", "std_answer": "B"})
        self.assertEqual(result["answer"], "A")
        body = session.post.call_args.kwargs["json"]
        self.assertNotIn("private", json.dumps(body))
        self.assertNotIn("std_answer", json.dumps(body))
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])

    def test_malformed_truncated_or_incomplete_results_are_rejected(self):
        for content, finish in [("oops", "stop"), ('{"answer":"A","explanation":""}', "length"),
                                ('{"answer":"A","confidence":0.9,"explanation":7}', "stop"),
                                ('{"confidence":0.9,"explanation":"理由"}', "stop"),
                                ('{"answer":"A"}', "stop"), ('[]', "stop")]:
            with self.subTest(content=content, finish=finish):
                client, _ = self.client(content, finish)
                with self.assertRaises(AIError):
                    client.answer({"title": "题干"})

    def test_a_complete_written_answer_can_contain_its_own_explanation(self):
        essay = prepare_question({"id": "q", "typeId": 6, "title": "分析案例并说明原因"}, 0)
        client, session = self.client('{"answer":"案例分析及理由。"}')
        self.assertEqual(client.answer(essay), {"answer": "案例分析及理由。", "explanation": ""})
        session.post.assert_called_once()
        for content, finish in [('{"answer":"正文"}', "length"), ('{"answer":"  "}', "stop"),
                                ('{"answer":null}', "stop"), ('{"answer":"正文","explanation":42}', "stop")]:
            with self.subTest(content=content), self.assertRaises(AIResponseError):
                self.client(content, finish)[0].answer(essay)
        with self.assertRaises(AIResponseError):
            client.answer(prepare_question(question(), 0))

    def test_an_unusable_reply_says_why_and_logs_how_it_began(self):
        cases = [("oops 不是 JSON", "stop", "模型回的不是 JSON", "oops 不是 JSON"),
                 ('{"answer":"A","explanation":""}', "length", "回答太长被截断", ""),
                 ("", "content_filter", "被 AI 服务的内容审核拦下", ""),
                 ('{"answer":"A"}', "stop", "JSON 缺少 answer 或 explanation", '{"answer":"A"}'),
                 ("x", "weird<script>", "没有正常结束（finish_reason=weirdscript）", "")]
        for content, finish, reason, opening in cases:
            with self.subTest(finish=finish, content=content):
                client, _ = self.client(content, finish)
                with self.assertLogs("ai.client", level="WARNING") as logs, self.assertRaises(AIResponseError) as caught:
                    client.answer({"title": "题干"})
                self.assertIn("（%s）" % reason, str(caught.exception))
                self.assertIn(reason, logs.output[-1])
                if opening:
                    self.assertIn("开头：" + opening, logs.output[-1])
                else:
                    self.assertNotIn("开头：", logs.output[-1])

    def test_valid_answer_ignores_any_legacy_confidence_field(self):
        for field in ('"confidence":0.1,', '"confidence":null,', '"confidence":"high",',
                      '"confidence":true,', '"confidence":NaN,', '"confidence":-1,',
                      '"confidence":2,', '"confidence":%s,' % (10 ** 400),
                      '"confidence":-%s,' % (10 ** 400), '"confidence":1e400,',
                      '"confidence":-1e400,', ''):
            with self.subTest(field=field[:40]):
                client, _ = self.client('{"answer":"A",%s"explanation":"理由"}' % field)
                self.assertEqual(client.answer({"title": "题干"})["answer"], "A")

    def test_only_a_usable_confidence_metadata_value_is_kept(self):
        for field in ('"confidence":"high",', '"confidence":null,', '"confidence":true,',
                      '"confidence":NaN,', '"confidence":-1,', '"confidence":2,', '',
                      '"confidence":%s,' % (10 ** 400), '"confidence":-%s,' % (10 ** 400)):
            with self.subTest(field=field[:40]):
                client, _ = self.client('{"answer":"A",%s"explanation":""}' % field)
                self.assertNotIn("confidence", client.answer({"title": "题干"}))
        for value in (0, 0.2, 1):
            with self.subTest(value=value):
                client, _ = self.client('{"answer":"A","confidence":%s,"explanation":""}' % value)
                self.assertEqual(client.answer({"title": "题干"})["confidence"], value)

    def test_network_errors_do_not_echo_credentials(self):
        client, session = self.client("")
        session.post.side_effect = requests.ConnectionError("secret")
        with self.assertRaises(AIError) as error:
            client.answer({"title": "题干"})
        self.assertNotIn("secret", str(error.exception))


class QuestionTests(unittest.TestCase):
    def test_matching_choices_keep_slot_order_and_bank_identity(self):
        raw = matching_question()
        prepared = prepare_question(raw, 4)
        self.assertEqual(prepared["blank_count"], 2)
        self.assertIn("morning", prepared["context"])
        self.assertEqual([o["text"] for o in prepared["options"]], ["supper", "breakfast", "lunch"])
        self.assertEqual(answer_record(prepared, ["B", "A"]), {"paperId": "match", "questionNo": 4, "answer": "0,2"})
        for answer in (["A"], ["A", "A"], ["A", "D"], ["A", None], "B,A"):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                answer_record(prepared, answer)
        old = dict(raw, optionAnswer=raw["optionAnswer"].replace("supper", "tea"))
        self.assertNotEqual(question_fingerprint(prepared), question_fingerprint(prepare_question(old, 4)))

    def test_cloze_labels_refer_to_each_blanks_own_choices(self):
        prepared = prepare_question(cloze_question(), 1)
        self.assertEqual(prepared["blank_count"], 2)
        options = prepared["options"]
        self.assertIn("A. red", options[0]["text"])
        self.assertIn("A. ran", options[1]["text"])
        self.assertEqual(answer_record(prepared, ["A", "A"]), {"paperId": "cloze", "questionNo": 1, "answer": "4,1"})
        for answer in (["A"], ["A", "C"], ["B", ""], [1, 0]):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                answer_record(prepared, answer)

    def test_grouped_choice_unknown_shapes_stop_preparation(self):
        matching, cloze = matching_question(), cloze_question()
        bad = [dict(matching, optionAnswer="[]"), dict(matching, dataJson='[{"SortOrder":0}]'),
               dict(matching, optionAnswer=matching["optionAnswer"].replace('"SortOrder": 2', '"SortOrder": 0')),
               dict(cloze, dataJson=[[]]), dict(cloze, dataJson=[[{"Content": "a"}, {"Content": "b"}]]),
               dict(cloze, dataJson=cloze["dataJson"].replace('"Content": "red"', '"Content": ""'))]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_question(raw, 0)
        for raw in (matching, cloze):
            with self.assertRaisesRegex(ValueError, "暂不支持题型"):
                prepare_question(raw, 0, {"id": "parent"}, 0)

    def test_grouped_choice_needs_the_full_set_of_text_blanks(self):
        for raw in (matching_question(), cloze_question()):
            with self.subTest(kind=raw["typeId"], missing="slot"), self.assertRaises(ValueError):
                prepare_question(dict(raw, dataJson=json.loads(raw["dataJson"])[:1]), 0)
            with self.subTest(kind=raw["typeId"], missing="image"), self.assertRaises(ValueError):
                prepare_question(dict(raw, title=raw["title"] + '<img src="a.png">'), 0)
            with self.subTest(kind=raw["typeId"], missing="attachment"), self.assertRaises(ValueError):
                prepare_question(dict(raw, fileInfo={"name": "听力材料"}), 0)
            with self.subTest(kind=raw["typeId"], missing="declared blank"), self.assertRaises(ValueError):
                prepare_question(dict(raw, answerNum="3"), 0)
        with self.assertRaisesRegex(ValueError, "选项.*不完整"):
            prepare_question(dict(cloze_question(), dataJson='[[{"Content":"a","SortO…'), 0)

    def test_choice_uses_original_sort_order_not_display_index(self):
        q = prepare_question(question(), 0)
        result = answer_record(q, "A")
        self.assertEqual(result["answer"], "3")
        self.assertEqual(json.loads(result["optionSort"])[0]["SortOrder"], 3)
        with self.assertRaises(ValueError):
            answer_record(q, "C")

    def test_multiple_judgement_blanks_and_text(self):
        self.assertEqual(answer_record(prepare_question(question(2), 0), ["B", "A"])["answer"], "0,3")
        self.assertEqual(answer_record(prepare_question(question(3), 0), False)["answer"], "0")
        self.assertEqual(json.loads(answer_record(prepare_question(question(4), 0), ["钢琴", "小提琴"])["answer"]), ["钢琴", "小提琴"])
        self.assertEqual(answer_record(prepare_question(question(6), 0), "说明")["answer"], "说明")
        for kind, answer in [(2, ["A", "A"]), (3, "0"), (4, ["一个空"]), (6, "")]:
            with self.assertRaises(ValueError):
                answer_record(prepare_question(question(kind), 0), answer)

    def test_subquestion_preserves_parent_and_child_identity(self):
        q = prepare_question(question(1, "child"), 2, {"id": "parent", "title": "材料"}, 1)
        result = answer_record(q, "B")
        self.assertEqual((result["paperId"], result["paperSubId"]), ("parent", "child"))
        self.assertEqual(json.loads(result["questionNo"]), [2, 1])

    def test_media_questions_are_answered_from_their_text_and_unknown_types_refused(self):
        with self.assertRaises(ValueError):
            prepare_question(question(12), 0)
        for raw in [dict(question(), title='<img src="x">辨认乐谱'), dict(question(), audioUrl="https://example.org/a")]:
            q = prepare_question(raw, 0)
            self.assertIn("推测", q["context"])  # the model is told part of it is out of sight
        self.assertEqual(prepare_question(dict(question(), title='<img src="x">'), 0)["title"], "（题干是图片或音频）")


class APITests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.headers = {}
        client = SimpleNamespace(user_id="self", default_base_url="https://example.org/prod-api", access_token="platform-secret")
        self.api = ExamAPI(client, self.session)
        self.session.request.return_value.status_code = 200
        self.session.request.return_value.json.return_value = {"code": 200, "data": {}}

    def test_submission_wire_encoding_matches_web_client(self):
        payload = {"examName": "音乐 '()!", "isLast": True, "taskExamProblemRecordList": [{"answer": "0,3"}]}
        self.api.submit(payload)
        args = self.session.request.call_args
        self.assertEqual(args.args[:2], ("POST", "https://example.org/prod-api/course/exam/record"))
        self.assertEqual(json.loads(unquote(base64.b64decode(args.kwargs["data"]).decode())), payload)
        self.assertFalse(args.kwargs["allow_redirects"])

    def test_ambiguous_network_failure_is_not_retried(self):
        self.session.request.side_effect = requests.Timeout("platform-secret")
        with self.assertRaises(ExamError) as error:
            self.api.submit({})
        self.assertEqual(self.session.request.call_count, 1)
        self.assertNotIn("platform-secret", str(error.exception))

    def test_business_failure_is_not_success(self):
        for value in ({"code": 500}, {"data": "ok"}, {"code": 205}, []):
            self.session.request.return_value.json.return_value = value
            with self.assertRaises(ExamError):
                self.api.submit({})

    def test_unknown_record_response_does_not_mean_empty(self):
        self.assertEqual(checked_list({"code": 200, "data": []}), [])
        self.assertEqual(checked_list({"rows": [{"status": 0}]}), [{"status": 0}])
        for payload in ({"code": 200, "data": {}}, {"code": 200}, {"data": [None]}):
            with self.assertRaises(ExamError):
                checked_list(payload)

    def test_pending_review_counts_as_submitted_in_history_and_after_hand_in(self):
        self.session.request.return_value.json.return_value = {
            "code": 200, "data": [{"taskId": "task", "status": 1, "score": None}]}
        self.assertEqual(self.api.completion_status("exam"), "submitted")
        self.assertTrue(self.api.verify_submitted("exam", "task"))
        self.assertEqual(self.session.request.call_count, 2)

    @patch("mooc.exam_api.time.sleep")
    def test_only_unambiguous_history_for_this_attempt_confirms_hand_in(self, _):
        for statuses in ([], [0], [-1], [3], [0, 1], [0, 2]):
            with self.subTest(statuses=statuses):
                rows = [{"id": "old", "status": "1"}] + [{"id": "task", "status": s} for s in statuses]
                self.session.request.return_value.json.return_value = {"code": 200, "data": rows}
                self.assertFalse(self.api.verify_submitted("exam", "task"))

    def test_paper_endpoint_accepts_current_platform_bare_paper(self):
        # Captured response: HTTP 200, questions + taskExamRecord, no code field.
        paper = {"name": "测试作业", "questions": [question()],
                 "taskExamRecord": {"id": "task", "status": "0"}}
        self.session.request.return_value.json.return_value = paper
        self.assertEqual(self.api.paper("exam"), paper)

    def test_bare_paper_exception_does_not_accept_error_or_write(self):
        paper = {"questions": [question()], "taskExamRecord": {"id": "task"}}
        for payload in ({**paper, "code": 403}, {"questions": []}, {"questions": [], "taskExamRecord": {}}):
            self.session.request.return_value.json.return_value = payload
            with self.assertRaises(ExamError):
                self.api.paper("exam")
        self.session.request.return_value.json.return_value = paper
        with self.assertRaises(ExamError):
            self.api.submit({})


class FakeClock:
    elapsed = 12
    def __init__(self, *args):
        pass
    def start(self):
        return self
    def check(self):
        pass
    def stop(self):
        pass


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.course = {"id": "course-info", "courseId": "course", "courseName": "测试音乐课"}
        self.item = {"id": "exam", "name": "测试测验"}
        self.api = Mock()
        self.api.user_id = "user"
        self.api.records.return_value = []
        self.api.paper.return_value = {"name": "测试测验", "questions": [question()], "surplusSecond": 300,
                                       "taskExamRecord": {"id": "task", "status": 0, "userId": "user"}}
        self.api.verify_submitted.return_value = True
        self.ai = Mock()
        self.ai.config.model = "test-model"
        self.ai.answer.return_value = {"answer": "A", "confidence": 0.95, "explanation": "说明"}

    def run_paper(self, submit=True):
        runner = self.runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=submit, output=Mock(),
                                            clock_factory=FakeClock)
        return runner.run_paper(self.course, self.item, 3)

    def test_grouped_choices_submit_only_on_mooc(self):
        self.api.paper.return_value["questions"] = [matching_question(), cloze_question()]
        for site in ("zyk", "zjy"):
            with self.subTest(site=site):
                self.course["_site"] = site
                self.assertEqual(self.run_paper()["status"], "needs_review")
                self.api.submit.assert_not_called()
                self.ai.answer.assert_not_called()
        self.course["_site"] = "mooc"
        self.ai.answer.side_effect = [{"answer": ["B", "A"], "explanation": ""},
                                      {"answer": ["A", "A"], "explanation": ""}]
        self.assertEqual(self.run_paper()["status"], "submitted")
        records = self.api.submit.call_args.args[0]["taskExamProblemRecordList"]
        self.assertEqual([row["answer"] for row in records], ["0,2", "4,1"])

    def test_other_site_diagnostics_cannot_replay_as_supported_mooc_questions(self):
        from core.observability.runs import normalize_paper
        from tools.save_fixture import clean_paper
        from web.replay import replay, replay_paper
        from web.sandbox import MoocExams

        self.api.paper.return_value["questions"] = [cloze_question()]
        for site in ("zyk", "zjy"):
            with self.subTest(site=site):
                self.course["_site"] = site
                report = self.run_paper()
                fx = report["findings"][0]["evidence"]["fixture"]
                with self.assertRaisesRegex(ValueError, "暂不支持题型"):
                    replay(fx)
                paper = clean_paper(normalize_paper(self.runner.capture))
                self.assertEqual(replay_paper(paper)["ok"], 0)
                exams = MoocExams([paper], "回放")
                course, item, category = exams.entries()[0]
                runner = AnswerRunner(exams, self.ai, self.temp.name, auto_submit=True, clock_factory=FakeClock)
                self.assertEqual(runner.run_paper(course, item, category)["status"], "needs_review")
                self.ai.answer.assert_not_called()

    def test_complete_answers_submit_once_and_verify(self):
        self.assertEqual(self.run_paper()["status"], "submitted")
        payload = self.api.submit.call_args.args[0]
        self.assertEqual(payload["taskExamProblemRecordList"][0]["answer"], "3")
        self.assertEqual(payload["examTime"], 12)
        self.api.submit.assert_called_once()
        self.api.verify_submitted.assert_called_once_with("exam", "task")

    def test_selecting_submitted_paper_starts_a_new_attempt_and_regenerates_answers(self):
        first = self.run_paper()
        self.api.records.return_value = [{"id": "task", "status": 2}]
        self.api.paper.return_value["taskExamRecord"]["id"] = "next-task"
        self.ai.answer.return_value = {"answer": "B", "confidence": .95, "explanation": "新一轮"}
        second = self.run_paper()
        self.assertEqual(second["status"], "submitted")
        self.assertEqual(second["task_id"], "next-task")
        self.assertEqual(self.ai.answer.call_count, 2)
        self.assertEqual([call.args[0]["id"] for call in self.api.submit.call_args_list], ['task', 'next-task'])
        self.assertEqual(second["answers"][0]["answer"], 'B')
        archived = list((Path(self.temp.name) / self.course['courseName'] / 'history').rglob('*.json'))
        self.assertEqual(len(archived), 1)
        self.assertEqual(json.loads(archived[0].read_text()), first)

    def test_preview_does_not_submit(self):
        self.assertEqual(self.run_paper(False)["status"], "preview")
        self.api.submit.assert_not_called()
        self.assertTrue(list(Path(self.temp.name).rglob("*.md")))

    def test_invalid_answers_and_ai_failure_never_submit(self):
        for result in [{"answer": None, "confidence": 0.9, "explanation": ""},
                       {"answer": "Z", "confidence": 0.99, "explanation": ""}]:
            self.ai.answer.return_value = result
            self.assertEqual(self.run_paper()["status"], "needs_review")
            self.api.paper.return_value["taskExamRecord"]["id"] += "-next"
        self.ai.answer.side_effect = AIError("AI failed")
        self.api.paper.return_value["taskExamRecord"]["id"] += "-next"
        self.assertEqual(self.run_paper()["status"], "needs_review")
        self.api.submit.assert_not_called()

    def test_low_confidence_answer_is_valid_and_submitted(self):
        self.ai.answer.return_value = {"answer": "A", "confidence": 0.2, "explanation": ""}
        self.assertEqual(self.run_paper()["status"], "submitted")
        self.api.submit.assert_called_once()

    def test_unsupported_question_blocks_whole_paper(self):
        self.api.paper.return_value["questions"].append(question(12, "file"))
        report = self.run_paper()
        self.assertEqual(report["status"], "needs_review")
        self.assertIn("第 2 题：暂不支持题型 12", report["message"])
        self.api.submit.assert_not_called()

    def test_duplicate_id_blocks_whole_paper(self):
        self.api.paper.return_value["questions"].append(question())
        self.assertEqual(self.run_paper()["status"], "needs_review")
        self.api.submit.assert_not_called()

    def test_count_mismatch_and_wrong_owner_stop_before_ai(self):
        self.api.paper.return_value["questionCount"] = 2
        self.assertEqual(self.run_paper()["status"], "error")
        self.ai.answer.assert_not_called()
        del self.api.paper.return_value["questionCount"]
        self.api.paper.return_value["taskExamRecord"]["userId"] = "another-user"
        self.assertEqual(self.run_paper()["status"], "error")
        self.api.submit.assert_not_called()

    def test_existing_submission_does_not_block_new_paper(self):
        self.api.records.return_value = [{"id": "previous", "status": 2}]
        self.assertEqual(self.run_paper()["status"], "submitted")
        self.api.paper.assert_called_once_with('exam')
        self.api.submit.assert_called_once()

    def test_stale_platform_response_cannot_resubmit_same_completed_attempt(self):
        self.assertEqual(self.run_paper()['status'], 'submitted')
        # Both remote reads are stale, but the first POST was already verified.
        for _ in range(2):
            report = self.run_paper()
            self.assertEqual(report['status'], 'error')
            self.assertIn('平台未提供新的可作答记录', report['message'])
        self.api.submit.assert_called_once()
        self.api.paper.return_value['taskExamRecord']['id'] = 'new-task'
        self.assertEqual(self.run_paper()['status'], 'submitted')
        self.assertEqual([call.args[0]['id'] for call in self.api.submit.call_args_list], ['task', 'new-task'])

    def test_platform_returning_old_submitted_attempt_reports_reason_without_writing_it(self):
        self.api.records.return_value = [{"id": "task", "status": 2}]
        report = self.run_paper()
        self.assertEqual(report["status"], "error")
        self.assertIn('平台未提供新的可作答记录', report['message'])
        self.ai.answer.assert_not_called()
        self.api.submit.assert_not_called()

    def test_platform_unavailable_attempt_is_error_instead_of_silent_skip(self):
        self.api.paper.return_value['tjzt'] = 1
        report = self.run_paper()
        self.assertEqual(report['status'], 'error')
        self.assertIn('无法再次作答', report['message'])
        self.api.submit.assert_not_called()

    def test_old_history_does_not_hide_current_attempt_submitted_in_browser(self):
        self.api.records.side_effect = [[{'id': 'older', 'status': 2}],
                                       [{'id': 'older', 'status': 2}, {'taskId': 'task', 'status': 2}]]
        self.assertEqual(self.run_paper()['status'], 'error')
        self.api.paper.assert_called_once()
        self.ai.answer.assert_called_once()
        self.api.submit.assert_not_called()

    def test_browser_submission_during_ai_stops_write(self):
        self.api.records.side_effect = [[], [{"status": 2, "id": "task"}]]
        self.assertEqual(self.run_paper()["status"], "error")
        self.api.submit.assert_not_called()

    def test_submission_timeout_persisted_and_not_retried_on_restart(self):
        self.api.submit.side_effect = ExamError("timeout")
        self.assertEqual(self.run_paper()["status"], "submission_unknown")
        self.assertEqual(self.run_paper()["status"], "submission_unknown")
        self.api.submit.assert_called_once()

    def test_unverified_success_stays_unknown(self):
        self.api.verify_submitted.return_value = False
        self.assertEqual(self.run_paper()["status"], "submission_unknown")

    def test_unsupported_question_populates_adaptation_findings_and_snapshot(self):
        bad_q = {
            "id": "file-q",
            "typeId": 12,
            "typeName": "文件上传题",
            "title": "<p>请上传实验压缩包</p>",
            "token": "secret-tok-123",
            "dataJson": json.dumps([{"SortOrder": 0, "Content": "附件"}]),
        }
        self.api.paper.return_value["questions"].append(bad_q)
        report = self.run_paper()
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failure_class"], "adaptation")
        findings = report.get("findings") or []
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f["code"], "paper_error")
        self.assertEqual(f["reason_key"], "qtype:12")
        ev = f.get("evidence") or {}
        self.assertEqual(ev["stage"], "parse_question")
        self.assertEqual(ev["question_no"], "2")
        self.assertEqual(ev["type_id"], 12)
        self.assertEqual(ev["type_name"], "文件上传题")
        self.assertEqual(ev["title"], "请上传实验压缩包")
        self.assertEqual(ev["snapshot"]["typeId"], 12)
        self.assertEqual(ev["snapshot"]["token"], "[hidden]")
        self.assertNotIn("secret-tok-123", json.dumps(report, ensure_ascii=False))
        # The whole paper stays with the runner for the report (redacted when it is filed), not in the report file.
        self.assertEqual(self.runner.capture["parser"], "mooc")
        self.assertEqual([q["id"] for q in self.runner.capture["questions"]][-1], "file-q")
        self.assertNotIn("questions", report)

    def test_duplicate_reason_keys_deduplicate_and_ai_needs_review_not_adaptation(self):
        self.api.paper.return_value["questions"] = [
            question(),
            {"id": "f1", "typeId": 12, "typeName": "文件上传题", "title": "上传1"},
            {"id": "f2", "typeId": 12, "typeName": "文件上传题", "title": "上传2"},
            {"id": "f3", "typeId": 15, "typeName": "连线题", "title": "连线"},
        ]
        report = self.run_paper()
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failure_class"], "adaptation")
        findings = report.get("findings") or []
        self.assertEqual([f["reason_key"] for f in findings], ["qtype:12", "qtype:15"])
        self.assertEqual(findings[0]["evidence"]["question_no"], "2、3")

        self.api.paper.return_value["questions"] = [question()]
        self.api.paper.return_value["taskExamRecord"]["id"] = "task-ai-fail"
        self.ai.answer.side_effect = AIError("AI failed")
        ai_fail = self.run_paper()
        self.assertEqual(ai_fail["status"], "needs_review")
        self.assertEqual(ai_fail["failure_class"], "ai")
        self.assertFalse(ai_fail.get("findings"))

    def test_submit_failure_classification_transient_vs_protocol(self):
        self.api.submit.side_effect = ExamServiceError("平台服务不可用（HTTP 503）")
        transient = self.run_paper()
        self.assertEqual(transient["status"], "submission_unknown")
        self.assertEqual(transient["failure_class"], "transient")
        self.assertTrue(transient.get("stop_queue"))
        self.assertFalse(transient.get("findings"))

        self.api.submit.side_effect = None
        self.api.verify_submitted.return_value = False
        self.api.paper.return_value["taskExamRecord"]["id"] = "task-proto"
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True, output=Mock(), clock_factory=FakeClock)
        protocol = runner.run_paper(self.course, {"id": "exam-proto", "name": "测试测验"}, 3)
        self.assertEqual(protocol["status"], "submission_unknown")
        self.assertEqual(protocol["failure_class"], "protocol")
        findings = protocol.get("findings") or []
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["code"], "paper_unknown")
        self.assertEqual(findings[0]["evidence"]["stage"], "submit")

    def test_run_paper_emits_record_paper_summary_info_log(self):
        with self.assertLogs("mooc.answer", "INFO") as captured:
            report = self.run_paper()
        self.assertEqual(report["status"], "submitted")
        lines = [line for line in captured.output if "汇总：" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("MOOC", lines[0])
        self.assertIn("测试音乐课", lines[0])
        self.assertIn("测试测验", lines[0])
        self.assertIn("汇总：submitted", lines[0])
        self.assertIn("共 1 题（记忆复用 0 / AI 1 / 重试 0 / 兜底 0）", lines[0])

    def test_run_paper_summary_counts_retries_and_guesses_and_in_run_unavailable(self):
        self.api.paper.return_value["questions"] = [question(qid="q1"), question(qid="q2")]
        self.ai.answer.side_effect = [
            AIResponseError("临时错误"),
            {"answer": "A", "confidence": 0.9, "explanation": "ok"},
            {"answer": None, "confidence": 0.1, "explanation": "unsure"},
        ]
        self.ai.guess.return_value = {"answer": "B", "confidence": 0.3, "explanation": "guess"}
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True, output=Mock(), clock_factory=FakeClock)
        with patch("mooc.answer.time.sleep", return_value=None), self.assertLogs("mooc.answer", "INFO") as captured:
            report = runner.run_paper(self.course, {"id": "exam-metrics", "name": "统计测试"}, 3)
        self.assertEqual(report["status"], "submitted")
        lines = [line for line in captured.output if "汇总：" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("共 2 题（记忆复用 0 / AI 1 / 重试 1 / 兜底 1）", lines[0])

        # TaskUnavailableError raised during _run_paper carries availability.failure_class onto report
        item = {"id": "exam-late", "name": "即将截止", "endTime": "2026-10-10 15:00:00"}
        now = [datetime(2026, 10, 10, 15, 0, 0, tzinfo=timezone(timedelta(hours=8)))]
        def expire_on_records(_):
            now[0] = now[0] + timedelta(seconds=1)
            return []
        self.api.records.side_effect = expire_on_records
        with patch("core.task_capabilities.datetime") as clock:
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.now.side_effect = lambda tz: now[0]
            late = AnswerRunner(self.api, self.ai, self.temp.name, output=Mock()).run_paper(self.course, item, 3)
        self.assertEqual(late["status"], "skipped")
        self.assertEqual(late["failure_class"], "eligibility")

    def test_reports_scoped_to_account(self):
        first = report_path(self.temp.name, "one", self.course, "exam")
        second = report_path(self.temp.name, "two", self.course, "exam")
        self.assertNotEqual(first, second)

    def test_real_clock_deadline(self):
        clock = AttemptClock(self.api, self.course, "exam", "task", -1, False)
        with self.assertRaises(ExamError):
            clock.check()

    def test_second_process_cannot_run_same_task(self):
        lock = report_path(self.temp.name, "user", self.course, "exam").with_suffix(".lock")
        lock.parent.mkdir(parents=True)
        lock.write_text("123")
        with self.assertRaises(ExamError):
            self.run_paper()
        self.api.paper.assert_not_called()

    def test_error_reason_is_visible_in_terminal(self):
        self.api.records.side_effect = ExamError("平台拒绝请求（code=None）")
        output = Mock()
        runner = AnswerRunner(self.api, self.ai, self.temp.name, output=output, clock_factory=FakeClock)
        result = runner.run_paper(self.course, self.item, 1)
        self.assertEqual(result["status"], "error")
        self.assertTrue(any("code=None" in str(call) for call in output.call_args_list))

    def test_a_failing_child_question_carries_its_whole_question_as_a_replayable_fixture(self):
        from tools.save_fixture import replay

        bad = {"id": "file-q", "typeId": 12, "title": "上传附件", "dataJson": json.dumps([{"SortOrder": 0, "Content": "附件"}])}
        parent = {"id": "material", "typeId": 6, "title": "阅读材料", "questionSubList": [question(qid="ok"), bad]}
        self.api.paper.return_value["questions"] = [question(), parent]
        report = self.run_paper()
        fx = report["findings"][0]["evidence"]["fixture"]
        self.assertEqual(fx["parser"], "mooc")
        self.assertEqual([q["id"] for q in fx["question"]["questionSubList"]], ["ok", "file-q"])
        with self.assertRaisesRegex(ValueError, "12"):
            replay(fx)


if __name__ == "__main__":
    unittest.main()
