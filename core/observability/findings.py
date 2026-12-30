# -*- coding: utf-8 -*-
"""Failure classification, structured finding evidence, fingerprints, Markdown rendering, and gap aggregation."""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Optional

from core.observability.redact import _clean_html_text, fixture, redact, snapshot

FAILURE_CLASSES = ("adaptation", "protocol", "transient", "risk", "eligibility", "ai")
REPORTABLE_FAILURE_CLASSES = frozenset({"adaptation", "protocol"})

FINDING_META = {
    "unknown_type": ("未适配资源类型", "unknown"),
    "skipped_unit": ("跳过无法处理的节点", "skipped"),
    "unverified_unit": ("提交后平台未标记完成", "unverified"),
    "resource_error": ("学习单元处理失败", "failed"),
    "activity_error": ("课程活动未完成", "failed"),
    "empty_units": ("未读取到可学习内容", "skipped"),
    "unsupported_course": ("未适配的课程类型", "unknown"),
    "paper_skipped": ("试卷暂不支持或被跳过", "skipped"),
    "paper_error": ("试卷未能完成", "failed"),
    "paper_unknown": ("交卷结果未确认", "unverified"),
    "paper_grade": ("交卷后成绩异常", "unverified"),
    "job_error": ("任务执行异常", "failed"),
}

PLATFORM_NAMES = {"mooc": "智慧职教", "zhs": "智慧树", "zyk": "资源库", "cx": "学习通"}
MAX_FINDINGS = 30
MAX_LOGS = 25

EVIDENCE_KEYS = (
    "stage",
    "question_no",
    "type_id",
    "type_name",
    "title",
    "endpoint",
    "http_status",
    "biz_code",
    "snapshot",
    "fixture",
    "unit",
)
# Which parser replays evidence["fixture"] (tests/test_adaptation_fixtures.py): 智慧树共享课题目,
# 智慧树考试/作业的单题, and one MOOC question (with its questionSubList, if any).
FIXTURE_PARSERS = ("zhs.shared", "zhs.exam", "mooc", "cx.work")
MAX_FIXTURES = 5  # per issue check: each may be several KB
_EVIDENCE_INT_KEYS = frozenset({"type_id", "http_status", "biz_code"})
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def should_report_failure(failure_class: Optional[str]) -> bool:
    """Return True when a failure should auto-enter adaptation issue reporting."""
    if failure_class in (None, ""):
        return True
    if not isinstance(failure_class, str):
        return False
    return failure_class in REPORTABLE_FAILURE_CLASSES


def _clean_text(value: Any, limit: int = 240) -> str:
    if value in (None, ""):
        return ""
    try:
        text = _CTRL.sub("", str(value)).strip()
        text = " ".join(text.split())
        text = redact(text)
        if len(text) > limit:
            text = text[:limit] + "…"
        return text
    except Exception:
        return ""


def _cap_text(value: Any, limit: int, *, strip_html: bool = False) -> str:
    if value in (None, ""):
        return ""
    try:
        raw = _clean_html_text(value) if strip_html else str(value)
        text = _CTRL.sub("", raw).strip()
        text = " ".join(text.split())
        text = redact(text)
        if len(text) > limit:
            text = (text[: max(0, limit - 1)] + "…") if limit > 1 else text[:limit]
        return text
    except Exception:
        return ""


def replay_options(raw: dict) -> dict:
    """Keep the same parser constraints when a question or a whole paper is replayed."""
    if raw.get("parser") == "zhs.exam" and raw.get("allow_images") is True:
        return {"allow_images": True}
    if raw.get("parser") == "mooc" and raw.get("site") in ("zyk", "zjy"):
        return {"site": raw["site"]}
    return {}


def normalize_fixture(raw: Any) -> Optional[dict]:
    """Redact one question while retaining the parser and its options."""
    if not isinstance(raw, dict) or raw.get("parser") not in FIXTURE_PARSERS or not isinstance(raw.get("question"), dict):
        return None
    question = fixture(raw["question"], require_complete=True)
    if not isinstance(question, dict) or not question:
        return None
    return {"parser": raw["parser"], "question": question, **replay_options(raw)}


