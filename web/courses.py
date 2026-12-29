"""One person's courses as the platforms list them: course cards, papers, learning units and assessment points,
each kept a while in its Platform's cache (CACHE_TTL) and dropped when a job changes it (Courses.forget)."""
import re
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor

import core.log
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.concurrency import INTERACTIVE_WORKERS
from core.task_capabilities import task_availability, task_type_label
from core.task_metrics import completion_with_score, score_text
from core.exam_errors import ExamError
from mooc.paper import paper_display_name, paper_exam_id
from cx.api import CxCaptchaRequired
from cx.exam_api import CxExamAPI
from zhs.answer import catalog
from zhs.api import CaptchaRequired
from zyk.diagnostics import grade_fields
from web.errors import HttpError
from web.icve import SITES, client_of, site_of
from web.platforms import CACHE_TTL, WAITING_TTL, _course_id, course_features, identify_courses, read_only_course

STATUS_LABEL = {"submitted": "已提交", "draft": "未提交", "not_started": "未作答", "unknown": "状态未知", "read_failed": "读取失败"}

# Into the daily log file like the platform modules, so the admin's log export shows papers Studia cannot do yet.
logger = core.log.Logger(__name__).get_log()


def _task_id(pid, item, category):
    if pid in ("zhs", "cx"):
        return str(item["id"])
    return "%s-%s" % (category, re.sub(r"[^\w-]", "_", paper_exam_id(item)))


def _mooc_catalog(client, row, *, review_grades=False):
    """智慧职教 homework, exams and quizzes with their completion state, read in parallel."""
    api = SITES[site_of(row)]["exams"](client_of(client, row))
    zyk = site_of(row) == "zyk"
    review = {}

    def status(exam_id):
        try:
            if exam_id in review:
                return api.completion_status(exam_id, course=row, review=review[exam_id])
            return api.completion_status(exam_id)
        except ExamError:
            return "read_failed"

    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        categories = (1, 2, 3)
        listed = [(row, item, category) for category, items
                  in zip(categories, pool.map(lambda category: api.catalog(row, category), categories)) for item in items]
        if zyk and review_grades:
            review = {paper_exam_id(item): item for _, item, _ in listed
                      if str(item.get("status")) == "2" and score_text(item) == "0"}
        open_ids = list(dict.fromkeys(paper_exam_id(item) for _, item, category in listed
                                      if task_availability(item, category).available and not item.get("_handed_in")))
        statuses = dict(zip(open_ids, pool.map(status, open_ids)))
    # Papers not checked (closed, attempts used up) still count as handed in when they carry a score.
    catalog = []
    for course, item, category in listed:
        history = "submitted" if item.get("_handed_in") else statuses.get(paper_exam_id(item), "unknown")
        state = completion_with_score(item, history)
        entry = dict(item, _completion_status=state)
        if zyk and state == "submitted" and not item.get("_redo") and task_availability(item, category).available:
            entry["_unavailable"] = ("已提交", item.get("_grade_note") or "已提交，未发现新的可作答记录")
        catalog.append((course, entry, category))
    return catalog


def _cx_catalog(client, row):
    """Chapter task-point work cards only, with their platform completion state."""
    api = CxExamAPI(client)
    items = api.catalog(row)

    def status(item):
        try:
            return api.completion_status(item)
        except ExamError:
            return "read_failed"

    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        statuses = dict(zip((str(i["id"]) for i in items), pool.map(status, items)))
    return [(row, dict(item, _completion_status=statuses.get(str(item["id"]), "unknown")), None)
            for item in items]


def _cx_summaries(items, prefix, category):
    # Only chapter tasks belong in platform.entries. All three sources can share a numeric id.
    return [{
        "id": "%s-%s" % (prefix, item["id"]), "name": item["name"], "category": category,
        "status": item["status"], "deadline": item.get("deadline", ""), "score": None,
        "available": False, "done": item["status"] in ("已提交", "已批阅", "待批阅"),
        "reason": "请在学习通处理",
        "preview": category == "独立作业" and item["status"] == "暂存" and item.get("preview") is True,
    } for item in items]


