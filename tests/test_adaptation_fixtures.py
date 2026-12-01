"""Every question in tests/fixtures/adaptation/ must parse.

A file there is the「完整题目结构」block of a「适配上报」diagnostic ({"parser", "question"}),
saved with `python -m tools.save_fixture`. Adapting a new question type starts by saving its file:
this test fails until the parser handles it, and keeps it handled afterwards.
"""
import json
import unittest
from pathlib import Path

from core.observability.findings import FIXTURE_PARSERS, normalize_fixture
from tools.save_fixture import replay

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "adaptation"


def fixture_files():
    return sorted(FIXTURES.glob("*.json"))


class AdaptationFixturesTest(unittest.TestCase):
    def test_every_parser_has_a_fixture(self):
        parsers = {json.loads(path.read_text(encoding="utf-8"))["parser"] for path in fixture_files()}
        self.assertEqual(parsers, set(FIXTURE_PARSERS))

    def test_every_fixture_is_already_redacted(self):
        for path in fixture_files():
            with self.subTest(path.name):
                fx = json.loads(path.read_text(encoding="utf-8"))
                clean = normalize_fixture(fx)
                self.assertIsNotNone(clean, "需要 parser 和 question")
                self.assertEqual(clean["question"], fx["question"], "请用 python -m tools.save_fixture 保存")

    def test_every_fixture_parses(self):
        for path in fixture_files():
            with self.subTest(path.name):
                prepared = replay(json.loads(path.read_text(encoding="utf-8")))
                self.assertTrue(prepared)
                self.assertTrue(all(prepared))


if __name__ == "__main__":
    unittest.main()
