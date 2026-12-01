# Studia 轻量模块化观测与诊断层 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a cohesive, zero-dependency `core/observability/` package that produces lossless redacted 2–3 level schema snapshots and structured evidence on unseen courses/questions/nodes, filters non-adaptation failures out of「适配上报」, unifies upstream/paper logging, and extracts log retention, audit, and export from `web/hosting.py`.

**Architecture:** Four focused internal modules under `core/observability/` (`redact.py`, `storage.py`, `findings.py`, `events.py`) exported through a small facade in `core/observability/__init__.py`, with `core/log.py` and `core/issue_check.py` preserved as thin backwards-compatible wrappers. Platform and web layers (`zhs/`, `mooc/`, `ai/`, `web/`) act as thin adapters calling those interfaces, while `web/static/studia.js` renders structured `evidence` and `snapshot` blocks cleanly in the admin「适配上报」panel and「复制诊断」Markdown.

**Tech Stack:** Python 3.9–3.12 stdlib (`logging`, `json`, `re`, `hashlib`, `os`, `time`, `datetime`, `pathlib`, `urllib.parse`), `unittest`, vanilla JS/CSS (`web/static/studia.js`, `studia.css`).

**Spec:** [2026-12-01-observability-diagnostics-design.md](file:///Users/yijunjie/studia/docs/superpowers/specs/2026-12-01-observability-diagnostics-design.md)

## Global Constraints

- Python 3.9 and 3.12 compatible; zero new external dependencies.
- Keep all public symbols of `core/log.py` (`Logger`, `redact`, `summarize_fields`, `DailyFileHandler`, `RedactFilter`, `line_context`, `is_dev_mode`) and `core/issue_check.py` (`FINDING_META`, `PLATFORM_NAMES`, `make_finding`, `build_issue_check`, `format_issue_markdown`, `summarize_issue_gaps`, `_sanitize_logs`, `_clean_text`) backwards-compatible.
- Keep `web.hosting.export_logs` importable and `/api/admin/logs` query contract (`kind`, `from`, `to`, max 92 days, 20MB cap) unchanged.
- Never leak cookies, Bearer tokens, API keys, `secretStr`, passwords, emails, Chinese 11-digit mobile numbers, or raw `eid` ciphertexts in snapshots or diagnostics.
- Any failure inside observability/redaction/storage/retention code must be swallowed cleanly (debug-logged at most) and never alter business behavior or trigger retries.
- Preserve `web/server.py` `_EventLogHandler.PREFIXES` forwarding (`zhs.`, `mooc.`, `core.log`, `ai.`) and all existing `tests/test_zhs_api.py::FailureDiagnosticsTest` assertions.
- UI stays restrained: reuse `--text-3` and `.issue_fields` tokens in `web/static/studia.css`; render nothing extra when legacy DB records have no `evidence`.
- Full verification command: `.venv/bin/python -m unittest discover -s tests` (all tests green) and `node --check web/static/studia.js`.

## Review Focus

1. **Huge, deeply nested, or malformed platform payloads passed to `snapshot()`** (e.g., 50 keys, 200 options, invalid JSON in `dataJson`, circular refs) — must terminate cleanly without raising, stay ≤ 1200 serialized chars, keep distinct list samples, and strip all secret keys/values. *(Pinned in Task 1)*
2. **Bare platform numeric IDs and long camelCase endpoint names in plain-text logs** (e.g., `saveDatabaseIntervalTimeV2`, `shared-1000011214`, `lessonId=12345678`) — global `redact()` must preserve them while scrubbing credentials, emails, Chinese 11-digit mobiles, and query-string secrets. *(Pinned in Task 1)*
3. **Log retention cleanup in directories containing `audit.log` or unrelated `.log` files or `OSError`** — `DailyFileHandler` must only remove strictly matched `^(?:studia|icve-ai-assistant)-log_(\d{4}-\d{2}-\d{2})\.log$` older than retention days and survive permission/unlink errors silently. *(Pinned in Task 2)*
4. **Legacy `issue_reports.payload_json` rows without `evidence`/`reason_key` and legacy runner stubs omitting `failure_class`** — must render/copy cleanly without empty blocks and preserve existing finding generation for untyped stubs. *(Pinned in Task 3 & Task 7)*
5. **Submit-time transport timeout/5xx vs post-200 submit verification failure** — both must keep user-facing `status="submission_unknown"` (never retry), while only post-200 verification failure gets `failure_class="protocol"` (auto-reported); transport errors get `failure_class="transient"` (kept out of「适配上报」). *(Pinned in Task 5 & Task 6)*

---

## File Structure

| File | Responsibility |
| --- | --- |
| `core/observability/__init__.py` | Small public facade re-exporting redaction, storage, findings, and events |
| `core/observability/redact.py` | Layered redaction: `redact()`, `clean_message()`, `type_shape()`, `snapshot()`, `summarize_fields()` |
| `core/observability/storage.py` | `DailyFileHandler` with retention cleanup, `Logger`, `RedactFilter`, `line_context`, `AuditLog`, `export_logs()` |
| `core/observability/findings.py` | Failure classes, `should_report_failure()`, `make_finding(..., reason_key, evidence)`, refined `_fingerprint()`, `format_issue_markdown()`, `summarize_issue_gaps()` |
| `core/observability/events.py` | `record_upstream_failure()` and `record_paper_summary()` |
| `core/log.py` | Thin backwards-compatible shim delegating to `core/observability` |
| `core/issue_check.py` | Thin backwards-compatible shim delegating to `core/observability/findings.py` |
| `zhs/api.py`, `mooc/exam_api.py`, `core/api_client.py`, `ai/client.py` | Upstream failure instrumentation via `record_upstream_failure()` with `elapsed_ms` |
| `zhs/answer.py`, `zhs/main.py` | Shared-course full pre-scan, structured `evidence`/`reason_key`, `failure_class`, `record_paper_summary()` |
| `core/task_capabilities.py`, `ai/runner.py`, `mooc/main.py` | Availability `failure_class`, MOOC structured `evidence`/`reason_key`, submit failure classification, `record_paper_summary()` |
| `web/server.py`, `web/hosting.py` | `failure_class` gating, runner `findings` passthrough, thin delegation to `AuditLog`/`export_logs` |
| `web/static/studia.js`, `web/static/studia.css` | Render structured `evidence` + compact `snapshot` in admin detail card & `formatIssueMarkdown()` |

---

### Task 1: Layered Redaction & Nested Schema Snapshot (`core/observability/redact.py`)

**Files:**
- Create: `core/observability/__init__.py`
- Create: `core/observability/redact.py`
- Modify: `core/log.py:15-65`
- Test: `tests/test_observability_redact.py`

**Interfaces:**
- Consumes: `mooc.export_questions.clean_html_text`
- Produces:
  - `redact(message: str) -> str`
  - `clean_message(text, limit: int = 200) -> str`
  - `type_shape(payload, *, max_keys: int = 30) -> str`
  - `snapshot(data, *, max_depth: int = 3, max_keys: int = 20, max_text: int = 60, max_items: int = 2, max_chars: int = 1200) -> Any`
  - `summarize_fields(data, keys=None, *, max_len: int = 80, max_keys: int = 24) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_observability_redact.py`**

```python
import json
import unittest

from core.observability.redact import clean_message, redact, snapshot, summarize_fields, type_shape


class RedactLayersTest(unittest.TestCase):
    def test_global_redact_masks_secrets_emails_mobiles_and_query_params_without_breaking_ids_or_paths(self):
        line = (
            "POST studyservice-api.zhihuishu.com/gateway/t/v1/learning/saveDatabaseIntervalTimeV2 "
            "course=shared-1000011214 lessonId=12345678 Bearer abc.def.ghi "
            "email=u@example.com phone=13800138000 ?ticket=ST-999&courseId=42"
        )
        out = redact(line)
        self.assertIn("saveDatabaseIntervalTimeV2", out)
        self.assertIn("shared-1000011214", out)
        self.assertIn("lessonId=12345678", out)
        self.assertIn("courseId=42", out)
        self.assertNotIn("abc.def.ghi", out)
        self.assertNotIn("u@example.com", out)
        self.assertNotIn("13800138000", out)
        self.assertNotIn("ST-999", out)

    def test_clean_message_and_type_shape_match_strict_upstream_policy(self):
        self.assertEqual(clean_message("请完成安全验证 13800138000"), "请完成安全验证 ***")
        shape = type_shape({"code": -12, "message": "ok", "data": {"token": "secret-val"}, "success": False})
        self.assertEqual(shape, "code(int), message(str), data(dict: token(str)), success(bool)")
        self.assertNotIn("secret-val", shape)

    def test_snapshot_captures_nested_distinct_samples_and_empty_lists(self):
        raw = {
            "id": 999,
            "eid": "d0D6cRJGwAnp95Hel4+MoA==",
            "name": "<p>阅读材料：<b>现代国防</b></p>",
            "questionType": {"id": 9, "name": "阅读理解（选择）/完型填空"},
            "questionDatas": [],
            "listenData": None,
            "questionChildrens": [
                {"id": 1001, "eid": "c1-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"},
                 "questionOptions": [{"id": 1, "content": "甲"}, {"id": 2, "content": "乙"}]},
                {"id": 1002, "eid": "c2-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"},
                 "questionOptions": [{"id": 3, "content": "丙"}]},
                {"id": 1003, "eid": "c3-encrypted-token-value", "questionType": {"id": 2, "name": "多选题"},
                 "questionOptions": [{"id": 4, "content": "丁"}]},
            ],
            "cookie": "secret-cookie",
            "studentNo": "2026000123",
        }
        snap = snapshot(raw)
        self.assertEqual(snap["eid"], "str(len=24)")
        self.assertEqual(snap["name"], "阅读材料：现代国防")
        self.assertEqual(snap["questionDatas"], [])
        self.assertIsNone(snap["listenData"])
        self.assertEqual(snap["cookie"], "[hidden]")
        self.assertEqual(snap["studentNo"], "[hidden]")
        children = snap["questionChildrens"]
        self.assertEqual(children["_list"], 3)
        sample_types = [item["questionType"]["id"] for item in children["sample"]]
        self.assertEqual(sample_types, [1, 2])
        self.assertNotIn("d0D6cRJGwAnp95Hel4+MoA==", json.dumps(snap, ensure_ascii=False))

    def test_snapshot_handles_nested_json_string_circular_ref_and_1200_char_cap(self):
        huge = {"id": 1, "dataJson": '[{"SortOrder": 0, "Content": "<p>选项A</p>"}]'}
        for i in range(60):
            huge["field_%d" % i] = "值" * 80
        huge["self_ref"] = huge  # circular reference
        snap = snapshot(huge)
        encoded = json.dumps(snap, ensure_ascii=False, sort_keys=True)
        self.assertLessEqual(len(encoded), 1200)
        self.assertEqual(snap["dataJson"]["_list"], 1)

    def test_snapshot_handles_malformed_datajson_and_masks_non_whitelisted_long_numbers(self):
        raw = {"id": 1000011214, "extraNum": 13800138000, "dataJson": "{not-json"}
        snap = snapshot(raw)
        self.assertEqual(snap["id"], 1000011214)
        self.assertEqual(snap["extraNum"], "[num]")
        self.assertEqual(snap["dataJson"], "{not-json")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_observability_redact.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.observability'`

- [ ] **Step 3: Implement `core/observability/redact.py`, `core/observability/__init__.py`, and delegate `core/log.py` redaction helpers**

In `core/observability/redact.py`:
- Implement `redact(message)` (Bearer, credential `key=val`, emails, Chinese 11-digit mobiles `(?<!\d)1[3-9]\d{9}(?!\d)`, query params `token|ticket|pwd|secretStr|access_token|password`).
- Implement `clean_message(text, limit=200)` with `email | \d{7,} | [A-Za-z0-9+/=_-]{16,}` → `***`.
- Implement `type_shape(payload, *, max_keys=30)` inspecting one level into dict values (`dict: k(type), ...`), matching `zhs/api.py`'s `_shape`.
- Implement `snapshot(data, *, max_depth=3, max_keys=20, max_text=60, max_items=2, max_chars=1200)`:
  - Track `seen: set[int]` of active container `id()`s to break circular references (`"[circular]"`).
  - Prioritize structural keys listed in spec §4.1 before remaining non-`_` keys; append `"_more_keys"` when truncated.
  - Sensitive key regex → `"[hidden]"`; `"eid"` → `"str(len=%d)" % len(val)` when non-empty string.
  - Distinct list sampling: deduplicate sample signatures by `(type, questionType.id / typeId / fileType / resourcesType / sorted keys)` up to `max_items`.
  - Parse JSON string values starting with `{` or `[` (on keys like `dataJson` / `dataArr`) with safe fallback on `ValueError`.
  - Enforce `max_chars=1200`: if serialized JSON exceeds `max_chars`, retry with progressively smaller `(max_depth, max_keys, max_text, max_items)` and finally truncate to `{"_truncated": encoded[:max_chars - 24] + "…"}`.
- Implement `summarize_fields(data, keys=None, *, max_len=80, max_keys=24)` reusing the shared `_SENSITIVE_KEY` and `redact()`.
- Update `core/log.py` to import `redact` and `summarize_fields` from `core.observability.redact`.

- [ ] **Step 4: Run targeted tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_observability_redact.py tests/test_diagnostic_logging.py tests/test_zhs_api.py`
Expected: PASS (0 failures, 0 errors)

- [ ] **Step 5: Commit**

```bash
git add core/observability/__init__.py core/observability/redact.py core/log.py tests/test_observability_redact.py
git commit -m "feat(observability): add unified layered redaction and nested schema snapshot"
```

---

### Task 2: Storage, Log Retention, Audit & Log Export (`core/observability/storage.py`)

**Files:**
- Create: `core/observability/storage.py`
- Modify: `core/observability/__init__.py`
- Modify: `core/log.py:67-132`
- Modify: `web/hosting.py:375-384,1274-1287,1384-1425`
- Test: `tests/test_observability_storage.py`

**Interfaces:**
- Consumes: `core.observability.redact.redact`
- Produces:
  - `DEFAULT_RETENTION_DAYS = 14`, `AUDIT_MAX_BYTES = 10 * 1024 * 1024`, `EXPORT_LIMIT = 20 * 1024 * 1024`
  - `DailyFileHandler(directory=".", *, retention_days=None)`
  - `RedactFilter`, `Logger`, `is_dev_mode()`, `line_context()`
  - `AuditLog(data_dir, *, max_bytes=AUDIT_MAX_BYTES)` with `.record(action, *, actor="", target="", ip="", ok=True)`
  - `export_logs(directory, kind, start, end) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_observability_storage.py`**

```python
import datetime
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core.observability.storage import AuditLog, DailyFileHandler, export_logs


class LogRetentionAndAuditTest(unittest.TestCase):
    def test_daily_file_handler_prunes_only_expired_studia_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today = datetime.date.today()
            old_studia = root / f"studia-log_{(today - datetime.timedelta(days=20)).isoformat()}.log"
            old_legacy = root / f"icve-ai-assistant-log_{(today - datetime.timedelta(days=15)).isoformat()}.log"
            recent = root / f"studia-log_{(today - datetime.timedelta(days=3)).isoformat()}.log"
            audit = root / "audit.log"
            other = root / "custom-2020-01-01.log"
            for p in (old_studia, old_legacy, recent, audit, other):
                p.write_text("x\n", encoding="utf-8")

            handler = DailyFileHandler(directory=root, retention_days=14)
            handler.close()

            self.assertFalse(old_studia.exists())
            self.assertFalse(old_legacy.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(audit.exists())
            self.assertTrue(other.exists())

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
            exported = export_logs(root, "audit", start, end)
            actors = [json.loads(line)["actor"] for line in exported.strip().splitlines()]
            self.assertEqual(actors, ["alice", "bob", "carol"])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_observability_storage.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.observability.storage'`

- [ ] **Step 3: Implement `core/observability/storage.py` and re-export from `core/log.py` and `web/hosting.py`**

- Move `RedactFilter`, `is_dev_mode`, `line_context`, `DailyFileHandler`, `Logger` into `core/observability/storage.py`.
  - Keep `core.log.line_context` monkeypatch compatibility: `DailyFileHandler.emit()` reads `core.log.line_context()` if `core.log` is loaded so `web/hosting.py` patching `core.log.line_context` continues working unchanged.
  - Read `STUDIA_LOG_RETENTION_DAYS` env var (default `14`; `0` disables); strictly match `^(?:studia|icve-ai-assistant)-log_(\d{4}-\d{2}-\d{2})\.log$` in `self.directory`, run cleanup on init and date rollover, swallow `OSError`.
- Implement `AuditLog(data_dir, *, max_bytes=AUDIT_MAX_BYTES)` with internal `threading.Lock`, mode `0o600`, rotating `audit.log` → `audit.log.1` when size ≥ `max_bytes`.
- Move `export_logs(directory, kind, start, end)` into `core/observability/storage.py`, reading `[audit.log.1, audit.log]` in chronological order for `kind == "audit"`.
- Update `core/log.py` to re-export symbols from `core.observability.storage` + `core.observability.redact`.
- Update `web/hosting.py` so `Hub.audit` delegates to `self.audit_log.record(...)`, and import `export_logs` from `core.observability.storage` (keeping `web.hosting.export_logs` exposed).

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_observability_storage.py tests/test_web_hosting.py tests/test_diagnostic_logging.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/observability/storage.py core/observability/__init__.py core/log.py web/hosting.py tests/test_observability_storage.py
git commit -m "feat(observability): add log retention, rotating AuditLog, and extract log export"
```

---

### Task 3: Structured Findings, Failure Classification & Refined Fingerprints (`core/observability/findings.py`)

**Files:**
- Create: `core/observability/findings.py`
- Modify: `core/observability/__init__.py`
- Modify: `core/issue_check.py:1-325`
- Test: `tests/test_issue_reports.py`

**Interfaces:**
- Consumes: `core.observability.redact.redact`, `core.observability.redact.snapshot`
- Produces:
  - `FAILURE_CLASSES = ("adaptation", "protocol", "transient", "risk", "eligibility", "ai")`
  - `REPORTABLE_FAILURE_CLASSES = frozenset({"adaptation", "protocol"})`
  - `should_report_failure(failure_class: str | None) -> bool` (True if `failure_class in (None, "")` or in `REPORTABLE_FAILURE_CLASSES`; False otherwise)
  - `make_finding(code, *, name="", kind="", detail="", fields="", label="", reason_key="", evidence=None) -> dict`
  - `build_issue_check(job, *, findings, course_meta=None) -> dict | None`
  - `format_issue_markdown(check, *, note="") -> str`
  - `summarize_issue_gaps(reports, *, limit=8) -> list[dict]`

- [ ] **Step 1: Add failing tests to `tests/test_issue_reports.py`**

Add tests asserting:
1. `should_report_failure("adaptation")` and `should_report_failure("protocol")` and `should_report_failure(None)` are `True`; `"transient"`, `"risk"`, `"eligibility"`, `"ai"` are `False`.
2. `make_finding("paper_error", name="期末考试", kind="考试", detail="第 67 题：暂不支持题型 9", reason_key="qtype:9", evidence={"stage": "parse_question", "question_no": "67", "type_id": 9, "type_name": "阅读理解（选择）/完型填空", "title": "材料题", "snapshot": {"questionType": {"id": 9}}})` preserves normalized `reason_key` and `evidence`, and `format_issue_markdown()` renders the structured evidence line and JSON snapshot block.
3. `_fingerprint` produces DIFFERENT fingerprints for two findings on the same course with `(paper_error, 考试, reason_key="qtype:9")` vs `(paper_error, 考试, reason_key="qtype:10")`, while keeping identical fingerprint when `reason_key=""` (legacy format compatibility).
4. `summarize_issue_gaps()` splits open reports by `(platform, code, kind, reason_key)` and keeps legacy reports without `reason_key`/`evidence` working cleanly.
5. `format_issue_markdown()` on a legacy check dict (no `evidence`, no `reason_key`) produces output without any empty `"证据"` or `"```json"` section.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_issue_reports.py`
Expected: FAIL (`ImportError` / unexpected keyword argument `reason_key` / `evidence`)

- [ ] **Step 3: Implement `core/observability/findings.py` and convert `core/issue_check.py` to thin re-export**

- Move `FINDING_META`, `PLATFORM_NAMES`, `MAX_FINDINGS`, `MAX_LOGS`, `_clean_text`, `_sanitize_logs`, `_sanitize_shares`, `make_finding`, `build_issue_check`, `format_issue_markdown`, `summarize_issue_gaps` to `core/observability/findings.py`.
- Implement `normalize_evidence(raw)`: whitelist keys `("stage", "question_no", "type_id", "type_name", "title", "endpoint", "http_status", "biz_code", "snapshot")`; clean text values (`title` ≤ 80 chars, others ≤ 120 chars); if `snapshot` is passed, sanitize/cap via `redact.snapshot()`. Omit `evidence` key from finding dict when empty/None so legacy shape stays compact.
- Include `reason_key` in `_dedupe_findings` key `(code, name, kind, reason_key, detail)` and `_fingerprint` signature (`"%s:%s:%s"` when `reason_key` non-empty, else `"%s:%s"`).
- In `format_issue_markdown()`, render `evidence` summary line (`阶段` / `题号` / `题型` / `题干` / `接口`) and fenced `json` `snapshot` block only when `item.get("evidence")` is present.
- In `summarize_issue_gaps()`, include `reason_key` in `gap_key` and output dict (`"reason_key": reason_key`).
- Re-export all symbols in `core/issue_check.py` and `core/observability/__init__.py`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_issue_reports.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/observability/findings.py core/observability/__init__.py core/issue_check.py tests/test_issue_reports.py
git commit -m "feat(observability): add failure taxonomy, structured finding evidence, and reason-keyed fingerprints"
```

---

### Task 4: Unified Upstream Failure & Paper Summary Events (`core/observability/events.py` + API Clients)

**Files:**
- Create: `core/observability/events.py`
- Modify: `core/observability/__init__.py`
- Modify: `zhs/api.py:59-130,262-351,890-909`
- Modify: `mooc/exam_api.py:91-137`
- Modify: `core/api_client.py:49-76`
- Modify: `ai/client.py:163-210`
- Test: `tests/test_observability_events.py`

**Interfaces:**
- Consumes: `core.observability.redact.clean_message`, `core.observability.redact.type_shape`
- Produces:
  - `record_upstream_failure(log, *, platform, method, url, status=None, biz_code=None, message=None, payload=None, elapsed_ms=None, captcha=False, captcha_type=None, level=logging.WARNING) -> None`
  - `record_paper_summary(log, *, platform, course, paper, status, total, reused=0, ai_ok=0, ai_retries=0, guessed=0, elapsed_s=0.0, message="") -> None`

- [ ] **Step 1: Write failing tests in `tests/test_observability_events.py`**

```python
import logging
import unittest
from unittest.mock import Mock

from core.observability.events import record_paper_summary, record_upstream_failure


class EventsTest(unittest.TestCase):
    def test_record_upstream_failure_formats_type_only_payload_scrubbed_msg_and_trailing_elapsed_ms(self):
        log = logging.getLogger("test.events.upstream")
        with self.assertLogs("test.events.upstream", "WARNING") as cap:
            record_upstream_failure(
                log,
                platform="智慧树",
                method="POST",
                url="https://studyservice-api.zhihuishu.com/gateway/t/v1/learning/save?secret=1",
                status=200,
                biz_code=-12,
                message="请完成安全验证 13800138000",
                payload={"code": -12, "data": {"token": "abc1234567890"}},
                elapsed_ms=235,
                captcha=True,
                captcha_type="未知",
            )
        line = cap.output[0]
        self.assertIn("智慧树接口失败：POST studyservice-api.zhihuishu.com/gateway/t/v1/learning/save", line)
        self.assertNotIn("secret=1", line)
        self.assertIn("业务码 -12 · 提示：请完成安全验证 *** · 验证类型：未知", line)
        self.assertIn("响应字段：code(int), data(dict: token(str))", line)
        self.assertNotIn("abc1234567890", line)
        self.assertTrue(line.endswith("耗时 235ms"))

    def test_record_paper_summary_logs_compact_metrics(self):
        log = logging.getLogger("test.events.paper")
        with self.assertLogs("test.events.paper", "INFO") as cap:
            record_paper_summary(
                log, platform="智慧树", course="军事理论", paper="期末考试",
                status="submitted", total=68, reused=10, ai_ok=56, ai_retries=2, guessed=0, elapsed_s=18.4,
            )
        line = cap.output[0]
        self.assertIn("军事理论", line)
        self.assertIn("期末考试", line)
        self.assertIn("submitted", line)
        self.assertIn("68 题", line)
        self.assertIn("记忆复用 10", line)
        self.assertIn("耗时 18.4s", line)
```

Also add a test verifying `AIClient.answer()` logs provider/model/HTTP status/elapsed_ms on HTTP 500/429/401 WITHOUT logging `api_key`, and `ExamAPI._request()` / `BaseAPIClient._request()` log `elapsed_ms` on HTTP 500/code!=200.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_observability_events.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.observability.events'`

- [ ] **Step 3: Implement `core/observability/events.py` and wire ZHS / MOOC / AI clients**

- Implement `record_upstream_failure(...)` and `record_paper_summary(...)` in `core/observability/events.py`; swallow internal logging exceptions to debug.
- In `zhs/api.py`: delete private `_endpoint`, `_clean`, `_type`, `_shape`, `_SENSITIVE`, `_log_failure`; track `t0 = time.monotonic()` in `_request` (attach `elapsed_ms` on `_Json` response and pass to `record_upstream_failure`), keep `_captcha_type` for ZHS-specific captcha field extraction.
- In `mooc/exam_api.py` and `core/api_client.py`: measure `elapsed_ms` around HTTP call and log failures via `record_upstream_failure(..., platform="MOOC")`.
- In `ai/client.py`: measure `elapsed_ms` around `self.session.post(...)`; on network error or `status_code != 200`, call `record_upstream_failure(..., platform="AI(%s/%s)" % (provider_name or "custom", model))` without passing response body or API key.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_observability_events.py tests/test_zhs_api.py tests/test_ai.py tests/test_api_client.py`
Expected: PASS (all existing `FailureDiagnosticsTest` assertions remain green)

- [ ] **Step 5: Commit**

```bash
git add core/observability/events.py core/observability/__init__.py zhs/api.py mooc/exam_api.py core/api_client.py ai/client.py tests/test_observability_events.py
git commit -m "feat(observability): unify upstream failure diagnostics and paper summaries across ZHS, MOOC, and AI"
```

---

### Task 5: ZHS Shared Pre-Scan, Structured Evidence, Failure Classification & Paper Summary (`zhs/answer.py`, `zhs/main.py`)

**Files:**
- Modify: `zhs/answer.py:356-760`
- Modify: `zhs/main.py:160-260,620-715`
- Test: `tests/test_zhs_shared_answer.py`, `tests/test_zhs_answer.py`, `tests/test_zhs_study.py`

**Interfaces:**
- Consumes: `core.observability.findings.make_finding`, `core.observability.redact.snapshot`, `core.observability.events.record_paper_summary`
- Produces:
  - `ZHSAnswerRunner.run_paper(...)` result dict optionally includes:
    - `"failure_class": "adaptation" | "protocol" | "transient" | "risk" | "eligibility" | "ai"`
    - `"findings": list[dict]` (pre-built `make_finding(...)` entries with `reason_key` and `evidence`)
  - `zhs/main.py` study findings include `reason_key` and `evidence` (`stage="study_unit"`, `snapshot=snapshot(...)`).

- [ ] **Step 1: Add failing tests to `tests/test_zhs_shared_answer.py` and `tests/test_zhs_study.py`**

Add tests verifying:
1. **Shared full pre-scan**: a 3-question shared exam where Q1 is valid, Q2 is unsupported type 10 (`听力题`), Q3 is unsupported type 4 (`问答题`) — fails before calling AI (`ai.asked == []`), returns `status="error"`, `failure_class="adaptation"`, and `result["findings"]` contains **2** findings with `reason_key` `"qtype:10"` and `"qtype:4"`, each carrying `evidence["snapshot"]` (and when Q2 & Q4 share `"qtype:10"`, they collapse into 1 finding listing `"第 2、4 题"`, capped at 5 distinct reason keys per paper).
2. **Failure classification**:
   - `PlatformUnavailable` during `shared_do_exam` → `status="error"`, `failure_class="transient"`.
   - `PlatformUnavailable` during `shared_submit_exam` → `status="submission_unknown"`, `failure_class="transient"`.
   - `ZHSApiError("statu", ...)` during `shared_submit_exam` (HTTP 200 but platform rejected submit status) → `status="submission_unknown"`, `failure_class="protocol"`.
   - `DO_EXAM_REFUSED` `"3"` → `failure_class="risk"`; `"4"`/`"7"` → `failure_class="eligibility"`; `"5"`/`"8"` → `failure_class="protocol"`.
   - `_unavailable` (`已满分`/`无重做次数`/`已提交`/`无剩余次数`/`禁止考试`) → `failure_class="eligibility"`; `需要验证` → `failure_class="risk"`; `状态未知` → `failure_class="adaptation"`.
3. **Paper summary**: completing a shared exam emits a `record_paper_summary` INFO log line with total, reused, AI, retries, guessed, and elapsed time.
4. **Study resource evidence** (`tests/test_zhs_study.py`): unknown AI course resource type attaches `reason_key="resource:<type>"` and `evidence={"stage": "study_unit", "type_id": ..., "snapshot": ...}` to `study.findings`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests/test_zhs_shared_answer.py tests/test_zhs_study.py`
Expected: FAIL (missing `failure_class`, only Q2 reported instead of Q2+Q3, missing `evidence`)

- [ ] **Step 3: Implement ZHS pre-scan, failure classification, structured evidence, and paper summary**

- In `zhs/answer.py`:
  - Update `_result(self, name, status, message, *, failure_class=None, findings=None)` to attach optional `failure_class` and `findings`.
  - Add helper `_question_evidence(stage, raw, *, question_no="", extra=None)` building `{"stage": stage, "question_no": ..., "type_id": ..., "type_name": ..., "title": ..., "snapshot": snapshot(raw)}` and `_reason_key_for_parse_error(raw, exc)` (mapping unsupported type → `"qtype:<id>"`, child type → `"qtype:9.child:<id>"`, attachment/media → `"media"`, etc.).
  - Update `_prepare_shared_sheet(self, name, raw_sheet)` to scan ALL top-level questions, merge repeated `reason_key` occurrences (tracking question numbers), cap at 5 distinct reason keys, build structured `findings` with `evidence`, and return error result with `failure_class="adaptation"` and `findings=...`.
  - In `_shared()`, `run_paper()`, and `_run()`: classify `PlatformUnavailable` as `"transient"`, `DO_EXAM_REFUSED` / `_unavailable` per spec §4.2, `submit()` exceptions (`PlatformUnavailable` / `requests.RequestException` → `"transient"`, `ZHSApiError` / other → `"protocol"`), and AI-course parse failures (`_FetchFailed`) with `failure_class="adaptation"` + `evidence`.
  - Track per-paper `ai_retries` and `guessed` counters on the runner and emit `record_paper_summary(...)` in `_run()` `finally` block.
- In `zhs/main.py`: attach `reason_key` and `evidence={"stage": "study_unit", ..., "snapshot": snapshot(meta_or_video)}` when recording `unsupported_course`, `unknown_type`, `resource_error`, `unverified_unit`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_zhs_shared_answer.py tests/test_zhs_answer.py tests/test_zhs_memory.py tests/test_zhs_study.py tests/test_diagnostic_logging.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add zhs/answer.py zhs/main.py tests/test_zhs_shared_answer.py tests/test_zhs_study.py
git commit -m "feat(zhs): add full shared pre-scan, structured evidence, failure classes, and paper summaries"
```

---

### Task 6: MOOC Structured Evidence, Failure Classification & Paper Summary (`core/task_capabilities.py`, `ai/runner.py`, `mooc/main.py`)

**Files:**
- Modify: `core/task_capabilities.py:9-72`
- Modify: `ai/runner.py:45-55,514-531,596-689`
- Modify: `mooc/main.py:302-405`
- Test: `tests/test_ai.py`, `tests/test_task_availability.py`, `tests/test_diagnostic_logging.py`

**Interfaces:**
- Consumes: `core.observability.findings.make_finding`, `core.observability.redact.snapshot`, `core.observability.events.record_paper_summary`
- Produces:
  - `TaskAvailability(available, label="", reason="", failure_class="")` (`"adaptation"` for `暂不支持`/`时间未知`/`状态未知`; `"eligibility"` for `次数用完`/`未开始`/`已截止`/`已满分`/`无重做次数`/`已提交`/`禁止考试`; `"risk"` for `需要验证`)
  - `TaskUnavailableError(reason, failure_class="eligibility")`
  - `AnswerRunner.run_paper(...)` report carries `"failure_class"` and structured `"findings"` (for `needs_review` unadapted questions & `submission_unknown` protocol mismatches).

- [ ] **Step 1: Add failing tests to `tests/test_task_availability.py`, `tests/test_ai.py`, and `tests/test_diagnostic_logging.py`**

Add tests verifying:
1. `task_availability` sets `failure_class="adaptation"` on attachment homework (`typeId=3`) and bad time windows (`时间未知`), and `failure_class="eligibility"` on expired (`已截止`), not-started (`未开始`), and exhausted (`answerCount=-1`) items.
2. `AnswerRunner.run_paper()` on a paper with an unsupported type 12 question populates `report["failure_class"] == "adaptation"` and `report["findings"]` with `reason_key="qtype:12"` and `evidence["snapshot"]` containing the question structure.
3. `AnswerRunner.run_paper()` submit outcomes:
   - `api.submit()` raises `ExamServiceError` (transport 503/timeout) → `status="submission_unknown"`, `failure_class="transient"`.
   - `api.submit()` succeeds (HTTP 200) but `api.verify_submitted()` returns `False` → `status="submission_unknown"`, `failure_class="protocol"`.
4. `AnswerRunner.run_paper()` emits `record_paper_summary` INFO log on completion.
5. `mooc/main.py` unknown node type (`unknown_type`) attaches `reason_key` and `evidence["snapshot"]` to `self.findings`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests/test_task_availability.py tests/test_ai.py tests/test_diagnostic_logging.py`
Expected: FAIL (missing `failure_class` / `findings` / `evidence`)

- [ ] **Step 3: Implement MOOC failure classification, structured evidence, and paper summary**

- In `core/task_capabilities.py`: add optional `failure_class: str = ""` to `TaskAvailability` and populate it on every unavailable branch (mapping `_unavailable` label via small lookup table).
- In `ai/runner.py`:
  - Update `TaskUnavailableError.__init__(self, message, failure_class="eligibility")` and pass `availability.failure_class` when raising.
  - When a question fails preparation (`preparation_error`), capture structured `evidence` (with `snapshot(value)`) and `reason_key` (`qtype:<typeId>` or parse reason) onto `item_report`, and assemble deduplicated `report["findings"]` + `report["failure_class"] = "adaptation"` on `needs_review`.
  - On `verify_submitted() == False` set `failure_class="protocol"`; on `except ExamServiceError` set `failure_class="transient"`; on `except TaskUnavailableError` set `failure_class=exc.failure_class`.
  - Emit `record_paper_summary(...)` in `finally`.
- In `mooc/main.py`: attach `reason_key` and `evidence={"stage": "study_unit", "type_name": file_type, "title": resource_name, "snapshot": snapshot(node)}` in `_record_finding(...)` calls.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_task_availability.py tests/test_ai.py tests/test_diagnostic_logging.py tests/test_course_activities.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/task_capabilities.py ai/runner.py mooc/main.py tests/test_task_availability.py tests/test_ai.py tests/test_diagnostic_logging.py
git commit -m "feat(mooc): classify failure causes, attach structured snapshots, and log paper summaries"
```

---

### Task 7: Server Gating, Runner Findings Passthrough & Admin UI Rendering (`web/server.py`, `web/static/studia.js`, `web/static/studia.css`)

**Files:**
- Modify: `web/server.py:1404-1435`
- Modify: `web/static/studia.js:1098-1110,1920-1934`
- Modify: `web/static/studia.css:790-810`
- Test: `tests/test_issue_reports.py`, `tests/test_web_responsiveness.py`

**Interfaces:**
- Consumes: `core.observability.findings.should_report_failure`, `result["failure_class"]`, `result["findings"]`, `item["evidence"]`
- Produces:
  - `web/server.py` suppresses automatic `finding` creation when `not should_report_failure(result.get("failure_class"))`, and forwards runner-supplied `result["findings"]` (enriched with paper `name`, `kind`, and `fields` if omitted).
  - Admin「适配上报」card and「复制诊断」Markdown render structured `evidence` summary + compact `snapshot` when present, and omit both when absent (legacy rows).

- [ ] **Step 1: Add failing tests to `tests/test_issue_reports.py`**

Add tests verifying:
1. When a runner returns `{"status": "error", "message": "智慧树返回 HTTP 503", "failure_class": "transient"}` or `{"status": "skipped", "message": "已截止", "failure_class": "eligibility"}` or `{"status": "submission_unknown", "message": "超时", "failure_class": "transient"}`, `Studia` does NOT produce an `issue_check` / finding (so it does NOT auto-report to「适配上报」).
2. When a runner returns `{"status": "error", "message": "...", "failure_class": "adaptation", "findings": [f1, f2]}` (with `reason_key` and `evidence`), `Studia` preserves BOTH structured findings inside `job["issue_check"]["items"]` instead of overwriting them with a single paper-only finding.
3. Legacy runner stub returning `{"status": "skipped", "message": "附件作业不支持"}` with NO `failure_class` still produces a `paper_skipped` finding (backwards-compatible).
4. Node smoke check (or `test_web_responsiveness.py` check): `formatIssueMarkdown` in `web/static/studia.js` formats `evidence` and `snapshot` identically to Python's `format_issue_markdown`, and omits them cleanly for legacy items.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_issue_reports.py`
Expected: FAIL (`transient`/`eligibility` still created findings; runner `findings` ignored)

- [ ] **Step 3: Implement server gating/passthrough and frontend evidence display**

- In `web/server.py:1404-1435`:
  - Propagate `failure_class` from `TaskUnavailableError` (`getattr(exc, "failure_class", "eligibility")`) and `ExamServiceError` (`"transient"`).
  - Guard finding creation with `if status not in ("ai_error", "waiting") and should_report_failure(result.get("failure_class")):`.
  - If `result.get("findings")` is a non-empty list, merge/append each finding (filling default `name`/`kind`/`fields` if missing); otherwise fall back to the existing single paper-level `make_finding(...)`.
- In `web/static/studia.js`:
  - Update `formatIssueMarkdown(check, note)`: when `it.evidence` exists, append `- 证据：...` (stage/question_no/type_id/type_name/title/endpoint) and a fenced `json` block with `JSON.stringify(it.evidence.snapshot)` when `it.evidence.snapshot` exists.
  - Update `reportDetail(r)`: when `it.evidence` exists, render a concise `.issue_evidence` line and a compact `<details class="issue_snap"><summary>结构快照</summary><pre>...</pre></details>` (collapsed or scrollable max-height, using existing `--text-3` / `--card` / `--line` tokens).
- In `web/static/studia.css`: add minimal `.issue_evidence` and `.issue_snap` rules using `--text-3`, `--mono`, `--line`, `max-height: 180px; overflow: auto`.

- [ ] **Step 4: Run targeted tests, JS syntax check, and full test suite**

Run:
1. `node --check web/static/studia.js` — Expected: exit 0
2. `.venv/bin/python -m unittest tests/test_issue_reports.py tests/test_diagnostic_logging.py tests/test_observability_redact.py tests/test_observability_storage.py tests/test_observability_events.py` — Expected: PASS
3. `.venv/bin/python -m unittest discover -s tests` — Expected: ALL PASS (0 failures, 0 errors)

- [ ] **Step 5: Commit**

```bash
git add web/server.py web/static/studia.js web/static/studia.css tests/test_issue_reports.py
git commit -m "feat(web): gate issue reports by failure class and render structured snapshot evidence"
```
