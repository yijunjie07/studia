# -*- coding: utf-8 -*-
# @Time : 2022/5/23 10:44
# @Author : Melon
# @Site :
# @Note :
# @File : log.py
# @Software: PyCharm
"""Backwards-compatible logging shim forwarding to core.observability."""

from core.observability.redact import _SENSITIVE_KEY, redact, summarize_fields
from core.observability.storage import (
    DailyFileHandler,
    Logger,
    RedactFilter,
    is_dev_mode,
    line_context,
)

__all__ = [
    "DailyFileHandler",
    "Logger",
    "RedactFilter",
    "_SENSITIVE_KEY",
    "is_dev_mode",
    "line_context",
    "redact",
    "summarize_fields",
]
