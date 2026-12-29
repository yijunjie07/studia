"""职教云自动学习：读目录、上报课件进度，每个课件写完都回查平台上的进度。"""
import random
import re
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, Optional

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.concurrency import INTERACTIVE_WORKERS, validate_workers
from core.issue_check import make_finding
from core.log import Logger, summarize_fields
from core.observability.redact import snapshot
from core.reporting import Reporter
from core.study import check_study_response, course_status, run_resources
from core.util import parse_duration
from zjy.api import StudyPace, UnlearnableResource, raise_if_unlearnable, study_retry_after
from zjy.rules import MissingDuration, file_of, file_total, is_container, is_done, opens_at, resolve_zjy_rule

_logger = Logger(__name__).get_log()
MAX_LEVEL = 5  # 父节点 1、子节点 2、课件 3; deeper than any course seen, and an end to a directory that loops
# One report adds at most five seconds of study time, however much it claims (seen 2026-12-25).
REPORT_SECONDS = 5
FIELDS = ("id", "name", "fileType", "courseId", "courseInfoId", "speed")


def is_fast(course: Dict[str, Any]) -> bool:
    """A 快速课 is taught through classroom activities: it has no courseware directory to learn from."""
    return str(course.get("isCriteria")) == "0"


def mark_bare(client, rows) -> None:
    """Flag the courses with no courseware at all, so they do not read as 0 % learned. Only those the platform puts at
    0 are asked about, one request each; a course that cannot be read is left as it is."""
    def look(row):
        try:
            row["_bare"] = is_fast(row) or not client.study_nodes(row)
        except AuthenticationExpired:
            raise
        except Exception as exc:
            _logger.info("职教云 · 课程「%s」有没有课件没查到：%s", row.get("courseName") or "未知课程", exc)

    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        list(pool.map(look, [row for row in rows if not row.get("studySpeed")]))


def _leaves(nodes, opens=""):
    """The courseware under these nodes; one in a chapter still to open carries `_opens`, the time it does."""
    for node in nodes or ():
        later = max(opens, opens_at(node))
        if node.get("children"):
            yield from _leaves(node["children"], later)
        elif not is_container(node):
            yield dict(node, _opens=later) if later else node


def _unread(nodes, level=1):
    """Track actual tree depth, including levels already present in the response."""
    if level >= MAX_LEVEL:
        return
    for node in nodes or ():
        children = node.get("children")
        if children:
            yield from _unread(children, level + 1)
        elif is_container(node) and node.get("isLeaf") not in (1, "1"):
            # An inline 文件夹 may be genuinely empty. A lazy parent often starts with [].
            if children == [] and node.get("fileType") == "文件夹" and node.get("isLeaf") not in (0, "0"):
                continue
            yield node, level


def load_directory(client, course) -> List[Dict[str, Any]]:
    """The whole directory, read level by level. A level that cannot be read raises (ZjyApi.read)."""
    chapters = client.study_nodes(course)
    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        pending = list(_unread(chapters))
        while pending:
            found = list(pool.map(
                lambda item: client.study_nodes(course, item[0]["id"], item[1] + 1), pending))
            following = []
            for (node, level), children in zip(pending, found):
                node["children"] = children
                following.extend(_unread(children, level + 1))
            pending = following
    return chapters


def course_units(client, course):
    """Chapters with their courseware and how far each one is, without studying."""
    if is_fast(course):
        return []
    unknown, chapters = set(), []
    for chapter in load_directory(client, course):
        units = []
        for node in _leaves([chapter]):
            kind = node.get("fileType") or ""
            rule = resolve_zjy_rule(kind, node.get("fileUrl"))
            if rule.action == "answered":
                continue
            if not rule.known and kind not in unknown:
                unknown.add(kind)
                _logger.warning("职教云 · 课程「%s」发现未适配学习单元类型「%s」· 节点「%s」· 原始字段：%s",
                                course.get("courseName") or "未知课程", kind, node.get("name") or "资源",
                                summarize_fields(node, keys=FIELDS))
            note = node["_opens"][:16] + " 开放" if node.get("_opens") else rule.label if rule.action == "unsupported" else ""
            units.append(dict({"id": str(node.get("id")), "name": node.get("name") or "资源", "kind": kind or "资源",
                               "state": "done" if is_done(node) else "skipped" if note else "queued"},
                              **({"note": note} if note else {})))
        if units:
            chapters.append({"name": chapter.get("name") or "未命名章节", "units": units})
    return chapters


def _resource_changed(before, after):
    """A progress-only response can omit file metadata. Compare the fields that identify the pending work."""
    def file_key(item):
        file = file_of(item.get("fileUrl"))
        return (file.get("url"), file.get("duration"), file.get("page_count") or file.get("pageCount"))

    def attachments(cell):
        return [(item.get("resourceId"), item.get("fileType"), file_key(item))
                for item in cell.get("knowledgeExplainStudyDetails") or ()]

    if before.get("fileType") and after.get("fileType"):
        if str(before["fileType"]).strip().lower() != str(after["fileType"]).strip().lower():
            return True
    if "resourceId" in after and before.get("resourceId") != after.get("resourceId"):
        return True
    if "fileUrl" in after and file_key(before) != file_key(after):
        return True
    if "linkUrl" in after and before.get("linkUrl") != after.get("linkUrl"):
        return True
    return attachments(before) != attachments(after)


