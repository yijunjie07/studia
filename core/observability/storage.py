# -*- coding: utf-8 -*-
"""Runtime file logging, retention cleanup, rotating audit log, and log export."""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from core.observability.redact import redact

DEFAULT_RETENTION_DAYS = 14
MAX_RETENTION_DAYS = 36500
AUDIT_MAX_BYTES = 10 * 1024 * 1024
EXPORT_LIMIT = 20 * 1024 * 1024

LOG_TIME = re.compile(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_LOG_FILE_RE = re.compile(r"^(?:studia|icve-ai-assistant)-log_(\d{4}-\d{2}-\d{2})\.log$")


class RedactFilter(logging.Filter):
    """Apply Layer 1 redaction to every log record before formatting."""

    def filter(self, record):
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def is_dev_mode() -> bool:
    """命令行是否带 -dev / --dev"""
    return any(arg in ("-dev", "--dev") for arg in sys.argv[1:])


def line_context():
    """Whose work a log line is, e.g. "alice/ab12cd34"; the web server replaces this, elsewhere it is empty."""
    return ""


_DEFAULT_LINE_CONTEXT = line_context


def _resolve_retention_days(retention_days: Optional[int]) -> int:
    try:
        if retention_days is None:
            raw = os.environ.get("STUDIA_LOG_RETENTION_DAYS", "").strip()
            if not raw:
                return DEFAULT_RETENTION_DAYS
            retention_days = int(raw)
        # Anything past a century means "keep forever"; date arithmetic overflows near 2.7 million years.
        return min(max(0, int(retention_days)), MAX_RETENTION_DAYS)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_RETENTION_DAYS


class DailyFileHandler(logging.FileHandler):
    """Writes each record to that day's file, pruning expired daily logs on init and rollover."""

    def __init__(self, directory=".", *, retention_days: Optional[int] = None):
        self.directory = Path(os.path.abspath(os.fspath(directory)))
        self.retention_days = _resolve_retention_days(retention_days)
        self.day = datetime.date.today()
        super().__init__(str(self._path_for(self.day)), encoding="utf-8", delay=True)
        self._cleanup(self.day)

    @staticmethod
    def path(day):
        return "./studia-log_{t}.log".format(t=day.isoformat())

    def _path_for(self, day: datetime.date) -> Path:
        return self.directory / ("studia-log_%s.log" % day.isoformat())

    def _cleanup(self, reference_day: datetime.date) -> None:
        if self.retention_days <= 0:
            return
        try:
            cutoff = reference_day - datetime.timedelta(days=self.retention_days)
            for entry in self.directory.iterdir():
                match = _LOG_FILE_RE.match(entry.name)
                if not match:
                    continue
                try:
                    file_day = datetime.date.fromisoformat(match.group(1))
                except ValueError:
                    continue
                if file_day < cutoff:
                    try:
                        if entry.is_file():
                            entry.unlink()
                    except OSError:
                        pass
        except Exception:  # cleanup must never stop a logger from being created
            pass

    @staticmethod
    def _resolve_who() -> str:
        # web/server.py monkeypatches core.log.line_context at runtime; honor that first.
        core_log = sys.modules.get("core.log")
        ctx_fn = getattr(core_log, "line_context", None) if core_log is not None else None
        if not callable(ctx_fn) or ctx_fn is _DEFAULT_LINE_CONTEXT:
            ctx_fn = line_context
        try:
            who = ctx_fn()
        except Exception:
            who = ""
        return "[%s]" % who if who else ""

    def emit(self, record):
        day = datetime.date.fromtimestamp(record.created)
        if day != self.day:
            # Called under the handler's lock (Handler.handle), so switching files is safe.
            if self.stream:
                self.stream.close()
                self.stream = None
            self.baseFilename = os.path.abspath(str(self._path_for(day)))
            self.day = day
            self._cleanup(day)
        record.who = self._resolve_who()
        super().emit(record)


class Logger:
    """Named logger configured with redaction filter and daily rotating file handler."""

    def __init__(self, name):
        self.logger = logging.getLogger(name)
        self.logger.setLevel(level=logging.DEBUG)
        if not any(isinstance(f, RedactFilter) for f in self.logger.filters):
            self.logger.addFilter(RedactFilter())

        # Console handlers are owned exclusively by ui.py.
        self.logger.propagate = True

        # 文件日志始终带完整上下文，便于排查
        if not any(isinstance(h, logging.FileHandler) for h in self.logger.handlers):
            formatter = logging.Formatter(
                "[%(asctime)s][%(thread)d][%(filename)s][line: %(lineno)d][%(levelname)s]%(who)s :: %(message)s"
            )
            fh = DailyFileHandler()
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(formatter)
            self.logger.addHandler(fh)

    def get_log(self):
        return self.logger


class AuditLog:
    """Append-only security audit log with single-backup size rotation."""

    def __init__(self, data_dir, *, max_bytes: int = AUDIT_MAX_BYTES):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "audit.log"
        self.backup_path = self.data_dir / "audit.log.1"
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def record(self, action, *, actor="", target="", ip="", ok=True) -> None:
        """Append one JSON audit event; swallow I/O failures to avoid disrupting requests."""
        try:
            line = json.dumps(
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "action": action,
                    "ok": ok,  # names are typed by anyone
                    "actor": str(actor)[:64],
                    "target": str(target)[:64],
                    "ip": str(ip)[:64],
                },
                ensure_ascii=False,
            )
            with self._lock:
                self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                if self.max_bytes > 0 and self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                    os.replace(self.path, self.backup_path)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
        except Exception:
            pass


def export_logs(directory, kind, start, end) -> str:
    """Log lines written between two epoch times. A line without its own time (a traceback)
    goes with the line before it. Runtime logs are one file per day; audit reads audit.log.1 then audit.log."""
    base = Path(directory)
    if kind == "audit":
        files = [base / "audit.log.1", base / "audit.log"]
    else:
        # From the day before: older servers kept writing into the file of the day they started.
        day = datetime.date.fromtimestamp(start) - datetime.timedelta(days=1)
        last = datetime.date.fromtimestamp(end)
        files = []
        while day <= last:
            files.extend(sorted(base.glob("*-log_%s.log" % day.isoformat())))
            day += datetime.timedelta(days=1)
    lines, size, keep = [], 0, False
    for path in files:
        try:
            if not path.is_file():
                continue
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if kind == "audit":
                        try:
                            stamp = json.loads(line)["time"]
                        except (ValueError, KeyError, TypeError):
                            continue
                    else:
                        match = LOG_TIME.match(line)
                        stamp = match[1] if match else None
                    if stamp:
                        try:
                            keep = start <= time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S")) <= end
                        except (ValueError, OverflowError):
                            keep = False
                    if keep:
                        lines.append(line)
                        size += len(line)
                        if size > EXPORT_LIMIT:
                            lines.append("……超过 20MB，后面的省略了，请缩短时间段\n")
                            return "".join(lines)
        except OSError:
            continue
    return "".join(lines) or "这段时间没有日志。\n"
