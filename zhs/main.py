"""智慧树自动学习流程。"""
import base64
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from core.auth import AuthenticationExpired, PlatformUnavailable
from core.concurrency import INTERACTIVE_WORKERS
from core.issue_check import make_finding
from core.log import Logger, summarize_fields
from core.observability.redact import snapshot
from core.reporting import Reporter
from zhs.api import (
    CaptchaRequired,
    StudyTimeLimit,
    ZHSApiError,
    ZHSError,
    WatchPoints,
    encode_ev,
)
from zhs.rules import ai_resource_pair, resolve_zhs_ai_rule, resolve_zhs_course_rule


def _to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _nonneg_int(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _video_key(video):
    return "%s-%s" % (video["lessonId"], video["id"])


def _ai_status(item):
    value = item.get("studyStatus")
    if type(value) in (int, str) and value in (0, 1, "0", "1"):
        return int(value)
    return None


def _resource_key(point, item):
    detail = item.get("resourcesDetail") or {}
    uid = detail.get("resourcesUid") or detail.get("resourcesFileId") or item.get("resourcesUid")
    if type(uid) not in (int, str) or not str(uid).strip():
        return ""
    return "%s:%s" % (str(point["knowledgeId"]).strip(), str(uid).strip())


def _ai_identity(item):
    detail = item.get("resourcesDetail") or {}
    # Non-file resources can use null, an empty string or zero for the file ID.
    return ai_resource_pair(detail, item), str(detail.get("resourcesFileId") or 0).strip()


def _ai_resources(client, course_id, class_id, point):
    items = client.ai_resources(course_id, class_id, point["knowledgeId"])
    if not isinstance(items, list):
        raise ZHSError("智慧树智慧课资源目录返回格式异常")
    resources, seen = [], {}
    for item in items:
        detail = item.get("resourcesDetail") if isinstance(item, dict) else None
        if not isinstance(item, dict) or (detail is not None and not isinstance(detail, dict)):
            raise ZHSError("智慧树智慧课资源目录返回格式异常")
        key = _resource_key(point, item)
        if key:
            identity = (_ai_status(item), _ai_identity(item))
            if key in seen:
                if seen[key] != identity:
                    raise ZHSError("智慧树智慧课资源信息冲突")
                continue
            seen[key] = identity
        # Keep unidentified resources for the existing per-item error diagnostics.
        resources.append(item)
    return resources


def _catalog_rows(parent, field):
    if not isinstance(parent, dict):
        raise ZHSError("智慧树课程目录返回格式异常")
    rows = parent.get(field)
    if rows is None:
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ZHSError("智慧树课程目录返回格式异常")
    return rows


def ai_groups(client, row):
    """Knowledge points of an AI course, each with its learning resources."""
    course_id, class_id = row["zhs"]["courseId"], row["zhs"]["classId"]
    basic = client.ai_course_basic(course_id, class_id)
    points = {}
    for theme in _catalog_rows(basic, "cakeThemeList"):
        for point in _catalog_rows(theme, "knowledgeList"):
            kid = point.get("knowledgeId")
            if type(kid) not in (int, str) or not str(kid).strip():
                raise ZHSError("智慧树智慧课知识点缺少标识")
            points.setdefault(str(kid).strip(), point)
    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        resources = pool.map(lambda point: _ai_resources(client, course_id, class_id, point), points.values())
        return list(zip(points.values(), resources))


def shared_context(client, row, log):
    """Log into a shared course and read its videos with their watch states."""
    course = row.get("courseName") or "未知课程"
    z = row["zhs"]
    if z.get("kind") != "shared":
        raise ZHSError("仅共享课可按共享课流程处理")
    secret = z["secret"]
    client.shared_gologin(secret)
    info = client.shared_course(secret) or {}
    recruit_id = info["recruitId"]
    report_course_id = (info.get("courseInfo") or {}).get("courseId")
    data = client.shared_videos(secret) or {}
    cc_course_id = data["courseId"]
    videos = ZHSHandler._shared_videos(data)
    if not videos:
        log.warning("%s：没有可学习的视频", course)
        return None

    lesson_ids = [video["lessonId"] for video in videos]
    video_ids = [video["id"] for video in videos if video["id"]]
    states = client.shared_study_info(lesson_ids, video_ids, recruit_id) or {}
    client.shared_last_video(recruit_id)

    for video in videos:
        watch, played = ZHSHandler._shared_state(states, video, initial=True)
        video["watchState"] = watch
        video["studyTotalTime"] = played
    ctx = {
        "course": course,
        "recruit_id": recruit_id,
        "cc_course_id": cc_course_id,
        "report_course_id": report_course_id,
    }
    return ctx, videos, lesson_ids, video_ids


def _hike_number(value):
    """Hike ids and seconds may be numeric strings. Never truncate fractions or count True as 1."""
    if isinstance(value, str) and value.strip().isdecimal():
        return _to_int(value)
    return _nonneg_int(value)


def _hike_resource_kind(node):
    if _hike_number(node.get("dataType")) == 3:
        return "video"
    # A typed leaf may be a quiz or discussion. Only a named file identifies a document here.
    filename = node.get("fileName")
    if _hike_number(node.get("fileId")) and (node.get("dataType") is None or
                                            isinstance(filename, str) and filename.strip()):
        return "doc"
    return "其他"


_HIKE_MAX_DEPTH = 100


def _hike_units(node, seen, active=frozenset()):
    if not isinstance(node, dict):
        raise ZHSError("智慧树翻转课章节返回格式异常")
    children = node.get("childList")
    if children is not None and not isinstance(children, list):
        raise ZHSError("智慧树翻转课章节返回格式异常")
    if children:
        if len(active) >= _HIKE_MAX_DEPTH:
            raise ZHSError("智慧树翻转课章节目录层级过深")
        if id(node) in active:
            raise ZHSError("智慧树翻转课章节目录存在循环引用")
        path = active | {id(node)}
        for child in children:
            yield from _hike_units(child, seen, path)
        return

    kind = _hike_resource_kind(node)
    # Empty childList is a leaf only when video/file metadata proves it is a resource.
    if children is not None and kind == "其他":
        return
    node_id = _hike_number(node.get("id"))
    if node_id <= 0:
        raise ZHSError("智慧树翻转课资源缺少标识")
    total = _hike_number(node.get("totalTime")) if kind != "其他" else 0
    studied = _hike_number(node.get("studyTime"))
    done = total > 0 and studied >= total
    unit = {
        "id": str(node_id), "name": node.get("name") or node.get("fileName") or "资源",
        "kind": kind, "state": "done" if done else "skipped",
    }
    if not done:
        if total <= 0:
            unit["note"] = "请在智慧树学习"
        elif total % 60 == 0 and studied % 60 == 0:
            unit["note"] = "已学 %d/%d 分钟" % (studied // 60, total // 60)
        else:
            unit["note"] = "已学 %d/%d 秒" % (studied, total)
    # Dedupe repeated leaves by normalized node id only; never merge by fileId.
    identity = (unit["name"], kind, total, studied, _hike_number(node.get("dataType")),
                _hike_number(node.get("fileId")), node.get("fileName"))
    if node_id in seen:
        if seen[node_id] != identity:
            raise ZHSError("智慧树翻转课资源信息冲突")
        return
    seen[node_id] = identity
    yield unit


def hike_chapters(client, row):
    """Keep the top-level headings and flatten each nested resource list into the grid."""
    nodes = client.hike_resources(row["zhs"]["courseId"])
    if not isinstance(nodes, list):
        raise ZHSError("智慧树翻转课资源目录返回格式异常")
    chapters = []
    seen = {}
    for node in nodes:
        units = list(_hike_units(node, seen))
        if units:
            chapters.append({"name": node.get("name") or node.get("fileName") or "未命名章节", "units": units})
    return chapters


def course_units(client, row):
    """Chapters with their videos/resources and how far each one is, without studying."""
    kind = (row.get("zhs") or {}).get("kind")
    if kind == "hike":
        return hike_chapters(client, row)
    if resolve_zhs_course_rule(kind) is None:
        return []
    if kind == "ai":
        chapters = []
        for point, items in ai_groups(client, row):
            units = []
            for item in items:
                detail = item.get("resourcesDetail") or {}
                rule = resolve_zhs_ai_rule(detail, item)
                key = _resource_key(point, item)
                if not key:
                    raise ZHSError("智慧树智慧课资源缺少标识")
                units.append({
                    "id": key,
                    "name": detail.get("resourcesName") or item.get("resourcesName") or "资源",
                    "kind": rule.unit_kind,
                    "state": "done" if _ai_status(item) == 1 else
                             "skipped" if rule.action == "unsupported" else "queued",
                })
            chapters.append({"name": point.get("knowledgeName") or point.get("name") or "知识点", "units": units})
        return chapters
    prepared = shared_context(client, row, Logger(__name__).get_log())
    chapters = {}
    for video in prepared[1] if prepared else ():
        cid = video.get("chapterId")
        chapter_key = ("id", str(cid)) if cid is not None and cid != "" else ("name", video["chapter"])
        unit_id = _video_key(video)
        chapter = chapters.setdefault(chapter_key, {"name": video["chapter"], "units": []})
        chapter["units"].append({
            "id": unit_id, "name": video["name"], "kind": "video", "minutes": round(_nonneg_int(video["videoSec"]) / 60),
            "state": "done" if video["watchState"] == 1 else "queued",
        })
    return list(chapters.values())


class ZHSHandler:
    def __init__(self, *, client, course_rows, on_progress=None, max_workers=1,
                 cancel_event=None, sleep=time.sleep, rng=None, review_minutes=0, captcha_ai=None):
        self.client = client
        self.captcha_ai = captcha_ai
        self.review_seconds = int(review_minutes) * 60
        self.course_rows = course_rows or []
        self.progress = Reporter(on_progress)
        # 仅为与其他平台签名一致：智慧树同一账号同时看多个视频会被判定为多窗口，
        # 因此这里始终逐门课、逐个资源串行执行，max_workers 不参与调度。
        self.max_workers = max_workers
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.log = Logger(__name__).get_log()
        # A captcha or study-time limit that stopped the run; only a person can clear it.
        self.blocked = None
        self.findings = []
        self.start_courses()

    def _record_finding(self, code, **kwargs):
        self.findings.append(make_finding(code, **kwargs))

    def start_courses(self):
        course_rows = self.course_rows
        if not course_rows:
            self.log.warning("当前没有课程数据")
            return
        self.progress.begin("智慧树学习", len(course_rows), "门课程")
        for row in course_rows:
            if self.cancel_event.is_set():
                break
            name = row.get("courseName") or "未知课程"
            self.progress.detail(name)
            try:
                kind = (row.get("zhs") or {}).get("kind")
                course_rule = resolve_zhs_course_rule(kind)
                if course_rule is None:
                    if not self.review_seconds:
                        kind_label = str(kind or "unknown")
                        self._record_finding(
                            "unsupported_course",
                            name=name,
                            kind=kind_label,
                            detail="当前仅适配智慧树共享课与智慧课程",
                            fields=summarize_fields(row.get("zhs") or {}, keys=("kind", "courseId", "recruitId", "classId")),
                            reason_key="course:%s" % kind_label,
                            evidence={
                                "stage": "study_unit",
                                "type_name": kind_label,
                                "title": name,
                                "snapshot": snapshot(row),
                                "unit": {"parser": "zhs.course", "data": {"kind": kind_label}},
                            },
                        )
                    status = "skipped"
                else:
                    method_name = course_rule.review_method if self.review_seconds else course_rule.study_method
                    status = getattr(self, method_name)(row) if method_name else "skipped"
            except (CaptchaRequired, StudyTimeLimit) as error:
                self.log.warning("%s：%s；后续课程未执行", name, error)
                self.progress.result(name, "waiting")
                self.blocked = error
                break
            except (AuthenticationExpired, KeyboardInterrupt):
                raise
            except Exception as error:
                self.log.error("%s：学习失败：%s", name, error)
                self.progress.result(name, "error")
                continue
            self.progress.result(name, status)

    # ---------------------------------------------------------------- 共享课

    def study_shared(self, row):
        prepared = shared_context(self.client, row, self.log)
        if prepared is None:
            if _to_int(row.get("studySpeed")) < 100:
                course_name = row.get("courseName") or "未知课程"
                self._record_finding(
                    "empty_units",
                    name=course_name,
                    kind="shared",
                    detail="共享课未读取到可学习的视频列表",
                    reason_key="empty_units:shared",
                    evidence={
                        "stage": "study_unit",
                        "type_name": "shared",
                        "title": course_name,
                        "snapshot": snapshot(row),
                    },
                )
            return "skipped"
        ctx, videos, lesson_ids, video_ids = prepared
        course, recruit_id = ctx["course"], ctx["recruit_id"]
        done = sum(1 for video in videos if video["watchState"] == 1)
        self.log.info("%s：共 %d 个视频（已完成 %d）", course, len(videos), done)
        total = len(videos)
        success = skipped = failed = 0
        attempted = set()
        self.progress.resources(f"{course} · 读取资源 · 成功 0 · 跳过 0 · 失败 0", 0, total)
        for video in videos:
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            name = video["name"]
            key = _video_key(video)
            if video["watchState"] == 1:
                skipped += 1
            else:
                self.progress.unit(key, name, "running")
                try:
                    self.play_shared(ctx, video)
                    success += 1
                    attempted.add(key)
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except Exception as error:
                    failed += 1
                    self.progress.unit(key, name, "failed")
                    self.log.error(
                        "智慧树 · %s · %s（lessonId=%s, videoId=%s）：学习失败：%s",
                        course, name, video.get("lessonId"), video.get("id"), error,
                    )
                    self._record_finding(
                        "resource_error",
                        name=name,
                        kind="video",
                        detail=str(error),
                        fields=summarize_fields(video, keys=("lessonId", "id", "videoId", "chapterId", "videoSec")),
                        reason_key="resource:video",
                        evidence={
                            "stage": "study_unit",
                            "type_name": "video",
                            "title": name,
                            "snapshot": snapshot(video),
                        },
                    )
            completed = success + skipped + failed
            self.progress.resources(
                f"{course} · {name} · 成功 {success} · 跳过 {skipped} · 失败 {failed}",
                completed, total,
            )

        states = self.client.shared_study_info(lesson_ids, video_ids, recruit_id) or {}
        ready = 0
        for video in videos:
            watch, _ = self._shared_state(states, video)
            key = _video_key(video)
            if key in attempted:
                self.progress.unit(key, video["name"], "done" if watch == 1 else "failed")
            if watch == 1:
                ready += 1
            elif watch == 0 and key in attempted:
                self._record_finding(
                    "unverified_unit",
                    name=video["name"],
                    kind="video",
                    detail="视频播放完成后回查 watchState 仍未标记完成",
                    fields=summarize_fields(video, keys=("lessonId", "id", "videoId", "chapterId", "videoSec")),
                    reason_key="resource:video",
                    evidence={
                        "stage": "study_unit",
                        "type_name": "video",
                        "title": video["name"],
                        "snapshot": snapshot(video),
                    },
                )
        self.log.info("%s：服务端确认 %d/%d 个视频已完成", course, ready, total)
        return "success" if ready == total and not failed else "error"

    def review_shared(self, row):
        """Rewatch finished videos in real time until the daily review budget is spent."""
        prepared = shared_context(self.client, row, self.log)
        if prepared is None:
            return "skipped"
        ctx, videos, _, _ = prepared
        course = ctx["course"]
        watched = [video for video in videos if video["watchState"] == 1]
        if not watched:
            self.log.warning("%s：还没有看完的视频，请先自动学习", course)
            return "skipped"
        # Rotate by date so each day starts on a different lesson.
        start = date.today().toordinal() % len(watched)
        order = watched[start:] + watched[:start]
        budget = self.review_seconds
        reviewed = 0
        self.log.info("%s：每日复习 %d 分钟", course, budget // 60)
        index = 0
        pass_start = 0
        while reviewed < budget:
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            if index and index % len(order) == 0:
                if reviewed == pass_start:
                    break
                pass_start = reviewed
            video = order[index % len(order)]
            index += 1
            try:
                reviewed += self.play_shared(ctx, video, review=budget - reviewed)
            except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                raise
            except Exception as error:
                self.log.error("%s · %s：复习失败：%s", course, video["name"], error)
            self.progress.resources(
                f"{course} · 每日复习 · {reviewed // 60}/{budget // 60} 分钟",
                min(reviewed, budget), budget)
        self.log.info("%s：今日复习 %d 分钟", course, reviewed // 60)
        return "success" if reviewed >= budget else "error"

    @staticmethod
    def _shared_videos(data):
        videos, seen = [], {}
        for chapter in _catalog_rows(data, "videoChapterDtos"):
            for lesson in _catalog_rows(chapter, "videoLessons"):
                smalls = _catalog_rows(lesson, "videoSmallLessons")
                if not smalls and not lesson.get("videoId"):
                    continue
                for entry in smalls or [lesson]:
                    small_id = 0
                    if smalls:
                        raw_id = entry.get("id")
                        if type(raw_id) not in (str, int) or not str(raw_id).isdecimal() or int(raw_id) < 1:
                            raise ZHSError("智慧树共享课小节编号异常")
                        small_id = int(raw_id)
                    lesson_id = entry.get("lessonId") if smalls else None
                    lesson_id = lesson_id or lesson.get("id")
                    video_id = entry.get("videoId")
                    if not lesson_id or not video_id:
                        raise ZHSError("智慧树共享课视频缺少标识")
                    # The two server watch tables use different identities.
                    key = ("lv", small_id) if smalls else ("lesson", str(lesson_id))
                    identity = (str(lesson_id), str(video_id), str(chapter.get("id")))
                    if key in seen:
                        if seen[key] != identity:
                            raise ZHSError("智慧树共享课视频标识冲突")
                        continue
                    seen[key] = identity
                    videos.append({
                        "videoId": video_id,
                        "id": small_id,
                        "name": entry.get("name") or lesson.get("name") or "未命名视频",
                        "lessonId": lesson_id,
                        "chapterId": chapter.get("id"),
                        "chapter": chapter.get("name") or "未命名章节",
                        "videoSec": entry.get("videoSec"),
                    })
        return videos

    @staticmethod
    def _shared_state(states, video, *, initial=False):
        small_id = _to_int(video.get("id"))
        source = "lv" if small_id > 0 else "lesson"
        key = str(small_id if small_id > 0 else video.get("lessonId"))
        table = states.get(source, {}) if isinstance(states, dict) else None
        item = table.get(key, {}) if isinstance(table, dict) else None
        if not isinstance(item, dict):
            if initial:
                raise ZHSError("智慧树共享课进度格式异常")
            return None, 0
        watch = item.get("watchState")
        if type(watch) is not int or watch not in (0, 1):
            # A new video may lack a record altogether. An explicit invalid state is ambiguous.
            if initial and "watchState" in item:
                raise ZHSError("智慧树共享课视频完成状态异常")
            watch = None
        return watch, _nonneg_int(item.get("studyTotalTime"))

    def play_shared(self, ctx, video, review=0):
        """Play one video; with review > 0, rewatch it from 0:00 at 1x for at most that
        many seconds and return the seconds added to its study time."""
        course = ctx["course"]
        recruit_id = ctx["recruit_id"]
        cc_course_id = ctx["cc_course_id"]
        lesson_id = video["lessonId"]
        video_id = video["id"]
        play_id = video["videoId"]
        video_sec = _to_int(video.get("videoSec"))
        end = max(video_sec, 1)
        initial = _nonneg_int(video.get("studyTotalTime"))
        state = {"played": initial, "head": 0 if review else initial, "last_submit": initial}

        def captcha_context():
            return encode_ev([
                recruit_id, video["chapterId"], ctx["report_course_id"], lesson_id,
                str(timedelta(seconds=min(video_sec, int(state["head"])))),
                int(state["played"]), play_id, video_id,
                int(state["played"] - state["last_submit"]),
            ])

        def prelearning():
            payload = {
                "ccCourseId": cc_course_id,
                "chapterId": video["chapterId"],
                "isApply": 1,
                "lessonId": lesson_id,
                "lessonVideoId": video_id,
                "recruitId": recruit_id,
                "videoId": play_id,
            }
            data = self.client.shared_prelearning(payload) or {}
            if data.get("isFace"):
                raise CaptchaRequired("智慧树要求人脸验证，请在平台完成后重试")
            if data.get("isSlide"):
                if not self.client.pass_captcha(captcha_context(), vision=self.captcha_ai):
                    raise CaptchaRequired("智慧树要求图片验证，请在平台完成后重试")
                data = self.client.shared_prelearning(payload) or {}
                if data.get("isSlide") or data.get("isFace"):
                    raise CaptchaRequired("智慧树仍要求验证，请在平台完成后重试")
            dto = data.get("studiedLessonDto") or {}
            token = base64.b64encode(str(dto.get("id", 0)).encode("ascii")).decode("ascii")
            return token, _nonneg_int(dto.get("studyTotalTime"))

        token, server_time = prelearning()
        state = {
            "played": max(_nonneg_int(video.get("studyTotalTime")), server_time),
            "token": token,
            "last_submit": 0,
        }
        state["last_submit"] = state["played"]
        start = state["played"]
        # The playhead equals the study time on a first watch; a review restarts it.
        state["head"] = 0 if review else state["played"]
        wp = WatchPoints(int(state["head"]))

        data = self.client.shared_question_points({
            "lessonId": lesson_id,
            "lessonVideoId": video_id,
            "recruitId": recruit_id,
            "courseId": cc_course_id,
        }) or {}
        points = [] if review else [
            point for point in (data.get("questionPoint") or [])
            if _to_int(point.get("timeSec")) > state["played"]
        ]
        points.sort(key=lambda point: _to_int(point.get("timeSec")))
        if points:
            end = max(end, _to_int(points[-1].get("timeSec")))

        def build_payload(played, last_submit, token_value):
            wp.add(state["head"])
            ev = encode_ev([
                recruit_id, lesson_id, video_id, play_id, video["chapterId"],
                "0", int(played - last_submit), int(played),
                str(timedelta(seconds=min(video_sec, int(state["head"])))),
                (self.client.uuid or "") + "zhs",
            ])
            return {"ewssw": wp.text(), "sdsew": ev, "zwsds": token_value}

        def send(payload):
            self.client.shared_save_progress(dict(payload, courseId=ctx["report_course_id"]),
                                             captcha_ev=captcha_context(), captcha_vision=self.captcha_ai)

        def report():
            payload = build_payload(state["played"], state["last_submit"], state["token"])
            # The cache save is optional; it used to go out without courseId and failed every time
            # (-1). After one failure it stays off for this course run instead of failing on every report.
            if not ctx.get("cache_off") and self.client.shared_save_cache(
                    dict(payload, courseId=ctx["report_course_id"]), captcha_ev=captcha_context(),
                    captcha_vision=self.captcha_ai) is None:
                ctx["cache_off"] = True
                self.log.info("%s：缓存进度接口不可用，本次不再调用（正式进度照常保存）", course)
            sent_payload = payload
            try:
                send(payload)
            except (CaptchaRequired, AuthenticationExpired):
                raise
            except PlatformUnavailable as error:
                # A network hiccup is retried on the next tick with the unsent delta.
                self.log.warning("%s · %s：进度上报失败：%s", course, video["name"], error)
                return False
            except ZHSApiError as error:
                if error.code == -9:
                    raise StudyTimeLimit("学习时长已达平台上限") from error
                if error.code == -10:
                    self.sleep(3)
                    token, _ = prelearning()
                    state["token"] = token
                    sent_payload = dict(payload, zwsds=token)
                elif error.code == -8:
                    token, server_time = prelearning()
                    state["token"] = token
                    if server_time > state["played"]:
                        state["played"] = server_time
                        if not review:
                            state["head"] = server_time
                        sent_payload = build_payload(
                            state["played"], state["last_submit"], token
                        )
                    else:
                        sent_payload = dict(payload, zwsds=token)
                else:
                    self.log.warning("%s · %s：进度上报失败：%s", course, video["name"], error)
                    return False
                try:
                    send(sent_payload)
                except (CaptchaRequired, AuthenticationExpired):
                    raise
                except PlatformUnavailable as retry:
                    self.log.warning("%s · %s：进度上报失败：%s", course, video["name"], retry)
                    return False
                except ZHSApiError as retry:
                    if retry.code == -9:
                        raise StudyTimeLimit("学习时长已达平台上限") from retry
                    self.log.warning("%s · %s：进度上报失败：%s", course, video["name"], retry)
                    return False
            state["last_submit"] = state["played"]
            wp.reset(int(state["head"]))
            return True

        # 预检：delta=0 的上报会提前暴露验证码和时长上限。
        report()
        if not review and state["played"] >= end:
            return 0

        threading.Thread(
            target=self.client.open_video, kwargs={"video_id": play_id}, daemon=True
        ).start()
        self.client.shared_courseware(play_id)
        self.log.info("%s · %s：%s（%s）", course, "开始复习" if review else "开始播放",
                      video["name"], self._mmss(end))

        def pace():
            return 1.0 if review else 1.5 + self.rng.uniform(-0.15, 0.15)

        speed = pace()
        interval = 30 + self.rng.randint(-5, 5)
        elapsed = 0
        paused_until = 0
        force = False
        failures = 0
        while True:
            self.sleep(1)
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            elapsed += 1
            if elapsed % 5 == 0:
                self.progress.detail(
                    f"{course} · {video['name']} · "
                    f"{self._mmss(state['head'])}/{self._mmss(end)}"
                )
            if elapsed <= paused_until:
                continue
            if self.rng.random() < 0.0025:
                paused_until = elapsed + 60
                continue
            if review:
                if state["head"] < end and state["played"] - start < review:
                    state["played"] += speed
                    state["head"] = min(state["head"] + speed, end)
                finished = state["head"] >= end or state["played"] - start >= review
            else:
                state["played"] = min(state["played"] + speed, end)
                state["head"] = state["played"]
                finished = state["played"] >= end
            if elapsed % 2 == 0:
                wp.add(state["head"])
            while points and state["played"] >= _to_int(points[0].get("timeSec")):
                self._answer_popup(ctx, video, points.pop(0))
                paused_until = elapsed + 2
                force = True
            if elapsed % interval == 0 or finished or force:
                if report():
                    failures = 0
                    force = False
                    speed = pace()
                    interval = 30 + self.rng.randint(-5, 5)
                else:
                    failures += 1
                    if failures >= 5:
                        raise ZHSError("连续 5 次进度上报失败，停止学习")
            if finished and state["last_submit"] >= state["played"] and not force:
                break
        self.log.info("%s · %s：%s", course, "复习结束" if review else "播放完成", video["name"])
        self.sleep(1 + self.rng.random())
        return int(state["played"] - start)

    def _answer_popup(self, ctx, video, point):
        try:
            data = self.client.shared_popup_question({
                "lessonId": video["lessonId"],
                "lessonVideoId": video["id"],
                "questionIds": point.get("questionIds"),
            }) or {}
            items = data.get("lessonTestQuestionUseInterfaceDtos") or []
            test = (items[0] or {}).get("testQuestion") or {} if items else {}
            answer = ",".join(
                str(option.get("id"))
                for option in test.get("questionOptions") or []
                if str(option.get("result")) == "1"
            )
            self.client.shared_save_popup({
                "courseId": ctx["cc_course_id"],
                "recruitId": ctx["recruit_id"],
                "testQuestionId": test.get("questionId", test.get("id")),
                "isCurrent": "1",
                "lessonId": video["lessonId"],
                "lessonVideoId": video["id"],
                "answer": answer,
                "testType": 0,
            })
            self.log.info("%s · 已回答视频弹题", ctx["course"])
        except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
            raise
        except Exception as error:
            self.log.warning("%s · 弹题处理失败：%s", ctx["course"], error)

    @staticmethod
    def _mmss(seconds):
        seconds = int(seconds)
        return "%02d:%02d" % (seconds // 60, seconds % 60)

    # ---------------------------------------------------------------- 智慧课程

    def study_ai(self, row):
        course = row.get("courseName") or "未知课程"
        course_id, class_id = row["zhs"]["courseId"], row["zhs"]["classId"]
        groups = ai_groups(self.client, row)
        total = sum(len(items) for _, items in groups)
        if total == 0:
            self.log.warning("%s：没有可学习的资源", course)
            if _to_int(row.get("studySpeed")) < 100:
                self._record_finding(
                    "empty_units",
                    name=course,
                    kind="ai",
                    detail="智慧课程未读取到可学习资源",
                    reason_key="empty_units:ai",
                    evidence={
                        "stage": "study_unit",
                        "type_name": "ai",
                        "title": course,
                        "snapshot": snapshot(row),
                    },
                )
            return "skipped"
        statuses = [_ai_status(item) for _, items in groups for item in items]
        if None in statuses:
            raise ZHSError("智慧树智慧课资源完成状态异常")
        done = statuses.count(1)
        self.log.info("%s：共 %d 项资源（已完成 %d）", course, total, done)

        self.progress.resources(f"{course} · 读取资源 · 成功 0 · 跳过 0 · 失败 0", 0, total)
        success = skipped = failed = 0
        attempted = set()
        # Instant resources first so visible progress is not stuck behind long videos.
        ordered = sorted(
            ((point, item) for point, items in groups for item in items),
            key=lambda pair: resolve_zhs_ai_rule(pair[1].get("resourcesDetail") or {}, pair[1]).action == "play_video",
        )
        for point, item in ordered:
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            detail = item.get("resourcesDetail") or {}
            name = detail.get("resourcesName") or item.get("resourcesName") or "资源"
            self.progress.detail(f"{course} · {name}")
            key = _resource_key(point, item)
            rule = resolve_zhs_ai_rule(detail, item)
            rt, rdt = ai_resource_pair(detail, item)
            if _ai_status(item) == 1:
                skipped += 1
            elif rule.action == "unsupported":
                skipped += 1
                self.progress.unit(key, name, "skipped")
                meta = dict(item, **detail) if isinstance(detail, dict) else dict(item)
                type_label = "%s/%s" % (rt, rdt)
                fields = summarize_fields(meta, keys=("resourcesType", "resourcesDistributeType",
                                                      "resourcesUid", "resourcesFileId", "studyStatus"))
                self.log.warning("智慧树 · %s · %s：跳过未支持资源类型（%s）· 字段：%s", course, name, type_label, fields)
                self._record_finding(
                    "skipped_unit",
                    name=name,
                    kind=type_label,
                    detail=rule.label or "该资源类型暂不支持自动完成",
                    fields=fields,
                    reason_key="resource:%s" % type_label,
                    evidence=dict(self._ai_resource_evidence(meta, rt, type_label, name),
                                  unit={"parser": "zhs.ai_unit", "data": {"detail": detail, "item": item}}),
                )
            else:
                self.progress.unit(key, name, "running")
                self.sleep(self.rng.uniform(0.2, 2))
                try:
                    if not key:
                        raise ZHSError("智慧树智慧课资源缺少标识")
                    if rule.action == "play_video":
                        self.play_ai(
                            course_id, class_id, point["knowledgeId"],
                            detail["resourcesFileId"], _to_int(item.get("schedule")),
                            course, name,
                        )
                    else:
                        self.client.ai_complete(
                            course_id, class_id, point["knowledgeId"],
                            detail["resourcesUid"],
                        )
                        self.log.info("%s · 已完成：%s", course, name)
                    success += 1
                    attempted.add(key)
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except Exception as error:
                    failed += 1
                    self.progress.unit(key, name, "failed")
                    meta = dict(item, **detail) if isinstance(detail, dict) else dict(item)
                    type_label = "%s/%s" % (rt, rdt)
                    fields = summarize_fields(meta, keys=("resourcesType", "resourcesDistributeType",
                                                          "resourcesUid", "resourcesFileId", "studyStatus"))
                    self.log.error(
                        "智慧树 · %s · %s：学习失败：%s · 资源字段：%s",
                        course, name, error, fields,
                    )
                    self._record_finding(
                        "resource_error",
                        name=name,
                        kind=type_label,
                        detail=str(error),
                        fields=fields,
                        reason_key="resource:%s" % type_label,
                        evidence=self._ai_resource_evidence(meta, rt, type_label, name),
                    )
            completed = success + skipped + failed
            self.progress.resources(
                f"{course} · {name} · 成功 {success} · 跳过 {skipped} · 失败 {failed}",
                completed, total,
            )

        ready = 0
        consistent = True
        for point, original in groups:
            latest = _ai_resources(self.client, course_id, class_id, point)
            by_key = {_resource_key(point, item): item for item in latest}
            expected = {_resource_key(point, item) for item in original}
            if "" in expected or expected != by_key.keys():
                consistent = False
                self.log.warning("%s：知识点 %s 回查目录与初读不一致", course, point["knowledgeId"])
            for previous in original:
                key = _resource_key(point, previous)
                item = by_key.get(key, {})
                status = _ai_status(item) if _ai_identity(item) == _ai_identity(previous) else None
                if key in attempted:
                    name = (previous.get("resourcesDetail") or {}).get("resourcesName") or previous.get("resourcesName")
                    self.progress.unit(key, name or "资源", "done" if status == 1 else "failed")
                if status == 1:
                    ready += 1
                if status != 0 or key not in attempted:
                    continue
                detail = item.get("resourcesDetail") or {}
                item_name = detail.get("resourcesName") or item.get("resourcesName") or "资源"
                meta = dict(item, **detail) if isinstance(detail, dict) else dict(item)
                rt, rdt = ai_resource_pair(detail, item)
                type_label = "%s/%s" % (rt, rdt)
                fields = summarize_fields(meta, keys=("resourcesType", "resourcesDistributeType",
                                                      "resourcesUid", "resourcesFileId", "studyStatus"))
                self.log.warning(
                    "智慧树 · %s · %s：提交后回查仍未完成 · 资源字段：%s",
                    course, item_name, fields,
                )
                self._record_finding(
                    "unverified_unit",
                    name=item_name,
                    kind=type_label,
                    detail="提交完成接口后回查 studyStatus 仍未变为 1",
                    fields=fields,
                    reason_key="resource:%s" % type_label,
                    evidence=self._ai_resource_evidence(meta, rt, type_label, item_name),
                )
        self.log.info("%s：服务端确认 %d/%d 项资源已完成", course, ready, total)
        return "success" if consistent and ready == total and not failed else "error"

    @staticmethod
    def _ai_resource_evidence(meta, rt, type_label, title):
        return {
            "stage": "study_unit",
            "type_id": rt,
            "type_name": type_label,
            "title": title,
            "snapshot": snapshot(meta),
        }

    def play_ai(self, course_id, class_id, knowledge_id, file_id, schedule,
                course="", name=""):
        length = self.client.ai_video_length(course_id, class_id, file_id)
        if length <= 0:
            raise ZHSError("无法获取视频时长")
        position = int(length * schedule / 100)
        threading.Thread(
            target=self.client.open_video, kwargs={"file_id": file_id}, daemon=True
        ).start()
        self.log.info("%s · 开始播放：%s", course, name)
        if position >= length:
            self.client.ai_report(course_id, class_id, file_id, knowledge_id, length)
            self.log.info("%s · 播放完成：%s", course, name)
            return
        # 1.5x of the time that really passed, so request latency is not lost; a
        # long stall (sleep, network) is capped instead of turning into a jump.
        played = float(position)
        last = time.monotonic()
        while True:
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            now = time.monotonic()
            played = min(played + 1.5 * min(max(now - last, 2), 5), length)
            last = now
            position = int(played)
            attempts = 0
            while True:
                try:
                    self.client.ai_report(course_id, class_id, file_id, knowledge_id, position)
                    break
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except Exception as error:
                    attempts += 1
                    if attempts >= 3:
                        raise ZHSError("智慧课程进度上报失败：%s" % error) from error
                    self.sleep(1)
            self.sleep(2)
            self.progress.detail(f"{course} · {name} · {self._mmss(position)}/{self._mmss(length)}")
            if position == length:
                break
        self.log.info("%s · 播放完成：%s", course, name)
