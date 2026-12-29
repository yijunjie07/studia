import json
import unittest
from unittest.mock import patch

import requests

from core.auth import AuthenticationExpired, PlatformUnavailable
from cx.api import CxApi
from cx.decode import decode_cards_page

PLACEHOLDER = '<script>var mArg = ""; try{ mArg = $mArg; }catch(e){ }</script>'


CHAPTERS = '<div class="chapter_unit"><h2>第一章</h2><ul><li id="cur8001"><span>1.1</span></li></ul></div>'


def cards(*attachments, **extra):
    kid = extra.pop("defaults_kid", "8001")
    payload = {"defaults": {"knowledgeid": kid}, "attachments": list(attachments)}
    payload.update(extra)
    return "mArg=" + json.dumps(payload) + ";"


def cards_with_defaults(attachments, defaults, **extra):
    payload = {"defaults": dict(defaults, knowledgeid="8001"), "attachments": list(attachments)}
    payload.update(extra)
    return "mArg=" + json.dumps(payload) + ";"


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

    def test_jobless_same_position_different_resource_or_name_kept_and_duplicates_removed(self, _sleep):
        page0 = cards({"type": "video", "property": {"objectId": "o1", "name": "甲"}}, cardcount=2)
        page1 = cards(
            {"type": "video", "property": {"objectId": "o2", "name": "乙"}},
            {"type": "video", "property": {"objectId": "o1", "name": "甲"}},
        )
        session = Session(Response(page0), Response(page1))
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual([c["name"] for c in found], ["甲", "乙"])
        self.assertTrue(all(not c.get("jobid") for c in found))

        same_pos = "".join(cards({"type": "video", "property": {"name": name}}) for name in ("甲", "乙", "甲"))
        _, decoded, _, _ = decode_cards_page(same_pos)
        self.assertEqual([c["name"] for c in decoded], ["甲", "乙"])

    def test_jobless_same_title_different_lowercase_objectids_are_distinct(self, _sleep):
        page = cards(*[{"type": "video", "property": {"name": "讲解", "objectid": oid}}
                       for oid in ("a", "b", "a")])
        _, decoded, _, _ = decode_cards_page(page)
        self.assertEqual([c["property"]["objectid"] for c in decoded], ["a", "b"])

    def test_conflicting_knowledgeid_blocks_catalog_and_unit_passed(self, _sleep):
        wrong = cards({"type": "video", "jobid": "v1", "isPassed": True}, defaults_kid="9002")
        session = Session(*[Response(wrong) for _ in range(3)])
        client = CxApi(session=session)
        with self.assertRaises(PlatformUnavailable):
            client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})

        session = Session(*[Response(wrong) for _ in range(3)])
        client = CxApi(session=session)
        with self.assertRaises(PlatformUnavailable):
            client.unit_passed({"courseId": "101", "clazzId": "202"},
                               {"knowledgeid": "8001", "jobid": "v1", "type": "video"})

    def test_absent_or_contradictory_chapter_identity_cannot_confirm_progress(self, _sleep):
        for defaults in ({"clazzId": "202"}, {"knowledgeid": "8001", "knowledgeId": "9002"}):
            page = cards({"type": "video", "jobid": "v1", "isPassed": True}, defaults=defaults, cardcount=1)
            client = CxApi(session=Session(*(Response(page) for _ in range(3))))
            with self.subTest(defaults=defaults), self.assertRaises(PlatformUnavailable):
                client.unit_passed({"courseId": "101", "clazzId": "202"},
                                   {"knowledgeid": "8001", "jobid": "v1", "type": "video"})

    def test_wrong_or_contradictory_class_and_course_block_cards_and_unit_passed(self, _sleep):
        video = {"type": "video", "jobid": "v1", "isPassed": True}
        for defaults in (
            {"clazzid": "999", "courseid": "101"},
            {"clazzId": 999},
            {"courseId": 999},
            {"clazzId": "202", "clazzid": "203"},
            {"courseid": "101", "courseId": "102"},
        ):
            with self.subTest(defaults=defaults):
                page = cards_with_defaults([video], defaults, cardcount=1)
                client = CxApi(session=Session(*(Response(page) for _ in range(3))))
                with self.assertRaises(PlatformUnavailable):
                    client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})

                client = CxApi(session=Session(*(Response(page) for _ in range(3))))
                with self.assertRaises(PlatformUnavailable):
                    client.unit_passed({"courseId": "101", "clazzId": "202"},
                                       {"knowledgeid": "8001", "jobid": "v1", "type": "video"})

    def test_numeric_class_and_course_match_requested_ids(self, _sleep):
        video = {"type": "video", "jobid": "v1", "isPassed": True}
        page = cards_with_defaults([video], {"clazzid": 202, "courseId": 101}, cardcount=1)
        client = CxApi(session=Session(Response(page)))
        self.assertTrue(client.unit_passed({"courseId": "101", "clazzId": "202"},
                                           {"knowledgeid": "8001", "jobid": "v1", "type": "video"}))
        self.assertEqual(len(client.session.calls), 1)

    def test_larger_cardcount_in_second_marg_keeps_later_pages(self, _sleep):
        page0 = (
            cards(cardcount=1)
            + cards(cardCount=3)
        )
        session = Session(
            Response(page0),
            Response(cards({"type": "video", "jobid": "v2"}, cardCount=1)),
            Response(cards({"type": "video", "jobid": "v3"}, cardCount=1)),
        )
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual([card["jobid"] for card in found], ["v2", "v3"])
        self.assertEqual([c[2]["params"]["num"] for c in session.calls], [0, 1, 2])

    def test_explicit_multipage_continues_empty_first_and_middle_pages(self, _sleep):
        video = {"type": "video", "jobid": "v2"}
        quiz = {"type": "workid", "jobid": "w3", "property": {"title": "章节测验"}}
        for label, page0, chapter in (
            ("hidden input", '<input type="hidden" id="cardcount" value="3">' + cards(), {"id": "8001"}),
            ("chapter cardCount", cards(), {"id": "8001", "cardCount": "3"}),
            ("both chapter hints", cards(), {"id": "8001", "cardcount": 1, "cardCount": "3"}),
            ("mArg top cardcount", cards(cardcount="3"), {"id": "8001"}),
            ("defaults cardCount", cards_with_defaults([], {"cardCount": 3}), {"id": "8001"}),
        ):
            with self.subTest(source=label):
                session = Session(Response(page0), Response(cards()), Response(cards(video, quiz)))
                client = CxApi(session=session)
                _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, chapter)
                self.assertEqual([c["jobid"] for c in found], ["v2", "w3"])
                self.assertEqual([c[2]["params"]["num"] for c in session.calls], [0, 1, 2])

    def test_single_page_cardcount_stops_without_extra_request(self, _sleep):
        video = {"type": "video", "jobid": "v1"}
        for label, page0, chapter in (
            ("chapter int", cards(video), {"id": "8001", "cardcount": 1}),
            ("chapter str", cards(video), {"id": "8001", "cardCount": "1"}),
            ("hidden name", '<input type="hidden" name="cardCount" value="1">' + cards(video), {"id": "8001"}),
            ("mArg cardCount", cards(video, cardCount=1), {"id": "8001"}),
            ("defaults cardcount", cards_with_defaults([video], {"cardcount": "1"}), {"id": "8001"}),
        ):
            with self.subTest(source=label):
                session = Session(Response(page0), Response("unexpected extra request"))
                client = CxApi(session=session)
                _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, chapter)
                self.assertEqual([c["jobid"] for c in found], ["v1"])
                self.assertEqual(len(session.calls), 1)

    def test_trusted_multipage_reads_through_duplicate_and_empty_pages(self, _sleep):
        video = {"type": "video", "jobid": "v1"}
        quiz = {"type": "workid", "jobid": "w1"}
        session = Session(
            Response(cards(video, cardcount=3)),
            Response(cards(video, cardcount=3)),  # repeated page: no new cards, still continue
            Response(cards(quiz)),
        )
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual([c["jobid"] for c in found], ["v1", "w1"])
        self.assertEqual(len(session.calls), 3)

    def test_cardcount_change_keeps_known_count_and_caps_requests_at_seven(self, _sleep):
        session = Session(
            Response(cards(cardCount="4")),
            Response(cards(cardcount=1)),  # smaller later hint must not shrink known 4
            Response(cards(cardcount=2)),  # also smaller than 4
            Response(cards({"type": "video", "jobid": "v4"}, cardcount=2)),
        )
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual([c["jobid"] for c in found], ["v4"])
        self.assertEqual(len(session.calls), 4)

        # Huge cardcount is capped at the existing 7-page request limit.
        replies = [Response(cards({"type": "video", "jobid": "v%d" % i}, cardcount=10000)) for i in range(7)]
        session = Session(*replies)
        client = CxApi(session=session)
        _, found = client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
        self.assertEqual(len(found), 7)
        self.assertEqual([c[2]["params"]["num"] for c in session.calls], list(range(7)))

    def test_invalid_cardcount_values_are_ignored(self, _sleep):
        bad_values = (True, False, "true", "abc", "-1", -1, "2.5", 2.5, "10001", 10001, None, [2])
        for bad in bad_values:
            with self.subTest(value=bad):
                session = Session(
                    Response(cards({"type": "video", "jobid": "v1"}, cardcount=bad)),
                    Response(cards({"type": "video", "jobid": "v1"})),  # duplicate -> conservative stop
                    Response(cards({"type": "video", "jobid": "v2"})),
                )
                client = CxApi(session=session)
                _, found = client.cards_for({"courseId": "101", "clazzId": "202"},
                                            {"id": "8001", "cardcount": bad})
                self.assertEqual([c["jobid"] for c in found], ["v1"])
                self.assertEqual(len(session.calls), 2)

    def test_expected_more_pages_with_placeholder_or_broken_page_raise_incomplete(self, _sleep):
        bad_pages = (
            PLACEHOLDER,
            '<script>var mArg = "";</script>',
            "mArg = {broken;",
            "<div>broken fragment</div>",
        )
        for bad in bad_pages:
            with self.subTest(bad=bad[:30]):
                retries = [Response(bad)] * 3 if "broken" in bad or "div>" in bad else [Response(bad)]
                session = Session(Response(cards({"type": "video", "jobid": "v1"}, cardcount=2)), *retries)
                client = CxApi(session=session)
                with self.assertRaises(PlatformUnavailable):
                    client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001"})
                self.assertEqual(len(session.calls), 1 + len(retries))

    def test_chapter_hint_last_page_placeholder_also_reports_incomplete(self, _sleep):
        session = Session(
            Response(cards({"type": "video", "jobid": "v1"})),
            Response(PLACEHOLDER),
        )
        client = CxApi(session=session)
        with self.assertRaises(PlatformUnavailable):
            client.cards_for({"courseId": "101", "clazzId": "202"}, {"id": "8001", "cardcount": 2})
        self.assertEqual(len(session.calls), 2)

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
