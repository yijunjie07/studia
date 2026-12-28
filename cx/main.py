"""M0 read-only projection plus the M1 task-point study runner."""
import threading

from core.log import Logger

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.exam_errors import PlatformRefusal
from core.observability.findings import make_finding
from core.observability.redact import fixture
from core.reporting import Reporter
from cx.api import CxCaptchaRequired
from cx.catalog import load_catalog, newly_opened, shared_cache
from cx.decode import course_id
from cx.rules import (
    card_dtype,
    card_kind,
    card_state,
    handle_book,
    handle_document,
    handle_read,
    handle_video,
)


KIND_WORDS = {"video": "视频", "audio": "音频", "document": "文档", "read": "阅读", "book": "图书"}


class CxHandler:
    def __init__(self, client, course_rows=None, on_progress=None, cancel_event=None,
                 max_workers=1, catalog_cache=None, **_ignored):
        self.client = client
        self.findings = []  # Kept on the handler so web.server._run_handler can collect them during study.
        # Its own lines reach the job's log on the page (web.server forwards loggers named cx.*).
        self.logging = Logger(__name__).get_log()
        self._findings_lock = threading.Lock()
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        # Task points are learned one after another; video reports must not overlap.
        self.max_workers = 1
        self.progress = _Reporter(on_progress)
        self.course_rows = course_rows
        # Chapter/card reads are shared with the answer task when the web server passes its cache in.
        self.catalog_cache = shared_cache(client, catalog_cache)
        self.study_record_list = ()  # done ids observed while reading the catalog
        self.cards_read = 0
        self.locked_count = 0
        self._course_failed = False
        self._course_processed = False
        self._current_course_name = ""
        if course_rows is not None:
            self.start_courses()

    def _record_finding(self, code, **kwargs):
        item = make_finding(code, **kwargs)
        with self._findings_lock:
            self.findings.append(item)

    def _finding(self, name, card, state="unknown"):
        code = "unknown_type" if state == "unknown" else "skipped_unit"
        kind = str(card.get("type") or card_kind(card))
        self.findings.append(make_finding(
            code, name=name, kind=kind,
            detail=("只读目录中的任务类型或字段尚不支持" if state == "unknown"
                    else "讨论任务点要自己去回帖" if kind == "discussion" else "这类任务点暂不支持自动完成"),
            evidence={"stage": "read_units", "title": name,
                      "unit": {"parser": "cx.unit", "data": card}, "snapshot": fixture(card)},
        ))

    def _discover(self, course):
        """Catalog once; the UI and the study runner read the same chapters, cards and findings."""
        self._current_course_name = course.get("courseName") or "未知课程"
        chapter_data = load_catalog(self.client, course, self.catalog_cache)
        # Cards read at all, task points or not: a course of pictures and chapter tests only is not an empty read.
        self.cards_read = sum(len(cards) for group in chapter_data for _, _, cards in group["chapters"])
        self.locked_count = sum(bool(ch.get("locked")) for group in chapter_data for ch, _, _ in group["chapters"])
        return self._project(course, chapter_data, set())

    def _project(self, course, chapter_data, seen):
        groups, work = [], []
        for chapter_group in chapter_data:
            units = []
            for chapter, defaults, cards in chapter_group["chapters"]:
                if chapter.get("locked"):
                    # Explicitly locked chapters show as waiting placeholders, never done or study work.
                    units.append({
                        "id": "locked:%s" % chapter["id"],
                        "name": chapter.get("name") or "章节",
                        "kind": "章节", "state": "waiting",
                        "note": chapter.get("lock_reason") or "章节未解锁",
                    })
                    continue
                knowledge = defaults.get("knowledgeid") or chapter["id"]
                for card in cards:
                    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
                    if not card.get("jobid") and prop.get("_jobid"):
                        card = dict(card, jobid=str(prop["_jobid"]))
                    name = str(card.get("name") or prop.get("name") or "未命名任务")
                    kind = card_kind(card)
                    state = card_state(card)
                    if state == "excluded":
                        continue
                    if not card.get("jobid"):
                        self._finding(name, card)
                        continue
                    if kind == "work":
                        # Chapter work is answered by the AI answering task (CxExamAPI), not studied here:
                        # neither a skipped-unit finding nor a study pass/fail row (§ answer/study split).
                        continue
                    unit_id = str(card["jobid"])
                    if unit_id in seen:
                        continue
                    if state == "unknown":
                        self._finding(name, card)
                    elif state == "skipped":
                        self._finding(name, card, "skipped")
                    if not chapter.get("available", True):
                        state = "skipped"
                    seen.add(unit_id)
                    units.append({
                        "id": unit_id, "name": name, "kind": kind,
                        "state": "skipped" if state == "unknown" else state,
                    })
                    if state == "done":
                        self.study_record_list += (unit_id,)
                    if state in ("queued", "skipped", "unknown", "done"):
                        work.append({
                            "id": unit_id, "name": name, "state": state,
                            "kind": kind,
                            "card": card, "defaults": defaults, "chapter_id": knowledge,
                            "course": course, "dtype": card_dtype(card),
                        })
            groups.append({"name": chapter_group.get("name") or "章节", "units": units})
        return groups, work

    def course_units(self, course):
        groups, _ = self._discover(course)
        return groups

    def resources(self, course):
        """Study runner: one full node per task point, carrying the card the write needs."""
        groups, work = self._discover(course)
        if not work and not any(group["units"] for group in groups) and not self.cards_read:
            self._record_finding(
                "empty_units", name=course.get("courseName") or "未知课程", kind="cx",
                detail="未读取到课程章节或任务点",
                evidence={"stage": "study_unit", "type_name": "cx", "title": course.get("courseName") or "未知课程"},
            )
        for node in work:
            yield (node,)

    def start_courses(self) -> None:
        """One course per run; web.server passes the row, so the constructor does the studying."""
        for course in self.course_rows or ():
            if self.cancel_event.is_set():
                break
            name = course.get("courseName") or "未知课程"
            self.progress.begin(name, None, "门课程")
            self.progress.detail(name)
            self._run_course(course)

    def _run_course(self, course):
        from core.study import run_resources  # imported here: core must not import platform modules upward
        name = course.get("courseName") or "未知课程"
        self.study_record_list = ()
        self._course_failed = False
        self._course_processed = False
        self.progress.offset = 0
        batch = list(self.resources(course))
        seen = {node["id"] for node, in batch}
        while batch and not self.cancel_event.is_set():
            self._course_processed = False
            run_resources(self, batch, name)
            if self.cancel_event.is_set():
                # Stop, pause and step-aside are owned by the web runner.
                self._course_failed = False
                return
            if self._course_failed or not self._course_processed or not self.locked_count:
                break
            opened = newly_opened(self.client, course, self.catalog_cache, self.cancel_event)
            if not opened:
                break
            self.locked_count -= len(opened)
            self.progress.offset += len(batch)
            _, work = self._project(course, [{"chapters": opened}], seen)
            batch = [(node,) for node in work]
        if self._course_failed:
            raise RuntimeError("部分任务点未完成或完成状态未确认，请查看任务记录并到学习通核对")

    def handle_resource(self, node) -> str:
        """One task point; returns success / skipped / error / cancelled for run_resources."""
        if self.cancel_event.is_set():
            return "cancelled"
        state = node.get("state")
        if state in ("skipped", "unknown", "done"):
            return "skipped"
        card, course = node["card"], node["course"]
        job = dict(node["defaults"])
        job.update(card)
        job.update(knowledgeid=node["chapter_id"], duration=card.get("duration"))
        kind = node["kind"]
        self.logging.info("开始：%s（%s）", node["name"], KIND_WORDS.get(kind, kind))
        try:
            if kind == "video":
                outcome = handle_video(self.client, course, job, self.cancel_event, log=self.logging)
                if outcome == "cancelled":
                    return "cancelled"
                if not outcome:
                    self.logging.warning("%s：播完后学习通没有确认完成", node["name"])
                    self._unverified(node, kind, card, "视频完成后平台没有确认这个任务点")
                else:
                    self.logging.info("完成：%s", node["name"])
                if outcome:
                    card["isPassed"] = True  # confirmed by unit_passed; keep the shared catalog view current
                return "success" if outcome else "error"
            jtoken = job.get("jtoken") or ""
            if not jtoken:
                self._record_finding(
                    "unverified_unit", name=node["name"], kind=kind,
                    detail="任务卡片缺少 jtoken，无法调用完成接口",
                    evidence={"stage": "study_unit", "type_name": kind, "title": node["name"],
                              "unit": {"parser": "cx.unit", "data": card}, "snapshot": fixture(card)},
                )
                return "error"
            if kind == "document":
                outcome = handle_document(self.client, course, job, node["chapter_id"], jtoken)
            elif kind == "read":
                outcome = handle_read(self.client, course, job, node["chapter_id"], jtoken)
            elif kind == "book":
                outcome = handle_book(self.client, course, job, node["chapter_id"], jtoken)
            else:
                return "skipped"
            if not outcome:
                self.logging.warning("%s：写入后学习通没有确认完成", node["name"])
                self._unverified(node, kind, card, "写入后平台没有确认这个任务点完成，请到学习通核对")
            else:
                self.logging.info("完成：%s", node["name"])
            if outcome:
                card["isPassed"] = True  # confirmed by unit_passed; keep the shared catalog view current
            return "success" if outcome else "error"
        except (PlatformRefusal, AuthenticationExpired, RequestRateLimited, CxCaptchaRequired):
            # A refusal, a login loss, throttling or a verification demand stops the whole task.
            raise
        except Exception as exc:
            self.logging.warning("%s：写入结果说不清：%s: %s", node["name"], type(exc).__name__, exc)
            self._record_finding(
                "unverified_unit", name=node["name"], kind=kind,
                detail="写入结果说不清（%s），请到学习通核对" % type(exc).__name__,
                evidence={"stage": "study_unit", "type_name": kind, "title": node["name"],
                          "unit": {"parser": "cx.unit", "data": card}, "snapshot": fixture(card)},
            )
            return "error"

    def _unverified(self, node, kind, card, detail):
        self._record_finding(
            "unverified_unit", name=node["name"], kind=kind, detail=detail,
            evidence={"stage": "study_unit", "type_name": kind, "title": node["name"],
                      "unit": {"parser": "cx.unit", "data": card}, "snapshot": fixture(card)},
        )


class _Reporter(Reporter):
    """Count completed resources across successive chapters as they open."""
    offset = 0

    def resources(self, name, completed, total=None):
        super().resources(name, self.offset + completed, None if total is None else self.offset + total)


def course_rows(client):
    return [{
        "id": course_id(row), "courseName": row["courseName"], "teacher": row.get("teacher", ""),
        "studySpeed": row.get("studySpeed"), "courseId": row["courseId"],
        "clazzId": row["clazzId"], "cpi": row.get("cpi", ""),
    } for row in client.my_course_list()]
