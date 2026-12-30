import base64
import random
import threading
import time
import unittest

import cv2
import numpy as np

from ai.client import AIError, AIResponseError, AITransientServiceError
from core.auth import PlatformUnavailable
from unittest.mock import Mock, patch
from zhs.answer import (ZHSAnswerRunner, _enlarge_formula_png, catalog, download_images, encode,
                        prepare, replay_formula_images)
from zhs.api import CaptchaRequired


class FixedRng(random.Random):
    def uniform(self, a, b):
        return a


def raw_question(qid, kind=1, content="1+1=?", options=None, user_answer=None):
    if options is None:
        options = [
            {"id": 101, "content": "1", "isCorrect": 0},
            {"id": 102, "content": "2", "isCorrect": 1},
        ]
    return {
        "id": qid,
        "content": content,
        "questionType": kind,
        "optionVos": options,
        "userAnswerVo": user_answer,
    }


class FakeClient:
    def __init__(self, questions, sheet=None, detail=None):
        self.questions = dict(questions)
        self.sheet = sheet if sheet is not None else [
            {"questionId": qid, "version": 1} for qid in questions
        ]
        self.detail = detail or {}
        self.calls = []
        self.submitted = False
        self.heartbeats = 0

    def _record(self, name, payload=None):
        self.calls.append((name, payload))

    def exam_open(self, payload):
        self._record("exam_open", payload)

    def exam_sheet(self, test_id, paper_id, *, all_parts):
        self._record("exam_sheet", {"all_parts": all_parts})
        return list(self.sheet)

    def exam_question(self, test_id, paper_id, question_id, version):
        self._record("exam_question", question_id)
        question = dict(self.questions[question_id])
        if self.submitted:
            question["userAnswerVo"] = [{"isCorrect": 1, "answer": ""}]
        return question

    def exam_save_answer(self, payload):
        self._record("exam_save_answer", payload)

    def exam_save_batch(self, payload):
        self._record("exam_save_batch", payload)

    def exam_heartbeat(self, test_id, paper_id, seconds):
        self.heartbeats += 1

    def exam_submit(self, payload, *, expect_body=True):
        self._record("exam_submit", {"payload": payload, "expect_body": expect_body})
        self.submitted = True

    def ai_exam_pull_paper(self, course_id, class_id, exam_test_id):
        self._record("ai_exam_pull_paper", exam_test_id)

    def ai_exam_detail(self, payload):
        self._record("ai_exam_detail", payload)
        return dict(self.detail)

    def names(self):
        return [name for name, _ in self.calls]

    def call(self, name):
        return [payload for called, payload in self.calls if called == name]


class FakeAI:
    def __init__(self, answers):
        self.answers = list(answers)
        self.asked = []

    def answer(self, question):
        self.asked.append(question)
        result = self.answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return {"answer": result, "explanation": ""}


class ConcurrentFakeAI:
    """Answers every question with 'B' while recording peak in-flight calls."""

    def __init__(self):
        self.lock = threading.Lock()
        self.in_flight = 0
        self.peak = 0
        self.overlap = threading.Event()
        self.asked = []

    def answer(self, question):
        with self.lock:
            self.asked.append(question)
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            if self.in_flight >= 2:
                self.overlap.set()
        self.overlap.wait(0.2)
        with self.lock:
            self.in_flight -= 1
        # Keep the task alive briefly so later questions are still queued.
        threading.Event().wait(0.01)
        return {"answer": "B", "explanation": ""}


class MapFakeAI:
    """Answers by question title so concurrent order does not matter."""

    def __init__(self, by_title):
        self.by_title = by_title
        self.lock = threading.Lock()

    def answer(self, question):
        with self.lock:
            result = self.by_title[question["title"]]
        if isinstance(result, Exception):
            raise result
        return {"answer": result, "explanation": ""}


def numbered_questions(count):
    questions = {}
    sheet = []
    for qid in range(1, count + 1):
        questions[qid] = raw_question(qid, content="Q%d" % qid)
        sheet.append({"questionId": qid, "version": 1})
    return questions, sheet


def homework_item():
    return {
        "name": "知识点 · 作业",
        "zhs": {"kind": "ai_homework", "courseId": 1, "classId": 2, "knowledgeId": 3,
                "examTestId": 11, "paperId": 22},
    }


def exam_item():
    return {
        "name": "期末考试",
        "zhs": {"kind": "ai_exam", "courseId": 1, "classId": 2, "examTestId": 11,
                "examPaperId": 22, "taskId": 7, "userId": "u1"},
    }


COURSE = {"courseName": "课程", "zhs": {"kind": "ai", "courseId": 1, "classId": 2}}


