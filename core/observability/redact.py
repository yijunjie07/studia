# -*- coding: utf-8 -*-
"""Layered redaction, upstream type shape inspection, and bounded schema snapshots."""
from __future__ import annotations

import hashlib
import html as html_module
import json
import math
import re
from typing import Any, Iterable, Optional, Set, Tuple

# Layer 1: global plaintext redaction (never breaks numeric platform IDs or API paths)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[^\s,'\"}]+")
_CREDENTIAL_KV_RE = re.compile(
    r"(?i)((?:access_token|refresh_token|token|api_?key|password|pwd|secretStr|secret|authorization|cookie|ticket)"
    r"[\"']?\s*[:=]\s*[\"']?)([^\s,\"'&}\]]+)"
)
_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:token|ticket|pwd|secretStr|access_token|refresh_token|password|secret|api_?key|"
    r"sign|signature|auth_key|ossaccesskeyid|expires|x-amz-signature|x-oss-signature)=)([^&\s\"']+)"
)
_URL_WITH_QUERY_RE = re.compile(r"(https?://[^\s?#\"'<>]+)\?[^\s\"'<>]+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MOBILE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")

# Layer 2: strict upstream untrusted text redaction (matches zhs/api.py policy)
_STRICT_SENSITIVE_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\d{7,}|[A-Za-z0-9+/=_-]{16,}")

# Layer 3: key-aware redaction & snapshot rules
_SENSITIVE_KEY = re.compile(
    r"(?i)token|cookie|password|passwd|secret|authorization|api_?key|"
    r"ticket|session|phone|mobile|email|id_?card|student_?(?:no|num|code)|stu_?(?:no|num)|"
    r"user_?account|login_?name|real_?name|uuid"
)
_HIGH_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=._-]{24,}")
_EID_SNAPSHOT_RE = re.compile(r"str\(len=\d+\)")
_DIGITS_RE = re.compile(r"[0-9]{7,}")

_INVISIBLE_CHARS = (
    "\u200b", "\u200c", "\u200d", "\ufeff",
    "\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
)

_PRIORITY_KEYS: Tuple[str, ...] = (
    "id", "typeId", "typeName", "questionType", "questionTypeName",
    "name", "title", "content", "code", "status", "msg", "message",
    "resourcesType", "resourcesDistributeType", "fileType", "cellType",
    "categoryName", "questionChildrens", "questionOptions", "optionVos",
    "questionDatas", "listenData", "dataJson", "dataArr",
)

_NUMERIC_WHITELIST_KEYS = frozenset({
    "id", "courseid", "courseinfoid", "examid", "questionid", "lessonid",
    "videoid", "recruitid", "classid", "knowledgeid", "typeid",
    "questiontypeid", "parentid", "chapterid", "categoryid", "paperid",
    "stuexamid", "examtestid", "groupid", "nodeid", "cellid", "sectionid",
    "unitid", "listenid", "code", "status", "score", "totalscore",
    "videosec", "questionscore", "answernum", "questioncount", "sort",
    "sortorder", "version", "resourcestype", "resourcesdistributetype",
    "celltype", "source", "isframe",
})

_TEXT_WHITELIST_KEYS = frozenset({
    "name", "title", "content", "msg", "message", "typename",
    "questiontypename", "categoryname", "resourcesname", "knowledgename",
    "coursename", "papername", "examname", "description", "desc",
    "label", "hint", "tip", "analysis", "answer",
})


