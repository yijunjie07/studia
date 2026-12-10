import unittest
from unittest.mock import patch

import requests

from core.auth import AuthenticationExpired
from cx.api import CxApi


CHAPTERS = '<div class="chapter_unit"><h2>第一章</h2><ul><li id="cur8001"><span>1.1</span></li></ul></div>'


def cards(*attachments):
    import json
    return "mArg=" + json.dumps({"defaults": {"knowledgeid": "8001"}, "attachments": list(attachments)}) + ";"


class Response:
    status_code = 200
    content = b""
    headers = {}
    url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"

    def __init__(self, text):
        self.text = text

    def close(self):
        pass


class Session:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.replies.pop(0)

    def close(self):
        pass


@patch("cx.api.time.sleep")
class CxReadProtocolTest(unittest.TestCase):
    def test_chapters_use_the_documented_host_path_and_parameters(self, _sleep):
        session = Session(Response(CHAPTERS))
        client = CxApi(session=session)
        client.chapters({"courseId": "101", "clazzId": "202", "cpi": "303"})
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse")
        self.assertEqual(kwargs["params"], {"courseid": "101", "clazzid": "202", "cpi": "303", "ut": "s"})

    def test_cards_use_documented_pages_without_a_stale_previous_chapter(self, _sleep):
        session = Session(Response(cards({"type": "video", "jobid": "v1"})),
                          Response(cards({"type": "video", "jobid": "v1"})))
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202", "cpi": "303"}, {"id": "8001"})
        self.assertEqual(len(found), 1)
        self.assertEqual(len(session.calls), 2)
        for index, (method, url, kwargs) in enumerate(session.calls):
            self.assertEqual(method, "GET")
            self.assertEqual(url, "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards")
            self.assertEqual(kwargs["params"], {
                "clazzid": "202", "courseid": "101", "knowledgeid": "8001", "ut": "s", "cpi": "303",
                "v": "2025-0424-1038-3", "mooc2": "1", "num": index,
            })

    def test_jobless_cards_survive_cross_page_deduplication(self, _sleep):
        session = Session(Response(cards({"type": "video", "property": {"name": "甲"}},
                                         {"type": "video", "property": {"name": "乙"}})),
                          Response(cards({"type": "video", "property": {"name": "甲"}})))
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual([card["name"] for card in found], ["甲", "乙"])

    def test_a_200_passport_login_page_confirms_expiry(self, _sleep):
        session = Session(Response('<form action="https://passport2.chaoxing.com/fanyalogin"></form>'),
                          Response('<form action="https://passport2.chaoxing.com/fanyalogin"></form>'))
        session.cookies.set("_uid", "42")
        client = CxApi(session=session)
        with self.assertRaises(AuthenticationExpired):
            client.my_course_list()
        self.assertIs(client.signed_in(), False)


if __name__ == "__main__":
    unittest.main()