def _task_point_progress(chapters):
    """学习通's own measure: finished task points over all of them (its course list carries no progress)."""
    units = [unit for chapter in chapters for unit in chapter.get("units", [])]
    if not units or any(unit.get("state") == "waiting" for unit in units):
        # A locked chapter stands for an unknown number of task points.
        return None
    return sum(unit.get("state") == "done" for unit in units) * 100 // len(units)


def _course(pid, row, shares=None):
    z = row.get("zhs") or {}
    progress = row.get("studySpeed", z.get("progress"))
    try:
        progress = round(float(progress))
    except (TypeError, ValueError):
        progress = None
    bare = {"bare": True} if row.get("_bare") else {}
    if bare:  # nothing to learn is not 0 % learned
        progress = None
    return {"id": _course_id(pid, row), "platform": pid, "name": row.get("courseName") or "未命名课程",
            # 学习通 has no course type; its course list names the teacher instead.
            # A 职教云 course's offering is mostly named like the course; the class tells more.
            "type": (row.get("className") if row.get("_site") == "zjy" else row.get("courseInfoName")
                     or (row.get("teacher") if pid == "cx" else "")) or "",
            "kind": z.get("kind") or row.get("_site") or pid, "progress": progress,
            "features": course_features(pid, row, shares), "shares": shares, **bare}


