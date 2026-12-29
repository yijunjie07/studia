import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from core.settings import SettingsStore
from web.qa import ask_texts
from web.server import JOBS, HttpError, Studia, drain

ROW = {"courseName": "新一代信息技术导论", "zhs": {"kind": "shared", "courseId": 1000091138, "recruitId": 444872}}
LONG = "这是一段足够长的回答，讲清楚了概念和它的用途。" * 3
DRAFT = "边缘计算和云计算各自适合什么样的业务场景？"


class FakeBridge:
    """Stands in for QaBridge: a board with questions by answer count; records what gets posted."""

    def __init__(self, board=None):
        self.board = board or [{"id": 1, "content": "分层架构为什么能让系统更容易维护？", "answers": 1},
                               {"id": 2, "content": "边缘计算和云计算在工厂里应该怎样分工？", "answers": 0},
                               {"id": 3, "content": "物联网设备的安全为什么总是难以保障？", "answers": 5}]
        self.published, self.asked = [], []

    def __enter__(self): return self
    def __exit__(self, *exc): pass

    def questions(self, max_answers=1, limit=10, **_):
        return [dict(q) for q in self.board if q["answers"] <= max_answers][:limit]

    def publish(self, qid, text):
        self.published.append((qid, text))
        return 9000 + qid

    def ask(self, text):
        self.asked.append(text)
        return 7000 + len(self.asked)


class WebQaTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = self.app.platforms["zhs"]
        platform.rows, platform.client = [ROW], Mock(access_token="[]")
        self.app._ai = Mock(return_value=Mock(answer=Mock(return_value={"answer": LONG})))
        self.addCleanup(drain, 5)

    def run_job(self, body, bridge):
        with patch("web.qa.QaBridge", return_value=bridge), patch("web.qa.QA_PACE", (0, 0)), \
                patch("web.qa.ASK_PACE", (0, 0)):
            self.app.start_job(dict(body, platform="zhs", course="shared-1000091138"))
            deadline = time.time() + 5
            while self.app.jobs and time.time() < deadline:
                time.sleep(0.05)
        return self.app.history[0]

    def test_parallel_score_and_qa_reads_share_the_platform_request(self):
        platform = self.app.platforms["zhs"]
        entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
        def read_score(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"interactive": 10, "qa": {"questions": 10, "answers": 20, "qualified": 5}}
        platform.client.score_earned.side_effect = read_score
        def read_posts():
            second_started.set()
            return self.app.qa.posts("zhs", "shared-1000091138")
        with ThreadPoolExecutor(max_workers=2) as pool:
            score = pool.submit(self.app.courses.score, "zhs", "shared-1000091138")
            self.assertTrue(entered.wait(2))
            posts = pool.submit(read_posts)
            self.assertTrue(second_started.wait(2))
            time.sleep(0.1)
            release.set()
            self.assertEqual(score.result()["earned"]["interactive"], 10)
            self.assertEqual(posts.result()["room"]["ask"], 0)
        self.assertEqual(platform.client.score_earned.call_count, 1)

    def test_failed_shared_score_read_can_be_retried(self):
        platform = self.app.platforms["zhs"]
        platform.client.score_earned.side_effect = [RuntimeError("读取失败"), {"qa": {"questions": 1, "answers": 0}}]
        with self.assertRaisesRegex(RuntimeError, "读取失败"):
            self.app.courses.score("zhs", "shared-1000091138")
        self.assertEqual(self.app.qa.posts("zhs", "shared-1000091138")["room"]["ask"], 5)
        self.assertEqual(platform.client.score_earned.call_count, 2)

    def test_history_filters_other_offerings_and_keeps_older_records_without_recruit(self):
        qa = self.app.qa
        for recruit in (None, 444872, 111):
            qa._record_post(1000091138, "answer", "q", "a", 1, recruit=recruit)
        posts = qa.posts("zhs", "shared-1000091138")["posts"]
        self.assertEqual([post.get("recruit") for post in posts], [444872, None])

    def test_score_finishing_after_logout_does_not_restore_the_old_cache(self):
        platform = self.app.platforms["zhs"]
        entered, release = threading.Event(), threading.Event()
        def read():
            entered.set()
            self.assertTrue(release.wait(3))
            return {"qa": {"questions": 10}}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.app.courses.cached, platform, ("earned", 1000091138), False, read)
            self.assertTrue(entered.wait(2))
            self.app.drop(platform)
            release.set()
            pending.result()
        self.assertNotIn(("earned", 1000091138), platform.cache)

    def test_fresh_score_is_not_overwritten_by_an_older_inflight_read(self):
        platform = self.app.platforms["zhs"]
        entered, release = threading.Event(), threading.Event()
        key = ("earned", 1000091138)
        def old_score():
            entered.set()
            self.assertTrue(release.wait(3))
            return 9
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.app.courses.cached, platform, key, False, old_score)
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.app.courses.cached(platform, key, True, lambda: 10), 10)
            release.set()
            self.assertEqual(pending.result(), 9)
        self.assertEqual(platform.cache[key][1], 10)

    def test_fresh_score_finishing_after_logout_does_not_restore_the_old_cache(self):
        platform = self.app.platforms["zhs"]
        entered, release = threading.Event(), threading.Event()
        key = ("earned", 1000091138)
        def old_score():
            entered.set()
            self.assertTrue(release.wait(3))
            return 9
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.app.courses.cached, platform, key, True, old_score)
            self.assertTrue(entered.wait(2))
            self.app.drop(platform)
            release.set()
            self.assertEqual(pending.result(), 9)
        self.assertNotIn(key, platform.cache)

    def test_newer_fresh_score_wins_when_refreshes_finish_out_of_order(self):
        platform = self.app.platforms["zhs"]
        entered, release = threading.Event(), threading.Event()
        key = ("earned", 1000091138)
        def old_score():
            entered.set()
            self.assertTrue(release.wait(3))
            return 9
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.app.courses.cached, platform, key, True, old_score)
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.app.courses.cached(platform, key, True, lambda: 10), 10)
            release.set()
            self.assertEqual(pending.result(), 9)
        self.assertEqual(platform.cache[key][1], 10)

    def test_unanswered_questions_go_first_and_every_post_is_listed(self):
        bridge = FakeBridge()
        job = self.run_job({"type": "qa", "limit": 2}, bridge)
        self.assertEqual(job["state"], "done")
        self.assertEqual([qid for qid, _ in bridge.published], [2, 1])
        posts = self.app.qa.posts("zhs", "shared-1000091138")["posts"]
        self.assertEqual([(p["kind"], p["question"]) for p in posts], [("answer", "分层架构为什么能让系统更容易维护？"), ("answer", "边缘计算和云计算在工厂里应该怎样分工？")])
        self.assertEqual(posts[0]["text"], LONG)

    def test_asking_publishes_the_reviewed_texts(self):
        bridge = FakeBridge()
        job = self.run_job({"type": "ask", "texts": ["  请问 TCP 三次握手为什么不能是两次？ ", "云计算和边缘计算各适合什么场景？"]}, bridge)
        self.assertEqual(job["state"], "done")
        self.assertEqual(bridge.asked, ["TCP 三次握手为什么不能是两次？", "云计算和边缘计算各适合什么场景？"])
        self.assertEqual(job["summary"], "发布了 2 条提问")  # not to be mistaken for the answering job
        self.assertEqual(self.app.qa.posts("zhs", "shared-1000091138")["posts"][0]["kind"], "ask")

    def test_ask_texts_are_checked(self):
        for bad in ({}, {"texts": []}, {"texts": ["太短？"]}, {"texts": [DRAFT] * 6},
                    {"texts": ["云计算好吗？"]}, {"texts": ["物联网安全为什么难做？？"]}):
            with self.assertRaises(HttpError):
                ask_texts(bad)
        self.assertEqual(ask_texts({"texts": [DRAFT, DRAFT]}), [DRAFT])

    def test_draft_writes_one_question_at_a_time_from_the_quiet_threads(self):
        ai = Mock(answer=Mock(return_value={"answer": "边缘计算和云计算各自适合什么样的业务场景？"}))
        self.app._ai = Mock(return_value=ai)
        with patch("web.qa.QaBridge", return_value=FakeBridge()) as bridge:
            first = self.app.qa.draft("zhs", {"course": "shared-1000091138"})
            again = self.app.qa.draft("zhs", {"course": "shared-1000091138", "have": first["questions"]})
        self.assertEqual(first["questions"], ["边缘计算和云计算各自适合什么样的业务场景？"])
        self.assertEqual(again["questions"], [])  # the one the page already has is not repeated
        prompt = ai.answer.call_args.args[0]["title"]
        self.assertIn("边缘计算和云计算在工厂里应该怎样分工？", prompt)
        self.assertIn("边缘计算和云计算各自适合什么样的业务场景？", prompt)  # shown to the model so it writes something else
        self.assertNotIn("物联网设备的安全为什么总是难以保障？", prompt)
        self.assertEqual(bridge.call_count, 1)  # the board is read once, not per question
        self.assertFalse(JOBS)

    def test_daily_limit_and_cap_hold_back_jobs(self):
        for n in range(10):  # ten answers already posted today
            self.app.qa._record_post(1000091138, "answer", "q", "a", n)
        with self.assertRaises(HttpError) as refused:
            self.app.start_job({"platform": "zhs", "course": "shared-1000091138", "type": "qa", "limit": 5})
        self.assertIn("明天再来", str(refused.exception))
        self.app.platforms["zhs"].client.score_earned.return_value = {"qa": {"questions": 8, "answers": 0}}
        self.app.platforms["zhs"].cache.clear()  # the score the first try read
        room = self.app.qa.posts("zhs", "shared-1000091138")["room"]
        self.assertEqual((room["ask"], room["answer"]), (2, 0))  # 10 questions score, 8 already count
        with self.assertRaises(HttpError) as refused:
            self.app.start_job({"platform": "zhs", "course": "shared-1000091138", "type": "ask", "texts": [DRAFT, LONG[:20] + "为什么？", "云计算的弹性扩展为什么会让成本难以预估？"]})
        self.assertIn("还能发 2 条", str(refused.exception))
        self.assertFalse(JOBS)

    def test_caps_explain_that_only_the_quantity_scores_are_full(self):
        self.app.platforms["zhs"].client.score_earned.return_value = {"qa": {"questions": 10, "answers": 20, "received": 31}}
        room = self.app.qa.posts("zhs", "shared-1000091138")["room"]
        self.assertEqual((room["ask"], room["answer"]), (0, 5))
        self.assertIn("提问数量分", room["why"]["ask"])
        self.assertIn("有效回答", room["why"]["ask"])
        self.assertIn("回答数量分", room["why"]["answer"])
        with self.assertRaises(HttpError) as refused:
            self.app.start_job({"platform": "zhs", "course": "shared-1000091138", "type": "ask", "texts": [DRAFT]})
        self.assertIn("提问数量分", str(refused.exception))
        # Once 5 answers are posted today after reaching full score, answering stops until tomorrow.
        for n in range(5):
            self.app.qa._record_post(1000091138, "answer", "q", "a", 100 + n)
        room_done = self.app.qa.posts("zhs", "shared-1000091138")["room"]
        self.assertEqual(room_done["answer"], 0)
        with self.assertRaises(HttpError) as refused_qa:
            self.app.start_job({"platform": "zhs", "course": "shared-1000091138", "type": "qa", "limit": 1})
        self.assertIn("明天再来", str(refused_qa.exception))

    def test_answers_before_full_allow_10_daily_without_stopping_at_20(self):
        self.app.platforms["zhs"].client.score_earned.return_value = {"qa": {"questions": 0, "answers": 18}}
        room = self.app.qa.posts("zhs", "shared-1000091138")["room"]
        self.assertEqual(room["answer"], 10)

    def test_drafting_waits_for_slow_models_without_testing_first(self):
        config = Mock(timeout=120, api_format="chat_completions")
        self.app.store.ai_config = Mock(return_value=config)
        with patch("web.server.replace", side_effect=lambda c, **kw: kw) as copied, \
                patch("web.server.AIClient") as client:
            Studia._ai(self.app, "", timeout=300)
        self.assertEqual(copied.call_args.kwargs["timeout"], 300)
        client.return_value.check_connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
