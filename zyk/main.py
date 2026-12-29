import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.concurrency import INTERACTIVE_WORKERS, validate_workers
from core.icve_catalog import paged_course_rows
from core.issue_check import make_finding
from core.log import Logger, summarize_fields
from core.observability.redact import snapshot
from core.reporting import Reporter
from core.study import check_study_response, course_status, first_resource, run_resources
from core.util import get_mp3_duration, parse_duration
from zyk.api import ZykApi
from zyk.rules import compute_study_total, is_node_completed, resolve_zyk_rule

_zyk_logger = Logger(__name__).get_log()


def _course_ids(course: Dict[str, Any]):
    info_id = str(course.get("courseInfoId") or course.get("id") or "")
    course_id = str(course.get("courseId") or "")
    return info_id, course_id


_CONTAINER_TYPES = ("子节点", "章节", "文件夹")
_MAX_TREE_DEPTH = 10


def _module_leaves(client, info_id, module):
    expanded = set()
    leaves = []

    def visit(node, path):
        raw_id = node.get("id") if isinstance(node, dict) else None
        if type(raw_id) not in (str, int) or not str(raw_id).strip():
            raise PlatformUnavailable("资源库目录节点缺少有效编号")
        key = str(raw_id).strip()
        if key in path:
            raise PlatformUnavailable("资源库目录存在循环引用")
        children = node.get("children")
        if children is not None and not isinstance(children, list):
            raise PlatformUnavailable("资源库子目录格式异常")
        kind = node.get("fileType")
        flag = node.get("isLeaf")
        folder = flag in (0, "0") or (flag not in (1, "1") and kind in _CONTAINER_TYPES)
        if path and not children and not folder:
            leaves.append(node)
            return
        if key in expanded:
            return
        if len(path) >= _MAX_TREE_DEPTH:
            raise PlatformUnavailable("资源库目录层级过深，无法完整读取")
        expanded.add(key)
        if not children:
            level = 1 if not path else 3 if kind == "文件夹" else 2
            children = client.study_list(info_id, key, level=level)
            if not isinstance(children, list):
                raise PlatformUnavailable("资源库子目录格式异常")
        child_path = path | {key}
        for child in children:
            visit(child, child_path)

    visit(module, set())
    # A repeated directory reference may omit both its children and its type.
    return [node for node in leaves if str(node["id"]).strip() not in expanded]


def _load_chapters(client: ZykApi, info_id: str, course_id: str = "") -> List[tuple]:
    modules = client.study_module_list(info_id)
    if not isinstance(modules, list) or not all(isinstance(m, dict) for m in modules):
        raise PlatformUnavailable("资源库课程模块格式异常")
    top_modules = [m for m in modules if m.get("parentId") in (0, "0", "", None)] or modules
    # Deduplicate in module order, independent of which parallel read finishes first.
    seen = set()
    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        cells = pool.map(lambda mod: _module_leaves(client, info_id, mod), top_modules)
        return [(mod, [node for node in nodes if first_resource(node, seen)])
                for mod, nodes in zip(top_modules, cells)]


def course_units(client: ZykApi, course: Dict[str, Any]):
    info_id, course_id = _course_ids(course)
    course_name = course.get("courseName") or "未知课程"
    chapter_pairs = _load_chapters(client, info_id, course_id)

    unknown_seen = set()
    chapters = []
    for chapter, chapter_cells in chapter_pairs:
        units = []
        for node in chapter_cells:
            file_type = node.get("fileType") or ""
            rule = resolve_zyk_rule(file_type)
            if rule.action == "answered":
                continue
            if not rule.known and file_type not in unknown_seen:
                unknown_seen.add(file_type)
                _zyk_logger.warning(
                    "资源库 · 课程「%s」发现未适配学习单元类型「%s」· 节点「%s」· 原始字段：%s",
                    course_name, file_type, node.get("name") or "资源",
                    summarize_fields(node, keys=("id", "name", "fileType", "cellType", "categoryName")),
                )
            units.append({
                "id": str(node.get("id")),
                "name": node.get("name") or "资源",
                "kind": file_type or "资源",
                "state": "done" if is_node_completed(node) else
                         "skipped" if rule.action != "study" else "queued",
            })
        if units:
            chapters.append({"name": chapter.get("name") or "未命名章节", "units": units})
    return chapters