def runner(client, ai, auto_submit=True, **kwargs):
    kwargs.setdefault("heartbeat_interval", 3600)
    kwargs.setdefault("sleep", lambda seconds: None)
    kwargs.setdefault("rng", FixedRng())
    return ZHSAnswerRunner(client, ai, auto_submit=auto_submit, **kwargs)


class PrepareTest(unittest.TestCase):
    def test_image_urls_are_kept_for_the_model(self):
        raw = raw_question(1, content='概率为<img src="https://oss.example/p/q.png">',
                           options=[{"id": 1, "content": '<img src="https://oss.example/p/a.png?x=1">'},
                                    {"id": 2, "content": '<img src="http://oss.example/p/b.png">'}])
        prepared = prepare(raw, True)
        self.assertEqual(prepared["images"], {"q.png": "https://oss.example/p/q.png",
                                              "a.png": "https://oss.example/p/a.png?x=1"})
        self.assertIn("[图片:q.png]", prepared["public"]["title"])

    def test_download_images_rejects_non_images(self):
        def get(url, **kwargs):
            ok = url.endswith("ok.png")
            return Mock(status_code=200, iter_content=Mock(return_value=iter([b"x"])),
                        headers={"Content-Type": "image/png" if ok else "text/html"})
        self.assertEqual(download_images({"ok.png": "https://h/ok.png"}, get=get),
                         [("ok.png", "image/png", b"x")])
        self.assertIsNone(download_images({"ok.png": "https://h/ok.png", "bad": "https://h/bad"}, get=get))

    def test_single_choice(self):
        prepared = prepare(raw_question(1))
        self.assertEqual(prepared["public"]["type"], "单选题")
        self.assertEqual(prepared["public"]["options"][0], {"label": "A", "text": "1"})
        self.assertEqual(prepared["ids"], {"A": 101, "B": 102})
        self.assertEqual(encode(prepared, "B", fill_sep="#@#"), [102])

    def test_multiple_choice(self):
        prepared = prepare(raw_question(2, kind=2))
        self.assertEqual(prepared["public"]["type"], "多选题")
        self.assertEqual(encode(prepared, ["B", "A"], fill_sep="#@#"), [102, 101])

    def test_judgement(self):
        options = [{"id": 1, "content": "对"}, {"id": 2, "content": "错"}]
        prepared = prepare(raw_question(3, kind=14, options=options))
        self.assertEqual(prepared["public"]["type"], "单选题")
        self.assertEqual(encode(prepared, "A", fill_sep="#@#"), [1])

    def test_fill_blank(self):
        prepared = prepare(raw_question(4, kind=3, options=[{}, {}, {}]))
        self.assertEqual(prepared["public"]["type"], "填空题")
        self.assertEqual(prepared["blank_count"], 3)
        self.assertEqual(encode(prepared, [" x ", "y", "z"], fill_sep="#@#"), ["x#@#y#@#z"])
        self.assertEqual(encode(prepared, [" x ", "y", "z"], fill_sep="/"), ["x/y/z"])
        self.assertEqual(encode(prepare(raw_question(5, kind=3, options=[])), "a", fill_sep="/"),
                         ["a"])

    def test_media_and_errors(self):
        with self.assertRaises(ValueError):
            prepare(raw_question(6, content='看图<img src="x.png">'))
        with self.assertRaises(ValueError):
            prepare(raw_question(7, content=""))
        with self.assertRaisesRegex(ValueError, "暂不支持题型 5"):
            prepare(raw_question(8, kind=5))
        with self.assertRaises(ValueError):
            prepare(raw_question(9, options=[{"id": 1, "content": "only"}]))

    def test_encode_rejects_unknown_option(self):
        prepared = prepare(raw_question(10))
        with self.assertRaises(ValueError):
            encode(prepared, "C", fill_sep="#@#")
        with self.assertRaises(ValueError):
            encode(prepared, ["A", "A"], fill_sep="#@#")
        multi = prepare(raw_question(11, kind=2))
        with self.assertRaises(ValueError):
            encode(multi, [], fill_sep="#@#")


