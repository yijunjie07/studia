# -*- coding: utf-8 -*-
"""Unified upstream failure diagnostics and per-paper summary logging."""
from __future__ import annotations

import logging
import urllib.parse
from typing import Any, Optional

from core.observability.redact import clean_message, redact, type_shape


def _endpoint(url: Any) -> str:
    parts = urllib.parse.urlsplit(str(url or ""))
    return parts.netloc + parts.path


def _clean_captcha_type(captcha_type: Any) -> str:
    raw = str(captcha_type or "").strip()
    if not raw:
        return "未知"
    if "=" in raw:
        field, value = raw.split("=", 1)
        clean_field = clean_message(field, 40)
        clean_value = clean_message(value, 40)
        return "%s=%s" % (clean_field, clean_value) if clean_field else (clean_value or "未知")
    return clean_message(raw, 40) or "未知"


def record_upstream_failure(
    log: Any,
    *,
    platform: str,
    method: str,
    url: str,
    status: Optional[int] = None,
    biz_code: Any = None,
    message: Any = None,
    payload: Any = None,
    elapsed_ms: Optional[float] = None,
    captcha: bool = False,
    captcha_type: Optional[str] = None,
    level: int = logging.WARNING,
) -> None:
    """Log one compact, redacted upstream failure line via caller's logger without altering flow."""
    try:
        endpoint = _endpoint(url)
        http_text = str(status) if status not in (None, "") else "无响应"
        parts = [
            "%s接口失败：%s %s" % (platform, str(method or "").upper(), endpoint),
            "HTTP %s" % http_text,
        ]
        if biz_code is not None:
            parts.append("业务码 %s" % clean_message(biz_code, 20))
        if message is not None:
            parts.append("提示：%s" % (clean_message(message) or "（空）"))
        if captcha:
            parts.append("验证类型：%s" % _clean_captcha_type(captcha_type))
        if payload is not None:
            parts.append("响应字段：%s" % type_shape(payload))
        if elapsed_ms is not None:
            parts.append("耗时 %dms" % max(0, int(round(float(elapsed_ms)))))
        if log is not None:
            log.log(level, " · ".join(parts))
    except Exception:
        if log is not None:
            try:
                log.debug("记录上游接口失败诊断失败", exc_info=True)
            except Exception:
                pass


def record_paper_summary(
    log: Any,
    *,
    platform: str,
    course: Any,
    paper: Any,
    status: Any,
    total: int,
    reused: int = 0,
    ai_ok: int = 0,
    ai_retries: int = 0,
    guessed: int = 0,
    elapsed_s: float = 0.0,
    message: str = "",
) -> None:
    """Log one compact per-paper summary line at INFO level without exposing secrets."""
    try:
        course_text = redact(" ".join(str(course or "未知课程").split()))[:120]
        paper_text = redact(" ".join(str(paper or "未命名试卷").split()))[:120]
        status_text = redact(" ".join(str(status or "").split()))[:40]
        parts = [
            str(platform or ""),
            "课程「%s」" % course_text,
            paper_text,
            "汇总：%s" % status_text,
            "共 %d 题（记忆复用 %d / AI %d / 重试 %d / 兜底 %d）"
            % (int(total), int(reused), int(ai_ok), int(ai_retries), int(guessed)),
            "耗时 %.1fs" % max(0.0, float(elapsed_s)),
        ]
        msg_text = redact(" ".join(str(message or "").split()))[:160]
        if msg_text:
            parts.append(msg_text)
        if log is not None:
            log.info(" · ".join(parts))
    except Exception:
        if log is not None:
            try:
                log.debug("记录试卷汇总诊断失败", exc_info=True)
            except Exception:
                pass
