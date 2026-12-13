import unittest
from pathlib import Path

from cx.decode import decode_cards, decode_chapters, decode_course_list


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cx"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class DecodeCoursesTest(unittest.TestCase):
    def test_course_fields_and_closed_course(self):
        rows = decode_course_list(fixture("courses.html"))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["courseName"], "软件基础")
        self.assertEqual(row["courseId"], "101")
        self.assertEqual(row["clazzId"], "202")
        self.assertEqual(row["cpi"], "303")
        self.assertEqual(row["studySpeed"], 45)

    def test_chapters_and_locked_node(self):
        chapters = decode_chapters(fixture("chapters.html"))
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0]["name"], "第一章 认识软件")
        self.assertEqual([n["id"] for n in chapters[0]["chapters"]], ["8001", "8002", ""])
        self.assertEqual(chapters[0]["chapters"][0]["jobCount"], 3)
        self.assertFalse(chapters[0]["chapters"][2]["available"])

    def test_cards_accept_whitespace_catch_and_keep_work_without_jobid(self):
        defaults, cards = decode_cards(fixture("cards.html"))
        self.assertEqual(defaults["knowledgeid"], "8001")
        self.assertEqual([c["jobid"] for c in cards], ["video-1", "work-9", "doc-1"])
        self.assertEqual(cards[1]["type"], "workid")
        self.assertEqual(cards[1]["name"], "章节测验")
        self.assertTrue(cards[2]["isPassed"])

    def test_chapter_test_cards_take_their_name_from_the_title(self):
        page = 'mArg = {"defaults": {"knowledgeid": "1"}, "attachments": [' \
               '{"type": "workid", "jobid": "work-9", "job": true, "property": {"title": "专题一测验", "workid": "9"}}]};'
        _, cards = decode_cards(page)
        self.assertEqual(cards[0]["name"], "专题一测验")

    def test_duplicate_card_pages_are_deduplicated(self):
        defaults, cards = decode_cards(fixture("cards.html") + fixture("cards.html"))
        self.assertEqual(len(cards), 3)
        self.assertEqual(defaults["clazzId"], "202")

    def test_broken_cards_and_missing_identity_are_errors(self):
        with self.assertRaises(ValueError):
            decode_cards("var mArg = {broken;")
        with self.assertRaises(ValueError):
            decode_cards("mArg={\"defaults\":{\"knowledgeid\":\"\"},\"attachments\":[{\"type\":\"video\"}]};")

    def test_object_literal_is_found_after_an_empty_declaration(self):
        html = '<script>var mArg = ""; mArg = {"defaults": {"knowledgeid": "8"}, "attachments": [{"type": "video"}]};</script>'
        _, cards = decode_cards(html)
        self.assertEqual(cards[0]["type"], "video")

    def test_empty_last_page_returns_an_empty_list(self):
        self.assertEqual(decode_cards('<script>var mArg = {"defaults": {}, "attachments": []};</script>')[1], [])
        self.assertEqual(decode_cards('<script>var mArg = "";</script>')[1], [])

    def test_unrecognised_or_login_html_is_not_an_empty_course_or_chapter_list(self):
        login = '<form action="https://passport2.chaoxing.com/fanyalogin"></form>'
        for parser in (decode_course_list, decode_chapters):
            with self.subTest(parser=parser.__name__):
                with self.assertRaises(ValueError):
                    parser(login)
                with self.assertRaises(ValueError):
                    parser("<html><h1>服务器错误</h1></html>")

    def test_only_explicit_empty_markers_mean_empty_lists(self):
        self.assertEqual(decode_course_list("<div>暂无课程</div>"), [])
        self.assertEqual(decode_chapters("<div>暂无章节</div>"), [])

    def test_jobless_cards_of_the_same_type_keep_their_page_positions(self):
        text = '''mArg={"defaults":{"knowledgeid":"8001"},"attachments":[
          {"type":"video","property":{"name":"视频甲"}},
          {"type":"video","property":{"name":"视频乙"}}
        ]};'''
        _, cards = decode_cards(text)
        self.assertEqual([card["name"] for card in cards], ["视频甲", "视频乙"])


if __name__ == "__main__":
    unittest.main()