class ConcurrencyTest(unittest.TestCase):
    def test_ai_runs_concurrently_and_saves_in_order(self):
        questions, sheet = numbered_questions(6)
        client = FakeClient(questions, sheet=sheet)
        ai = ConcurrentFakeAI()
        result = runner(client, ai, max_workers=4).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted", result)
        self.assertGreater(ai.peak, 1)
        names = client.names()
        self.assertLessEqual(names.index("exam_save_answer"), names.index("exam_submit"))
        self.assertEqual(names.count("exam_save_answer"), 6)
        saved = client.call("exam_save_answer")
        self.assertEqual([item["questionId"] for item in saved], [1, 2, 3, 4, 5, 6])


    def test_one_failure_saves_nothing(self):
        questions, sheet = numbered_questions(4)
        client = FakeClient(questions, sheet=sheet)
        ai = MapFakeAI({"Q1": "B", "Q2": "B", "Q3": AIError("down"), "Q4": "B"})
        result = runner(client, ai, max_workers=4).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "ai_error")
        self.assertIn("第 3 题", result["message"])
        self.assertEqual(client.call("exam_save_answer"), [])
        self.assertNotIn("exam_submit", client.names())

    def test_earliest_failure_is_reported(self):
        questions, sheet = numbered_questions(4)
        client = FakeClient(questions, sheet=sheet)
        ai = MapFakeAI({"Q1": "B", "Q2": AIError("two"), "Q3": ValueError("three"), "Q4": "B"})
        result = runner(client, ai, max_workers=4).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "ai_error")
        self.assertIn("第 2 题", result["message"])
        self.assertEqual(client.call("exam_save_answer"), [])


    def test_cancel_event_raises_keyboard_interrupt(self):
        questions, sheet = numbered_questions(4)
        client = FakeClient(questions, sheet=sheet)
        cancel = threading.Event()

        class CancellingAI:
            def answer(self, question):
                cancel.set()
                return {"answer": "B", "explanation": ""}

        with self.assertRaises(KeyboardInterrupt):
            runner(client, CancellingAI(), max_workers=2,
                   cancel_event=cancel).run_paper(COURSE, homework_item(), 1)
        self.assertNotIn("exam_submit", client.names())