class ZykHandler:
    def __init__(
        self,
        jump_content: str = "",
        token: str = None,
        username: str = None,
        password: str = None,
        *,
        client=None,
        course_rows=None,
        on_progress=None,
        max_workers: int = 1,
        cancel_event=None,
        **_ignored,
    ):
        self.max_workers = min(validate_workers(max_workers), 2)
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.jump_list = jump_content.split("#")[1:] if jump_content and "#" in jump_content else []
        self.client = client if client is not None else ZykApi(token=token, username=username, password=password)
        self.course_rows = course_rows
        self.logging = Logger(__name__).get_log()
        self._current_course_name = "未知课程"
        self._findings_lock = threading.Lock()
        self.findings = []
        self.progress = Reporter(on_progress)
        try:
            self.start_courses()
        finally:
            if client is None:
                self.client.close()

    def _record_finding(self, code, **kwargs):
        item = make_finding(code, **kwargs)
        with self._findings_lock:
            self.findings.append(item)

    def start_courses(self) -> None:
        try:
            if self.course_rows is None:
                course_rows = paged_course_rows(self.client, "zyk")
            else:
                course_rows = self.course_rows
            if not course_rows:
                self.logging.warning("资源库当前没有课程数据")
                return
            self.progress.begin("学习管理", len(course_rows), "门课程")
            for course in course_rows:
                if self.cancel_event.is_set():
                    break
                course_name = course.get("courseName", "未知课程")
                self.progress.resources(f"{course_name} · 正在读取资源目录", 0)
                if any(s in course_name for s in self.jump_list):
                    self.progress.result(course_name, "skipped")
                    continue
                self._course_failed = False
                self._course_processed = False
                self._course_pending = False
                self.progress.detail(course_name)
                self.process_course(course)
                self.progress.result(course_name, course_status(self))
        except (AuthenticationExpired, RequestRateLimited):
            # The page signs the account out on these; swallowing them ended the task as "learned".
            raise
        except Exception as exc:
            self.logging.error("资源库 · 课程「%s」获取或处理失败: %s", self._current_course_name, exc)
            self.progress.result("读取或处理课程", "error")

    def process_course(self, course: Dict[str, Any]) -> None:
        course_name = course.get("courseName", "未知课程")
        self._current_course_name = course_name
        info_id, course_id = _course_ids(course)
        if not info_id:
            self.logging.warning("资源库 · 课程「%s」缺少 courseInfoId，跳过", course_name)
            return

        chapter_pairs = _load_chapters(self.client, info_id, course_id)

        def resources():
            for chapter, chapter_cells in chapter_pairs:
                parent_id = str(chapter.get("id") or "")
                for node in chapter_cells:
                    yield node, str(node.get("parentId") or parent_id), info_id, course_id

        run_resources(self, resources(), course_name)

    def handle_resource(self, node: Dict[str, Any], parent_id: str, course_info_id: str, course_id: str) -> str:
        if self.cancel_event.is_set():
            return "cancelled"
        resource_name = node.get("name") or "资源"
        file_type = node.get("fileType") or ""
        source_id = str(node.get("id") or "")
        if not source_id:
            return "skipped"

        if is_node_completed(node):
            self.logging.debug("资源库 · %s 已完成，跳过", resource_name)
            return "skipped"

        rule = resolve_zyk_rule(file_type)
        if rule.action != "study":
            return "skipped"

        if not rule.known:
            fields = summarize_fields(node, keys=("id", "name", "fileType", "courseId", "courseInfoId"))
            self.logging.warning("资源库 · 课程「%s」· 未知资源类型「%s」· %s · 原始字段：%s",
                                 self._current_course_name, file_type, resource_name, fields)

        try:
            total_num = compute_study_total(node, rule, parse_duration, get_mp3_duration)
            if total_num is None:
                self.logging.warning("「%s」未能确认音视频时长，已跳过，请在平台核对", resource_name)
                return "pending"
            study_time = max(1, int(total_num))
            record = node.get("studentStudyRecord")
            record_id = str(record.get("id")) if isinstance(record, dict) and record.get("id") else None

            res = self.client.study_record(
                course_info_id=course_info_id,
                source_id=source_id,
                parent_id=parent_id,
                study_time=study_time,
                actual_num=total_num,
                last_num=total_num,
                total_num=total_num,
                record_id=record_id,
                student_id=getattr(self.client, "user_id", None),
            )
            check_study_response(res)
            self.logging.info("资源库 · 课程「%s」· 已完成「%s」（%s）", self._current_course_name, resource_name, file_type or "资源")
            time.sleep(random.uniform(1.0, 2.0))
            return "success"
        except (AuthenticationExpired, RequestRateLimited):
            raise
        except Exception as exc:
            fields = summarize_fields(node, keys=("id", "name", "fileType", "courseId", "courseInfoId"))
            self.logging.error(
                "资源库 · 课程「%s」· 资源「%s」（类型：%s，ID：%s）处理失败：%s · 原始字段：%s",
                self._current_course_name, resource_name, file_type, source_id, exc, fields,
            )
            self._record_finding(
                "resource_error",
                name=resource_name,
                kind=file_type or "unknown",
                detail=str(exc),
                fields=fields,
                evidence={"stage": "study_unit", "type_name": file_type, "title": resource_name, "snapshot": snapshot(node)},
            )
            return "error"
