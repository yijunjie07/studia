"""资源库学习流程（登录过期上抛）与音频时长（只认 MPEG Layer III）的回归测试。不联网。"""
import json
import unittest
from unittest.mock import Mock, patch

from core.api_client import BaseAPIClient
from core.auth import AuthenticationExpired
from core.study import check_study_response
from core.util import get_mp3_duration, parse_duration
from zyk.api import ZykApi
from zyk.main import ZykHandler
from zyk.rules import compute_study_total, resolve_zyk_rule

# MPEG-1 Layer III, 128 kbps, 44100 Hz, no padding -> frame size 417 bytes, 1152 samples per frame.
_MP3_FRAME_HEADER = bytes([0xFF, 0xFB, 0x90, 0x00])
# AAC ADTS, MPEG-4, layer bits 00: the old parser read these bytes as MPEG-2 Layer III.
_AAC_ADTS_HEADER = bytes([0xFF, 0xF1, 0x50, 0x80])
# MPEG-1 Layer II (layer bits 10) — also not playable as Layer III.
_MPEG1_LAYER2_HEADER = bytes([0xFF, 0xFD, 0x90, 0x00])


def _streamed(body, size):
    response = Mock(status_code=200)
    response.headers = {"Content-Length": str(size)}
    response.raw.read.return_value = body
    return response


class AudioDurationTests(unittest.TestCase):
    def test_mpeg1_layer3_frame_header_yields_real_duration(self):
        size = 160000  # 10 s of 128 kbps
        body = _MP3_FRAME_HEADER + b"\x00" * (size - len(_MP3_FRAME_HEADER))
        with patch("core.util.requests.get", return_value=_streamed(body, size)):
            duration = get_mp3_duration("https://example.invalid/a.mp3")
        self.assertAlmostEqual(duration, 10.0, delta=0.2)

    def test_aac_adts_header_is_not_read_as_mp3(self):
        body = _AAC_ADTS_HEADER + b"\x00" * 4092
        with patch("core.util.requests.get", return_value=_streamed(body, 4096)):
            self.assertEqual(get_mp3_duration("https://example.invalid/a.aac"), 0.0)

    def test_mpeg_layer1_and_layer2_headers_are_skipped(self):
        for header in (_MPEG1_LAYER2_HEADER, bytes([0xFF, 0xFF, 0x50, 0x00])):
            with self.subTest(header=header.hex()):
                body = header + b"\x00" * 4092
                with patch("core.util.requests.get", return_value=_streamed(body, 4096)):
                    self.assertEqual(get_mp3_duration("https://example.invalid/a.mp3"), 0.0)

    def test_layer3_frame_after_leading_garbage_is_still_found(self):
        size = 160000
        body = b"\x00" * 1000 + _MP3_FRAME_HEADER + b"\x00" * (size - 1000 - len(_MP3_FRAME_HEADER))
        with patch("core.util.requests.get", return_value=_streamed(body, size)):
            self.assertAlmostEqual(get_mp3_duration("https://example.invalid/a.mp3"), 10.0, delta=0.2)


class ZykAudioRuleTests(unittest.TestCase):
    def test_only_mp3_uses_the_audio_duration_parser(self):
        self.assertEqual(resolve_zyk_rule("mp3").strategy, "audio")
        for file_type in ("aac", "m4a", "flac", "wav"):
            with self.subTest(file_type=file_type):
                self.assertEqual(resolve_zyk_rule(file_type).strategy, "metadata")

    def test_aac_uses_metadata_duration_instead_of_the_audio_parser(self):
        node = {"fileType": "aac", "fileUrl": json.dumps({"ossOriUrl": "https://x/a.aac", "duration": "00:00:42"})}
        calls = []

        def audio_parser(url):
            calls.append(url)
            return 180.0

        self.assertEqual(
            compute_study_total(node, resolve_zyk_rule("aac"), parse_duration, audio_parser), 42)
        self.assertEqual(calls, [])


class _FakeZykClient:
    """Just enough of ZykApi for ZykHandler; the first study write answers 401."""

    user_id = None

    def __init__(self, status=401):
        self.status = status
        self.study_record_calls = 0

    def my_course_list(self, page_size=9999):
        return {"rows": [{"id": "ci1", "courseInfoId": "ci1", "courseId": "c1", "courseName": "课程"}]}

    def study_module_list(self, info_id):
        return [{"id": "m1", "name": "第一章", "parentId": 0}]

    def study_list(self, info_id, parent_id, level=1):
        return [{"id": "n1", "name": "第一节 视频", "parentId": "m1",
                 "fileType": "video", "fileUrl": '{"duration": "00:00:10"}'}]

    def log_module_list(self, *args, **kwargs):
        return []

    def study_record(self, **kwargs):
        self.study_record_calls += 1
        check_study_response({"code": self.status, "msg": "expired"})

    def close(self):
        pass


class ExpiredLoginPropagatesTests(unittest.TestCase):
    def test_401_on_first_write_aborts_the_task_instead_of_completing_it(self):
        client = _FakeZykClient(status=401)
        events = []
        with patch("zyk.main.time.sleep"):
            with self.assertRaises(AuthenticationExpired):
                ZykHandler(client=client, on_progress=events.append)
        self.assertGreaterEqual(client.study_record_calls, 1)
        # The course must not be reported as finished.
        self.assertNotIn("success", [e.status for e in events if e.kind == "result"])

    def test_rate_limited_on_first_write_aborts_the_task(self):
        client = _FakeZykClient(status=429)
        with patch("zyk.main.time.sleep"):
            with self.assertRaises(Exception) as caught:
                ZykHandler(client=client)
        self.assertEqual(type(caught.exception).__name__, "RequestRateLimited")



if __name__ == "__main__":
    unittest.main()