class FormulaReplayTest(unittest.TestCase):
    FORMULA = "https://image.zhihuishu.com/zhs/question-import/formula/202612/" + "a" * 32 + ".png"
    PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
        "AQUBAScY42YAAAAASUVORK5CYII="
    )

    def test_replay_formula_images_upscales_tiny_pngs(self):
        response = Mock(status_code=200, headers={"Content-Type": "image/png"})
        response.iter_content.return_value = [self.PNG]
        with patch("requests.Session.request", return_value=response):
            pictures = replay_formula_images({self.FORMULA.rsplit("/", 1)[-1]: self.FORMULA})
        width = int.from_bytes(pictures[0][2][16:20], "big")
        height = int.from_bytes(pictures[0][2][20:24], "big")
        self.assertGreaterEqual(width, 8)
        self.assertGreaterEqual(height, 8)

    def test_replay_formula_images_flattens_transparent_png_onto_white(self):
        # Imported equations can use the alpha channel for their glyphs. Sending
        # that RGBA bitmap directly makes a vision model see a transparent/black
        # block instead of the equation on a page.
        source = np.zeros((2, 2, 4), dtype=np.uint8)
        source[0, 0] = (0, 0, 0, 255)
        encoded_ok, encoded = cv2.imencode(".png", source)
        self.assertTrue(encoded_ok)

        _, mime, flattened = _enlarge_formula_png("transparent.png", "image/png", encoded.tobytes())
        image = cv2.imdecode(np.frombuffer(flattened, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        self.assertEqual(mime, "image/png")
        self.assertEqual(image.shape[2], 3)
        self.assertTrue(np.all(image[0, 0] < 16))
        self.assertTrue(np.all(image[-1, -1] > 239))

    def test_replay_formula_images_flattens_large_transparent_png_without_upscaling(self):
        source = np.zeros((96, 96, 4), dtype=np.uint8)
        encoded_ok, encoded = cv2.imencode(".png", source)
        self.assertTrue(encoded_ok)

        _, _, flattened = _enlarge_formula_png("large-transparent.png", "image/png", encoded.tobytes())
        image = cv2.imdecode(np.frombuffer(flattened, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        self.assertEqual(image.shape, (96, 96, 3))
        self.assertTrue(np.all(image == 255))

    def test_formula_question_retries_a_null_answer_without_random_fallback(self):
        raw = raw_question(1, content='<img src="%s">' % self.FORMULA)
        client = FakeClient({1: raw})
        replies = [None, "B"]
        ai = Mock()
        ai.answer.side_effect = lambda question, images=None: {
            "answer": replies.pop(0), "explanation": ""
        }
        result = runner(client, ai, fetch_images=lambda images: [(next(iter(images)), "image/png", self.PNG)]).run_paper(
            COURSE, exam_item(), 1)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(ai.answer.call_count, 2)


class PacingTest(unittest.TestCase):
    def test_fetch_and_save_sleeps(self):
        questions, sheet = numbered_questions(4)
        client = FakeClient(questions, sheet=sheet)
        sleeps = []
        rng = random.Random(0)
        result = runner(client, ConcurrentFakeAI(), max_workers=2,
                        sleep=sleeps.append, rng=rng).run_paper(
            COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted", result)
        # 4 题之间 3 次拿题 + 4 次保存之间 3 次
        self.assertEqual(len(sleeps), 6)
        self.assertTrue(all(0.5 <= value <= 1 for value in sleeps[:3]))
        self.assertTrue(all(1 <= value <= 2 for value in sleeps[3:]))

    def test_fast_pace_quarters_the_pauses(self):
        questions, sheet = numbered_questions(4)
        sleeps = []
        result = runner(FakeClient(questions, sheet=sheet), ConcurrentFakeAI(), max_workers=2, fast=True,
                        sleep=sleeps.append, rng=random.Random(0)).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(len(sleeps), 6)
        self.assertTrue(all(0.125 <= value <= 0.25 for value in sleeps[:3]))
        self.assertTrue(all(0.25 <= value <= 0.5 for value in sleeps[3:]))

    def test_ai_starts_while_the_rest_are_still_being_read(self):
        questions, sheet = numbered_questions(3)
        answering = threading.Event()

        class SlowLastRead(FakeClient):
            def exam_question(self, test_id, paper_id, question_id, version):
                if question_id == 3:  # the last read waits until the AI has picked up an earlier question
                    self.overlapped = answering.wait(2)
                return super().exam_question(test_id, paper_id, question_id, version)

        class AI:
            def answer(self, question):
                answering.set()
                return {"answer": "B", "explanation": ""}

        client = SlowLastRead(questions, sheet=sheet)
        result = runner(client, AI(), max_workers=2).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted", result)
        self.assertTrue(client.overlapped)


class LogTest(unittest.TestCase):
    def test_answer_logs_progress(self):
        client = FakeClient({1: raw_question(1)})
        with self.assertLogs("zhs.answer", "INFO") as captured:
            runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        text = "\n".join(captured.output)
        self.assertIn("AI 作答 1/", text)
        self.assertIn("已保存", text)


class HomeworkFlowTest(unittest.TestCase):
    def test_full_flow(self):
        client = FakeClient({1: raw_question(1), 2: raw_question(2, kind=2)})
        ai = FakeAI(["B", ["A", "B"]])
        result = runner(client, ai).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["correct"], 2)
        self.assertEqual(result["total"], 2)
        self.assertIn("答对 2/2", result["message"])
        self.assertEqual(client.names()[:2], ["exam_open", "exam_sheet"])
        self.assertFalse(client.call("exam_sheet")[0]["all_parts"])
        saved = client.call("exam_save_answer")
        self.assertEqual(saved[0]["questionId"], 1)
        self.assertEqual(saved[0]["answer"], "102")
        self.assertEqual(saved[1]["answer"], "101#@#102")
        self.assertIsNone(saved[0]["dataVos"])
        submit = client.call("exam_submit")[0]
        self.assertEqual(submit["payload"]["courseType"], 8)
        self.assertEqual(submit["payload"]["aiKnlowledgeId"], 3)

    def test_preview_does_not_submit(self):
        client = FakeClient({1: raw_question(1)})
        result = runner(client, FakeAI(["B"]), auto_submit=False).run_paper(
            COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "preview")
        self.assertNotIn("exam_submit", client.names())

    def test_unusable_answers_end_in_a_random_option_not_a_blank(self):
        # A blank held back the whole paper; a random option may still score.
        client = FakeClient({1: raw_question(1), 2: raw_question(2), 3: raw_question(3)})
        ai = FakeAI(["Z"] * 9)
        runner(client, ai).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(len(ai.asked), 9)  # three tries per question, the last two told to guess
        self.assertIn("必须作答", str(ai.asked[1]))
        saved = client.call("exam_save_answer")
        self.assertEqual(len(saved), 3)
        self.assertTrue(all(item["answer"] in {"101", "102"} for item in saved))

    def test_ai_error(self):
        client = FakeClient({1: raw_question(1)})
        result = runner(client, FakeAI([AIError("down")])).run_paper(
            COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "ai_error")
        self.assertNotIn("exam_submit", client.names())

    def test_malformed_json_regenerates_but_never_uses_the_partial_reply(self):
        for replies, expected in (([AIResponseError("不完整 JSON"), "B"], "submitted"),
                                  ([AIResponseError("不完整 JSON")] * 3, "ai_error")):
            with self.subTest(expected=expected):
                client = FakeClient({1: raw_question(1)})
                ai = FakeAI(replies)
                worker = runner(client, ai)
                result = worker.run_paper(COURSE, homework_item(), 1)
                self.assertEqual(result["status"], expected)
                self.assertEqual(worker.ai_retries, len(replies) - 1)
                self.assertEqual(len(ai.asked), len(replies))
                if expected == "ai_error":
                    self.assertEqual(result.get("failure_class"), "ai")
                    self.assertFalse(client.call("exam_save_answer") or client.submitted)

    def test_transient_retries_then_succeeds(self):
        client = FakeClient({1: raw_question(1)})
        ai = FakeAI([AITransientServiceError("busy"), AITransientServiceError("busy"), "B"])
        result = runner(client, ai).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(len(ai.asked), 3)

    def test_captcha_propagates(self):
        client = FakeClient({1: raw_question(1)})
        client.exam_open = lambda payload: (_ for _ in ()).throw(CaptchaRequired("captcha"))
        with self.assertRaises(CaptchaRequired):
            runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)


class ExamFlowTest(unittest.TestCase):
    def test_batches_and_detail_hidden(self):
        questions = {qid: raw_question(qid) for qid in range(1, 6)}
        client = FakeClient(questions, detail={"isLookAnswer": 0, "isAllowShowDetail": 0})
        ai = FakeAI(["B"] * 5)
        result = runner(client, ai, batch_size=2).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["status"], "submitted")
        self.assertNotIn("correct", result)
        self.assertIn("平台未开放答案", result["message"])
        names = client.names()
        self.assertLess(names.index("ai_exam_pull_paper"), names.index("exam_open"))
        self.assertTrue(client.call("exam_sheet")[0]["all_parts"])
        batches = client.call("exam_save_batch")
        self.assertEqual([len(batch["answerList"]) for batch in batches], [2, 2, 1])
        answer = batches[0]["answerList"][0]
        self.assertEqual(answer["questionType"], 1)
        self.assertEqual(answer["answer"], "102")
        self.assertIsNone(answer["dataVos"])
        submit = client.call("exam_submit")[0]
        self.assertFalse(submit["expect_body"])
        self.assertEqual(client.names().count("exam_question"), 5)

    def test_detail_visible_counts_correct(self):
        client = FakeClient({1: raw_question(1)}, detail={"isLookAnswer": 1})
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["correct"], 1)
        self.assertEqual(client.call("ai_exam_detail")[0]["studentId"], "u1")

    def test_submit_failure_is_unknown(self):
        client = FakeClient({1: raw_question(1)})
        client.exam_submit = lambda payload, *, expect_body=True: (_ for _ in ()).throw(
            PlatformUnavailable("down"))
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["status"], "submission_unknown")
        self.assertIn("未重试", result["message"])

    def test_open_failure_fails_only_this_paper(self):
        client = FakeClient({1: raw_question(1)})
        client.exam_open = lambda payload: (_ for _ in ()).throw(PlatformUnavailable("down"))
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "error")
        self.assertIn("打开试卷失败", result["message"])
        self.assertNotIn("exam_submit", client.names())

    def test_option_without_id_is_rejected(self):
        raw = raw_question(1)
        raw["optionVos"][0]["id"] = None
        with self.assertRaises(ValueError):
            prepare(raw)

    def test_empty_sheet(self):
        client = FakeClient({}, sheet=[])
        result = runner(client, FakeAI([])).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["status"], "error")


