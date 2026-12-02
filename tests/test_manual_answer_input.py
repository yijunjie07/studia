"""Human answers are converted to the same typed values the AI path produces."""
import unittest

from mooc.questions import prepare_question, question_fingerprint
from tests.test_ai import question


class FingerprintTests(unittest.TestCase):
    def prepared(self, kind=1, **changes):
        raw = dict(question(kind), **changes)
        return prepare_question(raw, 0)

    def test_the_same_question_has_the_same_fingerprint(self):
        self.assertEqual(question_fingerprint(self.prepared()), question_fingerprint(self.prepared()))

    def test_title_options_context_type_and_blank_count_change_the_fingerprint(self):
        base = question_fingerprint(self.prepared())
        changed = [
            self.prepared(title="改过的题干"),
            self.prepared(dataJson='[{"SortOrder": 3, "Content": "钢琴"}, {"SortOrder": 0, "Content": "椅子"}]'),
            prepare_question(question(1, "child"), 0, {"id": "parent", "title": "材料"}, 0),
            prepare_question(question(2), 0),
            prepare_question(question(4), 0),
        ]
        for variant in changed:
            with self.subTest(fingerprint=variant):
                self.assertNotEqual(base, question_fingerprint(variant))

    def test_fingerprint_records_child_mapping(self):
        child = prepare_question(question(1, "child"), 2, {"id": "parent", "title": "材料"}, 1)
        fingerprint = question_fingerprint(child)
        self.assertEqual((fingerprint["paper_id"], fingerprint["paper_sub_id"]), ("parent", "child"))
        self.assertEqual((fingerprint["number"], fingerprint["child_number"]), (2, 1))


if __name__ == "__main__":
    unittest.main()