class ZjyHandler:
    def __init__(self, *, client, course_rows, on_progress=None, max_workers: int = 1, cancel_event=None, **_ignored):
        self.max_workers = min(validate_workers(max_workers), 2)
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.client = client
        self._pace = getattr(client, "study_pace", None) or StudyPace()
        self.course_rows = course_rows
        self.logging = _logger
        self._current_course_name = "未知课程"
        self._findings_lock = threading.Lock()
        self.findings = []
        self.blocked = None
        self.progress = Reporter(on_progress)
        self.start_courses()

    def _record_finding(self, code, name, kind, detail, node, *, replay=False):
        evidence = {"stage": "study_unit", "type_name": kind, "title": name, "snapshot": snapshot(node)}
        if replay:  # the whole node, so the code running later can read it again
            evidence["unit"] = {"parser": "zjy.unit", "data": node}
        item = make_finding(code, name=name, kind=kind or "unknown", detail=detail,
                            fields=summarize_fields(node, keys=FIELDS),
                            reason_key="resource:%s" % (kind or "unknown"), evidence=evidence)
        with self._findings_lock:
            self.findings.append(item)

    def start_courses(self) -> None:
        self.progress.begin("学习管理", len(self.course_rows), "门课程")
        for course in self.course_rows:
            if self.cancel_event.is_set():
                break
            name = self._current_course_name = course.get("courseName") or "未知课程"
            self.progress.resources("%s · 正在读取资源目录" % name, 0)
            self._course_failed = self._course_processed = self._course_pending = False
            self.progress.detail(name)
            try:
                self.process_course(course)
            except (AuthenticationExpired, RequestRateLimited):
                # The server must expire the login or report the rate limit.
                raise
            except Exception as exc:
                self._course_failed = True
                self.blocked = exc
                self.logging.error("职教云 · 课程「%s」获取或处理失败: %s", name, exc)
            if self.cancel_event.is_set():
                break
            if self._course_failed and self.blocked is None:
                self.blocked = RuntimeError("部分课件处理失败或进度未确认，请查看任务记录")
            self.progress.result(name, course_status(self))

    def process_course(self, course: Dict[str, Any]) -> None:
        if is_fast(course):
            self.logging.info("职教云 · 课程「%s」是快速课，没有课件可学", self._current_course_name)
            return
        directory = load_directory(self.client, course)
        run_resources(self, ((node, course) for node in _leaves(directory)), self._current_course_name)

    def handle_resource(self, node: Dict[str, Any], course: Dict[str, Any]) -> str:
        if self.cancel_event.is_set():
            return "cancelled"
        name, kind = node.get("name") or "资源", node.get("fileType") or ""
        rule = resolve_zjy_rule(kind, node.get("fileUrl"))
        if rule.action != "study" or is_done(node):
            return "skipped"
        if node.get("_opens"):
            self.logging.info("职教云 · 课程「%s」·「%s」%s 才开放，跳过", self._current_course_name, name, node["_opens"])
            return "skipped"
        self.progress.detail(name)
        report_unknown = not rule.known
        try:
            cell = self._study_cell(node, course, rule)
            if not is_done(cell.get("studentStudyRecord") or {}):
                record = self.report(cell, rule, node, course)
                if not is_done(record):
                    self._course_failed = True
                    self.logging.warning("职教云 · 课程「%s」· 资源「%s」（类型：%s）上报后回查进度是 %s%%",
                                         self._current_course_name, name, kind, record.get("speed") or 0)
                    self._record_finding("unverified_unit", name, kind,
                                         "学习记录接口返回成功，但回查进度仍未到 100%", node)
                    return "error"
            self._course_processed = True
            self.logging.info("职教云 · 课程「%s」· 已完成「%s」（%s）", self._current_course_name, name, kind or "资源")
            self.cancel_event.wait(random.uniform(1.0, 2.0))
            return "success"
        except MissingDuration as exc:
            report_unknown = False
            self.logging.warning("职教云 · 课程「%s」· 跳过「%s」· %s", self._current_course_name, name, exc)
            return "pending"
        except UnlearnableResource as exc:
            report_unknown = False
            self.logging.warning("职教云 · 课程「%s」· 跳过「%s」· %s", self._current_course_name, name, exc)
            return "skipped"
        except CancelledError:
            return "cancelled"
        except (AuthenticationExpired, RequestRateLimited):
            self.cancel_event.set()
            raise
        except Exception as exc:
            self._course_failed = True
            self.logging.error("职教云 · 课程「%s」· 资源「%s」（类型：%s，ID：%s）处理失败：%s · 原始字段：%s",
                               self._current_course_name, name, kind, node.get("id"), exc,
                               summarize_fields(node, keys=FIELDS))
            self._record_finding("resource_error", name, kind, str(exc), node)
            return "error"
        finally:
            if report_unknown:
                self._record_finding("unknown_type", name, kind, rule.label, node, replay=True)

    def _study_cell(self, node, course, rule):
        """Check the latest type before writing, including after a cooldown."""
        cell = self.client.cell_info(node["id"], course["classId"])
        current = resolve_zjy_rule(cell.get("fileType") or node.get("fileType"),
                                   cell.get("fileUrl") or node.get("fileUrl"))
        if current.action != "study":
            raise UnlearnableResource(current.label)
        if current.strategy != rule.strategy or is_container(cell):
            raise UnlearnableResource("课件类型与目录不一致，请刷新后核对")
        # All attachments share one total. Omitting any of them would change the denominator.
        if rule.strategy == "attachments":
            for item in cell.get("knowledgeExplainStudyDetails") or ():
                attachment = resolve_zjy_rule(item.get("fileType"))
                if attachment.action != "study":
                    raise UnlearnableResource(attachment.label)
        return cell

    def report(self, cell, rule, node, course) -> Dict[str, Any]:
        """Return the platform's last progress check, including a completion observed during backoff."""
        for record in self._records(cell, rule, node, course):
            with self._pace.turn(self.cancel_event):
                delay = self._send(record)
            if delay is not None:
                self.logging.warning("职教云 · 操作过于频繁，等待 %s 秒后核对「%s」进度", delay, node.get("name"))
                with self._pace.turn(self.cancel_event):
                    check = self._study_cell(node, course, rule)
                    if _resource_changed(cell, check):
                        raise UnlearnableResource("限流等待期间课件或附件已变化，请刷新后核对")
                    current = check.get("studentStudyRecord")
                    # An explicit null means unopened. A missing or malformed record proves nothing.
                    if "studentStudyRecord" not in check:
                        raise RequestRateLimited("职教云限流后未查到课件进度，请稍后核对")
                    if current is not None:
                        speed = str(current.get("speed")) if isinstance(current, dict) else ""
                        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", speed):
                            raise RequestRateLimited("职教云限流后课件进度不明确，请稍后核对")
                        if is_done(current):
                            return current
                    # A record now exists: never start an already opened document or video over.
                    if current and record["studyTime"] == 1 and record["totalNum"] > 1:
                        continue
                    if self._send(record) is not None:
                        raise RequestRateLimited("职教云操作仍过于频繁，请稍后继续学习")
            if self.cancel_event.wait(random.uniform(0.5, 1.0)):
                raise CancelledError()
        return self.client.cell_info(node["id"], course["classId"]).get("studentStudyRecord") or {}

    def _records(self, cell, rule, node, course) -> Iterator[Dict[str, Any]]:
        base = {"courseInfoId": course["courseInfoId"], "classId": course["classId"], "sourceId": node["id"]}
        opened = {"actualNum": 1, "lastNum": 1, "studyTime": 1}

        def total_for(rule, raw):
            return file_total(rule, raw, self.client.resource_args, parse_duration,
                              pptx_pages=getattr(self.client, "pptx_pages", None))

        files = cell.get("knowledgeExplainStudyDetails") or []
        if rule.strategy == "attachments" and files:
            totals = []
            for file in files:
                kind = file.get("fileType") or str(file_of(file.get("fileUrl")).get("url") or "").rsplit(".", 1)[-1]
                totals.append(total_for(resolve_zjy_rule(kind), file.get("fileUrl")))
            for file, total in zip(files, totals):
                yield dict(base, actualNum=total, lastNum=total, totalNum=sum(totals), studyTime=REPORT_SECONDS,
                           resourceId=file.get("resourceId"), resourceTotalNum=total)
            return
        if rule.strategy == "attachments":
            total = 1
        else:
            raw = cell.get("fileUrl") or node.get("fileUrl")
            if rule.strategy == "seconds" and not file_of(raw):
                raise MissingDuration("平台没有给出时长")
            if not file_of(raw) and not cell.get("linkUrl"):
                raise RuntimeError("课件文件已失效")
            total = 1 if not file_of(raw) else total_for(rule, raw)
        if not cell.get("studentStudyRecord"):
            yield dict(base, totalNum=total, **opened)
        if total > 1 or cell.get("studentStudyRecord"):
            yield dict(base, actualNum=total, lastNum=total, totalNum=total, studyTime=REPORT_SECONDS)

    def _send(self, record) -> Optional[int]:
        """Send once under the account lock; return the server's requested pause on a refusal."""
        if self.cancel_event.is_set():
            raise CancelledError()
        try:
            response = self.client.study_record(record)
            delay = study_retry_after(response)
            if delay is None:
                raise_if_unlearnable(response)
                check_study_response(response)
        except RequestRateLimited:
            # Even without a usable retry time, slow down other courses on this login.
            self._pace.note_limit(0)
            raise
        except Exception:
            self._pace.note_error()
            raise
        else:
            if delay is not None:
                self._pace.note_limit(delay)
                return delay
        finally:
            # Apply the new spacing to the very next write, even with Retry-After: 0.
            self._pace.defer(self._pace.spacing(random.uniform(2.0, 3.0)))
        self._pace.note_success()
        return None