class CatalogTest(unittest.TestCase):
    def make_client(self):
        class CatalogClient:
            def __init__(self):
                self.basic = {"cakeThemeList": [{"knowledgeList": [
                    {"knowledgeId": 1, "knowledgeName": "知识点一"},
                    {"knowledgeId": 2, "knowledgeName": "知识点二"},
                ]}]}
                self.homework = {
                    1: {"examTestId": 11, "paperId": 22, "highMasteryScore": 100},
                    2: {"examTestId": 0, "paperId": 22, "highMasteryScore": 0},
                }
                self.tasks = [
                    {"taskType": 1, "taskName": "期末", "examTestId": 5, "examPaperId": 6,
                     "id": 7, "userId": "u1", "startTime": "a", "endTime": "b", "score": 10},
                    {"taskType": 1, "taskName": "缺 ID", "examTestId": None,
                     "examPaperId": 6, "id": 8, "userId": "u1"},
                ]
                self.fail_basic = False
                self.fail_tasks = False

            def ai_course_basic(self, course_id, class_id):
                if self.fail_basic:
                    raise PlatformUnavailable("down")
                return self.basic

            def ai_homework_info(self, course_id, class_id, knowledge_id):
                return self.homework[knowledge_id]

            def ai_exam_tasks(self, course_id):
                if self.fail_tasks:
                    raise PlatformUnavailable("down")
                return self.tasks

        return CatalogClient()

    def test_knowledge_points_are_read_side_by_side_and_listed_in_order(self):
        client = self.make_client()
        second_read = threading.Event()
        read = client.ai_homework_info

        def info(course_id, class_id, knowledge_id):
            if knowledge_id == 1:
                second_read.wait(2)  # finishes only once the second point is being read too
            else:
                second_read.set()
            return read(course_id, class_id, knowledge_id)

        client.ai_homework_info = info
        start = time.monotonic()
        names = [item["name"] for _, item, category in catalog(client, COURSE) if category == 1]
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(names, ["知识点一 · 作业"])  # 知识点二 has no paper id and is skipped

    def test_entries(self):
        entries = catalog(self.make_client(), COURSE)
        self.assertEqual([category for _, _, category in entries], [1, 2])
        homework = entries[0][1]
        self.assertEqual(homework["name"], "知识点一 · 作业")
        self.assertEqual(homework["score"], 100)
        self.assertEqual(homework["_completion_status"], "submitted")
        self.assertEqual(homework["zhs"]["kind"], "ai_homework")
        exam = entries[1][1]
        self.assertEqual(exam["score"], 10)
        self.assertEqual(exam["startTime"], "a")
        self.assertEqual(exam["zhs"]["taskId"], 7)
        for _, item, _ in entries:
            self.assertNotIn("typeId", item)
            self.assertNotIn("status", item)

    def test_full_mark_homework_is_closed_and_the_rest_can_be_redone(self):
        client = self.make_client()
        client.homework[2] = {"examTestId": 12, "paperId": 23, "highMasteryScore": 96}
        client.basic["cakeThemeList"][0]["knowledgeList"].append({"knowledgeId": 3, "knowledgeName": "知识点三"})
        client.homework[3] = {"examTestId": 13, "paperId": 24, "highMasteryScore": 0}
        full, partial, fresh = [item for _, item, category in catalog(client, COURSE) if category == 1]
        self.assertEqual(full["_unavailable"][0], "已满分")
        self.assertNotIn("_redo", full)
        self.assertTrue(partial["_redo"])
        self.assertIn("当前 96 分", partial["_hint"])
        self.assertNotIn("_unavailable", partial)
        self.assertEqual(fresh["_completion_status"], "not_started")
        self.assertNotIn("_redo", fresh)

    def test_partial_failure(self):
        client = self.make_client()
        client.fail_basic = True
        entries = catalog(client, COURSE)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][2], 2)

    def test_both_fail(self):
        client = self.make_client()
        client.fail_basic = True
        client.fail_tasks = True
        with self.assertRaises(PlatformUnavailable):
            catalog(client, COURSE)


