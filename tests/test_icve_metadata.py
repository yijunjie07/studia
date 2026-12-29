"""The web grid, handlers and offline replay must agree on incomplete media."""
import unittest
from unittest.mock import Mock, patch

from core.util import parse_duration
from mooc.main import AIMoocHandler
from mooc.rules import compute_study_total as mooc_total, resolve_mooc_rule
from web.replay import replay_unit
from zjy.rules import file_total, is_done, resolve_zjy_rule
from zyk.main import ZykHandler
from zyk.rules import compute_study_total as zyk_total, is_node_completed, resolve_zyk_rule


class CoursewareMetadataTests(unittest.TestCase):
    def totals(self, kind, value, **extra):
        node = dict(extra, fileType=kind, fileUrl=value)
        random = Mock()
        random.randint.return_value = -99
        probe = Mock(side_effect=AssertionError("unexpected audio download"))
        return (mooc_total(resolve_mooc_rule(kind), node, rng=random, mp3_duration=probe),
                zyk_total(node, resolve_zyk_rule(kind), parse_duration, probe, rng=random))

    def test_media_duration_aliases_without_a_short_url(self):
        for fields in ({"duration": "00:02:30"}, {"duration": "02:30.8"},
                       {"videoTime": 150}, {"duration": "bad", "videoTime": "150.8"},
                       [{"videoTime": 150}], '{"duration": null, "videoTime": "150"}'):
            with self.subTest(fields=fields):
                self.assertEqual(self.totals("video", fields), (150, 150))
        self.assertEqual(self.totals("mp4", None, videoTime=150), (150, 150))
        self.assertEqual(self.totals("音频", {"ossOriUrl": "https://example.invalid/a.mp3", "duration": 8}),
                         (8, 8))

    def test_unusable_duration_never_becomes_a_page_count_or_random_total(self):
        for duration in (None, False, True, "", 0, -1, "NaN", "inf", "0:62", "0:00:-5", "0.5", [], {}):
            for kind in ("视频", "mp4", "audio", "aac", "webm", "mpg", "mpeg", "3gp", "ts"):
                with self.subTest(duration=duration, kind=kind):
                    self.assertEqual(self.totals(kind, {"duration": duration, "pageCount": 8}), (None, None))

    def test_document_page_aliases_do_not_require_has_txt_file(self):
        self.assertEqual(self.totals("pdf", {"pageCount": "18"}), (18, 18))
        self.assertEqual(self.totals("ppt", '{"page_count": 12}'), (12, 12))
        self.assertEqual(self.totals("pptx", None, page_count=7), (7, 7))
        self.assertEqual(self.totals("图文", {}), (1, 1))

    def test_wrapped_audio_metadata_is_read_without_probing_new_links(self):
        wrapped = [{"ossOriUrl": "https://example.invalid/example.mp3"}]
        self.assertEqual(self.totals("audio", wrapped), (None, None))
        self.assertEqual(self.totals("audio", [dict(wrapped[0], duration=8)]), (8, 8))

    def test_school_course_secondary_metadata_precedes_a_second_read(self):
        read = Mock(side_effect=AssertionError("unnecessary metadata read"))
        info = {"url": "fixture", "duration": "bad", "videoTime": 32}
        self.assertEqual(file_total(resolve_zjy_rule("video"), info, read, parse_duration), 32)

    def test_non_numeric_progress_cannot_establish_completion(self):
        for value in (True, "Infinity", float("inf"), "NaN"):
            with self.subTest(value=value):
                self.assertFalse(is_node_completed({"studentStudyRecord": {"totalNum": 1, "actualNum": value}}))
                self.assertFalse(is_done({"speed": value}))

    def test_missing_duration_is_pending_and_later_units_are_still_visible(self):
        for handler in (AIMoocHandler, ZykHandler):
            with self.subTest(platform=handler.__name__), patch("time.sleep"):
                course = {"id": "i", "courseId": "c", "courseName": "离线样例"}
                nodes = [{"id": "bad", "name": "未知时长", "fileType": "video"},
                         {"id": "good", "name": "有时长", "fileType": "video", "fileUrl": {"duration": 25}}]
                client = Mock()
                client.study_design_list.return_value = client.study_module_list.return_value = [{"id": "ch"}]
                client.study_record_list.side_effect = [[], ["good"]]
                client.get_cell_list.return_value = client.study_list.return_value = nodes
                client.study_record.return_value = {"code": 200}
                events = []
                result = handler(client=client, course_rows=[course], on_progress=events.append)
                client.study_record.assert_called_once()
                self.assertEqual(result.findings, [])
                self.assertEqual([e.status for e in events if e.kind == "result"], ["partial"])
                states = {e.key: e.status for e in events if e.kind == "unit"}
                self.assertEqual(states, {"bad": "skipped", "good": "done"})

    def test_replay_does_not_verify_a_video_with_missing_metadata(self):
        for parser in ("mooc.unit", "zjy.unit"):
            with self.subTest(parser=parser):
                node = {"fileType": "video", "fileUrl": {"url": "example"}}
                self.assertFalse(replay_unit({"parser": parser, "data": node})[0])
                node["fileUrl"]["videoTime"] = 45
                self.assertTrue(replay_unit({"parser": parser, "data": node})[0])

    def test_school_course_replay_requires_actual_document_pages(self):
        node = {"fileType": "pptx", "fileUrl": {"url": "fixture"}}
        self.assertFalse(replay_unit({"parser": "zjy.unit", "data": node})[0])
        node["fileUrl"]["pageCount"] = 9
        self.assertTrue(replay_unit({"parser": "zjy.unit", "data": node})[0])
