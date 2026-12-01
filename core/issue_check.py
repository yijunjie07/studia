# -*- coding: utf-8 -*-
"""Backwards-compatible issue-check shim forwarding to core.observability.findings."""
from __future__ import annotations

from core.observability.findings import (
    FAILURE_CLASSES,
    FINDING_META,
    MAX_FINDINGS,
    MAX_LOGS,
    PLATFORM_NAMES,
    REPORTABLE_FAILURE_CLASSES,
    _clean_text,
    _dedupe_findings,
    _fingerprint,
    _headline,
    _sanitize_logs,
    _sanitize_shares,
    build_issue_check,
    format_issue_markdown,
    make_finding,
    normalize_evidence,
    should_report_failure,
    summarize_issue_gaps,
)

__all__ = [
    "FAILURE_CLASSES",
    "FINDING_META",
    "MAX_FINDINGS",
    "MAX_LOGS",
    "PLATFORM_NAMES",
    "REPORTABLE_FAILURE_CLASSES",
    "_clean_text",
    "_dedupe_findings",
    "_fingerprint",
    "_headline",
    "_sanitize_logs",
    "_sanitize_shares",
    "build_issue_check",
    "format_issue_markdown",
    "make_finding",
    "normalize_evidence",
    "should_report_failure",
    "summarize_issue_gaps",
]