if __name__ == "__main__":
    unittest.main()


class ImageQuestionTest(unittest.TestCase):
    def test_images_become_named_placeholders_only_when_allowed(self):
        raw = raw_question(1, content='看图<img src="https://x.test/a/fig1.png?v=2">选择')
        with self.assertRaises(ValueError):
            prepare(raw)
        prepared = prepare(raw, allow_images=True)
        self.assertIn("[图片:fig1.png]", prepared["public"]["title"])
        options = [{"id": 1, "content": '<img src="/p/one.png">'}, {"id": 2, "content": '<img src="/p/two.png">'}]
        texts = [o["text"] for o in prepare(raw_question(2, options=options), allow_images=True)["public"]["options"]]
        self.assertEqual(texts, ["[图片:one.png]", "[图片:two.png]"])

    FORMULA_ROOT = "https://image.zhihuishu.com/zhs/question-import/formula/202502/"
    PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
                           "AQUBAScY42YAAAAASUVORK5CYII=")

    def test_exam_formula_in_stem_and_option_reaches_vision_in_order(self):
        first, second = "a" * 32 + ".png", "b" * 32 + ".png"
        raw = raw_question(1, content=f'量 <img src="{self.FORMULA_ROOT}{first}"> 的单位？',
                           options=[{"id": 7, "content": "米"},
                                    {"id": 9, "content": f'<img src="{self.FORMULA_ROOT}{second}">'}])
        images = [(first, "image/png", self.PNG), (second, "image/png", self.PNG)]
        fetch = Mock(return_value=images)
        ai = Mock()
        ai.answer.return_value = {"answer": "B", "explanation": ""}
        client = FakeClient({1: raw})
        result = runner(client, ai, fetch_images=fetch, auto_submit=False).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["status"], "preview", result)
        fetch.assert_called_once_with({first: self.FORMULA_ROOT + first, second: self.FORMULA_ROOT + second})
        question = ai.answer.call_args.args[0]
        self.assertIn(f"[图片:{first}]", question["title"])
        self.assertEqual(question["options"][1]["text"], f"[图片:{second}]")
        self.assertEqual(ai.answer.call_args.kwargs["images"], images)
        self.assertEqual(client.call("exam_save_batch")[0]["answerList"][0]["answer"], "9")

    def test_unavailable_exam_formula_stops_without_asking_or_saving(self):
        raw = raw_question(1, content=f'<img src="{self.FORMULA_ROOT}{"a" * 32}.png">')
        client = FakeClient({1: raw})
        name = "a" * 32 + ".png"
        for pictures in (None, [], [(name, "text/html", b"login")],
                         [(name, "image/png", b"login")], [(name, "image/png", self.PNG[:-12])]):
            with self.subTest(pictures=pictures):
                ai = Mock()
                result = runner(client, ai, fetch_images=lambda _: pictures).run_paper(COURSE, exam_item(), 2)
                self.assertEqual(result.get("failure_class"), "transient", result)
                self.assertIn("公式图片", result["message"])
                ai.answer.assert_not_called()
                self.assertFalse(client.call("exam_save_batch") or client.submitted)

    def test_formula_does_not_admit_question_with_an_additional_attachment(self):
        raw = raw_question(1, content=f'<img src="{self.FORMULA_ROOT}{"a" * 32}.png">')
        raw["dataFileVos"] = [{"name": "audio.mp3"}]
        with self.assertRaisesRegex(ValueError, "人工处理"):
            prepare(raw)

    def test_model_abstaining_on_exam_formula_does_not_guess(self):
        name = "a" * 32 + ".png"
        client = FakeClient({1: raw_question(1, content=f'<img src="{self.FORMULA_ROOT}{name}">')})
        ai = Mock()
        ai.answer.return_value = {"answer": None, "explanation": "看不清公式"}
        result = runner(client, ai, fetch_images=lambda _: [(name, "image/png", self.PNG)]).run_paper(
            COURSE, exam_item(), 2)
        self.assertEqual(result.get("failure_class"), "ai", result)
        self.assertFalse(client.call("exam_save_batch") or client.submitted)

    def test_exam_refuses_unrecognised_images_in_a_formula_question(self):
        formula = self.FORMULA_ROOT + "a" * 32 + ".png"
        for url in (formula.replace("https:", "http:"), formula.replace(".com/", ".com.other/"),
                    formula.replace("formula/", "attachment/"), formula + "?redirect=1"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "人工处理"):
                prepare(raw_question(1, content=f'<img src="{formula}"><img src="{url}">'))

    def test_inline_drawing_with_formula_is_still_manual(self):
        url = self.FORMULA_ROOT + "a" * 32 + ".png"
        with self.assertRaisesRegex(ValueError, "人工处理"):
            prepare(raw_question(1, content=f'<img src="{url}"><svg><path d="M5 5"/></svg>'))

    def test_exported_equation_only_accepts_the_exact_png_path(self):
        url = ("https://hike-export.oss-cn-hangzhou.aliyuncs.com/paper/dev/20260905/"
               "00000000-1111-2222-3333-444444444444.png")
        self.assertTrue(prepare(raw_question(1, content=f'<img src="{url}">'))["require_images"])
        for invalid in (url.replace("https:", "http:"), url.replace(".com/", ".com.other/"),
                        url.replace("dev/", "other/"), url.replace("20260905", "202609"),
                        url.replace("3333-", ""), url + "?token=x", url + "#fragment"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "人工处理"):
                prepare(raw_question(1, content=f'<img src="{invalid}">'))

    def test_audio_is_still_rejected(self):
        with self.assertRaises(ValueError):
            prepare(raw_question(1, content='<audio src="a.mp3"></audio>听'), allow_images=True)

    def test_ai_homework_answers_image_questions_but_exam_does_not(self):
        raw = raw_question(1, content='看图<img src="/fig.png">')
        client = FakeClient({1: raw})
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "submitted", result)
        client = FakeClient({1: raw})
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(result["status"], "error")


