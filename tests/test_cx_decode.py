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

    def test_duplicate_card_pages_are_deduplicated(self):
        defaults, cards = decode_cards(fixture("cards.html") + fixture("cards.html"))
        self.assertEqual(len(cards), 3)
        self.assertEqual(defaults["clazzId"], "202")

    def test_broken_cards_and_missing_identity_are_errors(self):
        with self.assertRaises(ValueError):
            decode_cards("var mArg = {broken;")
        with self.assertRaises(ValueError):
            decode_cards("mArg={\"defaults\":{},\"attachments\":[]};")


if __name__ == "__main__":
    unittest.main()
