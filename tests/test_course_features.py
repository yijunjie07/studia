import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from core.settings import SettingsStore
from web.platforms import course_features
from web.server import HttpError, Studia
from zhs.api import ZHSApi

SHARED = {"courseName": "新一代信息技术导论", "zhs": {"kind": "shared", "courseId": 1000091138, "recruitId": 444872, "secret": "s1"}}
MOOC_LIKE = {"courseName": "通信基础与计算机网络", "zhs": {"kind": "shared", "courseId": 1000153421, "recruitId": 476565, "secret": "s2"}}
AI = {"courseName": "通信基础与计算机网络2026年秋冬学期", "zhs": {"kind": "ai", "courseId": 3, "classId": 9}}
# The two rules read from the live 成绩分析 page on 2026-11-03.
EARNS = {"progress": 20, "habit": 20, "interactive": 10, "knowledge": 0, "test": 10, "meet": 0, "final": 40}
NEITHER = {"progress": 40, "habit": 0, "interactive": 0, "knowledge": 0, "test": 20, "meet": 0, "final": 40}


class CourseFeaturesTest(unittest.TestCase):
    def test_review_and_qa_follow_the_assessment_rule(self):
        self.assertEqual(course_features("zhs", SHARED, EARNS),
                         {"study": True, "answer": True, "review": True, "qa": True})
        self.assertEqual(course_features("zhs", MOOC_LIKE, NEITHER),
                         {"study": True, "answer": True, "review": False, "qa": False})
        # An unreadable rule narrows nothing beyond the course kind.
        self.assertEqual(course_features("zhs", SHARED, None),
                         {"study": True, "answer": True, "review": True, "qa": True})
        self.assertEqual(course_features("zhs", AI, None),
                         {"study": True, "answer": True, "review": False, "qa": False})
        self.assertEqual(course_features("mooc", {"courseName": "英语"}, None),
                         {"study": True, "answer": True, "review": False, "qa": False})

    def test_score_shares_reads_the_rule(self):
        api = ZHSApi()
        api._request = Mock(return_value={"scoreAssessRuleDto": {
            "progressScoreShare": 20, "learnedHabitScoreShare": 20, "learnedInteractiveScoreShare": 10,
            "learnedKnowledgeScoreShare": 0, "examScoreShare": 10, "meetCourseScoreShare": None, "finalExamScoreShare": 40}})
        self.assertEqual(api.score_shares(1000091138, 444872), EARNS)
        self.assertEqual(api._request.call_args.kwargs["data"]["recruitId"], 444872)

    def test_score_earned_gathers_each_share(self):
        api = ZHSApi()
        replies = {"loadStuLearnReport/": {"ssd": {"courseScore": "20", "examScore": "9", "bbsScore": "0", "meetScore": "0",
                                                    "finalScore": "0", "usualScore": "29", "totalScore": "38"}},
                   "loadStuHabit/": {"learnedHabitScore": 9, "learnedHabitTotalScore": 20},
                   "loadCourseForum/": {"learnedInteractiveScore": None, "learnedInteractiveTotalScore": 10}}
        api._request = Mock(side_effect=lambda method, url, **kw: replies[url.rsplit("/stuLearnReportNew/", 1)[1]])
        self.assertEqual(api.score_earned(1000091138, 444872), {"progress": 20, "habit": 9, "interactive": 0, "knowledge": 0,
                                                                "test": 9, "meet": 0, "final": 0, "usual": 29, "total": 38,
                                                                "qa": {"answers": 0, "questions": 0, "received": 0, "qualified": None}})

    def test_score_earned_reads_knowledge_from_bbs_score(self):
        api = ZHSApi()
        for ssd, expected in (
            ({"bbsScore": 18, "courseScore": 20, "examScore": 9, "finalScore": 30, "meetScore": 0, "usualScore": 44, "totalScore": 83}, 18.0),
            ({"bbsScore": "12.5"}, 12.5),
            ({"bbsScore": None}, 0.0),
            ({}, 0.0),
            ({"bbsScore": -2}, 0.0),
        ):
            replies = {"loadStuLearnReport/": {"ssd": ssd}, "loadStuHabit/": {}, "loadCourseForum/": {}}
            api._request = Mock(side_effect=lambda method, url, **kw: replies[url.rsplit("/stuLearnReportNew/", 1)[1]])
            with self.subTest(ssd=ssd):
                self.assertEqual(api.score_earned(1000091138, 444872)["knowledge"], expected)

    def test_qualified_questions_use_platform_count_and_preserve_unknown(self):
        api = ZHSApi()
        replies = {"loadStuLearnReport/": {"ssd": {}}, "loadStuHabit/": {},
                   "loadCourseForum/": {"qaStatisticsMap": {"myInteractionDto": {
                       "getAnswer": 39, "vqHaveVaAllAmount": 1, "vqHotAmount": 0}}}}
        api._request = Mock(side_effect=lambda method, url, **kw: replies[url.rsplit("/stuLearnReportNew/", 1)[1]])
        mine = replies["loadCourseForum/"]["qaStatisticsMap"]["myInteractionDto"]
        for raw, expected in ((1, 1), (0, 0), ("3", 3), (None, None), (-1, None), (1.5, None), (True, None)):
            with self.subTest(raw=raw):
                mine["vqHaveVaAllAmount"] = raw
                qa = api.score_earned(1000091138, 444872)["qa"]
                self.assertEqual((qa.get("qualified"), qa["received"]), (expected, 39))

    def test_course_list_carries_features_and_jobs_outside_them_are_refused(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        platform.client = Mock()
        platform.client.my_course_list.return_value = {"rows": [SHARED, MOOC_LIKE, AI]}
        platform.client.score_shares.side_effect = lambda cid, rid: EARNS if cid == 1000091138 else NEITHER
        courses = {c["id"]: c for c in app.courses.list("zhs")["courses"]}
        self.assertEqual(courses["shared-1000091138"]["features"]["qa"], True)
        self.assertEqual(courses["shared-1000153421"]["shares"], NEITHER)
        self.assertEqual(courses["shared-1000153421"]["features"]["review"], False)
        self.assertIsNone(courses["ai-3"]["shares"])
        with self.assertRaises(HttpError) as refused:
            app.start_job({"platform": "zhs", "type": "review", "course": "shared-1000153421"})
        self.assertIn("学习习惯分", str(refused.exception))
        with self.assertRaises(HttpError):
            app.start_job({"platform": "zhs", "type": "qa", "course": "shared-1000153421"})

    def test_a_rule_that_cannot_be_read_keeps_the_course_usable(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        platform.client = Mock()
        platform.client.my_course_list.return_value = {"rows": [SHARED]}
        platform.client.score_shares.side_effect = RuntimeError("timeout")
        (course,) = app.courses.list("zhs")["courses"]
        self.assertEqual((course["shares"], course["features"]["review"]), (None, True))

    def test_shared_offerings_and_ai_classes_keep_separate_routes_and_scores(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        client = platform.client = Mock()
        other = dict(SHARED, zhs=dict(SHARED["zhs"], recruitId=33, secret="s3"))
        rows = [SHARED, other, AI, dict(AI, zhs=dict(AI["zhs"], classId=10))]
        client.my_course_list.return_value = {"rows": rows}
        client.score_shares.side_effect = lambda cid, rid: NEITHER if rid == 33 else EARNS
        client.score_earned.side_effect = lambda cid, rid: {"total": 42 if rid == 33 else 80}
        found = app.courses.list("zhs")["courses"]
        self.assertEqual(len({c["id"] for c in found}), 4)
        self.assertEqual([c["shares"] for c in found[:2]], [EARNS, NEITHER])
        first, second = found[:2]
        self.assertEqual([app.courses.score("zhs", c["id"])["earned"]["total"] for c in found[:2]], [80, 42])
        for course, row in zip(found, rows):
            routed = app.courses.find_row(platform, course["id"])
            self.assertEqual(routed["zhs"], row["zhs"])
            self.assertEqual(app.courses.features(platform, routed), course["features"])
        with self.assertRaises(HttpError):
            app.courses.find_row(platform, "shared-1000091138")
        client.my_course_list.return_value = {"rows": [other]}
        self.assertEqual(app.courses.list("zhs")["courses"][0]["id"], second["id"])
        with self.assertRaises(HttpError):
            app.courses.find_row(platform, first["id"])

    def test_late_rule_cannot_restore_features_removed_by_a_newer_list(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platforms["zhs"]
            client = platform.client = Mock()
            client.my_course_list.return_value = {"rows": [SHARED]}

            def late_rule(*args):
                client.score_shares.side_effect = None
                client.score_shares.return_value = NEITHER
                app.courses.list("zhs")
                return EARNS

            client.score_shares.side_effect = late_rule
            for _ in range(2):
                course, = app.courses.list("zhs")["courses"]
                self.assertEqual(course["shares"], NEITHER)
                self.assertFalse(app.courses.features(platform, platform.rows[0])["qa"])

    def test_expired_shares_cannot_block_features_after_a_failed_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platforms["zhs"]
            client = platform.client = Mock()
            client.my_course_list.return_value = {"rows": [SHARED]}
            client.score_shares.side_effect = RuntimeError("timeout")
            platform.cache[("shares", "shared-1000091138")] = (0, NEITHER)
            course, = app.courses.list("zhs")["courses"]
            self.assertEqual(course["features"], app.courses.features(platform, platform.rows[0]))
            self.assertTrue(course["features"]["qa"])

    def test_failed_rule_read_keeps_a_fresh_concurrent_result(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Studia(SettingsStore(directory))
            platform = app.platforms["zhs"]
            client = platform.client = Mock()
            client.my_course_list.return_value = {"rows": [SHARED]}

            reading, release = threading.Event(), threading.Event()

            def delayed_rule(*args):
                reading.set()
                release.wait(5)
                return NEITHER

            def failed_rule(*args):
                release.set()
                first.result(timeout=5)
                raise RuntimeError("timeout")

            with ThreadPoolExecutor(1) as pool:
                client.score_shares.side_effect = delayed_rule
                first = pool.submit(app.courses.list, "zhs")
                self.assertTrue(reading.wait(5))
                client.score_shares.side_effect = failed_rule
                course, = app.courses.list("zhs")["courses"]
            self.assertEqual(client.score_shares.call_count, 2)
            self.assertEqual(course["shares"], NEITHER)
            self.assertFalse(app.courses.features(platform, platform.rows[0])["qa"])

    def test_out_of_order_list_keeps_latest_classes_and_notices(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        client = platform.client = Mock()
        new = dict(AI, zhs=dict(AI["zhs"], classId=10))

        def late_read():
            client.my_course_list.side_effect = None
            client.my_course_list.return_value = {"rows": [new]}
            app.courses.list("zhs")
            return {"rows": [AI], "unread": ["旧提示"]}

        client.my_course_list.side_effect = late_read
        result = app.courses.list("zhs")
        self.assertEqual(result["unread"], [])
        self.assertEqual(platform.unread, [])
        self.assertEqual(platform.rows, [new])
        self.assertEqual(app.courses.list("zhs")["courses"][0]["id"], "ai-3")

    def test_account_switch_during_row_lookup_cannot_mix_course_and_client(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        replacement = Mock()

        def switch(*args):
            app.drop(platform)
            platform.client = replacement
            return SHARED

        with patch.object(app.courses, "find_row", side_effect=switch):
            for entry in (app.courses.units, app.courses.score, app.courses.tasks):
                with self.subTest(entry=entry), patch.dict(platform.spec, units=Mock(return_value=[])):
                    platform.client = Mock()
                    with self.assertRaises(HttpError) as caught:
                        entry("zhs", "shared-1000091138")
                    self.assertEqual(caught.exception.status, 409)
                    platform.spec["units"].assert_not_called()
                    self.assertEqual(replacement.method_calls, [])

    def test_slow_units_and_score_are_discarded_on_account_change(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]

        def late_read(*args):
            app.drop(platform)
            platform.client = Mock()
            return []

        for entry in (app.courses.units, app.courses.score):
            with self.subTest(entry=entry), patch.dict(platform.spec, units=late_read):
                platform.rows = [SHARED]
                platform.client = Mock()
                platform.client.score_earned.side_effect = late_read
                with self.assertRaises(HttpError) as caught:
                    entry("zhs", "shared-1000091138")
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(platform.cache, {})

    def test_slow_list_cannot_restore_courses_after_logout(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        platform = app.platforms["zhs"]
        client = platform.client = Mock()

        def late_read():
            app.drop(platform)
            return {"rows": [SHARED]}

        client.my_course_list.side_effect = late_read
        with self.assertRaises(HttpError) as caught:
            app.courses.list("zhs")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(platform.rows, [])
        self.assertEqual(platform.cache, {})
        client.score_shares.assert_not_called()


if __name__ == "__main__":
    unittest.main()
