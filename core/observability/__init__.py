# -*- coding: utf-8 -*-
"""Unified observability package for Studia."""
from __future__ import annotations

from core.observability.events import (
    record_paper_summary,
    record_upstream_failure,
)
from core.observability.findings import (
    FAILURE_CLASSES,
    FINDING_META,
    FIXTURE_PARSERS,
    MAX_FINDINGS,
    MAX_LOGS,
    PLATFORM_NAMES,
    REPORTABLE_FAILURE_CLASSES,
    build_issue_check,
    format_issue_markdown,
    make_finding,
    normalize_evidence,
    normalize_fixture,
    should_report_failure,
    summarize_issue_gaps,
)
from core.observability.redact import (
    clean_message,
    fixture,
    redact,
    snapshot,
    summarize_fields,
    type_shape,
)
from core.observability.storage import (
    AUDIT_MAX_BYTES,
    DEFAULT_RETENTION_DAYS,
    EXPORT_LIMIT,
    AuditLog,
    DailyFileHandler,
    Logger,
    RedactFilter,
    export_logs,
    is_dev_mode,
    line_context,
)

__all__ = [
    "AUDIT_MAX_BYTES",
    "AuditLog",
    "DEFAULT_RETENTION_DAYS",
    "DailyFileHandler",
    "EXPORT_LIMIT",
    "FAILURE_CLASSES",
    "FINDING_META",
    "FIXTURE_PARSERS",
    "Logger",
    "MAX_FINDINGS",
    "MAX_LOGS",
    "PLATFORM_NAMES",
    "REPORTABLE_FAILURE_CLASSES",
    "RedactFilter",
    "build_issue_check",
    "clean_message",
    "export_logs",
    "fixture",
    "format_issue_markdown",
    "is_dev_mode",
    "line_context",
    "make_finding",
    "normalize_evidence",
    "normalize_fixture",
    "record_paper_summary",
    "record_upstream_failure",
    "redact",
    "should_report_failure",
    "snapshot",
    "summarize_fields",
    "summarize_issue_gaps",
    "type_shape",
]
