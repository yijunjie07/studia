import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from core import log
from core.exam_errors import PlatformRefusal
from core.settings import SettingsStore
from web.server import Studia


class Response:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.headers = {}

    def json(self):
        import json
        return json.loads(self.text)


PAPER = """<form><input name="workId" value="55"><input name="workAnswerId" value="88">
<input name="courseId" value="101"><input name="classId" value="202"><input name="cpi" value="303">
<input name="pyFlag" value="1">
<div class="singleQuesId" data="q1"><div class="TiMu" data="0"><div class="Zy_TItle">第一章单选</div>
<ul><li><input name="typeq1" value="A"><a>甲</a></li><li><input name="typeq1" value="B"><a>乙</a></li></ul>
<input name="answertypeq1" value="0"></div></div></form>"""


class Session:
    def __init__(self):
        self.calls = []
        self.posts = []
        self.attempt = 0

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/api/work"):
            return Response(PAPER)
        if url.endswith("/work/record-list"):
            if self.posts and self.posts[-1].get("pyFlag") == "":
                self.attempt = 1
            if self.attempt:
                return Response("第1次作答 <input name='workAnswerId' value='88'> 已提交")
            if self.posts:
                return Response("<input name='workAnswerId' value='88'> 未提交 草稿")
            return Response("作答记录 暂无记录")
        if url.endswith("/work/record-detail"):
            if not self.attempt:
                raise PlatformRefusal("这一轮仍是草稿")
            return Response("我的答案 A 正确答案 A")
        if url.endswith("/work/addStudentWorkNew"):
            self.posts.append(dict(kwargs["data"]))
            if kwargs["data"].get("pyFlag") == "":
                self.attempt = 1
            return Response('{"status":true}')
        raise AssertionError(url)


class Client:
    def __init__(self):
        self.session = Session()
        self.user_id = "303"
        self.calls = self.session.calls

    def chapters(self, course):
        return [{"name": "第一章", "chapters": [{"id": "k1", "name": "小节", "available": True}]}]

    def cards_for(self, course, chapter):
        defaults = {"knowledgeid": "k1", "ktoken": "kt"}
        cards = [
            {"type": "workid", "jobid": "work-55", "enc": "card-enc", "property": {"name": "章节测验"}},
            {"type": "video", "jobid": "v1", "property": {"name": "视频"}},
            {"type": "workid", "property": {"name": "没有 jobid，不能打开"}},
        ]
        return defaults, cards


class AI:
    config = type("Config", (), {"model": "fake"})()
    session = type("Session", (), {"close": lambda self: None})()

    def answer(self, question):
        return {"answer": "A", "confidence": 0.9, "brief": ""}


class CxWebAnswerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        log.DATA = Path(self.tmp.name)
        self.app = Studia(SettingsStore(self.tmp.name), oauth=Mock(return_value=None))
        self.app.reports_dir = Path(self.tmp.name) / "reports"
        self.app.mooc_memory = None
        self.app.publish = Mock()
        self.app._ai = Mock(return_value=AI())
        self.app.progress_event = Mock()
        self.client = Client()
        self.app.platforms["cx"].client = self.client
        self.row = {"courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "课"}
        self.item = {
            "id": "work-55", "jobid": "work-55", "workId": "55", "courseId": "101", "clazzId": "202",
            "cpi": "303", "name": "章节测验", "knowledgeid": "k1", "ktoken": "kt", "enc": "card-enc",
        }
        self.job = {"id": "job-1", "course": "101:202", "cancel": threading.Event(), "replay_of": ""}

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_answer_path_saves_or_submits_without_retrial(self):
        for auto, expected, writes in ((False, "saved", 1), (True, "submitted", 2)):
            with self.subTest(auto=auto):
                self.client.session.posts.clear()
                summary = self.app._answer(self.app.platforms["cx"], [(self.row, self.item, None)], auto, self.job)
                self.assertEqual(summary, "处理完成 1/1 份试卷")
                result = [call.kwargs.get("status") for call in self.app.progress_event.call_args_list
                          if call.args and call.args[1] == "result"]
                self.assertEqual(result, [expected])
                self.app.progress_event.reset_mock()
                self.assertEqual(len(self.client.session.posts), writes)
                self.assertEqual(self.client.session.posts[0]["pyFlag"], "1")
                self.assertEqual(self.client.session.posts[0]["answerq1"], "A")
                if auto:
                    self.assertEqual(self.client.session.posts[1]["pyFlag"], "")

    def test_catalog_exposes_only_work_cards(self):
        from cx.exam_api import CxExamAPI
        items = CxExamAPI(self.client).catalog(self.row)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["workId"], "55")
        self.assertEqual(items[0]["knowledgeid"], "k1")


if __name__ == "__main__":
    unittest.main()
