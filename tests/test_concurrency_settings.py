"""Concurrency settings are user-local, validated, and used by the next run."""
import tempfile
import unittest
from pathlib import Path


from core.settings import SettingsError, SettingsStore


class ConcurrencySettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SettingsStore(Path(self.temp.name))

    def test_worker_bounds_reject_bool_float_strings_and_out_of_range(self):
        from core.concurrency import validate_workers
        for value in (1, 2, 8):
            self.assertEqual(validate_workers(value), value)
        for value in (True, False, 1.0, '2', None, 0, -1, 9, 100):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_workers(value)

    def test_answer_pace_defaults_to_steady_and_only_takes_known_values(self):
        self.assertEqual(self.store.answer_pace(), 'steady')
        self.store.save_answer_pace('fast')
        self.assertEqual(SettingsStore(Path(self.temp.name)).answer_pace(), 'fast')
        with self.assertRaises(SettingsError):
            self.store.save_answer_pace('turbo')
        self.store.set('answer_pace', 'turbo')  # a hand-edited file falls back to the safe pace
        self.assertEqual(self.store.answer_pace(), 'steady')

    def test_absent_settings_default_to_eight_without_creating_file(self):
        self.assertEqual(self.store.concurrency(), {'ai': 8, 'study': 8})
        self.assertFalse(self.store.path.exists())

    def test_restart_preserves_separate_values_and_other_settings(self):
        self.store.set('confidence', .9)
        self.store.save_concurrency(8, 2)
        restarted = SettingsStore(self.temp.name)
        self.assertEqual(restarted.concurrency(), {'ai': 8, 'study': 2})
        self.assertEqual(restarted.get('confidence'), .9)
        restarted.save_concurrency(1, 8)
        self.assertEqual(self.store.concurrency(), {'ai': 1, 'study': 8})

    def test_invalid_save_never_changes_previous_settings(self):
        self.store.save_concurrency(3, 4)
        before = self.store.path.read_bytes()
        for bad in (True, 0, 9, '8', 2.5, None):
            for values in ((bad, 2), (2, bad)):
                with self.subTest(values=values), self.assertRaises(SettingsError):
                    self.store.save_concurrency(*values)
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_malformed_saved_value_falls_back_per_field_without_rewrite(self):
        for saved, expected in ((None, {'ai': 8, 'study': 8}),
                                ([], {'ai': 8, 'study': 8}),
                                ({'ai': 8}, {'ai': 8, 'study': 8}),
                                ({'ai': 99, 'study': 4}, {'ai': 8, 'study': 4}),
                                ({'ai': True, 'study': '8'}, {'ai': 8, 'study': 8})):
            self.store.set('concurrency', saved)
            before = self.store.path.read_bytes()
            self.assertEqual(self.store.concurrency(), expected)
            self.assertEqual(self.store.path.read_bytes(), before)