class AiCourseObservabilityTest(unittest.TestCase):
    def test_ai_course_unsupported_question_attaches_adaptation_finding_with_snapshot(self):
        raw = {
            "id": 101,
            "content": "<p>请上传作品附件</p>",
            "questionType": {"id": 9, "name": "附件上传题"},
            "token": "tok-secret",
        }
        client = FakeClient({101: raw})
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["failure_class"], "adaptation")
        findings = result.get("findings") or []
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["reason_key"], "qtype:9")
        ev = findings[0]["evidence"]
        self.assertEqual(ev["stage"], "parse_question")
        self.assertEqual(ev["question_no"], "1")
        self.assertEqual(ev["type_id"], 9)
        self.assertEqual(ev["type_name"], "附件上传题")
        self.assertEqual(ev["snapshot"]["token"], "[hidden]")

    def test_ai_course_unsupported_question_carries_a_replayable_fixture(self):
        from tools.save_fixture import replay

        raw = {"id": 101, "content": "<p>请上传作品附件</p>", "questionType": {"id": 9, "name": "附件上传题"}, "optionVos": []}
        result = runner(FakeClient({101: raw}), FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        fx = result["findings"][0]["evidence"]["fixture"]
        self.assertEqual((fx["parser"], fx["question"]["id"]), ("zhs.exam", 101))
        with self.assertRaisesRegex(ValueError, "暂不支持题型"):
            replay(fx)

    @staticmethod
    def _bad(qid, kind, name):
        return {"id": qid, "content": "<p>第 %d 题题干</p>" % qid, "questionType": {"id": kind, "name": name}, "optionVos": []}

    def test_ai_course_reads_the_whole_paper_and_reports_every_problem_at_once(self):
        questions = {1: raw_question(1), 2: self._bad(2, 5, "连线题"), 3: raw_question(3, content="第三题？"),
                     4: self._bad(4, 7, "排序题"), 5: self._bad(5, 5, "连线题")}
        client = FakeClient(questions)
        ai = FakeAI(["B"] * 5)
        paper_runner = runner(client, ai)
        result = paper_runner.run_paper(COURSE, homework_item(), 1)
        self.assertEqual((result["status"], result["failure_class"]), ("error", "adaptation"))
        # Every question read goes with the report, so a fix can be replayed against the whole paper.
        from core.observability.runs import normalize_paper
        from web.replay import replay_paper
        self.assertEqual([q["id"] for q in paper_runner.capture["questions"]], [1, 2, 3, 4, 5])
        replayed = replay_paper(normalize_paper(dict(paper_runner.capture, name="作业")))
        self.assertEqual((replayed["ok"], [row["no"] for row in replayed["failed"]]), (2, [2, 4, 5]))
        self.assertEqual(client.call("exam_question"), [1, 2, 3, 4, 5])
        self.assertEqual([(f["reason_key"], f["evidence"]["question_no"]) for f in result["findings"]],
                         [("qtype:5", "2、5"), ("qtype:7", "4")])
        self.assertEqual(result["message"], "第 2、5 题：暂不支持题型 5；第 4 题：暂不支持题型 7")
        self.assertEqual([f["evidence"]["fixture"]["question"]["id"] for f in result["findings"]], [2, 4])
        self.assertFalse(any("第三题" in str(q) for q in ai.asked))  # nothing after the first bad question
        self.assertFalse(client.call("exam_save_answer") or client.call("exam_save_batch") or client.submitted)

    def test_ai_course_scan_stops_at_a_failed_read_and_still_reports_what_it_found(self):
        client = FakeClient({1: self._bad(1, 5, "连线题"), 2: raw_question(2), 3: raw_question(3)})
        read = client.exam_question

        def flaky(test_id, paper_id, question_id, version):
            if question_id == 2:
                raise PlatformUnavailable("智慧树返回 HTTP 503，请稍后重试")
            return read(test_id, paper_id, question_id, version)
        client.exam_question = flaky
        result = runner(client, FakeAI(["B"] * 3)).run_paper(COURSE, homework_item(), 1)
        self.assertEqual((result["status"], result["failure_class"]), ("error", "adaptation"))
        self.assertEqual([f["reason_key"] for f in result["findings"]], ["qtype:5"])
        self.assertIn("第 2 题读取失败（智慧树返回 HTTP 503，请稍后重试），之后的题未检查", result["message"])
        self.assertEqual(client.call("exam_question"), [1])

    def test_ai_course_transient_and_ai_failure_classification_and_summary(self):
        # exam_question raises PlatformUnavailable -> error + transient (no findings)
        client = FakeClient({1: raw_question(1)})
        client.exam_question = lambda *a: (_ for _ in ()).throw(PlatformUnavailable("503"))
        res = runner(client, FakeAI(["B"])).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure_class"], "transient")
        self.assertNotIn("findings", res)

        # exam_submit raises PlatformUnavailable -> submission_unknown + transient
        client = FakeClient({1: raw_question(1)})
        client.exam_submit = lambda *a, **kw: (_ for _ in ()).throw(PlatformUnavailable("timeout"))
        res = runner(client, FakeAI(["B"])).run_paper(COURSE, exam_item(), 2)
        self.assertEqual(res["status"], "submission_unknown")
        self.assertEqual(res["failure_class"], "transient")

        # AIError -> ai_error + ai
        client = FakeClient({1: raw_question(1)})
        res = runner(client, FakeAI([AIError("bad key")])).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(res["status"], "ai_error")
        self.assertEqual(res["failure_class"], "ai")

        # Transient AI retries counted in paper summary
        client = FakeClient({1: raw_question(1)})
        ai = FakeAI([AITransientServiceError("busy"), AITransientServiceError("busy"), "B"])
        with self.assertLogs("zhs.answer", "INFO") as captured:
            res = runner(client, ai).run_paper(COURSE, homework_item(), 1)
        self.assertEqual(res["status"], "submitted")
        lines = [line for line in captured.output if "汇总：" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("共 1 题（记忆复用 0 / AI 1 / 重试 2 / 兜底 0）", lines[0])