def normalize_evidence(raw: Any) -> Optional[dict]:
    """Whitelist, sanitize, and bound structured adaptation evidence; return None if empty."""
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        clean = {}
        for key in EVIDENCE_KEYS:
            if key not in raw:
                continue
            val = raw[key]
            if val in (None, ""):
                continue
            if key == "fixture":
                fx = normalize_fixture(val)
                if fx:
                    clean["fixture"] = fx
                continue
            if key == "unit":
                from core.observability.runs import normalize_unit_capture  # runs imports this module
                unit = normalize_unit_capture(val)
                if unit:
                    clean["unit"] = unit
                continue
            if key == "snapshot":
                if val in ({}, []):
                    continue
                snap = snapshot(val)
                if snap not in (None, "", {}, []):
                    clean["snapshot"] = snap
                continue
            if key in _EVIDENCE_INT_KEYS and isinstance(val, int) and not isinstance(val, bool):
                clean[key] = val
                continue
            limit = 80 if key == "title" else 120
            text = _cap_text(val, limit, strip_html=(key == "title"))
            if text:
                clean[key] = text
        return clean or None
    except Exception:
        return None


def make_finding(
    code: str,
    *,
    name: str = "",
    kind: str = "",
    detail: str = "",
    fields: str = "",
    label: str = "",
    reason_key: str = "",
    evidence: Optional[dict] = None,
) -> dict:
    """Build one sanitized finding dict safe to show in the UI and store in issue reports."""
    default_label, bucket = FINDING_META.get(code, ("未完成项", "failed"))
    finding = {
        "code": str(code or "job_error")[:40],
        "bucket": bucket,
        "label": _clean_text(label or default_label, 60),
        "name": _clean_text(name, 120),
        "kind": _clean_text(kind, 60),
        "detail": _clean_text(detail, 240),
        "fields": _clean_text(fields, 320),
    }
    clean_reason = _clean_text(reason_key, 80)
    if clean_reason:
        finding["reason_key"] = clean_reason
    norm_evidence = normalize_evidence(evidence)
    if norm_evidence:
        finding["evidence"] = norm_evidence
    return finding


def _dedupe_findings(findings: Any) -> list:
    items = []
    seen = set()
    for raw in findings or ():
        if not isinstance(raw, dict):
            continue
        item = make_finding(
            raw.get("code", "job_error"),
            name=raw.get("name", ""),
            kind=raw.get("kind", ""),
            detail=raw.get("detail", ""),
            fields=raw.get("fields", ""),
            label=raw.get("label", ""),
            reason_key=raw.get("reason_key", ""),
            evidence=raw.get("evidence"),
        )
        key = (
            item["code"],
            item["name"],
            item["kind"],
            item.get("reason_key", ""),
            item["detail"],
        )
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= MAX_FINDINGS:
            break
    return items


def _fingerprint(platform: Any, course_kind: Any, course_id: Any, job_kind: Any, items: Any) -> str:
    sigs = sorted({
        (
            str(item.get("code") or ""),
            str(item.get("kind") or ""),
            str(item.get("reason_key") or ""),
        )
        for item in (items or ())
        if isinstance(item, dict)
    })
    sig_parts = [
        "%s:%s:%s" % (code, kind, rk) if rk else "%s:%s" % (code, kind)
        for code, kind, rk in sigs
    ]
    basis = "|".join([
        str(platform or ""),
        str(course_kind or ""),
        str(course_id or ""),
        str(job_kind or ""),
        ",".join(sig_parts),
    ])
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _headline(job_kind: str, counts: dict, items: list) -> str:
    total = counts["total"]
    if job_kind == "answer":
        if any(item.get("code") == "paper_grade" for item in items):
            return "检测到交卷后成绩异常，请核对平台判分"
        return "有 %d 份试卷未能自动完成或被跳过" % total
    if counts["unknown"] and counts["unverified"]:
        return "发现 %d 项未适配或提交后仍未完成的内容" % total
    if counts["unknown"]:
        return "发现 %d 项暂未适配的课程内容" % counts["unknown"]
    if counts["unverified"]:
        return "有 %d 项提交后平台仍未标记完成" % counts["unverified"]
    if counts["skipped"] and not counts["failed"]:
        return "有 %d 项学习内容被跳过，无法自动完成" % counts["skipped"]
    if counts["failed"] and not counts["skipped"]:
        return "有 %d 项任务环节执行失败" % counts["failed"]
    return "检测到 %d 项未能完成或被跳过的课程内容" % total


