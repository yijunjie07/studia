import math
import random
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.concurrency import INTERACTIVE_WORKERS, validate_workers
from core.icve_catalog import paged_course_rows
from core.study import check_study_response, course_status, first_resource, run_resources
from core.reporting import Reporter
from core.issue_check import make_finding
from core.log import Logger, summarize_fields
from core.observability.redact import snapshot
from mooc.api import AIMoocApi
from mooc.activities import CourseActivities
from mooc.rules import (
    compute_study_total,
    resolve_mooc_rule,
)
from core.util import parse_duration, get_mp3_duration

_mooc_logger = Logger(__name__).get_log()

RECORD_LOOKUPS = 20  # unfinished units whose stored record is read after one course


def _record_number(record, key):
    """A figure of the platform's study record (its player reports fractions of a second), or None."""
    try:
        value = float(record.get(key))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _record_words(record):
    """What the platform keeps for one unit, for the log and the report."""
    if not record:
        return "平台没有这项的学习记录"
    actual, total, seconds = ("?" if value is None else "%g" % value for value in (
        _record_number(record, key) for key in ("actualNum", "totalNum", "studyDuration")))
    return "平台记录学到 %s / %s，累计 %s 秒" % (actual, total, seconds)


def _completed_ids(records):
    """The completion endpoint returns either IDs or rows containing a resource reference."""
    if not isinstance(records, (list, tuple)):
        raise PlatformUnavailable("无法读取课程已完成记录")
    done = set()
    for record in records:
        if isinstance(record, dict):
            record = next((record[k] for k in ("sourceId", "coursewareId", "id")
                           if record.get(k) not in (None, "")), None)
        if type(record) not in (int, str) or not str(record).strip():
            raise PlatformUnavailable("课程已完成记录缺少有效资源编号")
        done.add(str(record).strip())
    return done


def course_units(client, course):
    """Chapters with their leaf resources and how far each one is, without studying.

    The platform takes seconds per list, so the chapter list, the completion record and
    every chapter's cells are requested at the same time (reads only). A list that cannot be read
    raises: taken as empty, the course showed no units (or lost a chapter) until the cache ran out."""
    info_id, course_id = course.get("id") or course.get("courseInfoId"), course.get("courseId")
    course_name = course.get("courseName") or "未知课程"
    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        records = pool.submit(client.study_record_list, info_id, course_id)
        design = client.study_design_list(info_id, course_id)
        cells = list(pool.map(lambda chapter: client.get_cell_list(info_id, course_id, chapter.get("id")), design))
        done = _completed_ids(records.result())

    def leaves(nodes):
        for node in nodes:
            yield from leaves(node["children"]) if node.get("children") else (node,)

    # 测验、考试在「答题」里，不是学习单元：不画进格子，只剩它们的章节（期末考试）整章不要。
    unknown_seen = set()
    chapters = []
    seen = set()
    for chapter, chapter_cells in zip(design, cells):
        units = []
        for node in leaves(chapter_cells):
            if not first_resource(node, seen):
                continue
            file_type = node.get("fileType") or ""
            rule = resolve_mooc_rule(file_type)
            if rule.action == "answered":
                continue
            if not rule.known and file_type not in unknown_seen:
                unknown_seen.add(file_type)
                _mooc_logger.warning(
                    "MOOC · 课程「%s」发现未适配学习单元类型「%s」· 节点「%s」· 原始字段：%s",
                    course_name, file_type, node.get("name") or "资源",
                    summarize_fields(node, keys=("id", "name", "fileType", "cellType", "categoryName")),
                )
            units.append({
                "id": str(node.get("id")), "name": node.get("name") or "资源", "kind": file_type,
                "state": "done" if str(node["id"]).strip() in done else
                         "skipped" if rule.action != "study" else "queued",
            })
        if units:
            chapters.append({"name": chapter.get("name") or "未命名章节", "units": units})
    return chapters


