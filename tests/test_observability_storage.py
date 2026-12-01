import datetime
import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import core.log
from core.observability.storage import (
    AUDIT_MAX_BYTES,
    DEFAULT_RETENTION_DAYS,
    EXPORT_LIMIT,
    AuditLog,
    DailyFileHandler,
    export_logs,
)


class LogRetentionAndAuditTest(unittest.TestCase):
    def test_constants_match_contract(self):
        self.assertEqual(DEFAULT_RETENTION_DAYS, 14)
        self.assertEqual(AUDIT_MAX_BYTES, 10 * 1024 * 1024)
        self.assertEqual(EXPORT_LIMIT, 20 * 1024 * 1024)

    def test_daily_file_handler_prunes_only_expired_studia_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today = datetime.date.today()
            old_studia = root / f"studia-log_{(today - datetime.timedelta(days=20)).isoformat()}.log"
            old_legacy = root / f"icve-ai-assistant-log_{(today - datetime.timedelta(days=15)).isoformat()}.log"
            recent = root / f"studia-log_{(today - datetime.timedelta(days=3)).isoformat()}.log"
            audit = root / "audit.log"
            other = root / "custom-2020-01-01.log"
            bad_date = root / "studia-log_2020-99-99.log"
            for p in (old_studia, old_legacy, recent, audit, other, bad_date):
                p.write_text("x\n", encoding="utf-8")

            handler = DailyFileHandler(directory=root, retention_days=14)
            handler.close()

            self.assertFalse(old_studia.exists())
            self.assertFalse(old_legacy.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(audit.exists())
            self.assertTrue(other.exists())
            self.assertTrue(bad_date.exists())

    def test_daily_file_handler_zero_retention_disables_cleanup_and_oserror_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_file = root / "studia-log_2020-01-01.log"
            old_file.write_text("x\n", encoding="utf-8")
            handler = DailyFileHandler(directory=root, retention_days=0)
            handler.close()
            self.assertTrue(old_file.exists())

            with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                handler2 = DailyFileHandler(directory=root, retention_days=14)
                handler2.close()
            self.assertTrue(old_file.exists())

    def test_daily_file_handler_reads_env_var_and_prunes_on_date_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today = datetime.date.today()
            # 10 days old: kept under 14-day default, pruned once rollover jumps +6 days with retention=14 (cutoff=today-8)
            ten_days_ago = root / f"studia-log_{(today - datetime.timedelta(days=10)).isoformat()}.log"
            ten_days_ago.write_text("old\n", encoding="utf-8")
            # 5 days old under env retention=3 should be pruned immediately on init
            five_days_ago = root / f"studia-log_{(today - datetime.timedelta(days=5)).isoformat()}.log"
            five_days_ago.write_text("older\n", encoding="utf-8")

            with patch.dict(os.environ, {"STUDIA_LOG_RETENTION_DAYS": "3"}):
                handler = DailyFileHandler(directory=root)
                handler.close()
            self.assertFalse(five_days_ago.exists())
            self.assertFalse(ten_days_ago.exists())

            # Invalid env var falls back cleanly to default 14 days
            border_file = root / f"studia-log_{(today - datetime.timedelta(days=10)).isoformat()}.log"
            border_file.write_text("border\n", encoding="utf-8")
            with patch.dict(os.environ, {"STUDIA_LOG_RETENTION_DAYS": "not-an-int"}):
                handler2 = DailyFileHandler(directory=root)
                handler2.setFormatter(logging.Formatter("%(message)s"))
                self.assertTrue(border_file.exists())
                # Rollover 6 days ahead -> border_file is now 16 days before record date (> 14)
                future_ts = time.time() + 6 * 86400
                record = logging.LogRecord("test.rollover", logging.INFO, __file__, 1, "future", None, None)
                record.created = future_ts
                handler2.handle(record)
                handler2.close()
            self.assertFalse(border_file.exists())

    def test_daily_file_handler_resolves_core_log_line_context_dynamically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handler = DailyFileHandler(directory=root, retention_days=14)
            handler.setFormatter(logging.Formatter("%(who)s %(message)s"))
            original_ctx = core.log.line_context
            try:
                core.log.line_context = lambda: "alice/job123"
                record = logging.LogRecord("test.ctx", logging.INFO, __file__, 1, "hello", None, None)
                handler.handle(record)
            finally:
                core.log.line_context = original_ctx
                handler.close()

            log_file = next(root.glob("studia-log_*.log"))
            self.assertEqual(log_file.read_text(encoding="utf-8").strip(), "[alice/job123] hello")

    def test_audit_log_rotates_at_max_bytes_and_export_reads_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit = AuditLog(root, max_bytes=120)
            start = time.time() - 5
            audit.record("login", actor="alice", ip="127.0.0.1")
            audit.record("login", actor="bob", ip="127.0.0.1")
            audit.record("login", actor="carol", ip="127.0.0.1")
            end = time.time() + 5

            self.assertTrue((root / "audit.log").exists())
            self.assertTrue((root / "audit.log.1").exists())
            self.assertEqual(oct((root / "audit.log").stat().st_mode & 0o777), "0o600")
            exported = export_logs(root, "audit", start, end)
            actors = [json.loads(line)["actor"] for line in exported.strip().splitlines()]
            self.assertEqual(actors, ["alice", "bob", "carol"])

    def test_audit_log_swallows_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit = AuditLog(root, max_bytes=120)
            with patch("os.open", side_effect=OSError("disk full")):
                audit.record("login", actor="alice", ip="127.0.0.1")

    def test_export_logs_truncates_at_export_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day_file = root / "studia-log_2026-11-01.log"
            payload = "A" * 1024
            line = f"[2026-11-01 09:30:00,001][1][a.py][line: 1][INFO] :: {payload}\n"
            repeats = (EXPORT_LIMIT // len(line)) + 50
            day_file.write_text(line * repeats, encoding="utf-8")

            at = lambda text: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))
            exported = export_logs(root, "app", at("2026-11-01 09:00"), at("2026-11-01 10:00"))
            self.assertIn("……超过 20MB，后面的省略了，请缩短时间段", exported)


class RetentionOverflowTest(unittest.TestCase):
    def test_absurd_retention_values_never_stop_a_logger(self):
        from core.observability.storage import MAX_RETENTION_DAYS, DailyFileHandler

        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory) / "studia-log_2000-01-01.log"
            old.write_text("old")
            for value in (10 ** 7, 10 ** 30):
                handler = DailyFileHandler(directory, retention_days=value)
                self.assertEqual(handler.retention_days, MAX_RETENTION_DAYS)
                handler.close()
            with patch.dict(os.environ, {"STUDIA_LOG_RETENTION_DAYS": "1000000"}):
                handler = DailyFileHandler(directory)
                self.assertEqual(handler.retention_days, MAX_RETENTION_DAYS)
                handler.close()
            self.assertTrue(old.exists())


if __name__ == "__main__":
    unittest.main()