def _sanitize_logs(lines: Any) -> list:
    if not isinstance(lines, list):
        return []
    diagnostics = []
    important = []
    normal = []
    seen = set()
    for entry in lines:
        if not isinstance(entry, dict):
            continue
        text = _clean_text(entry.get("text", ""), 260)
        if not text:
            continue
        stamp = entry.get("time", "")
        if not stamp and isinstance(entry.get("t"), (int, float)):
            try:
                stamp = time.strftime("%H:%M", time.localtime(entry["t"]))
            except (ValueError, OverflowError, OSError):
                stamp = ""
        row = {
            "time": _clean_text(stamp, 16),
            "level": _clean_text(entry.get("level", ""), 16),
            "text": text,
        }
        if text in seen:
            continue
        seen.add(text)
        if entry.get("paper_diagnostic"):
            diagnostics.append(row)
        elif row["level"] in ("error", "warn"):
            important.append(row)
        else:
            normal.append(row)
    return (diagnostics + important + normal)[:MAX_LOGS]


def _numbered_questions(paper):
    """MOOC numbers flattened subquestions, while shared courses use e.g. 2.1 for the first child."""
    for question in paper["questions"]:
        children = question.get("questionSubList") if paper["parser"] == "mooc" and isinstance(question, dict) else None
        for _ in range(len(children) if isinstance(children, list) and children else 1):
            yield question


def truncated_options(question):
    """Old captures could cut an encoded option array in the middle of a value."""
    children = question.get("questionSubList")
    rows = [question] + (children if isinstance(children, list) else [])
    return any(isinstance(value, str) and value.lstrip().startswith("[") and value.rstrip().endswith("…")
               for row in rows if isinstance(row, dict)
               for value in (row.get("dataJson"), row.get("optionAnswer")))


def complete_question_evidence(items, load_papers):
    """Fill grouped errors from the same job. Most archived checks need no extra paper read."""
    papers = None
    remaining = MAX_FIXTURES - sum(bool(ev.get("fixture")) + len(ev.get("related_fixtures", {}))
                                   for ev in (item.get("evidence") or {} for item in items))
    for item in items:
        ev = item.get("evidence") or {}
        first = ev.get("fixture")
        if ev.get("stage") != "parse_question" or not first or ev.get("related_fixtures") or ev.get("fixture_note"):
            continue
        if truncated_options(first["question"]):
            del ev["fixture"]
            ev["fixture_note"] = "旧样本的选项数据已截断，无法完整回放"
            remaining += 1
            continue
        numbers = str(ev.get("question_no") or "").split("、")
        if len(numbers) < 2:
            continue
        if papers is None:
            papers = load_papers() or ()
        candidates = [p for p in papers if isinstance(p, dict) and isinstance(p.get("questions"), list)
                      and p.get("parser") == first.get("parser") and p.get("kind") == item.get("kind")
                      and p.get("name") == item.get("name") and replay_options(p) == replay_options(first)]
        questions = list(_numbered_questions(candidates[0])) if len(candidates) == 1 else []

        def sample(number):
            if not re.fullmatch(r"[1-9]\d{0,4}(?:\.[1-9]\d{0,4})?", number):
                return None
            pos = int(number.split(".")[0]) - 1
            if pos >= len(questions):
                return None
            return normalize_fixture(dict(first, question=questions[pos]))

        if sample(numbers[0]) != first:
            ev["fixture_note"] = "其余题目未保留可核对的同次试卷样本"
            continue
        related, missing = {}, []
        for number in numbers[1:]:
            fx = sample(number)
            if fx and (fx == first or fx in related.values()):
                continue  # several failed children can share one whole parent
            if not fx or remaining <= 0:
                missing.append(number)
                continue
            related[number] = fx
            remaining -= 1
        if related:
            ev["related_fixtures"] = related
        if missing:
            ev["fixture_note"] = "第 %s 题未保留完整样本%s" % (
                "、".join(missing), "（已达样本数量上限）" if remaining <= 0 else "")