class AIMoocHandler:
    def __init__(self, jump_content: str = "", token: str = None, username: str = None, password: str = None, *, client=None, course_rows=None, on_progress=None, max_workers=1, cancel_event=None, activity_ai=None, mp3_duration=None):
        """初始化 API 客户端和日志"""
        # 跳过课程列表
        self.max_workers = validate_workers(max_workers)
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.jump_list = []
        # 已完成的课程id列表
        self.study_record_list = []
        if jump_content and "#" in jump_content:
            self.jump_list = jump_content.split("#")[1:]

        # 根据是否提供token选择不同的初始化方式
        self.client = client if client is not None else AIMoocApi(token=token, username=username, password=password)
        self.course_rows = course_rows
        # How long an audio unit plays (downloads the file); a 回放 (web/sandbox.py) passes one that doesn't.
        self.mp3_duration = mp3_duration

        self.logging = Logger(__name__).get_log()
        self._current_course_name = "未知课程"
        self._findings_lock = threading.Lock()
        self.findings = []
        self._attempted_nodes = []
        self.progress = Reporter(on_progress)
        self.activities = (
            CourseActivities(self.client, activity_ai, cancel_event=self.cancel_event, log=self.logging,
                             on_detail=self.progress.detail)
            if activity_ai is not None else None
        )
        try:
            self.start_courses()
        finally:
            if client is None:
                self.client.close()

    def start_courses(self) -> None:
        """获取并处理课程列表"""
        try:
            if self.course_rows is None:
                course_rows = paged_course_rows(self.client, "mooc")
            else:
                course_rows = self.course_rows
            total_courses = len(course_rows)

            if not course_rows:
                self.logging.warning("当前没有课程数据")
                return
            self.progress.begin("学习管理", total_courses, "门课程")
            for course in course_rows:
                if self.cancel_event.is_set():
                    break
                course_name = course.get("courseName", "未知课程")
                self.progress.resources(f"{course_name} · 正在读取资源目录", 0)
                if any(s in course.get("courseName") for s in self.jump_list):
                    self.progress.result(course_name, "skipped")
                    continue
                self._course_failed = False
                self._course_processed = False
                self._course_pending = False
                self.progress.detail(course_name)
                self.process_course(course)
                self.progress.result(course_name, course_status(self))

        except (AuthenticationExpired, RequestRateLimited):
            # The server must expire the login or report the rate limit.
            raise
        except Exception as e:
            self.logging.error("MOOC · 课程「%s」获取或处理失败: %s", self._current_course_name, e)
            self.progress.result("读取或处理课程", "error")

    def _record_finding(self, code, **kwargs):
        lock = getattr(self, "_findings_lock", None)
        findings = getattr(self, "findings", None)
        if findings is None:
            return
        item = make_finding(code, **kwargs)
        if lock is not None:
            with lock:
                findings.append(item)
        else:
            findings.append(item)

    @staticmethod
    def _study_unit_evidence(file_type, resource_name, node, *, replay=False):
        evidence = {
            "stage": "study_unit",
            "type_name": file_type,
            "title": resource_name,
            "snapshot": snapshot(node),
        }
        if replay and isinstance(node, dict):
            # A type the rules don't handle: the whole node, so the code running later can read it again.
            evidence["unit"] = {"parser": "mooc.unit", "data": node}
        return evidence

    def process_course(self, course: Dict[str, Any]) -> None:
        """处理单个课程"""
        course_name = course.get("courseName", "未知课程")
        self._current_course_name = course_name
        teacher = course.get("displayName", "未知教师")  # 适配新字段
        course_info_name = course.get("courseInfoName", "未知课程信息")
        study_speed = course.get("studySpeed", "未知")  # 适配新字段：学习进度
        final_score = course.get("finalScore", "未知")
        course_info_id = course.get("id") or course.get("courseInfoId")
        course_id = course.get("courseId")

        self.logging.info(
            f" 课程: {course_name} ({course_info_name}) | 教师: {teacher} |  学习进度: {study_speed}% | 成绩: {final_score}"
        )

        if course_info_id:
            with self._findings_lock:
                self._attempted_nodes = []
            study_design_list = self.client.study_design_list(course_info_id, course_id)
            self.study_record_list = _completed_ids(self.client.study_record_list(course_info_id, course_id))

            if not study_design_list:
                try:
                    done_pct = float(str(study_speed).strip().rstrip("%"))
                except (TypeError, ValueError):
                    done_pct = 0.0
                if done_pct < 100:
                    self._record_finding(
                        "empty_units",
                        name=course_name,
                        kind="mooc",
                        detail="未读取到课程章节目录，当前进度未满 100%",
                        reason_key="empty_units:mooc",
                        evidence=self._study_unit_evidence("mooc", course_name, course),
                    )

            def resources():
                for node in study_design_list:
                    parent_id = node.get("id")
                    cell_list = self.client.get_cell_list(course_info_id, course_id, parent_id)
                    yield from self.print_course_structure(cell_list, parent_id)
            run_resources(self, resources(), course_name)
            self._verify_attempted(course_info_id, course_id)
            self.run_activities(course)
        else:
            self.logging.warning(f" 课程 {course_name} 缺少 CourseInfoId，跳过")
            self._record_finding(
                "empty_units",
                name=course_name,
                kind="mooc",
                detail="课程缺少 courseInfoId",
                reason_key="empty_units:missing_course_info_id",
                evidence=self._study_unit_evidence("mooc", course_name, course),
            )

    def _verify_attempted(self, course_info_id, course_id):
        if self.cancel_event.is_set():
            return
        with self._findings_lock:
            attempted = list(self._attempted_nodes)
        if not attempted:
            return
        try:
            done_ids = _completed_ids(self.client.study_record_list(course_info_id, course_id))
        except Exception as exc:
            self.logging.debug("MOOC 课后回查已完成列表失败：%s", exc)
            return
        unfinished = [entry for entry in attempted if str(entry[0]).strip() not in done_ids]
        records, resent = self._resend_unfinished(course_info_id, course_id, unfinished)
        if resent:
            try:
                done_ids = _completed_ids(self.client.study_record_list(course_info_id, course_id))
            except (AuthenticationExpired, RequestRateLimited):
                raise
            except Exception as exc:
                self.logging.warning("补交后没读到已完成列表：%s", exc)
        for entry in unfinished:
            source_id, resource_name, file_type, fields = entry[:4]
            node_snap = entry[4] if len(entry) > 4 else None
            if str(source_id).strip() not in done_ids:
                words = records.get(source_id)
                self.logging.warning(
                    "MOOC · 课程「%s」· 资源「%s」（类型：%s）提交后回查仍未完成 · 字段：%s",
                    self._current_course_name, resource_name, file_type, fields,
                )
                self._record_finding(
                    "unverified_unit",
                    name=resource_name,
                    kind=file_type,
                    detail="学习记录接口返回成功，但回查已完成列表仍未出现" + ("；" + words if words else ""),
                    fields=fields,
                    reason_key="resource:%s" % (file_type or "unknown"),
                    evidence=self._study_unit_evidence(file_type, resource_name, node_snap),
                )

    def _resend_unfinished(self, course_info_id, course_id, unfinished):
        """Compare what was sent for each unfinished unit with the record the platform keeps, and send it once more
        where they differ: the player's own length can exceed the one in the catalog, and the platform files a unit
        under its designId. The same figures are never sent again. Returns ({source id: record in words}, sent any)."""
        records, resent = {}, False
        for entry in unfinished[:RECORD_LOOKUPS]:
            sent = entry[5] if len(entry) > 5 else None
            if not sent or self.cancel_event.is_set():
                continue
            source_id, resource_name = entry[:2]
            try:
                record = self.client.study_info(course_info_id, course_id, source_id)
                words = _record_words(record)
                total = max(sent["total"], math.ceil(_record_number(record, "totalNum") or 0))
                parent = sent["design_id"] or sent["parent_id"]
                if str(parent) != str(sent["parent_id"]):
                    words += "，所属章节与目录不同"
                records[source_id] = words
                self.logging.info("「%s」未标记完成：提交 %s，%s", resource_name, sent["total"], words)
                if total == sent["total"] and str(parent) == str(sent["parent_id"]):
                    continue
                time.sleep(round(random.uniform(0.5, 1.5), 2))
                if self.cancel_event.is_set():
                    break
                check_study_response(self.client.study_record(
                    course_id, course_info_id, parent, total, source_id, total, total, total))
                resent = True
                records[source_id] = words + "，已按平台记录补交 %s" % total
                self.logging.info("「%s」已按平台记录补交 %s", resource_name, total)
            except (AuthenticationExpired, RequestRateLimited):
                self.cancel_event.set()
                raise
            except Exception as exc:
                self.logging.warning("「%s」核对平台学习记录失败：%s", resource_name, exc)
        return records, resent

    def run_activities(self, course: Dict[str, Any]) -> None:
        """参与课程主题讨论并提交五星课程评价（资源处理完成后独立执行）"""
        if self.activities is None or self.cancel_event.is_set():
            return
        course_name = course.get("courseName", "未知课程")
        # 资源都处理完了；不说一声，页面会一直停在最后一项资源上，像是卡住了。
        self.progress.detail("课程讨论和评价 · " + course_name)
        try:
            summary = self.activities.run_course(course)
        except (AuthenticationExpired, RequestRateLimited):
            self.cancel_event.set()
            raise
        except Exception as error:
            self._course_failed = True
            self.logging.error("课程讨论/评价处理失败: %s", error)
            self.progress.activity("discussion", "课程讨论", "failed")
            self._record_finding(
                "activity_error",
                name="课程讨论/评价",
                kind="activity",
                detail=str(error),
                reason_key="activity:error",
                evidence={
                    "stage": "activity",
                    "type_name": "activity",
                    "title": course_name,
                    "snapshot": snapshot(course),
                },
            )
            return
        label = {"submitted": "已提交五星评价", "evaluated": "已评价，跳过",
                 "failed": "失败", "skipped": "跳过"}.get(summary["evaluation"], summary["evaluation"])
        self.logging.info(
            "%s · 课程讨论 参与 %s · 跳过 %s · 失败 %s · 课程评价 %s",
            course_name, summary["discussion_posted"], summary["discussion_skipped"],
            summary["discussion_failed"], label,
        )
        self.progress.activity("discussion", "课程讨论", "failed" if summary["discussion_failed"] else "ok",
                               done=summary["discussion_posted"], failed=summary["discussion_failed"],
                               skipped=summary["discussion_skipped"])
        self.progress.activity("evaluation", "课程评价", summary["evaluation"])
        if summary["discussion_failed"] > 0:
            self._record_finding(
                "activity_error",
                name="课程主题讨论",
                kind="discussion",
                detail="有 %d 个讨论未能完成" % summary["discussion_failed"] + (
                    "（%s）" % self.activities.discussion_problem if self.activities.discussion_problem else ""),
                reason_key="activity:discussion",
                evidence={
                    "stage": "activity",
                    "type_name": "discussion",
                    "title": course_name,
                    "snapshot": snapshot(summary),
                },
            )
        if summary["evaluation"] == "failed":
            self._record_finding(
                "activity_error",
                name="课程评价",
                kind="evaluation",
                detail="课程评价提交失败",
                reason_key="activity:evaluation",
                evidence={
                    "stage": "activity",
                    "type_name": "evaluation",
                    "title": course_name,
                    "snapshot": snapshot(summary),
                },
            )
        self._course_processed |= summary["discussion_posted"] > 0 or summary["evaluation"] == "submitted"
        self._course_failed |= summary["discussion_failed"] > 0 or summary["evaluation"] == "failed" or self.cancel_event.is_set()

    def print_course_structure(
        self, nodes: List[Dict[str, Any]], parent_id: str, indent: int = 0
    ):
        """递归打印课程结构，按原顺序产出资源参数"""
        prefix = " " * (indent * 4)  # 每层缩进 4 个空格

        for node in nodes:
            name = node.get("name", "未知")
            file_type = node.get("fileType", "未知")
            self.logging.info(f"{prefix}- {name} ({file_type})")

            children = node.get("children", [])
            if children:
                yield from self.print_course_structure(children, parent_id, indent + 1)
            else:
                yield (node, parent_id, indent)

    def handle_resource(
        self, node: Dict[str, Any], parent_id: str, indent: int = 0
    ) -> str:
        """处理最终的资源，并保存学习记录"""
        resource_name = node.get("name", "未知资源")
        self.progress.detail(resource_name)
        file_type = node.get("fileType", "未知类型")
        course_id = node.get("courseId")
        source_id = node.get("id")
        prefix = " " * ((indent + 1) * 4)  # 每层缩进 4 个空格

        self.logging.info(f"{prefix}  资源: {resource_name} | 类型: {file_type}")

        node_fields = summarize_fields(
            node, keys=("id", "name", "fileType", "cellType", "categoryName", "courseId", "courseInfoId")
        )
        rule = resolve_mooc_rule(file_type)
        if rule.action == "answered":
            self.logging.info(f"{prefix}  跳过{file_type}")
            return "skipped"
        if rule.action == "unsupported":
            self.logging.info(f"{prefix}  跳过{file_type}")
            if str(source_id).strip() not in self.study_record_list:
                self._record_finding(
                    "skipped_unit",
                    name=resource_name,
                    kind=file_type,
                    detail=rule.label or "该节点类型暂无法展开或自动完成",
                    fields=node_fields,
                    reason_key="resource:%s" % (file_type or "unknown"),
                    evidence=self._study_unit_evidence(file_type, resource_name, node, replay=True),
                )
            return "skipped"

        # 已完成的课程不再处理
        if str(source_id).strip() in self.study_record_list:
            self.logging.info(f"{prefix}  跳过已完成的课程: {resource_name}")
            return "skipped"

        if not rule.known:
            self._record_finding(
                "unknown_type",
                name=resource_name,
                kind=file_type,
                detail=rule.label,
                fields=node_fields,
                reason_key="resource:%s" % (file_type or "unknown"),
                evidence=self._study_unit_evidence(file_type, resource_name, node, replay=True),
            )

        try:
            total_num = compute_study_total(
                rule,
                node,
                mp3_duration=getattr(self, "mp3_duration", None) or get_mp3_duration,
                duration_parser=parse_duration,
            )

            if total_num is None:
                self.logging.warning("「%s」未能确认音视频时长，已跳过，请在平台核对", resource_name)
                return "pending"
            course_info_id = node.get("courseInfoId")
            study_time = total_num

            wait_time = round(random.uniform(0.5, 1.5), 2)

            self.logging.info(
                f"{prefix}  学习数: {total_num}，等待 {wait_time} 秒..."
            )

            time.sleep(wait_time)
            if self.cancel_event.is_set():
                self._course_failed = True
                return "cancelled"
            response = self.client.study_record(
                course_id,
                course_info_id,
                parent_id,
                study_time,
                source_id,
                total_num,
                total_num,
                total_num,
            )
            check_study_response(response)
            self.logging.info("学习记录已保存")
            attempted = getattr(self, "_attempted_nodes", None)
            if source_id is not None and attempted is not None:
                lock = getattr(self, "_findings_lock", None)
                entry = (source_id, resource_name, file_type, node_fields, snapshot(node),
                         {"total": total_num, "parent_id": parent_id, "design_id": node.get("designId")})
                if lock is not None:
                    with lock:
                        attempted.append(entry)
                else:
                    attempted.append(entry)
            self._course_processed = True
            return "success"
        except (AuthenticationExpired, RequestRateLimited):
            self.cancel_event.set()
            raise
        except Exception as e:
            self._course_failed = True
            self.logging.error(
                "MOOC · 课程「%s」· 资源「%s」（类型：%s，ID：%s）处理失败：%s · 原始字段：%s",
                self._current_course_name, resource_name, file_type, source_id, e,
                node_fields,
            )
            self._record_finding(
                "resource_error",
                name=resource_name,
                kind=file_type,
                detail=str(e),
                fields=node_fields,
                reason_key="resource:%s" % (file_type or "unknown"),
                evidence=self._study_unit_evidence(file_type, resource_name, node),
            )
            return "error"