def _clean_html_text(text: Any) -> str:
    """Strip HTML tags and invisible control characters with pure stdlib."""
    if text is None:
        return ""
    value = str(text)
    if not value:
        return ""
    value = re.sub(r"<br\s*/?>", " ", value, flags=re.I)
    value = re.sub(r"</p\s*>", " ", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    value = html_module.unescape(value)
    for ch in _INVISIBLE_CHARS:
        value = value.replace(ch, "")
    return " ".join(value.split())


def redact(message: Any) -> str:
    """Layer 1 global redaction for logs and diagnostic text without breaking IDs or paths."""
    try:
        text = str(message)
        text = _BEARER_RE.sub(r"\1[hidden]", text)
        text = _QUERY_PARAM_RE.sub(r"\1[hidden]", text)
        text = _CREDENTIAL_KV_RE.sub(r"\1[hidden]", text)
        text = _EMAIL_RE.sub("[hidden]", text)
        text = _MOBILE_RE.sub("[hidden]", text)
        return text
    except Exception:
        return "[redact-error]"


def clean_message(text: Any, limit: int = 200) -> str:
    """Layer 2 strict sanitizer for untrusted upstream error messages."""
    try:
        collapsed = " ".join(str(text if text is not None else "").split())[:limit]
        return _STRICT_SENSITIVE_RE.sub("***", collapsed)
    except Exception:
        return "***"


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    return {
        bool: "bool",
        int: "int",
        float: "float",
        str: "str",
        list: "list",
        dict: "dict",
    }.get(type(value), "other")


def type_shape(payload: Any, *, max_keys: int = 30) -> str:
    """Layer 2 field-name & value-type summary (1 level into dict values), never values."""
    try:
        if not isinstance(payload, dict):
            return _type_name(payload)
        fields = []
        for name, value in list(payload.items())[:max_keys]:
            clean_name = clean_message(name, 40)
            if isinstance(value, dict):
                inner = ", ".join(
                    "%s(%s)" % (clean_message(k, 40), _type_name(v))
                    for k, v in list(value.items())[:max_keys]
                )
                fields.append("%s(dict: %s)" % (clean_name, inner))
            else:
                fields.append("%s(%s)" % (clean_name, _type_name(value)))
        return ", ".join(fields) or "（空）"
    except Exception:
        return "（类型解析失败）"


def _hashable_attr(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return type(value).__name__


def _sample_signature(item: Any) -> Tuple[Any, ...]:
    if isinstance(item, dict):
        qt = item.get("questionType")
        qt_id = qt.get("id") if isinstance(qt, dict) else qt
        return (
            "dict",
            _hashable_attr(qt_id),
            _hashable_attr(item.get("typeId")),
            _hashable_attr(item.get("questionTypeId")),
            _hashable_attr(item.get("fileType")),
            _hashable_attr(item.get("resourcesType")),
            _hashable_attr(item.get("resourcesDistributeType")),
            tuple(sorted(str(k) for k in item.keys() if not str(k).startswith("_"))),
        )
    if isinstance(item, list):
        return ("list", len(item) > 0)
    return (type(item).__name__,)


def _ordered_public_keys(data: dict) -> list:
    public = [k for k in data.keys() if not str(k).startswith("_")]
    priority_index = {name: idx for idx, name in enumerate(_PRIORITY_KEYS)}

    def _sort_key(k: Any) -> Tuple[int, int, str]:
        k_str = str(k)
        if k_str in priority_index:
            return (0, priority_index[k_str], k_str)
        return (1, 0, k_str)

    return sorted(public, key=_sort_key)


def _redact_snapshot_text(text: str, *, key: Optional[str] = None, strip_html: bool = True) -> str:
    raw = _clean_html_text(text) if strip_html else text
    cleaned = _URL_WITH_QUERY_RE.sub(r"\1?[redacted]", redact(raw))
    key_lower = (key or "").lower()
    if (
        key_lower not in _TEXT_WHITELIST_KEYS
        and len(cleaned) >= 24
        and not cleaned.startswith("/")
        and not any(ch.isspace() for ch in cleaned)
        and _HIGH_ENTROPY_TOKEN_RE.fullmatch(cleaned)
    ):
        return "[token]"
    return cleaned


def _snapshot_str(
    value: str,
    *,
    key: Optional[str],
    depth: int,
    max_depth: int,
    max_keys: int,
    max_text: int,
    max_items: int,
    seen: Set[int],
) -> Any:
    stripped = value.strip()
    if (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            return _snapshot_node(
                parsed,
                key=key,
                depth=depth,
                max_depth=max_depth,
                max_keys=max_keys,
                max_text=max_text,
                max_items=max_items,
                seen=seen,
            )

    cleaned = _redact_snapshot_text(value, key=key, strip_html=True)
    if cleaned == "[token]":
        return cleaned
    # A long all-digit string is a number in disguise (学号, 账号, userId): same rule as int values.
    if _DIGITS_RE.fullmatch(cleaned) and (key or "").lower() not in _NUMERIC_WHITELIST_KEYS:
        return "[num]"
    if len(cleaned) > max_text:
        return cleaned[:max_text] + "…"
    return cleaned


def _is_list_snapshot(value: dict) -> bool:
    return (
        len(value) == 2
        and "_list" in value
        and "sample" in value
        and isinstance(value["_list"], int)
        and not isinstance(value["_list"], bool)
        and value["_list"] >= 0
        and isinstance(value["sample"], list)
    )


def _snapshot_node(
    value: Any,
    *,
    key: Optional[str],
    depth: int,
    max_depth: int,
    max_keys: int,
    max_text: int,
    max_items: int,
    seen: Set[int],
) -> Any:
    if value is None or isinstance(value, bool):
        return value

    key_lower = (key or "").lower()

    if isinstance(value, int):
        if abs(value) >= 1_000_000 and key_lower not in _NUMERIC_WHITELIST_KEYS:
            return "[num]"
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        if abs(value) >= 1_000_000 and key_lower not in _NUMERIC_WHITELIST_KEYS:
            return "[num]"
        return value

    if isinstance(value, str):
        return _snapshot_str(
            value,
            key=key,
            depth=depth,
            max_depth=max_depth,
            max_keys=max_keys,
            max_text=max_text,
            max_items=max_items,
            seen=seen,
        )

    if isinstance(value, dict):
        obj_id = id(value)
        if obj_id in seen:
            return "[circular]"
        if depth > max_depth:
            if _is_list_snapshot(value):
                return "[len=%d]" % value["_list"]
            return "{keys:%d}" % len(value)
        if depth == 0 and len(value) == 1 and value.get("_snapshot_error") is True:
            return {"_snapshot_error": True}
        if depth == 0 and len(value) == 1 and isinstance(value.get("_truncated"), str):
            return {"_truncated": _redact_snapshot_text(value["_truncated"], strip_html=False)}
        if _is_list_snapshot(value):
            sample_list = value["sample"]
            sample_id = id(sample_list)
            if sample_id in seen:
                return "[circular]"
            seen.add(obj_id)
            seen.add(sample_id)
            try:
                return {
                    "_list": value["_list"],
                    "sample": [
                        _snapshot_node(
                            item,
                            key=key,
                            depth=depth + 1,
                            max_depth=max_depth,
                            max_keys=max_keys,
                            max_text=max_text,
                            max_items=max_items,
                            seen=seen,
                        )
                        for item in sample_list[: max(0, max_items)]
                    ],
                }
            finally:
                seen.discard(sample_id)
                seen.discard(obj_id)
        seen.add(obj_id)
        try:
            public_keys = _ordered_public_keys(value)
            out = {}
            for raw_k in public_keys[:max_keys]:
                k_str = str(raw_k)
                child = value[raw_k]
                if _SENSITIVE_KEY.search(k_str):
                    out[k_str] = "[hidden]"
                elif k_str.lower() == "eid" and isinstance(child, str) and child:
                    if _EID_SNAPSHOT_RE.fullmatch(child):
                        out[k_str] = child
                    else:
                        out[k_str] = "str(len=%d)" % len(child)
                else:
                    out[k_str] = _snapshot_node(
                        child,
                        key=k_str,
                        depth=depth + 1,
                        max_depth=max_depth,
                        max_keys=max_keys,
                        max_text=max_text,
                        max_items=max_items,
                        seen=seen,
                    )
            existing_more = value.get("_more_keys")
            preserved_more = (
                existing_more
                if isinstance(existing_more, int) and not isinstance(existing_more, bool) and existing_more > 0
                else 0
            )
            total_more = preserved_more + max(0, len(public_keys) - max_keys)
            if total_more > 0:
                out["_more_keys"] = total_more
            return out
        finally:
            seen.discard(obj_id)

    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if obj_id in seen:
            return "[circular]"
        if len(value) == 0:
            return []
        if depth > max_depth:
            return "[len=%d]" % len(value)
        seen.add(obj_id)
        try:
            samples = []
            seen_sigs = set()
            for item in value:
                sig = _sample_signature(item)
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                samples.append(
                    _snapshot_node(
                        item,
                        key=key,
                        depth=depth + 1,
                        max_depth=max_depth,
                        max_keys=max_keys,
                        max_text=max_text,
                        max_items=max_items,
                        seen=seen,
                    )
                )
                if len(samples) >= max_items:
                    break
            return {"_list": len(value), "sample": samples}
        finally:
            seen.discard(obj_id)

    text = redact(_clean_html_text(value))
    if len(text) > max_text:
        text = text[:max_text] + "…"
    return text


def _encode_snapshot(snap: Any) -> str:
    return json.dumps(snap, ensure_ascii=False, sort_keys=True, default=str)


def snapshot(
    data: Any,
    *,
    max_depth: int = 3,
    max_keys: int = 20,
    max_text: int = 60,
    max_items: int = 2,
    max_chars: int = 1200,
) -> Any:
    """Layer 3 bounded, deterministic, redacted nested schema snapshot for adaptation evidence."""
    try:
        snap = _snapshot_node(
            data,
            key=None,
            depth=0,
            max_depth=max_depth,
            max_keys=max_keys,
            max_text=max_text,
            max_items=max_items,
            seen=set(),
        )
        encoded = _encode_snapshot(snap)
        if len(encoded) <= max_chars:
            return snap

        budgets = (
            (min(max_depth, 3), min(max_keys, 12), min(max_text, 40), min(max_items, 2)),
            (min(max_depth, 2), min(max_keys, 10), min(max_text, 30), 1),
            (min(max_depth, 2), min(max_keys, 6), min(max_text, 20), 1),
            (min(max_depth, 1), min(max_keys, 5), min(max_text, 16), 1),
        )
        for d, k, t, i in budgets:
            snap = _snapshot_node(
                data,
                key=None,
                depth=0,
                max_depth=d,
                max_keys=k,
                max_text=t,
                max_items=i,
                seen=set(),
            )
            encoded = _encode_snapshot(snap)
            if len(encoded) <= max_chars:
                return snap

        limit = max(0, max_chars - 24)
        while limit > 0:
            candidate = {"_truncated": encoded[:limit] + "…"}
            if len(_encode_snapshot(candidate)) <= max_chars:
                return candidate
            limit = max(0, limit - max(16, limit // 4))
        return {"_truncated": "…"}
    except Exception:
        return {"_snapshot_error": True}


# ---------------------------------------------------------------- replayable question fixtures
# evidence["fixture"] keeps one whole question (every key, option, child and its HTML) so a test can
# feed it to the same parser again. Only what could point at a person is replaced, always by a value
# of the same type, so the parser sees the shape the platform sent.
FIXTURE_MAX_CHARS = 12000
FIXTURE_NUMBER = 1234567   # a long number that is not a platform object ID (user IDs, timestamps…)
FIXTURE_DIGITS = "1234567"
_FIXTURE_EID_RE = re.compile(r"eid:[0-9a-f]{8}")
_FIXTURE_BUDGETS = ((1000, 100), (300, 30), (120, 12))   # (characters per text, items per list)
_FIXTURE_JSON_ARRAY_KEYS = frozenset({"datajson", "optionanswer"})
_PERSON_ID_KEY = re.compile(
    r"(?i)^(?:u|user|stu|student|account|creator|create_?user|update_?user|owner|operator|teacher|person)_?id$")


def _fixture_object_id(key_lower: str, key: str) -> bool:
    """An ID of a question, option, paper or course: the parser needs it as it was."""
    return key_lower in _NUMERIC_WHITELIST_KEYS or (key_lower.endswith("id") and not _PERSON_ID_KEY.match(key))


def _fixture_node(value: Any, *, key: Optional[str], depth: int, text_cap: int, list_cap: int,
                  seen: Set[int], require_complete: bool) -> Any:
    if require_complete and depth > 12:
        raise ValueError("题目结构层数过多")
    if depth > 12 or value is None or isinstance(value, bool):
        return None if depth > 12 else value
    key_str = "" if key is None else str(key)
    key_lower = key_str.lower()
    if key_lower == "eid":
        # The per-account ciphertext of a question: a stable stand-in keeps "same question, same eid".
        if isinstance(value, str) and value and not _FIXTURE_EID_RE.fullmatch(value):
            return "eid:" + hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
        return value
    if key_str and _SENSITIVE_KEY.search(key_str):
        return "[hidden]"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if key_str and _PERSON_ID_KEY.match(key_str):
            return FIXTURE_NUMBER
        if abs(value) >= 1_000_000 and not _fixture_object_id(key_lower, key_str):
            return FIXTURE_NUMBER
        return value
    if isinstance(value, str):
        if key_lower in _FIXTURE_JSON_ARRAY_KEYS and value.lstrip().startswith("["):
            try:
                embedded = json.loads(value)
            except ValueError:
                embedded = None
            if isinstance(embedded, list):
                # Never slice a JSON array or its options: shrink other text or give up instead.
                clean_embedded = _fixture_node(
                    embedded, key=None, depth=depth + 1, text_cap=len(value), list_cap=len(value), seen=seen,
                    require_complete=require_complete)
                # Keep existing fixtures written with the default JSON separators byte-for-byte.
                if value == json.dumps(clean_embedded, ensure_ascii=False):
                    return value
                return json.dumps(clean_embedded, ensure_ascii=False, separators=(",", ":"))
        text = _URL_WITH_QUERY_RE.sub(r"\1?[redacted]", redact(value))
        if key_str and _PERSON_ID_KEY.match(key_str) and text:
            return FIXTURE_DIGITS
        if not _fixture_object_id(key_lower, key_str):
            if _DIGITS_RE.fullmatch(text):
                return FIXTURE_DIGITS
            if (key_lower not in _TEXT_WHITELIST_KEYS and len(text) >= 24 and not text.startswith(("/", "http", "{", "["))
                    and not any(ch.isspace() for ch in text) and _HIGH_ENTROPY_TOKEN_RE.fullmatch(text)):
                return "[token]"
        return text[:text_cap] + "…" if len(text) > text_cap else text
    if isinstance(value, dict):
        if id(value) in seen:
            return None
        inner = seen | {id(value)}
        return {str(k): _fixture_node(v, key=str(k), depth=depth + 1, text_cap=text_cap, list_cap=list_cap,
                                      seen=inner, require_complete=require_complete)
                for k, v in value.items() if not str(k).startswith("_")}
    if isinstance(value, (list, tuple)):
        if id(value) in seen:
            return None
        inner = seen | {id(value)}
        return [_fixture_node(v, key=key, depth=depth + 1, text_cap=text_cap, list_cap=list_cap,
                              seen=inner, require_complete=require_complete)
                for v in list(value)[:list_cap]]
    return redact(str(value))[:text_cap]


def fixture(data: Any, *, max_chars: int = FIXTURE_MAX_CHARS, require_complete: bool = False) -> Any:
    """A redacted, replayable copy of one platform question (see above); None if it can't fit max_chars.
    Idempotent: fixture(fixture(x)) == fixture(x), so it can be normalized again on every hop."""
    try:
        # Always try the whole redacted object first. A shortened question could replay as a
        # valid but different exam, so only descriptive captures may fall back to a smaller sample.
        budgets = ((max_chars, max_chars),) if require_complete else ((max_chars, max_chars),) + _FIXTURE_BUDGETS
        for text_cap, list_cap in budgets:
            out = _fixture_node(data, key=None, depth=0, text_cap=text_cap, list_cap=list_cap,
                                seen=set(), require_complete=require_complete)
            if len(json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str)) <= max_chars:
                return out
        return None
    except Exception:
        return None


def summarize_fields(
    data: Any,
    keys: Optional[Iterable[str]] = None,
    *,
    max_len: int = 80,
    max_keys: int = 24,
) -> str:
    """Compact, redacted key=value summary of a platform dict for adaptation diagnostics."""
    try:
        if not isinstance(data, dict):
            return type(data).__name__

        def _fmt(val: Any) -> str:
            if isinstance(val, dict):
                inner = [k for k in list(val.keys())[:8] if not _SENSITIVE_KEY.search(str(k))]
                return "{%s}" % ",".join(str(k) for k in inner) if inner else "{}"
            if isinstance(val, list):
                return "[len=%d]" % len(val)
            text = " ".join(str(val).split())
            if len(text) > max_len:
                text = text[:max_len] + "…"
            return redact(text)

        parts = []
        shown = set()
        def _pair(key: Any) -> str:
            val = data[key]
            if str(key).lower() == "eid":  # the platform's per-account ciphertext: shape only
                return "%s=str(len=%d)" % (key, len(str(val)))
            return "%s=%s" % (key, _fmt(val))

        for key in (keys or ()):
            if key in data and data[key] not in (None, "") and not _SENSITIVE_KEY.search(str(key)):
                parts.append(_pair(key))
                shown.add(key)
        extras = [
            str(k)
            for k in data.keys()
            if k not in shown and not str(k).startswith("_") and not _SENSITIVE_KEY.search(str(k))
        ]
        if not keys:
            for key in extras[:max_keys]:
                if data[key] not in (None, ""):
                    parts.append(_pair(key))
        elif extras:
            shown_extras = extras[:max_keys]
            suffix = "…" if len(extras) > max_keys else ""
            parts.append("extra_keys=[%s%s]" % (",".join(shown_extras), suffix))
        return ", ".join(parts) or "（空）"
    except Exception:
        return "（字段摘要失败）"
