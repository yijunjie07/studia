"""A unit the platform does not mark complete after the study record: compare records, send once more if they differ."""
import unittest
from unittest.mock import Mock, patch

from core.auth import AuthenticationExpired, PlatformUnavailable
from mooc.main import AIMoocHandler

COURSE = {"id": "info", "courseId": "c1", "courseName": "识图", "studySpeed": 99}


class Platform:
    """Completes a unit only under its own chapter and its own length."""

    def __init__(self, *, stored=None, chapter="chapter", design_id="chapter", needs=903, info_error=None):
        self.stored, self.chapter, self.needs, self.info_error = stored, chapter, needs, info_error
        self.node = {"id": "v1", "name": "楼板钢筋计算实例", "fileType": "video", "courseId": "c1",
                     "courseInfoId": "info", "designId": design_id, "fileUrl": '{"duration": "00:15:03"}'}
        self.sent, self.done, self.lookups = [], [], 0

    def study_design_list(self, info_id, course_id):
        return [{"id": "chapter"}]

    def get_cell_list(self, info_id, course_id, parent_id):
        return [self.node]

    def study_record_list(self, info_id, course_id):
        return list(self.done)

    def study_info(self, info_id, course_id, source_id):
        self.lookups += 1
        if self.info_error:
            raise self.info_error
        return self.stored or {}

    def study_record(self, course_id, info_id, parent_id, seconds, source_id, actual, last, total):
        self.sent.append((parent_id, actual, last, total, seconds))
        if parent_id == self.chapter and actual >= self.needs:
            self.done.append(source_id)
        return {"code": 200, "msg": "操作成功"}


class UnfinishedRecheckTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("mooc.main.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def study(self, platform):
        return AIMoocHandler(client=platform, course_rows=[dict(COURSE)])

    def test_a_unit_marked_complete_at_once_is_not_looked_up(self):
        platform = Platform()
        self.assertEqual(self.study(platform).findings, [])
        self.assertEqual((len(platform.sent), platform.lookups), (1, 0))

    def test_a_longer_stored_length_is_sent_once_more(self):
        platform = Platform(stored={"actualNum": 903, "totalNum": 903.72, "studyDuration": 40}, needs=903.72)
        self.assertEqual(self.study(platform).findings, [])
        self.assertEqual(platform.sent, [("chapter", 903, 903, 903, 903), ("chapter", 904, 904, 904, 904)])

    def test_the_units_own_chapter_is_used_when_it_differs(self):
        platform = Platform(chapter="other", design_id="other")
        self.assertEqual(self.study(platform).findings, [])
        self.assertEqual([row[0] for row in platform.sent], ["chapter", "other"])

    def test_the_same_figures_are_never_sent_again(self):
        platform = Platform(stored={"actualNum": 300, "totalNum": 903, "studyDuration": 5}, needs=5000)
        finding, = self.study(platform).findings
        self.assertEqual(len(platform.sent), 1)
        self.assertEqual(finding["code"], "unverified_unit")
        self.assertIn("平台记录学到 300 / 903，累计 5 秒", finding["detail"])

    def test_still_unfinished_after_the_second_record_is_reported_and_stops(self):
        platform = Platform(stored={"totalNum": 950}, needs=5000)
        finding, = self.study(platform).findings
        self.assertEqual([row[1] for row in platform.sent], [903, 950])
        self.assertIn("已按平台记录补交 950", finding["detail"])

    def test_an_unreadable_record_changes_nothing(self):
        platform = Platform(info_error=PlatformUnavailable("平台返回 HTTP 502"), needs=5000)
        finding, = self.study(platform).findings
        self.assertEqual(len(platform.sent), 1)
        self.assertEqual(finding["detail"], "学习记录接口返回成功，但回查已完成列表仍未出现")

    def test_odd_figures_are_not_trusted(self):
        for total in ("nan", "inf", None, "很长", -4):
            with self.subTest(total=total):
                platform = Platform(stored={"totalNum": total}, needs=5000)
                self.study(platform)
                self.assertEqual(len(platform.sent), 1)

    def test_an_expired_login_reaches_the_job(self):
        with self.assertRaises(AuthenticationExpired):
            self.study(Platform(info_error=AuthenticationExpired("平台登录已过期"), needs=5000))


class DiscussionReasonTests(unittest.TestCase):
    def test_the_report_says_which_topic_failed_and_why(self):
        platform = Platform()
        platform.discussion_list = Mock(return_value={"code": 200, "total": 1, "rows": [{"id": 7, "title": "谈谈平法"}]})
        platform.discussion_detail = Mock(return_value={"code": 500, "msg": "内部服务器错误"})
        platform.course_evaluation = Mock(return_value={"code": 200, "data": {"id": 1}})
        with patch("mooc.main.time.sleep"):
            handler = AIMoocHandler(client=platform, course_rows=[dict(COURSE)], activity_ai=Mock())
        finding, = handler.findings
        self.assertTrue(finding["detail"].startswith("有 1 个讨论未能完成（「谈谈平法」："), finding["detail"])
        self.assertIn("500", finding["detail"])


if __name__ == "__main__":
    unittest.main()