def _sanitize_shares(shares: Any) -> Optional[dict]:
    if not isinstance(shares, dict):
        return None
    clean = {}
    for key, value in list(shares.items())[:16]:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clean[str(key)[:32]] = value
    return clean or None


def build_issue_check(job: Any, *, findings: Any, course_meta: Optional[dict] = None) -> Optional[dict]:
    """Build a compact, redacted post-task check summary, or None when everything succeeded cleanly."""
    try:
        items = _dedupe_findings(findings)
        if not items:
            return None
        kept = {"fixture": 0, "unit": set()}
        for item in items:
            evidence = item.get("evidence")
            if isinstance(evidence, dict) and evidence.get("stage") == "parse_question" and not evidence.get("fixture"):
                evidence["fixture_note"] = "未保留完整样本（原始结构缺失或超过容量限制）"
            if isinstance(evidence, dict) and "fixture" in evidence:
                if kept["fixture"] >= MAX_FIXTURES:
                    del evidence["fixture"]
                    evidence["fixture_note"] = "未保留完整样本（已达样本数量上限）"
                else:
                    kept["fixture"] += 1
            if isinstance(evidence, dict) and "unit" in evidence:
                # One node per kind of unit is enough to replay all of that kind (web/replay.py).
                kind = (item.get("code"), item.get("kind"))
                if kind in kept["unit"] or len(kept["unit"]) >= MAX_FIXTURES:
                    del evidence["unit"]
                else:
                    kept["unit"].add(kind)
        job_dict = job if isinstance(job, dict) else {}
        complete_question_evidence(items, lambda: job_dict.get("captures"))
        meta = course_meta if isinstance(course_meta, dict) else {}
        platform = str(job_dict.get("platform") or "")
        course_id = str(job_dict.get("course") or "")
        course_name = _clean_text(job_dict.get("course_name") or "未知课程", 120)
        course_type = _clean_text(meta.get("type") or "", 60)
        course_kind = _clean_text(meta.get("kind") or platform, 40)
        progress = meta.get("progress")
        if isinstance(progress, bool) or not isinstance(progress, (int, float)):
            progress = None
        job_kind = str(job_dict.get("kind") or "")
        counts = {"failed": 0, "skipped": 0, "unverified": 0, "unknown": 0, "total": len(items)}
        for item in items:
            bucket = item.get("bucket")
            if bucket in counts:
                counts[bucket] += 1
        return {
            "fingerprint": _fingerprint(platform, course_kind, course_id, job_kind, items),
            "platform": platform,
            "platform_name": PLATFORM_NAMES.get(platform, platform or "未知平台"),
            "course_id": course_id,
            "course_name": course_name,
            "course_type": course_type,
            "course_kind": course_kind,
            "progress": progress,
            "shares": _sanitize_shares(meta.get("shares")),
            "job_id": str(job_dict.get("id") or ""),
            "job_kind": job_kind,
            "job_title": _clean_text(job_dict.get("title") or job_kind or "任务", 40),
            "job_state": str(job_dict.get("state") or ""),
            "job_summary": _clean_text(job_dict.get("summary") or "", 180),
            "headline": _headline(job_kind, counts, items),
            "counts": counts,
            "items": items,
            "logs": _sanitize_logs(job_dict["trail"][::-1] if job_dict.get("trail") else job_dict.get("lines")),
            "created_at": time.time(),
        }
    except Exception:
        return None


FIXTURE_HEADING = "完整题目结构（存成 tests/fixtures/adaptation/ 下的 .json 即可回放）"