class Courses:
    """The platform lists of one Studia's person, read with that Studia's sign-in."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _check_client(platform, client):
        if platform.client is not client:
            raise HttpError(409, "登录已更新，请刷新列表")

    def list(self, pid):
        platform = self.app.platform(pid)
        with self.app.lock:
            client = self.app.client(platform)
            platform.list_sequence += 1
            sequence = platform.list_sequence
        try:
            result = client.my_course_list() if pid in ("zhs", "cx") else client.my_course_list(page_size=9999, strict=True)
        except AuthenticationExpired:
            self._check_client(platform, client)
            raise self.app.expire(platform)
        except CxCaptchaRequired as exc:
            raise HttpError(409, str(exc))
        rows = result if pid == "cx" and isinstance(result, list) else result.get("rows") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise PlatformUnavailable("课程列表读取失败，请稍后重试")
        with self.app.lock:
            self._check_client(platform, client)
            # A late list must not register old classes and change current course links.
            rows = identify_courses(platform, rows) if sequence > platform.list_applied else []
        rules = self._score_shares(platform, client, rows)
        with self.app.lock, platform.cache_lock:
            self._check_client(platform, client)
            if sequence > platform.list_applied:
                # Publish assessment rules with their list. An older request may
                # still be waiting on one of the same courses.
                for cid, entry in rules.items():
                    key = ("shares", cid)
                    if entry is not None:
                        platform.cache[key] = entry
                    elif key in platform.cache and time.time() - platform.cache[key][0] >= CACHE_TTL:
                        platform.cache.pop(key)
                if pid == "cx":
                    for row in rows:
                        known = platform.cache.get(("progress", _course_id(pid, row)))
                        if row.get("studySpeed") is None and known and time.time() - known[0] < CACHE_TTL:
                            row["studySpeed"] = known[1]
                platform.list_applied = sequence
                platform.rows = rows
                platform.unread = (result.get("unread") or []) if isinstance(result, dict) else []
            else:
                rows = platform.rows
            shares = {cid: value for (kind, cid), (_, value) in platform.cache.items() if kind == "shares"}
            unread = platform.unread
        courses = [_course(pid, row, shares.get(_course_id(pid, row))) for row in rows]
        alike = Counter((course["name"], course["type"]) for course in courses)
        for course, row in zip(courses, rows):  # the same course from two teachers
            if alike[course["name"], course["type"]] > 1 and row.get("presidingTeacher"):
                course["type"] = " · ".join(filter(None, (course["type"], row["presidingTeacher"])))
        return {"courses": courses, "unread": unread}

    def _score_shares(self, platform, client, rows):
        """Each shared course's assessment rule (course id -> timestamp, shares), read side by side.
        A failed refresh clears the expired rule when this list is applied."""
        shared = [row for row in rows if (row.get("zhs") or {}).get("kind") == "shared"]

        def read(row):
            z = row["zhs"]
            try:
                with platform.cache_lock:
                    self._check_client(platform, client)
                    cached = platform.cache.get(("shares", _course_id(platform.id, row)))
                    if cached and time.time() - cached[0] < CACHE_TTL:
                        return cached
                value = client.score_shares(z["courseId"], z["recruitId"])
                if value is not None:
                    return time.time(), value
            except AuthenticationExpired:
                raise
            except Exception as exc:
                logger.info("读不到「%s」的考核规则：%s", row.get("courseName"), exc)
                return None

        if not shared:
            return {}
        with ThreadPoolExecutor(min(len(shared), INTERACTIVE_WORKERS)) as pool:
            found = list(pool.map(read, shared))
        return {_course_id(platform.id, row): value for row, value in zip(shared, found)}

    def score(self, pid, course_id, fresh=False):
        """One shared course's earned points per share (the 成绩分析 page), read when its page opens."""
        platform = self.app.platform(pid)
        client = self.app.client(platform)
        row = self.find_row(platform, course_id)
        z = row.get("zhs") or {}
        if pid != "zhs" or z.get("kind") != "shared":
            raise HttpError(400, "这门课没有考核得分可读")
        try:
            earned = self.cached(platform, ("earned", course_id), fresh,
                                 lambda: client.score_earned(z["courseId"], z["recruitId"]), client=client)
            self._check_client(platform, client)
            return {"earned": earned}
        except AuthenticationExpired:
            self._check_client(platform, client)
            raise self.app.expire(platform)

    def find_row(self, platform, course_id):
        if not platform.rows:
            self.list(platform.id)
        for row in platform.rows:
            if _course_id(platform.id, row) == course_id:
                return row
        if platform.unread:
            raise HttpError(503, "%s的课程暂时没读到，请稍后重试" % "、".join(platform.unread))
        raise HttpError(404, "没有找到这门课程，请刷新课程列表")

    def features(self, platform, row):
        """course_features for one course, narrowed by the assessment shares read with its score."""
        shares = platform.cache.get(("shares", _course_id(platform.id, row)), (0, None))[1]
        return course_features(platform.id, row, shares)

    @staticmethod
    def _drop_catalog(platform, course_id, kind=None):
        """Called with cache_lock held. A late card read must write to its old snapshot."""
        # Chaoxing's units and papers share the same cards. Elsewhere refresh them independently.
        shared = platform.id == "cx"
        sources = ("units", "tasks") if shared or kind is None else (kind,)
        for source in sources:
            key = (source, course_id)
            platform.cache.pop(key, None)
            platform.catalog_versions[course_id if shared else key] = object()
        if "tasks" in sources:
            platform.entries.pop(course_id, None)
        if shared:
            platform.cache.pop(("progress", course_id), None)
            cache = getattr(platform.client, "_catalog_cache", None)
            if isinstance(cache, dict):
                current = cache.copy()
                current.pop(course_id, None)
                platform.client._catalog_cache = current

    def cached(self, platform, key, fresh, load, *, client=None):
        with platform.cache_lock:
            if client is not None:
                self._check_client(platform, client)
            hit = platform.cache.get(key)
            if hit and not fresh and time.time() - hit[0] < CACHE_TTL:
                return hit[1]
            kind, cid = key
            if kind in ("units", "tasks") and (fresh or hit):
                self._drop_catalog(platform, cid, kind)
            scope = cid if platform.id == "cx" else key
            version = platform.catalog_versions.get(scope)
            epoch = platform.epoch
            pending = platform.score_reads.get(key) if key[0] == "earned" and not fresh else None
            leader = pending is None
            if leader and key[0] == "earned":
                platform.score_reads[key] = pending = Future()
        if not leader:
            return pending.result()
        try:
            value = load()
        except BaseException as exc:
            if pending:
                with platform.cache_lock:
                    if platform.score_reads.get(key) is pending:
                        del platform.score_reads[key]
                    pending.set_exception(exc)
            raise
        if kind == "class_quizzes" and any(item["status"] == "读取失败" for item in value):
            return value  # Let the next list read retry an unavailable detail.
        with platform.cache_lock:
            current = platform.epoch == epoch and platform.catalog_versions.get(scope) == version
            if current and (pending is None or platform.score_reads.get(key) is pending):
                platform.cache[key] = (time.time(), value)
            if pending:
                if platform.score_reads.get(key) is pending:
                    del platform.score_reads[key]
                pending.set_result(value)
        return value

    def tasks(self, pid, course_id, fresh=False):
        platform = self.app.platform(pid)
        if not platform.spec["answer"]:
            raise HttpError(400, "%s 的答题还在接入中" % platform.spec["name"])
        client = self.app.client(platform)
        row = self.find_row(platform, course_id)
        if read_only_course(pid, row):
            raise HttpError(400, "翻转课请在智慧树学习")
        with platform.cache_lock:
            hit = platform.cache.get(("tasks", course_id))
        if hit and time.time() - hit[0] >= WAITING_TTL and any(t.get("waiting") for t in hit[1][1]):
            fresh = True
        listed, result = self.cached(
            platform, ("tasks", course_id), fresh,
            lambda: self._read_tasks(platform, row, client=client, review_grades=fresh), client=client,
        )
        out = {"tasks": list(result)}
        if pid == "cx":
            self._cx_extras(platform, client, row, course_id, fresh, out)
        with self.app.lock, platform.cache_lock:
            self._check_client(platform, client)
            cached = platform.cache.get(("tasks", course_id))
            if cached and cached[1][0] is listed:
                platform.entries[course_id] = listed
        return out

    def _cx_extras(self, platform, client, row, course_id, fresh, out):
        # Cache each source separately so either one can be retried without losing the other.
        for method, prefix, category in (("homeworks", "homework", "独立作业"),
                                         ("class_quizzes", "class-quiz", "随堂测验")):
            read = getattr(client, method, None)
            if not callable(read):
                continue
            key = (method, course_id)
            if fresh:
                with platform.cache_lock:
                    self._check_client(platform, client)
                    platform.cache.pop(key, None)

            def load():
                self._check_client(platform, client)
                return _cx_summaries(read(row), prefix, category)

            try:
                out["tasks"].extend(self.cached(platform, key, fresh, load, client=client))
            except AuthenticationExpired:
                self._check_client(platform, client)
                raise self.app.expire(platform)
            except CxCaptchaRequired as exc:
                raise HttpError(409, str(exc))
            except PlatformUnavailable as exc:
                out.setdefault("notices", []).append("%s暂时没读到：%s" % (category, exc))

    def homework(self, action, body):
        course, task = body.get("course"), body.get("task")
        version = body.get("version")
        extra = {"preview": set(), "save": {"version", "answers"}, "submit": {"version", "confirmed"}}
        if (set(body) != {"course", "task"} | extra[action] or not isinstance(course, str)
                or not re.fullmatch(r"[0-9]+:[0-9]+", course) or not isinstance(task, str)
                or not re.fullmatch(r"homework-[0-9]+", task)):
            raise HttpError(400, "请选择要处理的独立作业")
        if action != "preview" and (not isinstance(version, str) or not version.strip()):
            raise HttpError(400, "请先预览草稿")
        if action == "submit" and body["confirmed"] is not True:
            raise HttpError(400, "请确认提交已暂存的作业")
        if action == "save" and not isinstance(body["answers"], list):
            raise HttpError(400, "请核对修改后的答案")
        platform = self.app.platform("cx")
        client = self.app.client(platform)
        row = self.find_row(platform, course)
        work_id = task.removeprefix("homework-")
        with platform.cache_lock:
            items = platform.cache.get(("homeworks", course), (0, []))[1]
            if platform.client is not client or not any(it["id"] == task and it.get("preview") for it in items):
                raise HttpError(409, "请刷新作业列表后查看草稿")
        try:
            if action == "preview":
                result = client.homework_preview(row, work_id)
            elif action == "save":
                result = client.homework_save(row, work_id, version, body["answers"])
            else:
                result = client.homework_submit(row, work_id, version, confirmed=True)
        except ValueError as exc:
            raise HttpError(409, str(exc))
        except AuthenticationExpired:
            if platform.client is not client:
                raise HttpError(409, "登录已更新，请刷新作业列表")
            raise self.app.expire(platform)
        with platform.cache_lock:
            if platform.client is not client:
                raise HttpError(409, "登录已更新，请刷新作业列表")
            if action == "submit":
                platform.cache.pop(("homeworks", course), None)
                platform.catalog_versions[course] = object()  # A late list must not restore the draft.
        return result

    def _read_tasks(self, platform, row, *, client=None, review_grades=False):
        pid = platform.id
        if client is None:
            client = self.app.client(platform)
        try:
            entries = (
                catalog(client, row) if pid == "zhs"
                else _cx_catalog(client, row) if pid == "cx"
                else _mooc_catalog(client, row, review_grades=review_grades)
            )
        except AuthenticationExpired:
            self._check_client(platform, client)
            raise self.app.expire(platform)
        except (CaptchaRequired, CxCaptchaRequired) as exc:
            raise HttpError(409, str(exc))
        except ExamError as exc:
            raise HttpError(502, str(exc) or "试卷列表读取失败")
        listed = {}
        result = []
        course_name = row.get("courseName") or "未知课程"
        course_id = _course_id(pid, row)
        pname = platform.spec["name"]
        diagnostic_labels = ("暂不支持", "状态未知", "时间未知", "需要验证", "禁止考试")
        for entry in entries:
            _, item, category = entry
            task_id = _task_id(pid, item, category)
            if task_id in listed:
                if listed[task_id] == entry:
                    continue
                raise HttpError(502, "平台返回了标识冲突的试卷，请刷新列表后再试")
            listed[task_id] = entry
            availability = task_availability(item, category)
            done = item.get("_completion_status") == "submitted"
            if pid == "zhs":
                score = item.get("score")
                if score == "":
                    score = None
            else:
                score = score_text(item)
                score = None if score in ("?", "--") else score
            name = (item.get("name") if pid in ("zhs", "cx") else paper_display_name(item)) or "未命名试卷"
            if done and site_of(row) == "zyk":
                logger.debug("资源库刷新列表「%s」· exam_id=%s · %s · 显示 %s",
                             name, paper_exam_id(item), grade_fields(item), score or "—")
            kind_label = "作业" if pid == "zhs" and category == 1 else "考试" if pid == "zhs" else (
                "章节测验" if pid == "cx" else task_type_label(item, category))
            status_label = ("退回重做" if item.get("_returned") and availability.available else "已提交" if done else availability.label or ("未开考" if item.get("_start") else None)
                            or STATUS_LABEL.get(item.get("_completion_status"), "未作答"))
            unknown_mooc_type = pid == "mooc" and item.get("typeId") not in (None, "", 1, "1", 3, "3", 4, "4")
            if (not availability.available and availability.label in diagnostic_labels) or unknown_mooc_type:
                field_keys = ("id", "examId", "categoryId", "typeId", "questionSettingMethod",
                              "status", "answerCount", "minSubmitDuration", "startTime", "endTime", "tjzt",
                              "score") if pid == "mooc" else (
                              "id", "startTime", "endTime", "score", "answerCount", "frequency", "zhs", "_entry")
                logger.warning(
                    "发现未适配或受限试卷 · %s · 课程「%s」（%s）· 试卷「%s」（%s）· 状态：%s · 原因：%s · 原始字段：%s",
                    pname, course_name, course_id, name, kind_label,
                    availability.label or status_label,
                    availability.reason or "未知类型",
                    core.log.summarize_fields(item, keys=field_keys),
                )
            result.append({
                "id": task_id,
                "name": name,
                "category": kind_label,
                # A handed-in paper reads 已提交 even once closed or out of attempts; the reason says which.
                "status": status_label,
                "score": score,
                "available": availability.available,
                "done": done and not item.get("_redo"),
                # Handed in already: no need to send anyone to the platform for it.
                "reason": "已提交" if done and availability.label == "暂不支持" else availability.reason,
                # Opened on the platform, not here: the page reads the list again when the student comes back.
                "waiting": bool(item.get("_waiting")),
                # Entered with the platform's picture code: the page asks for it before starting the job.
                "captcha": bool(item.get("_captcha")),
                "start": bool(item.get("_start")),  # and entering it starts the exam
                "hint": item.get("_hint", ""),
                "redo": bool(item.get("_redo")),
                "redo_left": item.get("answerCount") if item.get("_redo") else item.get("_left"),
            })
        avail_count = sum(1 for r in result if r["available"])
        done_count = sum(1 for r in result if r["done"])
        logger.info("读取试卷列表 · %s · 课程「%s」（%s）· 共 %d 项（可做 %d / 已完成 %d / 不可做 %d）",
                    pname, course_name, course_id, len(result), avail_count, done_count, len(result) - avail_count)
        return listed, result

    def units(self, pid, course_id, fresh=False):
        """Every learning unit of one course by chapter, for the course grid."""
        platform = self.app.platform(pid)
        if platform.spec["units"] is None:
            raise HttpError(400, "%s 暂不支持查看学习单元" % platform.spec["name"])
        course = getattr(self.app, "sandboxes", {}).get((pid, course_id))
        if course is not None:  # a 回放's stand-in course (web/sandbox.py), read the way the real one is
            return {"chapters": platform.spec["units"](course, course.row)}
        if course_id.startswith("replay-"):
            return {"chapters": []}
        client = self.app.client(platform)
        row = self.find_row(platform, course_id)
        try:
            original = self.cached(platform, ("units", course_id), fresh,
                                   lambda: platform.spec["units"](client, row), client=client)
        except AuthenticationExpired:
            self._check_client(platform, client)
            raise self.app.expire(platform)
        except (CaptchaRequired, CxCaptchaRequired) as exc:
            raise HttpError(409, str(exc))
        self._check_client(platform, client)
        chapters = self.with_marks(pid, course_id, original)
        if pid != "cx":
            return {"chapters": chapters}
        progress = _task_point_progress(chapters)
        with platform.cache_lock:
            cached = platform.cache.get(("units", course_id))
            if cached and cached[1] is original:
                platform.cache[("progress", course_id)] = (cached[0], progress)
                row["studySpeed"] = progress
        return {"chapters": chapters, "progress": progress}

    def with_marks(self, pid, course_id, chapters):
        """The grid as last read, with what this course's tasks have finished since laid over it (Studia._mark_unit).
        That read may predate their work: it is cached, and 学习通 builds it from chapter cards kept since earlier.
        A unit the platform already counts as done stays done. The cached grid itself is left as read."""
        marks = {}
        for job in list(getattr(self.app, "jobs", {}).values()):
            if job.get("platform") == pid and job.get("course") == course_id:
                marks.update(job.get("unit_marks") or {})
        if not marks:
            return chapters
        return [dict(chapter, units=[dict(unit, state=marks[unit.get("id")])
                                     if unit.get("id") in marks and unit.get("state") != "done" else unit
                                     for unit in chapter.get("units", [])])
                for chapter in chapters]

    def forget(self, platform, course_id):
        """The job changed this course's progress and papers; read them afresh next time."""
        with platform.cache_lock:
            self._drop_catalog(platform, course_id)
            platform.cache.pop(("homeworks", course_id), None)
            platform.cache.pop(("class_quizzes", course_id), None)
            for stale in [k for k in platform.cache if k[0] == "earned"]:  # points may have moved
                platform.cache.pop(stale, None)
            platform.score_reads.clear()