def _format_evidence_summary(ev: dict) -> str:
    parts = []
    if ev.get("stage"):
        parts.append("阶段=%s" % ev["stage"])
    if ev.get("question_no"):
        parts.append("题号=%s" % ev["question_no"])
    has_tid = ev.get("type_id") not in (None, "")
    tname = ev.get("type_name") or ""
    if has_tid and tname:
        parts.append("题型=%s（%s）" % (ev["type_id"], tname))
    elif has_tid:
        parts.append("题型=%s" % ev["type_id"])
    elif tname:
        parts.append("题型=%s" % tname)
    if ev.get("title"):
        parts.append("题干=%s" % ev["title"])
    api_parts = []
    if ev.get("endpoint"):
        api_parts.append(str(ev["endpoint"]))
    if ev.get("http_status") not in (None, ""):
        api_parts.append("HTTP %s" % ev["http_status"])
    if ev.get("biz_code") not in (None, ""):
        api_parts.append("biz=%s" % ev["biz_code"])
    if api_parts:
        parts.append("接口=%s" % " ".join(api_parts))
    if ev.get("fixture_note"):
        parts.append(ev["fixture_note"])
    return ", ".join(parts)


def format_issue_markdown(check: Any, *, note: str = "") -> str:
    """Format one issue_check payload into a clean, redacted Markdown block for copying."""
    try:
        payload = check if isinstance(check, dict) else {}
        lines = [
            "### 课程适配问题诊断",
            "- 平台：%s%s" % (
                payload.get("platform_name") or payload.get("platform") or "未知",
                "（%s）" % payload["course_type"] if payload.get("course_type") else "",
            ),
            "- 课程：%s（ID: `%s`，课型: `%s`）" % (
                payload.get("course_name") or "未知课程",
                payload.get("course_id") or "",
                payload.get("course_kind") or "",
            ),
            "- 任务：%s · 状态：%s%s" % (
                payload.get("job_title") or payload.get("job_kind") or "任务",
                payload.get("job_state") or "",
                "（%s）" % payload["job_summary"] if payload.get("job_summary") else "",
            ),
        ]
        if payload.get("progress") is not None:
            lines.append("- 当前进度：%s%%" % payload["progress"])
        if isinstance(payload.get("shares"), dict) and payload["shares"]:
            parts = ["%s=%s" % (k, v) for k, v in payload["shares"].items() if v]
            if parts:
                lines.append("- 考核占比：%s" % ", ".join(parts))
        clean_note = _clean_text(note, 500)
        if clean_note:
            lines.append("- 补充说明：%s" % clean_note)
        raw_items = payload.get("items") if isinstance(payload.get("items"), list) else []
        lines.append("")
        lines.append("#### 检测到的问题（共 %d 项）" % len(raw_items))
        for idx, item in enumerate(raw_items, 1):
            if not isinstance(item, dict):
                continue
            head = "%d. [%s] %s" % (idx, item.get("label") or item.get("code") or "job_error", item.get("name") or "未命名")
            if item.get("kind"):
                head += "（类型：`%s`）" % item["kind"]
            lines.append(head)
            if item.get("detail"):
                lines.append("   - 说明：%s" % item["detail"])
            if item.get("fields"):
                lines.append("   - 字段：`%s`" % item["fields"])
            ev = item.get("evidence")
            if isinstance(ev, dict) and ev:
                ev_line = _format_evidence_summary(ev)
                if ev_line:
                    lines.append("   - 证据：%s" % ev_line)
                snap = ev.get("snapshot")
                if snap not in (None, "", {}, []):
                    try:
                        snap_json = json.dumps(
                            snap,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            default=str,
                        )
                    except Exception:
                        snap_json = ""
                    if snap_json:
                        lines.append("   - 结构快照：")
                        lines.append("     ```json")
                        lines.append("     %s" % snap_json)
                        lines.append("     ```")
                samples = {"": ev.get("fixture"), **(ev.get("related_fixtures") or {})}
                for number, fx in samples.items():
                    if not isinstance(fx, dict) or not fx:
                        continue
                    try:
                        fx_json = json.dumps(fx, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
                    except Exception:
                        fx_json = ""
                    if fx_json:
                        prefix = "第 %s 题 · " % number if number else ""
                        lines.append("   - %s%s：" % (prefix, FIXTURE_HEADING))
                        lines.append("     ```json")
                        lines.append("     %s" % fx_json)
                        lines.append("     ```")
        logs = payload.get("logs") if isinstance(payload.get("logs"), list) else []
        if logs:
            lines.append("")
            lines.append("#### 相关日志")
            for row in logs[:MAX_LOGS]:
                if not isinstance(row, dict):
                    continue
                prefix = "[%s] " % row["time"] if row.get("time") else ""
                lines.append("- %s%s" % (prefix, row.get("text") or ""))
        return "\n".join(lines)
    except Exception:
        return "### 课程适配问题诊断\n- 诊断内容格式化失败"


def summarize_issue_gaps(reports: Any, *, limit: int = 8) -> list:
    """Aggregate open adaptation reports across courses by (platform, code, kind, reason_key) to surface top gaps."""
    try:
        groups = {}
        for report in reports or ():
            if not isinstance(report, dict) or report.get("status") != "open":
                continue
            platform = str(report.get("platform") or "")
            payload = report.get("payload") if isinstance(report.get("payload"), dict) else {}
            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            if not items:
                continue
            course_key = (platform, str(report.get("course_id") or report.get("course_name") or ""))
            course_name = str(report.get("course_name") or "未知课程")
            updated = float(report.get("updated") or 0)
            hit_count = int(report.get("report_count") or 1)
            reporter_count = int(report.get("reporter_count") or 1)
            is_manual = (report.get("source") or "manual") == "manual"
            usernames = {
                str(u.get("username") or "").strip()
                for u in (report.get("reporters") or ())
                if isinstance(u, dict) and str(u.get("username") or "").strip()
            }

            seen_keys = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("code") or "job_error")
                kind = str(item.get("kind") or "")
                reason_key = str(item.get("reason_key") or "")
                gap_key = (
                    "%s|%s|%s|%s" % (platform, code, kind, reason_key)
                    if reason_key
                    else "%s|%s|%s" % (platform, code, kind)
                )
                if gap_key in seen_keys:
                    continue
                seen_keys.add(gap_key)
                default_label, default_bucket = FINDING_META.get(code, ("未完成项", "failed"))
                bucket = str(item.get("bucket") or default_bucket)
                label = str(item.get("label") or default_label)
                group = groups.get(gap_key)
                if group is None:
                    group = {
                        "key": gap_key,
                        "platform": platform,
                        "platform_name": PLATFORM_NAMES.get(platform, platform or "未知平台"),
                        "code": code,
                        "bucket": bucket,
                        "label": label,
                        "kind": kind,
                        "reason_key": reason_key,
                        "courses": set(),
                        "users": set(),
                        "max_reporter_count": 0,
                        "report_count": 0,
                        "hit_count": 0,
                        "manual_count": 0,
                        "auto_count": 0,
                        "latest": 0.0,
                        "sample_course": course_name,
                    }
                    groups[gap_key] = group
                group["courses"].add(course_key)
                group["users"].update(usernames)
                group["max_reporter_count"] = max(group["max_reporter_count"], reporter_count)
                group["report_count"] += 1
                group["hit_count"] += hit_count
                if is_manual:
                    group["manual_count"] += 1
                else:
                    group["auto_count"] += 1
                if updated >= group["latest"]:
                    group["latest"] = updated
                    group["sample_course"] = course_name

        summary = []
        for group in groups.values():
            user_count = max(len(group["users"]), group["max_reporter_count"])
            summary.append({
                "key": group["key"],
                "platform": group["platform"],
                "platform_name": group["platform_name"],
                "code": group["code"],
                "bucket": group["bucket"],
                "label": group["label"],
                "kind": group["kind"],
                "reason_key": group["reason_key"],
                "course_count": len(group["courses"]),
                "report_count": group["report_count"],
                "user_count": user_count,
                "hit_count": group["hit_count"],
                "manual_count": group["manual_count"],
                "auto_count": group["auto_count"],
                "latest": group["latest"],
                "sample_course": group["sample_course"],
            })
        summary.sort(key=lambda g: (-g["user_count"], -g["course_count"], -g["hit_count"], -g["latest"]))
        return summary[:limit] if limit else summary
    except Exception:
        return []
