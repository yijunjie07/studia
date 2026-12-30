"""Local web interface: a 127.0.0.1-only HTTP server for every supported platform."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import shutil
import tempfile
import threading
import time
import webbrowser
import zlib
from collections import Counter
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import core.log
from mooc.exam_api import ExamError, ExamServiceError, TaskUnavailableError
from cx.exam_api import CxExamAPI
from cx.main import CxHandler
from mooc.paper import paper_display_name
from ai.client import AIClient, AIError, AIServiceError
from mooc.answer import AnswerRunner
from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable, StudyAuthenticationExpired
from cx.api import CxCaptchaRequired
from core.issue_check import build_issue_check, make_finding, should_report_failure
from core.observability.runs import PAPER_DONE, build_run, trail_add, unit_add
from mooc.oauth_login import oauth_login
from core.settings import SettingsStore
from core.task_capabilities import task_availability, task_type_label
from zhs.answer import ZHSAnswerRunner, replay_formula_images
from zhs.api import CaptchaRequired, StudyTimeLimit, ZHSError
from zhs.memory import ZhsAnswerMemory
from web.courses import Courses, _course, _task_id
from web.errors import HttpError, NeedsRetry
from web.exam_entry import ExamEntry
from web.login import PASSPORT_LAPSED, Login
from web.platforms import OLD_IDS, PLATFORMS, Platform, course_features, read_only_course
from web.preferences import Preferences
from web.qa import Qa, answer_options, ask_texts
from web.replay import paper_gap
from web import icve, sandbox
from mooc.memory import MoocAnswerMemory

STATIC = Path(__file__).resolve().parent / "static"
REVIEW_MINUTES = 30
HISTORY = 20
# Jobs one person runs at once (an administrator can change it in hosted mode); more wait in line.
MAX_JOBS = 4
# ponytail: running plus waiting jobs per person, so one browser cannot pile up threads.
MAX_PENDING = 20
LABEL = {"study": "自动学习", "review": "每日复习", "answer": "AI 答题", "qa": "问答区答题", "ask": "问答区提问"}
# Jobs that play course content conflict with each other; answering is separate.
# Answering the board and asking on it are separate lines, so drafting questions never waits out an answering run.
GROUP = {"study": "learn", "review": "learn", "answer": "answer", "qa": "qa", "ask": "ask"}
# 回放: an administrator's task that answers or studies what a「适配上报」kept, on a stand-in platform (web/sandbox.py).
REPLAY_TITLE = {"answer": "回放 · AI 答题", "study": "回放 · 自动学习"}
REPLAY_KEEP = 8  # finished study replays whose units the task page may still draw
# How often the Zhihuishu sign-in centre is touched for everyone signed in (Studia.keep_passport). Its ticket
# lapses two hours after last use, taking the Q&A board with it; touching it inside that window keeps it.
KEEPALIVE = 50 * 60
# ...but never past eight hours from the scan: in the keep-alive logs every ticket still held at 7.7–7.9 hours and
# was gone by 8.5–8.8, touched or not (the sign-in centre's defaults: two hours idle, eight at most). Studying
# carries on; the Q&A board needs a fresh scan after this.
PASSPORT_TTL = 8 * 3600
# Running job id -> its Studia app. A job thread is named "studia-job-<id>" and passes that
# name on to the helper threads it starts, so a log line can be traced back to its job.
JOBS = {}
# Restarts (an update): jobs that were running are written next to the settings and resumed on the
# next start if it comes within the hour; each job is resumed at most a few times in a row.
RESUME_WINDOW = 3600
RESUME_LIMIT = 3
STEADY = 600  # seconds a resumed job must run before its resume count starts over
TIMER_MAX = 24 * 3600  # 定时暂停: how far ahead a learning job may be set to pause
INTERRUPTED = "更新时中断"
JOB_THREAD = re.compile(r"studia-job-([0-9a-f]+)")
_REQUEST_OWNER = threading.local()


def set_request_owner(owner):
    """Bind the current HTTP request thread to a Studia username so non-job logs carry [who]."""
    _REQUEST_OWNER.owner = owner or ""


def _job_context():
    """Tag runtime-log lines with owner/job-id on job threads, or owner on HTTP request threads."""
    match = JOB_THREAD.match(threading.current_thread().name)
    if match:
        owner = getattr(JOBS.get(match[1]), "owner", None)
        return "%s/%s" % (owner, match[1]) if owner else "任务 %s" % match[1]
    return getattr(_REQUEST_OWNER, "owner", "") or ""


core.log.line_context = _job_context
# Into the daily log file like the platform modules, so the admin's log export shows sign-ins and expiries.
logger = core.log.Logger(__name__).get_log()


class Studia:
    """All state behind the web UI; one running job at a time across platforms."""

    def __init__(self, store=None, oauth=oauth_login, *, reports_dir="ai_results", oauth_url=None, memory=None, mooc_memory=None,
                 job_limit=None, zhs_parallel=None, answer_pace=None, issue_report=None, on_run=None, peers=None, on_job=None,
                 on_replay=None, on_event=None):
        self.store = store or SettingsStore()
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.platforms = {pid: Platform(pid) for pid in PLATFORMS}
        self.oauth = oauth
        # Hosted mode: answer reports stay in the user's own directory, jobs share
        # a site-wide slot pool, and browser login returns to the server instead
        # of a localhost listener.
        self.reports_dir = reports_dir
        # How many of this person's jobs may run at once; read each time, so an admin's change applies at once.
        self.job_limit = job_limit or (lambda: MAX_JOBS)
        # Whether different Zhihuishu courses may play videos at the same time (an admin switch, off by default).
        self.zhs_parallel = zhs_parallel or (lambda: False)
        # Hosted mode: the admin's site-wide Zhihuishu answer pace (Hub.answer_pace), not the person's to change.
        self.answer_pace = answer_pace or self.store.answer_pace
        self.pace_locked = answer_pace is not None
        # Hosted mode: the admin controls post-task issue checks & reporting site-wide; locally it is in 偏好.
        self.issue_report = issue_report or self.store.issue_report
        self.issue_report_locked = issue_report is not None
        # Hosted mode: every finished job goes to the site's 时间线 (on_run(check, run)), and its adaptation findings,
        # if any (check), into「适配上报」; it returns whether the check was filed.
        self.on_run = on_run
        # Hosted mode: every member/administrator/timer action on the administrator-only 时间线.
        self.on_event = on_event
        # Hosted mode: how a 回放 went, for its report's timeline (on_replay(report_id, job_id, ok, note)); never on_run.
        self.on_replay = on_replay
        # ("platform", course id) -> the stand-in course of a study 回放, so the task page can draw its units.
        self.sandboxes = {}
        # Hosted mode: questions other people on this site asked in the same class, answered first (Hub.peer_questions).
        self.peers = peers or (lambda course_id, recruit_id: [])
        self.on_job = on_job
        self.oauth_url = oauth_url
        # Hosted mode passes the site-wide memory; locally it lives next to the settings file.
        self.memory = memory
        self.mooc_memory = mooc_memory
        # The account name in hosted mode, shown in runtime-log lines; None locally.
        self.owner = None
        self.public_endpoints_only = False  # hosted mode: members' model URLs may not point inside the server's network
        self.jobs = {}
        self.timers = {}  # job id -> the Event that calls off its 定时暂停 (see _arm)
        if icve.drop_partial_session(self.store):
            self.platforms["mooc"].lapsed = True
        saved = icve.adopt_old_jobs(self._saved())
        self.history = saved.get("history", [])[:HISTORY]
        # When each course last ran ("platform:course" -> time). The history keeps only the last HISTORY jobs
        # across every course, so a course left alone a while lost its "上次" line on the course cards.
        self.last = saved.get("last") or {}
        for job in self.history:  # newest first; fills it in from files written before it existed
            self.last.setdefault("%s:%s" % (job["platform"], job["course"]), job.get("ended") or job.get("started"))
        # Set while the service shuts down: what was running stays on disk for resume().
        self.closing = False
        self.subscribers = set()
        self.courses = Courses(self)
        self.qa = Qa(self)
        self.preferences = Preferences(self)
        self.login = Login(self)
        self.exam_entry = ExamEntry(self)

    # ------------------------------------------------------------ events

    def publish(self, event):
        job = self.jobs.get(event.get("job"))
        if job is not None and event.get("type") in ("log", "progress"):
            line = _history_line(event)
            if line:
                job["lines"].insert(0, line)
                del job["lines"][60:]
                # The whole run, in order, for a 适配上报 (the page's lines above keep only the latest 60).
                trail_add(job, {"t": time.time(), "level": line.get("level", ""), "text": line.get("text", ""),
                                "paper_diagnostic": event.get("paper_diagnostic", False)})
        if job is not None and event.get("type") == "progress":
            _track(job.setdefault("progress", {}), event)
            if event.get("kind") == "unit" and event.get("status") != "running":
                self._mark_unit(job, event.get("key"), event.get("status"))
                unit_add(job, event.get("name"), event.get("status"))  # for the site's 时间线
            elif event.get("kind") == "activity":
                job.setdefault("activities", []).append({
                    "key": event.get("key"), "name": event.get("name"), "status": event.get("status"),
                    "done": event.get("completed"), "failed": event.get("failed"), "skipped": event.get("skipped")})
        for subscriber in list(self.subscribers):
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                # A tab that stopped reading (a sleeping Mac, a frozen tab) while its stream stayed open: it is told
                # once it reads again (_events), since it never sees a reconnect that would make it catch up.
                subscriber.missed = True
        if event.get("type") == "job" and self.on_job:
            self.on_job()

    @staticmethod
    def _mark_unit(job, unit_id, unit_state):
        """Keep a finished unit on the job; Courses.units lays these marks over every read of the grid while the job
        lasts. Written into the cached grid instead, they were lost once that cache expired (10 minutes) or another
        task's end cleared it: 学习通 then rebuilt the grid from chapter cards read before those units were learned,
        and a page opened after a night of study showed nearly the whole course as not started."""
        job.setdefault("unit_marks", {})[unit_id] = unit_state

    def progress_of(self, job):
        """The on_progress callback for one job's business code."""
        return lambda event: self.publish(dict(asdict(event), type="progress", job=job["id"]))

    def progress_event(self, job, kind, name, *, total=None, status="", unit="项", **extra):
        self.publish({"type": "progress", "kind": kind, "name": name, "total": total,
                      "status": status, "unit": unit, "completed": None, "job": job["id"], **extra})

    # ------------------------------------------------------------ state

    def platform(self, pid):
        platform = self.platforms.get(OLD_IDS.get(pid, pid))
        if platform is None:
            raise HttpError(404, "不支持这个平台")
        return platform

    def logged_in(self, platform):
        return platform.client is not None or bool(self.store.session(platform.id))

    def state(self):
        return {"platforms": [p.public(self.logged_in(p), *self.passport(p))
                              for p in self.platforms.values()],
                "jobs": self._running(), "history": [_job_public(j) for j in self.history], "last": dict(self.last),
                "job_limit": self.job_limit(), "zhs_parallel": self.zhs_parallel(),
                "issue_report": self.issue_report(), "build": static_build()}

    def client(self, platform):
        with self.lock:
            if platform.client is None:
                saved = self.store.session(platform.id)
                if not saved:
                    raise HttpError(401, "请先登录%s" % platform.spec["name"])
                try:
                    platform.client = platform.spec["api"](access_token=saved["access_token"])
                except AuthenticationExpired:
                    # Building it already asked the platform (MOOC reads the account) or found the saved cookies
                    # unreadable. Kept, the page went on showing a login that read no courses after a restart.
                    raise self.lapse(platform) from None
            return platform.client

    def drop(self, platform):
        with self.lock:
            if platform.client is not None and hasattr(platform.client, "close"):
                platform.client.close()
            with platform.cache_lock:
                platform.client, platform.rows, platform.entries, platform.cache = None, [], {}, {}
                platform.offerings.clear()
                platform.unread = []
                platform.score_reads = {}
                platform.catalog_versions.clear()
                platform.epoch += 1
                platform.lapsed = False

    def passport(self, platform):
        """(rescan, rescan_at) for the page: whether the Q&A board waits for a fresh scan, and when the ticket
        from the last scan runs out (None when the scan time is unknown or the ticket is already gone)."""
        if platform.id != "zhs" or not self.logged_in(platform):
            return False, None
        ends = self.passport_ends()
        if self.store.get(PASSPORT_LAPSED) or (ends is not None and time.time() >= ends):
            return True, None
        return False, ends

    def passport_ends(self):
        since = self.store.get("zhs_signed_in_at")
        return since + PASSPORT_TTL if isinstance(since, (int, float)) else None

    def keep_passport(self):
        """Keep this person's Zhihuishu logins from going idle. The business login answers one light call (a
        login it confirms gone is deleted, so the page asks for a scan). The sign-in centre is touched and the
        answer logged with the hours since the scan, until it says the ticket is gone past the eight-hour mark:
        then only a scan helps and asking again would fill the log. True/False for the ticket, None when not
        signed in or the platform could not be reached."""
        platform = self.platforms.get("zhs")
        if platform is None or not self.logged_in(platform):
            return None
        self.client(platform)
        if self.signed_in(platform) is False:  # one call now and then keeps it from going idle while nothing runs
            self.expire(platform)
            return None
        ends = self.passport_ends()
        if self.store.get(PASSPORT_LAPSED) and (ends is None or time.time() >= ends):
            return False
        try:
            alive = self.client(platform).passport_alive()
        except Exception as exc:  # a network blip says nothing about the ticket
            logger.info("%s智慧树登录中心保活没连上：%s", self.who(), type(exc).__name__)
            return None
        since = self.store.get("zhs_signed_in_at")
        age = "（扫码后 %.1f 小时）" % ((time.time() - since) / 3600) if isinstance(since, (int, float)) else ""
        if alive:
            logger.info("%s智慧树登录中心票据有效，已保活%s", self.who(), age)
        else:
            logger.warning("%s智慧树登录中心票据已失效，问答区要重新扫码才能进%s", self.who(), age)
        self.passport_seen(alive)
        self.save_sessions(platform)  # the sign-in centre may have renewed cookies
        return alive

    def passport_seen(self, alive):
        """Remember what the sign-in centre last said; the page asks for a fresh scan while the ticket is gone.
        Open pages hear about a change at once."""
        if bool(self.store.get(PASSPORT_LAPSED)) == (not alive):
            return
        self.store.set(PASSPORT_LAPSED, None if alive else time.time())
        self.publish({"type": "account"})

    def board_refused(self, platform):
        """The Q&A board sent us to sign in. Ask the sign-in centre why: a lapsed ticket needs a fresh scan,
        anything else may pass on another try."""
        try:
            alive = self.client(platform).passport_alive()
        except Exception:
            alive = None
        if alive is False:
            self.passport_seen(False)
            return "智慧树登录中心过期了，重新扫码后问答区才能进"
        return "问答区没进去，稍后重试；一直不行就重新扫码智慧树"

    def who(self):
        """Log prefix naming the Studia account on a hosted server; request threads carry no job tag."""
        return "%s · " % self.owner if self.owner else ""

    def signed_in(self, platform):
        """Ask the platform plainly whether the login still holds: True, False, or None when it cannot tell.
        A 401/403 from one business call is not proof; rate limiting and a course the account cannot open
        answer the same way, and wiping the login over them signed people out after nothing had expired."""
        client = platform.client
        if client is None:
            return False
        try:
            if hasattr(client, "signed_in"):
                return client.signed_in()
            client.get_info(strict=True)
            return True
        except AuthenticationExpired:
            return False
        except Exception:
            return None

    def expire(self, platform):
        """A call came back unauthorized. Delete the saved login only once the platform confirms it is gone."""
        name = platform.spec["name"]
        if self.signed_in(platform) is not False:
            logger.warning("%s%s 拒绝了一次请求，但登录仍然有效，保留登录", self.who(), name)
            return HttpError(503, "%s 暂时拒绝了请求，请稍后重试" % name)
        return self.lapse(platform)

    def lapse(self, platform):
        """Delete a login the platform confirmed gone. Open pages show the platform signed out, saying it expired."""
        name = platform.spec["name"]
        logger.warning("%s%s 登录已失效，已删除保存的登录状态", self.who(), name)
        with self.lock:
            self.drop(platform)
            self.store.clear_session(platform.id)
            platform.lapsed = True
        self.publish({"type": "account"})
        return HttpError(401, "%s 登录已过期，请重新登录" % name)

    # ------------------------------------------------------------ login

    # ------------------------------------------------------------ courses

    # ------------------------------------------------------------ jobs

    def _event(self, kind, job=None, *, by="", note="", platform=None):
        """Best-effort structured action record; a broken timeline must not break the action."""
        callback = getattr(self, "on_event", None)
        if not callable(callback):
            return
        job = job or {}
        event = {"kind": kind, "by": by, "platform": platform if platform is not None else job.get("platform", ""),
                 "course_id": job.get("course", ""), "course_name": job.get("course_name", ""),
                 "job_id": job.get("id", ""), "job_kind": job.get("kind", ""), "job_title": job.get("title", ""),
                 "note": note}
        try:
            callback(event)
        except Exception:
            logger.exception("时间线事件记录失败")

    def start_job(self, body, *, minutes=None, resumes=0, paused=False, pause_at=None):
        platform = self.platform(str(body.get("platform", "")))
        kind = body.get("type")
        course_id = str(body.get("course", ""))
        allowed = ({"study"} if platform.spec["study"] else set()) | \
                  ({"review"} if platform.spec["review"] else set()) | \
                  ({"answer"} if platform.spec["answer"] else set()) | \
                  ({"qa", "ask"} if platform.spec.get("qa") else set())
        if kind not in allowed:
            raise HttpError(400, "这个平台暂不支持该操作")
        row = self.courses.find_row(platform, course_id)
        if read_only_course(platform.id, row):
            raise HttpError(400, "翻转课请在智慧树学习")
        room = self.qa.room(platform, row) if kind in ("qa", "ask") else None  # reads the score: before the lock
        shares = platform.cache.get(("shares", course_id), (0, None))[1]
        if kind == "study" and not course_features(platform.id, row)["study"]:
            raise HttpError(400, "这门课是快速课，没有课件可学")
        if kind in ("review", "qa", "ask"):
            if not course_features(platform.id, row, shares)["qa" if kind == "ask" else kind]:
                raise HttpError(400, "这门课的考核里没有%s，不用%s" % (
                    ("学习习惯分", "每日复习") if kind == "review" else ("问答互动分", "刷问答区")))
        with self.lock:
            self._check_conflicts(platform.id, course_id, kind)
            job = _new_job(kind, LABEL[kind], platform.id, course_id, row.get("courseName") or "课程",
                           resumes=resumes, _course_meta=_course(platform.id, row, shares))
            if resumes:
                job["lines"].append({"text": "服务更新后自动继续", "level": "", "time": time.strftime("%H:%M")})
            if kind == "answer":
                selected = self._selected(platform, course_id, body.get("tasks") or [])
                job["papers"] = [(item.get("name") if platform.id == "zhs" else paper_display_name(item)) or "试卷"
                                 for _, item, _ in selected]
                if not body.get("auto_submit") and any(
                        item.get("_start") for _, item, _ in selected if icve.site_of(row) == "zjy"):
                    # Opening it starts its clock and ties it to this server: it cannot be finished in the browser.
                    raise HttpError(400, "考试打开就开始计时，只能选「AI 作答并交卷」")
                target = lambda: self._answer(platform, selected, bool(body.get("auto_submit")), job)
            elif kind == "qa":
                options = answer_options(body)
                if not room["answer"]:
                    raise HttpError(400, room["why"]["answer"])
                options["limit"] = min(options["limit"], room["answer"])
                target = lambda: self.qa.answer(platform, row, options, job)
            elif kind == "ask":
                texts = ask_texts(body)
                if len(texts) > room["ask"]:
                    raise HttpError(400, room["why"]["ask"] if not room["ask"] else "今天还能发 %d 条提问，删掉几条再发" % room["ask"])
                target = lambda: self.qa.ask(platform, row, texts, job)
            else:
                job["minutes"] = (REVIEW_MINUTES if minutes is None else minutes) if kind == "review" else 0
                target = lambda: self._study(platform, row, job["minutes"], job)
            self._enter(job, paused=paused, pause_at=pause_at)
        result = self._go(job, target, platform)
        if resumes or paused:
            self._event("restart_resume", job, by="系统", note="paused" if paused else "")
        elif not paused:
            self._event("start", job)
        return result

    def start_replay(self, replay):
        """回放 for an administrator: answer the papers (kind "answer") or study the units ("study") a「适配上报」
        kept, as a task of their own, with the real runner on a stand-in platform (web/sandbox.py). replay:
        {"report_id", "kind", "platform", "course_name", "papers" | "nodes"}. The task lines up and shows like any
        other; how it went goes to the report (on_replay), never to the 时间线 or another report."""
        kind, report_id = replay.get("kind"), str(replay.get("report_id") or "")
        if kind not in REPLAY_TITLE or not report_id:
            raise HttpError(400, "回放只能是答题或学习")
        platform = self.platform(str(replay.get("platform") or ""))
        course_id, course_name = "replay-%s" % report_id, replay.get("course_name") or "课程"
        with self.lock:
            self._check_conflicts(platform.id, course_id, kind)
            job = _new_job(kind, REPLAY_TITLE[kind], platform.id, course_id, course_name, replay_of=report_id)
            if kind == "answer":
                exams = (sandbox.ZhsExams if platform.id == "zhs"
                         else sandbox.CxExams if platform.id == "cx"
                         else sandbox.MoocExams)(replay["papers"], course_name)
                entries = exams.entries()
                for (_, item, _), paper in zip(entries, replay["papers"]):
                    item["_replay_gap"] = paper_gap(paper)
                job["papers"] = [item["name"] for _, item, _ in entries]
                target = lambda: self._answer_replay(platform, exams, entries, job)
            else:
                course = (sandbox.CxCourse if platform.id == "cx" else sandbox.icve_course(replay["nodes"]))(
                    replay["nodes"], course_name)
                job.update(minutes=0, replay_units=len(course.nodes), replay_ignored=course.ignored)
                key = (platform.id, course_id)
                self.sandboxes[key] = course
                active = {key} | {(job["platform"], job["course"]) for job in self.jobs.values() if job.get("replay_of")}
                finished = [saved for saved in self.sandboxes if saved not in active]
                for stale in finished[:max(0, len(finished) - REPLAY_KEEP)]:
                    self.sandboxes.pop(stale, None)
                target = lambda: self._study_replay(course, job)
            self._enter(job)
        result = self._go(job, target, None)
        self._event("start", job)
        return result

    def _enter(self, job, *, paused=False, pause_at=None):
        """Put a new job in this person's line. Call with self.lock held."""
        self.jobs[job["id"]] = job
        JOBS[job["id"]] = self
        if paused:  # an administrator's pause, carried over a restart
            job["state"] = "paused"
        elif pause_at:  # a 定时暂停 set before a restart
            self._arm(job, pause_at)
        self._take_turn(job)
        self._save()

    def _go(self, job, target, platform):
        """Announce a job that just entered the line and start its thread."""
        public = _job_public(job)
        self.publish(dict(public, type="job"))
        threading.Thread(target=self._run_job, args=(job, target, platform), daemon=True,
                         name="studia-job-%s" % job["id"]).start()
        # The page shows the job from this reply too, not only from the event stream, which a proxy may hold back.
        return {"ok": True, "id": job["id"], "job": public}

    def _check_conflicts(self, pid, course_id, kind):
        if len(self.jobs) >= MAX_PENDING:
            raise HttpError(409, "进行中和排队的任务已有 %d 个，请等一些结束" % MAX_PENDING)
        for other in self.jobs.values():
            if GROUP[other["kind"]] != GROUP[kind] or other["platform"] != pid:
                continue
            if other["course"] == course_id:
                raise HttpError(409, "这门课正在%s，请等它结束或先停止" % other["title"])
            if pid == "zhs" and GROUP[kind] == "learn" and not self.zhs_parallel():
                # Zhihuishu treats two videos playing on one account as multiple windows.
                # Within one course videos always play one at a time (ZHSHandler), switch or not.
                raise HttpError(409, "智慧树同一账号同时只能播放一个视频，请等「%s」的%s结束"
                                % (other["course_name"], other["title"]))
            if pid == "cx" and GROUP[kind] == "learn":
                # docs/CHAOXING.md 频率原则: study writes on one 学习通 account never overlap.
                raise HttpError(409, "学习通同一账号同时只学一门课，请等「%s」的%s结束"
                                % (other["course_name"], other["title"]))

    def stop_job(self, job_id=None, who=""):
        """Stop one job, or every running job when no id is given."""
        with self.lock:
            stopped = []
            for job in list(self.jobs.values()):
                if job_id in (None, job["id"]) and (not job["cancel"].is_set()
                                                     or job.get("hold") in ("pause", "queue")):
                    job["hold"] = None  # a stop outranks a pause or a step aside on its way
                    job["cancel"].set()
                    stopped.append(job)
        for job in stopped:
            self._event("stop", job, by=who)
        return {}

    # ------------------------------------------------------------ this person's line of jobs

    def act_job(self, action, job_id, body=None, who=""):
        """pause, continue, move or time one job, by the person or (who="管理员") an administrator. Stop has its own route."""
        if action == "move":
            return self.move_job(job_id, to=(body or {}).get("to"), swap=(body or {}).get("swap"), who=who)
        if action == "timer":
            return self.time_job(job_id, (body or {}).get("at"), who)
        return (self.pause_job if action == "pause" else self.continue_job)(job_id, who)

    def pause_job(self, job_id, who="", note=None):
        """Set a job aside: it stays in the list but takes no run slot. A learning job that is running
        stops at once and later carries on from the progress the platform recorded."""
        with self.lock:
            job = self._job(job_id)
            if job["state"] == "paused" or job.get("hold") == "pause":
                return {}
            self._disarm(job)  # paused by hand before its time: continuing later starts no new countdown
            if job["state"] == "queued":
                job["state"] = "paused"
                self._save()
            elif GROUP[job["kind"]] != "learn":
                raise HttpError(400, "答题和问答在运行中不能暂停，只能停止")
            else:
                job["hold"] = "pause"
                job["cancel"].set()
        self._announce(job, note or "%s暂停了这个任务" % who)
        self._event("pause", job, by=who)
        return {}

    def time_job(self, job_id, at, who=""):
        """定时暂停: pause a learning job once, when the clock reaches at (epoch seconds); at=None calls it off.
        Only learning jobs, since answering cannot be paused while it runs."""
        with self.lock:
            job = self._job(job_id)
            if at is None:
                if not self._disarm(job):
                    return {}
                text = "%s取消了定时暂停" % who
            else:
                now = time.time()
                if GROUP[job["kind"]] != "learn":
                    raise HttpError(400, "只有学习任务能定时暂停")
                if job["state"] == "paused" or job.get("hold") == "pause":
                    raise HttpError(400, "任务已经暂停了")
                if isinstance(at, bool) or not isinstance(at, (int, float)) or not now < at <= now + TIMER_MAX:
                    raise HttpError(400, "请选 24 小时之内的时间")
                self._arm(job, at)
                text = "%s定时 %s 暂停" % (who, _hhmm(at))
            self._save()
        self._announce(job, text)
        self._event("timer_off" if at is None else "timer", job, by=who,
                    note="" if at is None else _hhmm(at))
        return {}

    def _arm(self, job, at):
        """Count down to job's 定时暂停, replacing any earlier one. Call with self.lock held."""
        self._disarm(job)
        job["pause_at"] = at
        cancel = self.timers[job["id"]] = threading.Event()
        threading.Thread(target=self._countdown, args=(job["id"], at, cancel), daemon=True,
                         name="studia-timer-%s" % job["id"]).start()

    def _disarm(self, job):
        """Call off job's 定时暂停. Call with self.lock held. Returns whether it had one."""
        if job.pop("pause_at", None) is None:  # a countdown runs exactly while pause_at is set
            return False
        cancel = self.timers.pop(job["id"], None)
        if cancel is not None:
            cancel.set()
        return True

    def _countdown(self, job_id, at, cancel):
        # Looks at the wall clock every half minute rather than waiting once: a sleeping computer's
        # monotonic clock stands still, and a single long wait would go off late by however long it slept.
        while time.time() < at:
            if cancel.wait(min(30, at - time.time())):
                return
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or self.timers.get(job_id) is not cancel:
                return
            self._disarm(job)
        try:
            self.pause_job(job_id, who="定时", note="定时暂停（%s）" % _hhmm(at))
        except HttpError:  # it ended in the meantime
            pass

    def continue_job(self, job_id, who=""):
        """A paused job joins the back of the queue (the arrows move it up from there)."""
        with self.lock:
            job = self._job(job_id)
            if job.get("hold") == "pause":   # still stopping: let it come back queued instead
                job["hold"] = "queue"
            elif job["state"] == "paused":
                job["state"] = "queued"
            else:
                return {}
            job["order"] = max(_order(j) for j in self.jobs.values()) + 1
            self._take_turn(job)
            self._save()
        self._announce(job, "%s让这个任务继续，排在最后" % who)
        self._event("continue", job, by=who)
        return {}

    def move_job(self, job_id, to=None, swap=None, who=""):
        """Move a waiting job within this person's queue (to: its new place, 0 = next to run), or swap it into
        a running job's slot (swap: that job's id), which then waits at the front of the queue. The first
        job_limit() jobs in line run: a learning job pushed out steps aside and later carries on from the
        platform's progress. Answering is never interrupted."""
        with self.lock:
            job = self._job(job_id)
            running, queue = self._line()
            if job not in queue:
                raise HttpError(400, "只能移动排队中的任务")
            queue.remove(job)
            other = None
            if swap is not None:
                other = self.jobs.get(str(swap))
                if other not in running:
                    raise HttpError(409, "那个任务已经不在运行，请刷新")
                if GROUP[other["kind"]] != "learn":
                    raise HttpError(400, "答题和问答在运行中不能替换")
                running[running.index(other)] = job
                queue.insert(0, other)
            else:
                try:
                    queue.insert(max(0, int(to)), job)
                except (TypeError, ValueError):
                    raise HttpError(400, "位置无效") from None
            line = running + queue
            for place, j in enumerate(line):
                j["order"] = place
            limit = self.job_limit()
            # Slots the queued jobs now in front need, beyond the free ones (a job on its way out frees its slot);
            # the learning jobs furthest back give them up.
            short = sum(1 for j in line[:limit] if j["state"] == "queued") - (
                limit - sum(1 for j in self.jobs.values() if j["state"] == "running" and not j.get("hold")))
            aside = [j for j in reversed(line[limit:])
                     if j["state"] == "running" and not j.get("hold") and GROUP[j["kind"]] == "learn"][:max(0, short)]
            for j in aside:
                j["hold"] = "queue"
                j["cancel"].set()
            for j in queue:
                if j["state"] == "queued":
                    self._take_turn(j)
            self._save()
        if other is not None:
            self._announce(job, "%s把这个任务换上，「%s」先排队" % (who, other["course_name"]))
            self._announce(other, "%s让「%s」先跑，这个任务排在队首，学过的不受影响" % (who, job["course_name"]))
        for j in line:  # every place in line may have moved
            if other is None or j not in (job, other):
                self.publish(dict(_job_public(j), type="job"))
        self._event("move", job, by=who)
        return {}

    def _line(self):
        """This person's running jobs and queue, each in order. Paused jobs, and jobs on their way to a pause,
        are in neither; a job stepping aside is already in the queue. Call with self.lock held."""
        jobs = sorted((j for j in self.jobs.values() if j["state"] != "paused" and j.get("hold") != "pause"), key=_order)
        going = [j for j in jobs if j["state"] == "running" and j.get("hold") != "queue"]
        return going, [j for j in jobs if j not in going]

    def _job(self, job_id):
        job = self.jobs.get(job_id)
        if job is None:
            raise HttpError(404, "任务已经结束")
        return job

    def _announce(self, job, text):
        """Tell the job's page what changed: a line in its log, and its new state."""
        self.publish({"type": "log", "text": text, "level": "", "job": job["id"]})
        self.publish(dict(_job_public(job), type="job"))

    def _set_aside(self, job):
        """The job's work stopped because an administrator paused it or gave its slot away (job["hold"]).
        Keep it in the list, paused or queued, for its thread to take its turn again. Returns False
        when it was a plain stop and the job should end."""
        with self.lock:
            hold = job.pop("hold", None)
            if not hold or self.closing:
                return False
            if job.get("minutes") and job.get("running_since"):
                # Review time still owed: only the unplayed part comes back.
                job["minutes"] = max(1, round(job["minutes"] - (time.time() - job["running_since"]) / 60))
            job.update(state="paused" if hold == "pause" else "queued", running_since=None, cancel=threading.Event())
            self._save()
        self.publish(dict(_job_public(job), type="job"))
        return True

    def _running(self):
        """Running jobs first, then the queue in the order it will run, then the paused ones."""
        rank = {"running": 0, "queued": 1, "paused": 2}
        return [_job_public(job) for job in sorted(self.jobs.values(), key=lambda j: (rank.get(j["state"], 1), _order(j)))]

    def jobs_state(self):
        return {"jobs": self._running(), "history": [_job_public(j) for j in self.history]}

    def _selected(self, platform, course_id, task_ids):
        ids = [str(task_id) for task_id in task_ids] if isinstance(task_ids, list) else []
        with platform.cache_lock:
            entries = platform.entries.get(course_id) or {}
            selected = [entries[key] for key in ids if key in entries]
        if not selected or len(selected) != len(ids) or len(set(ids)) != len(ids):
            raise HttpError(400, "请先选择试卷（试卷列表可能已过期，请刷新）")
        if icve.site_of(selected[0][0]) == "zyk":
            if any(not task_availability(item, category).available for _, item, category in selected):
                raise HttpError(400, "部分资源库试卷已提交或不可作答，请刷新试卷列表后再试")
        return selected

    def _take_turn(self, job):
        """Start a waiting job when this person has a free place; first come, first served, unless an
        the person or an administrator moved it (move_job). A paused job waits for continue_job.
        Call with self.lock held. Returns whether the job may run."""
        if job["state"] == "running":
            return True
        if job["state"] == "paused":
            return False
        running = sum(1 for other in self.jobs.values() if other["state"] == "running")
        ahead = sum(1 for other in self.jobs.values()
                    if other["state"] == "queued" and other is not job and _order(other) < _order(job))
        if running + ahead >= self.job_limit():
            return False
        job["state"], job["running_since"] = "running", time.time()
        return True

    def _wait_turn(self, job):
        """Wait (cancellably) for a place among this person's running jobs before touching any platform."""
        while True:
            with self.lock:
                waited, ready = job["state"] != "running", self._take_turn(job)
            if ready:
                break
            if job["cancel"].wait(1):
                raise KeyboardInterrupt
        if waited:
            self.publish(dict(_job_public(job), type="job"))

    def _run_job(self, job, target, platform):
        state, summary = "done", ""
        pname = (PLATFORMS.get(job.get("platform")) or {}).get("name") or job.get("platform") or "未知平台"
        course_name = job.get("course_name") or "未知课程"
        course_id = job.get("course") or ""
        title = job.get("title") or job.get("kind") or "任务"
        papers = job.get("papers") or []
        paper_note = (" · 共 %d 份试卷：%s%s" % (
            len(papers), "、".join(papers[:5]), " 等" if len(papers) > 5 else ""
        )) if papers else ""
        started_logged = False
        attempt_start = 0
        non_adaptation_error = False
        protocol_error = None
        try:
            while True:
                self._wait_turn(job)
                if not started_logged:
                    logger.info("任务开始 · %s · 课程「%s」（%s）· %s%s", pname, course_name, course_id, title, paper_note)
                    started_logged = True
                else:
                    # Resuming reads the course again. Only that last pass can say what still needs a person.
                    attempt_start = len(job.get("findings") or ())
                try:
                    summary = target() or "已完成"
                except KeyboardInterrupt:
                    if not self._set_aside(job):
                        raise
                    continue
                # Paused or stepped aside by an administrator: wait for its turn again, then carry on.
                if not (job["cancel"].is_set() and self._set_aside(job)):
                    break
            if job["cancel"].is_set():
                state, summary = "stopped", "已停止"
            elif job.get("kind") == "answer" and not job.get("replay_of"):
                overall = (job.get("progress") or {}).get("overall") or {}
                if isinstance(overall.get("results"), list):
                    state, summary = _answer_outcome(overall)
                    if any(f.get("code") == "paper_grade" for f in job.get("findings") or ()):
                        state, summary = "partial", summary + "，成绩异常，请核对平台判分"
                    elif job.get("grade_pending"):
                        state, summary = "partial", summary + "，成绩待核对"
                    # Each failure was classified per paper. A blocked batch adds no protocol error.
                    non_adaptation_error = True
            elif job.get("kind") in ("study", "review"):
                overall = (job.get("progress") or {}).get("overall") or {}
                status = overall.get("study_status")
                latest = (job.get("findings") or ())[attempt_start:]
                pending = _manual_study_units(latest, job.get("unit_marks") or {})
                if status == "error":
                    state, summary = "error", "课程读取或处理失败，请查看任务记录"
                    # A result by itself carries no evidence of a platform incompatibility.
                    non_adaptation_error = True
                elif job["kind"] == "review" and status == "skipped":
                    state, summary = "partial", "本次复习已跳过，请查看任务记录"
                elif pending and not job.get("replay_of"):
                    state = "partial"
                    summary = "%d 项需人工处理，请在%s查看「%s」%s" % (
                        len(pending), pname, pending[0], "等内容" if len(pending) > 1 else "")
                elif status == "partial":
                    state = "error" if job.get("replay_of") else "partial"
                    non_adaptation_error = True
                    summary = "部分课件未完成，请查看任务记录"
                elif status == "skipped" and not job.get("replay_of"):
                    marks = set((job.get("unit_marks") or {}).values())
                    summary = "课件已全部完成" if marks == {"done"} else "本次课件全部跳过"
        except KeyboardInterrupt:
            state, summary = "stopped", "已停止"
        except (CaptchaRequired, CxCaptchaRequired, StudyTimeLimit, NeedsRetry) as exc:
            # Only the user can clear these: solve the captcha on the platform, or come back tomorrow.
            state, summary = "waiting", str(exc) or "平台要求验证"
        except StudyAuthenticationExpired as exc:
            login_state = self.signed_in(platform)
            if login_state is True:
                state, summary = "waiting", "智慧树学习接口的登录已过期，请重新扫码登录"
                non_adaptation_error = True
                logger.warning("%s智慧树学习接口 %s 登录已过期（HTTP 401），其他接口仍有效，保留登录",
                               self.who(), exc.endpoint)
            elif login_state is False:
                error = self.lapse(platform)
                non_adaptation_error = True
                state, summary = "waiting", str(error)
            else:
                protocol_error = exc
                state, summary = "error", "智慧树 暂时拒绝了请求，请稍后重试"
                logger.warning("%s智慧树学习接口 %s 登录已过期（HTTP 401），暂时无法确认其他接口，保留登录",
                               self.who(), exc.endpoint)
        except AuthenticationExpired as exc:
            error = self.expire(platform)
            non_adaptation_error = error.status in (400, 401, 403, 429)
            protocol_error = exc if error.status == 503 else None
            state, summary = ("waiting" if error.status == 401 else "error"), str(error)
        except HttpError as exc:  # e.g. a queued job rebuilt the client and found the login expired
            non_adaptation_error = exc.status in (400, 401, 403, 429)
            protocol_error = exc
            state, summary = "waiting" if exc.status == 401 else "error", str(exc)
        except Exception as exc:
            non_adaptation_error = (isinstance(exc, (AIError, PlatformUnavailable, RequestRateLimited))
                                    and getattr(exc, "failure_class", "") != "protocol")
            logger.exception("网页任务失败 · %s · 课程「%s」（%s）· %s", pname, course_name, course_id, title)
            state, summary = "error", str(exc) or "任务失败"
        finally:
            if platform is not None:
                self.courses.forget(platform, job["course"])
                self.save_sessions(platform)
            check_enabled = self.issue_report() if callable(getattr(self, "issue_report", None)) else False
            issue_check = run = outcome = None
            findings = list(job.get("findings") or ())
            if state == "error" and not findings and not non_adaptation_error:
                detail = summary
                if protocol_error is not None:
                    endpoint = getattr(protocol_error, "endpoint", "") or "未知接口"
                    status = getattr(protocol_error, "status", None)
                    detail += " · 接口：%s" % endpoint
                    if status is not None:
                        detail += " · HTTP %s" % status
                findings.append(make_finding("job_error", name=title, kind=job.get("kind") or "", detail=detail))
            replay_of = job.get("replay_of")
            on_run = getattr(self, "on_run", None)  # never let the run record keep a job from ending
            if replay_of:
                # A 回放 is the administrator trying a report's own data: it files nothing and is no member's run.
                # It ends as how it went, so the task page says it too: done when it got through, else failed.
                outcome = _replay_outcome(job, state, summary, findings)
                if outcome is not None:
                    summary = outcome[1]
                    if state == "done":
                        if outcome[0] is False:
                            state = "error"
                        elif outcome[0] is None:
                            state = "waiting"
            else:
                if check_enabled and state not in ("stopped", "waiting"):
                    issue_check = build_issue_check(
                        dict(job, state=state, summary=summary),
                        findings=findings,
                        course_meta=job.get("_course_meta"),
                    )
                    if protocol_error is not None:
                        for item in issue_check["items"]:
                            if item["code"] == "job_error":
                                item["failure_class"] = "protocol"
                if callable(on_run):
                    run = build_run(dict(job, state=state, summary=summary, ended=time.time(),
                                         findings=issue_check["items"] if issue_check else findings))
            with self.lock:
                if self.closing and state == "stopped":
                    summary = INTERRUPTED
                job.update(state=state, summary=summary, ended=time.time())
                self._disarm(job)
                if issue_check is not None:
                    job["issue_check"] = issue_check
                self._remember(job)
                self.jobs.pop(job["id"], None)
                # The history keeps the job; what was collected for the 时间线 and the report goes with the run.
                for key in ("trail", "trail_cut", "captures", "unit_counts", "unit_states", "activities", "unfinished"):
                    job.pop(key, None)
                self._save()
            on_replay = getattr(self, "on_replay", None)
            if outcome is not None and callable(on_replay):
                try:
                    on_replay(replay_of, job["id"], *outcome)
                except Exception:
                    logger.warning("回放结果没有记下", exc_info=True)
            if run is not None:
                try:
                    filed = bool(on_run(dict(issue_check) if issue_check is not None else None, run))
                except Exception:
                    logger.warning("任务记录或适配检查结果没有存下", exc_info=True)
                else:
                    if filed:
                        with self.lock:
                            if job.get("issue_check") is not None:
                                job["issue_check"]["filed"] = True
                            self._save()
            log_end = logger.error if state == "error" else logger.warning if state == "waiting" else logger.info
            log_end("任务结束 · %s · 课程「%s」（%s）· %s · 状态：%s · %s",
                    pname, course_name, course_id, title, state, summary or "无")
            self.publish(dict(_job_public(job), type="job"))
            JOBS.pop(job["id"], None)

    # ------------------------------------------------------------ restarts

    def _jobs_path(self):
        directory = getattr(self.store, "directory", None)
        return Path(directory) / "jobs.json" if directory is not None else None

    def _saved(self):
        try:
            data = json.loads(self._jobs_path().read_text(encoding="utf-8"))
        except (AttributeError, OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, stopped_at=None):
        """Write the running jobs and recent history to disk. Call with self.lock held."""
        if self.closing:
            return
        now = stopped_at or time.time()
        active = [{"platform": j["platform"], "type": j["kind"], "course": j["course"], "course_name": j["course_name"],
                   # Only back-to-back restarts count toward RESUME_LIMIT (a job that brings the service down);
                   # one that has studied for a while since its last start is not a crash loop.
                   "resumes": 0 if now - (j.get("running_since") or now) > STEADY else j.get("resumes", 0),
                   # Review time still owed: its length minus what it has already played.
                   "minutes": max(0, j.get("minutes", 0) - (now - j["running_since"]) / 60 if j.get("running_since") else j.get("minutes", 0)),
                   "paused": j["state"] == "paused" or j.get("hold") == "pause", "pause_at": j.get("pause_at")}
                  # In queue order, so a restart starts them again in the order an administrator left them.
                  # A 回放's stand-in platform lives in memory only: it is not started again.
                  for j in sorted(self.jobs.values(), key=lambda j: (j["state"] != "running", _order(j)))
                  if not j.get("replay_of")]
        data = {"stopped_at": stopped_at, "saved_at": now, "active": active,
                "history": [_job_public(j) for j in self.history], "last": self.last}
        path = self._jobs_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            logger.warning("任务记录保存失败", exc_info=True)

    def save_sessions(self, *platforms):
        """Write each live client's current cookies back to the store. The platform renews them while
        they are in use, and the copy saved at sign-in may no longer work after a restart."""
        for platform in platforms or self.platforms.values():
            with self.lock:
                client = platform.client
                if client is None:
                    continue
                try:
                    if client.access_token:
                        self.store.save_session(platform.id, client)
                except Exception:  # a cookie jar changing under us, a full disk: keep the older copy
                    logger.warning("保存%s登录状态失败", platform.spec["name"], exc_info=True)

    def shutdown(self):
        """The service is stopping (usually an update): keep the running jobs on disk for resume(), then stop them."""
        self.save_sessions()
        with self.lock:
            self._save(stopped_at=time.time())
            self.closing = True
        self.stop_job(who="系统")

    def resume(self):
        """Start again the jobs a restart interrupted. Learning continues from the progress the platform
        recorded; answering and Q&A posting are left to the person, since a paper may already be in or an answer public."""
        data = self._saved()
        active = [entry for entry in data.get("active") or [] if isinstance(entry, dict) and entry.get("type") in LABEL]
        if not active:
            return
        now = time.time()
        fresh = now - (data.get("stopped_at") or data.get("saved_at") or 0) < RESUME_WINDOW
        for entry in active:
            kind = entry["type"]
            if kind == "review" and entry.get("minutes", 0) < 1:
                continue
            pause_at = entry.get("pause_at")
            pause_at = pause_at if isinstance(pause_at, (int, float)) and not isinstance(pause_at, bool) else None
            # A paused job does not run by itself, so it comes back however long the service was down;
            # so does one whose 定时暂停 came while the service was down.
            paused = (entry.get("paused") is True or (pause_at is not None and pause_at <= now)) and kind in ("study", "review")
            if kind in ("answer", "qa", "ask") or (not paused and (not fresh or entry.get("resumes", 0) >= RESUME_LIMIT)):
                self._record(entry, "stopped", INTERRUPTED)
                continue
            body = {"platform": entry.get("platform"), "type": kind, "course": entry.get("course")}
            for attempt in range(3):
                try:
                    self.start_job(body, minutes=max(1, round(entry.get("minutes", 0))),
                                   resumes=0 if paused else entry.get("resumes", 0) + 1, paused=paused,
                                   pause_at=None if paused else pause_at)
                    break
                except HttpError as exc:
                    if exc.status == 401:
                        self._record(entry, "waiting", str(exc))
                        break
                    if exc.status != 409:  # 409: the same course is already running again
                        self._record(entry, "error", str(exc))
                    break
                except Exception as exc:
                    # The platform may not answer yet right after a restart; try again shortly.
                    if attempt == 2:
                        self._record(entry, "error", str(exc) or "恢复任务失败")
                    else:
                        time.sleep(20)
        with self.lock:
            self._save()

    def _record(self, entry, state, summary):
        """A history line for a job that resume() did not start again."""
        kind = entry["type"]
        now = time.time()
        job = {"id": secrets.token_hex(4), "kind": kind, "title": LABEL[kind], "course": entry.get("course"),
               "platform": entry.get("platform"), "course_name": entry.get("course_name") or "课程",
               "state": state, "summary": summary, "started": now, "ended": now, "lines": [], "progress": {}}
        with self.lock:
            self._remember(job)
        self.publish(dict(_job_public(job), type="job"))

    def _remember(self, job):
        """Put an ended job at the top of the history and note when its course last ran. Call with self.lock held."""
        self.history.insert(0, job)
        del self.history[HISTORY:]
        if not job.get("replay_of"):  # a 回放's course is a stand-in, not one of this person's
            self.last["%s:%s" % (job["platform"], job["course"])] = job["ended"]

    def _ai(self, cancel_message, timeout=0):
        """An AI client for the configured model. With a timeout, each call may take at least that long
        and a model whose request format is known is not tested first: on a slow reasoning model the
        test is another minute the person sits waiting for."""
        config = self.store.ai_config()
        if config is None:
            raise HttpError(400, cancel_message)
        ai = AIClient(replace(config, timeout=max(int(config.timeout or 0), timeout)))
        if timeout and config.api_format != "auto":
            return ai
        try:
            ai.check_connection()
        except AIError as exc:
            ai.session.close()
            self.store.save_ai_health(config, "error", str(exc))
            raise
        self.store.save_ai_health(ai.config, "ok", previous_config=config)
        return ai

    def _study(self, platform, row, minutes, job):
        # Which study code a 智慧职教 course runs is up to the site it is on.
        site = icve.site_of(row) if platform.id == "mooc" else None
        spec = icve.SITES[site] if site else platform.spec
        client = self.client(platform)
        kwargs = {"client": icve.client_of(client, row), "course_rows": [row], "on_progress": self.progress_of(job),
                  "cancel_event": job["cancel"], "max_workers": self.store.concurrency()["study"]}
        ai = None
        captcha_ai = None
        if spec["needs_ai"]:
            ai = kwargs["activity_ai"] = self._ai("MOOC 学习会自动参与讨论和评价，请先在设置里添加 AI 模型")
        elif platform.id == "zhs":
            config = self.store.ai_config()
            if config is not None:
                captcha_ai = kwargs["captcha_ai"] = AIClient(config)
        if minutes:
            kwargs["review_minutes"] = minutes
        try:
            self._run_handler(spec["handler"], kwargs, job)
        finally:
            if ai is not None:
                ai.session.close()
            if captcha_ai is not None:
                captcha_ai.session.close()
        return "今日复习完成" if minutes else "学习完成"

    @staticmethod
    def _run_handler(handler_type, kwargs, job):
        """Run one study handler (its constructor does the studying); what it found goes with the job, also when it
        raises."""
        # Keep the partially initialized handler: constructors run the study and may raise.
        handler = handler_type.__new__(handler_type) if isinstance(handler_type, type) else None
        try:
            if handler is None:
                handler = handler_type(**kwargs)
            else:
                handler.__init__(**kwargs)
            blocked = getattr(handler, "blocked", None)
            if blocked is not None:
                raise blocked
            if isinstance(handler, CxHandler) and handler.locked_count and not handler.cancel_event.is_set():
                raise NeedsRetry("还有 %d 个章节未解锁，请在学习通确认开放后继续" % handler.locked_count)
        finally:
            findings = getattr(handler, "findings", None)
            if isinstance(findings, (list, tuple)) and findings:
                job.setdefault("findings", []).extend(findings)

    def _study_replay(self, course, job):
        """A study 回放: the real study code on the kept units. Discussions and the course rating are left out."""
        if job["platform"] == "cx":
            self._run_handler(PLATFORMS["cx"]["handler"], {
                "client": course, "course_rows": [course.row], "on_progress": self.progress_of(job),
                "cancel_event": job["cancel"], "max_workers": 1}, job)
            return "学习完成"
        self._run_handler(icve.SITES[icve.site_of(course.row)]["handler"], {
            "client": course, "course_rows": [course.row], "on_progress": self.progress_of(job),
            "cancel_event": job["cancel"], "max_workers": self.store.concurrency()["study"],
            "mp3_duration": sandbox.no_download}, job)
        return "学习完成"

    def _answer_replay(self, platform, exams, entries, job):
        """An answering 回放: the real runner hands in every kept paper on the stand-in platform, answered by this
        person's own model. Its reports and answer memory live in a scratch folder that goes with the task."""
        cancel, on_progress = job["cancel"], self.progress_of(job)
        # Do not spend a connection test or any model calls on a wholly incomplete capture.
        ai = None
        if any(not item["_replay_gap"] for _, item, _ in entries):
            ai = self._ai("请先在设置里添加 AI 模型", timeout=120)
        scratch = Path(tempfile.mkdtemp(prefix="studia-replay-"))
        try:
            workers = self.store.concurrency()["ai"]
            if platform.id == "zhs":
                runner = ZHSAnswerRunner(exams, ai, auto_submit=True, on_progress=on_progress, cancel_event=cancel,
                                         max_workers=workers, fast=True, sleep=sandbox.no_wait,
                                         fetch_images=replay_formula_images, allow_homework_images=False,
                                         memory=ZhsAnswerMemory(scratch / "zhs-answers.json"))
            else:
                runner = AnswerRunner(exams, ai, output_dir=scratch / "reports", auto_submit=True,
                                      on_progress=on_progress, max_workers=workers, cancel_event=cancel,
                                      memory=None if platform.id == "cx" else MoocAnswerMemory(scratch / "mooc-answers.json"))
            return self._answer_papers(platform, runner, entries, ai, job)
        finally:
            if ai is not None:
                ai.session.close()
            shutil.rmtree(scratch, ignore_errors=True)

    def _answer(self, platform, selected, auto_submit, job):
        cancel, on_progress = job["cancel"], self.progress_of(job)
        ai = self._ai("请先在设置里添加 AI 模型")
        try:
            workers = self.store.concurrency()["ai"]
            if platform.id == "zhs":
                runner = ZHSAnswerRunner(
                    self.client(platform), ai, auto_submit=auto_submit, on_progress=on_progress,
                    cancel_event=cancel, max_workers=workers, fast=self.answer_pace() == "fast",
                    memory=self.memory or ZhsAnswerMemory(Path(self.store.path).parent / "zhs-answers.json"))
            else:
                # No manual-answer or confirm callbacks: unanswerable papers stay unsubmitted.
                course = selected[0][0] if selected else {}  # a task answers one course's papers
                exam_api = (CxExamAPI(self.client(platform)) if platform.id == "cx" else
                            icve.SITES[icve.site_of(course)]["exams"](icve.client_of(self.client(platform), course)))
                runner = AnswerRunner(exam_api, ai, output_dir=self.reports_dir,
                                      auto_submit=auto_submit, on_progress=on_progress, max_workers=workers,
                                      cancel_event=cancel,
                                      memory=None if platform.id == "cx" else (
                                          self.mooc_memory or MoocAnswerMemory(Path(self.store.path).parent / "mooc-answers.json")))
            return self._answer_papers(platform, runner, selected, ai, job)
        finally:
            ai.session.close()

    def _answer_papers(self, platform, runner, selected, ai, job):
        """Answer the selected papers one by one with runner, telling the page how each one went."""
        cancel = job["cancel"]
        names = [(item.get("name") if platform.id == "zhs" else paper_display_name(item)) or "试卷" for _, item, _ in selected]
        # The papers up front, so the page can draw the whole answer sheet before the first one is done.
        self.progress_event(job, "begin", "AI 答题", total=len(selected), unit="份试卷",
                            papers=[{"id": _task_id(platform.id, item, category), "name": name}
                                    for (_, item, category), name in zip(selected, names)])
        done = 0
        if job.get("replay_of"):
            job["unfinished"] = []
        pname = platform.spec["name"]
        course_name = job.get("course_name") or "未知课程"
        for (course, item, category), name in zip(selected, names):
            if cancel.is_set():
                break
            if platform.id == "mooc":
                course = icve.exam_course(course)
            elif platform.id == "cx":
                identity = course.get("id") or "%s:%s" % (course.get("courseId"), course.get("clazzId"))
                course = dict(course, id=identity)
            runner.capture = None
            try:
                if job.get("replay_of") and item.get("_replay_gap"):
                    raise TaskUnavailableError(item["_replay_gap"])
                if platform.id == "cx" or icve.site_of(course) == "zjy":
                    runner.api.register(item)
                result = runner.run_paper(course, item, category)
                if platform.id == "cx":
                    raw = (runner.api._papers.get(str(item["id"]), {}).get("raw") or []
                           if isinstance(runner.api, CxExamAPI) else [])
                    encrypted = [question for question in raw if question.get("error") == "字体加密，暂无法读题"]
                    if encrypted:
                        # Questions whose font was read went on as usual; only the unreadable ones are font findings.
                        by_id = {str(question["id"]): question for question in encrypted}
                        for finding in result.get("findings") or []:
                            evidence = finding.get("evidence") or {}
                            qid = str((evidence.get("snapshot") or {}).get("id", ""))
                            if qid not in by_id and len(encrypted) < len(raw):
                                continue
                            finding.update(code="paper_error", detail="字体加密，暂无法读题",
                                           reason_key="font_decrypt_failed")
                            if qid in by_id:
                                evidence["fixture"] = {"parser": "cx.work", "question": by_id[qid]}
                        result.update(status="needs_review", message="字体加密，暂无法读题",
                                      failure_class="adaptation", answers=None)
                if platform.id == "cx" and result.get("status") == "preview":
                    runner.api.submit({"examId": item["id"],
                                       "taskExamProblemRecordList": [row["record"] for row in result["answers"]
                                                                     if row.get("record", {}).get("answer") != ""]},
                                      save_only=True)
                    result.update(status="saved", message="答案已保存到学习通草稿，未自动交卷")
            except (CaptchaRequired, CxCaptchaRequired, StudyTimeLimit) as exc:
                logger.warning("答题受阻 · %s · 课程「%s」· 试卷「%s」· %s", pname, course_name, name, exc)
                self.progress_event(job, "result", name, status="waiting")
                raise
            except TaskUnavailableError as exc:
                result = {"status": "skipped", "message": str(exc),
                          "failure_class": getattr(exc, "failure_class", "") or "eligibility"}
                if job.get("replay_of") and "需重新采集" in str(exc):
                    job.setdefault("replay_gaps", []).append((name, " ".join(str(exc).split())))
            except AIServiceError as exc:
                result = {"status": "ai_error", "message": str(exc), "stop_queue": True, "failure_class": "ai"}
            except ExamError as exc:
                result = {"status": "error", "message": str(exc), "stop_queue": isinstance(exc, ExamServiceError)}
                if getattr(exc, "findings", None):
                    result["findings"] = exc.findings
                if isinstance(exc, ExamServiceError):
                    result["failure_class"] = "transient"
            status = result["status"]
            if status == "submitted":
                if result.get("grade_pending"):
                    job["grade_pending"] = True
                for finding in result.get("findings") or ():
                    if finding.get("code") == "paper_grade":
                        job.setdefault("findings", []).append(finding)
                        logger.warning("交卷后成绩异常 · %s · %s", name, finding.get("detail"))
                if icve.site_of(course) == "zyk" and not job.get("replay_of"):
                    with self.lock:
                        platform.entries.get(job["course"], {}).pop(_task_id(platform.id, item, category), None)
            if status not in PAPER_DONE:
                log_paper = logger.error if status in ("error", "ai_error") else logger.warning
                log_paper("答题未完成 · %s · 课程「%s」· 试卷「%s」· 状态：%s · %s%s",
                          pname, course_name, name, status, result.get("message") or "无详情",
                          " · 类别：%s" % result["failure_class"] if result.get("failure_class") else "")
                # Only real gaps reach「适配上报」: deadlines, 503s, captchas and AI
                # trouble stay in the run log. A result without a class is a gap.
                if status not in ("ai_error", "waiting") and should_report_failure(result.get("failure_class")):
                    code = ("paper_skipped" if status == "skipped"
                            else "paper_unknown" if status == "submission_unknown"
                            else "paper_error")
                    kind_label = (("作业" if category == 1 else "考试") if platform.id == "zhs"
                                  else "章节测验" if platform.id == "cx" else task_type_label(item, category))
                    field_keys = (
                        ("id", "examId", "categoryId", "typeId", "questionSettingMethod", "status", "answerCount",
                         "minSubmitDuration")
                        if platform.id == "mooc"
                        else ("id", "answerCount", "frequency", "zhs")
                    )
                    fields = core.log.summarize_fields(item, keys=field_keys)
                    capture = getattr(runner, "capture", None)
                    if isinstance(capture, dict) and capture.get("questions"):
                        # The whole paper goes with the report, so a fix can be replayed against all of it.
                        if platform.id == "cx":
                            paper = runner.api._papers.get(str(item["id"]), {}) if isinstance(runner.api, CxExamAPI) else {}
                            capture = dict(capture, parser="cx.work", questions=paper.get("raw") or capture["questions"])
                        job.setdefault("captures", []).append(dict(capture, name=name, kind=kind_label, status=status))
                    runner_findings = [f for f in result.get("findings") or () if isinstance(f, dict)]
                    if runner_findings:
                        # The runner already split the paper by cause, each with its snapshot.
                        if platform.id == "cx" and isinstance(runner.api, CxExamAPI):
                            raw = runner.api._papers.get(str(item["id"]), {}).get("raw") or []
                            by_id = {str(question["id"]): question for question in raw}
                            for finding in runner_findings:
                                fixture = (finding.get("evidence") or {}).get("fixture") or {}
                                question = fixture.get("question") or {}
                                if str(question.get("id")) in by_id:
                                    fixture.update(parser="cx.work", question=by_id[str(question["id"])])
                        job.setdefault("findings", []).extend(
                            dict(f, code=f.get("code") or code, name=f.get("name") or name,
                                 kind=kind_label if platform.id == "cx" else f.get("kind") or kind_label,
                                 fields=f.get("fields") or fields)
                            for f in runner_findings)
                    else:
                        job.setdefault("findings", []).append(make_finding(
                            code,
                            name=name,
                            kind=kind_label,
                            detail=result.get("message") or status,
                            fields=fields,
                        ))
            if status == "ai_error":
                self.store.save_ai_health(ai.config, "error", result.get("message", "AI 服务失败"))
            if job.get("replay_of"):
                if status not in PAPER_DONE:  # why it didn't get through, for the 回放's note
                    details = [f["detail"] for f in result.get("findings") or ()
                               if isinstance(f, dict) and f.get("detail")]
                    reason = "；".join(details) or result.get("message") or status
                    job["unfinished"].append((name, " ".join(reason.split())))
            else:
                # Before the event: the page reads the papers again on a handed-in one, and must get its new score.
                self.courses.forget(platform, job["course"])
            self.progress_event(job, "result", name, status=status)
            if result.get("message"):
                self.publish({"type": "log", "text": f"{name}：{result['message']}", "job": job["id"],
                              "level": "error" if status in ("error", "ai_error") else ""})
            done += status in PAPER_DONE
            # A paper skipped over an old unconfirmed submission sent nothing new: the rest still run.
            if result.get("stop_queue") or (status in ("ai_error", "submission_unknown", "submitting", "paused")
                                            and not result.get("reused")):
                break
        return f"处理完成 {done}/{len(selected)} 份试卷"

    def issue_check_for(self, job_id):
        """Return the server-built sanitized post-task check for a recent job, or None."""
        job_id = str(job_id or "").strip()
        if not job_id:
            return None
        with self.lock:
            for job in self.history:
                if job.get("id") == job_id and isinstance(job.get("issue_check"), dict):
                    return dict(job["issue_check"])
        return None


class _EventLogHandler(logging.Handler):
    """Forward course and answer log lines (already redacted at the source) to the page."""

    PREFIXES = ("zhs.", "mooc.", "zyk.", "zjy.", "cx.", "core.log", "core.answer_memory", "ai.")

    def __init__(self, app=None):
        super().__init__(logging.INFO)
        self.app = app

    def emit(self, record):
        # A line belongs to the job whose thread (or a helper thread it named) logged it;
        # lines from any other thread are dropped rather than risk a leak between users.
        match = JOB_THREAD.match(record.threadName or "")
        app = JOBS.get(match[1]) if match else None
        if app is None or (self.app is not None and app is not self.app) or not record.name.startswith(self.PREFIXES):
            return
        try:
            level = "error" if record.levelno >= logging.ERROR else "warn" if record.levelno >= logging.WARNING else ""
            event = {"type": "log", "text": record.getMessage(), "level": level, "job": match[1]}
            if getattr(record, "paper_diagnostic", False):
                event["paper_diagnostic"] = record.paper_diagnostic
            app.publish(event)
        except Exception:
            pass


STATUS_TEXT = {"success": "完成", "partial": "部分完成", "skipped": "跳过", "error": "出错", "submitted": "已交卷", "saved": "已保存答案", "preview": "已生成答案", "paused": "已暂停",
               "ai_error": "AI 出错", "submission_unknown": "交卷结果未知", "waiting": "等你操作"}


def _history_line(event):
    if event["type"] == "log":
        return {"text": event.get("text", ""), "level": event.get("level", ""), "time": time.strftime("%H:%M")}
    if event.get("kind") == "result":
        status = event.get("status")
        return {"text": "%s · %s" % (event.get("name"), STATUS_TEXT.get(status, status)), "done": True,
                "level": "error" if status in ("error", "ai_error") else "", "time": time.strftime("%H:%M")}
    return None


def _track(progress, event):
    """Keep the counters the page draws a job's progress bar from, so a page opened mid-run can redraw it.
    Mirrors handleEvent() in studia.js."""
    kind, name = event.get("kind"), event.get("name") or ""
    overall = progress.get("overall")
    if kind == "begin":
        progress["overall"] = {"name": name, "total": event.get("total") or 0, "done": 0, "unit": event.get("unit")}
        if event.get("papers"):  # AI 答题: the answer sheet's rows
            progress["overall"].update(papers=event["papers"], results=[])
    elif kind == "add_total" and overall:
        overall["total"] += event.get("total") or 0
    elif kind == "result" and overall:
        overall["done"] += 1
        sub = progress.pop("sub", None) or {}
        if "results" in overall:  # how each paper ended, with the questions it got through
            overall["results"].append({"name": name, "status": event.get("status"),
                                       "done": sub.get("done") or 0, "total": sub.get("total") or 0})
        elif event.get("status") in ("partial", "error") and overall.get("study_status") != "error":
            overall["study_status"] = event["status"]
        elif event.get("status") == "skipped" and overall["total"] == 1:
            overall.setdefault("study_status", "skipped")
    elif kind in ("resources", "questions"):
        unit = event.get("unit")
        progress["sub"] = {"name": name, "done": event.get("completed") or 0, "total": event.get("total") or 0,
                           "unit": "项" if unit == "项资源" else unit}
    elif kind == "detail":
        progress["detail"] = name
    elif kind == "unit" and event.get("status") == "running":
        progress["unit"] = {"name": name, "key": event.get("key")}
    elif kind == "unit" and (progress.get("unit") or {}).get("key") == event.get("key"):
        # That unit is over; what follows (MOOC's discussion and rating) is told by "detail", not by the last unit.
        progress.pop("unit")


def _job_public(job):
    if job is None:
        return None
    data = {key: job.get(key) for key in ("id", "kind", "title", "course", "course_name", "platform", "state",
                                      "summary", "started", "ended", "running_since", "lines", "progress", "hold",
                                      "pause_at")} | {"order": _order(job)}
    if job.get("replay_of"):
        data["replay_of"] = job["replay_of"]
    if job.get("issue_check") is not None:
        data["issue_check"] = job["issue_check"]
    return data


def _hhmm(at):
    return time.strftime("%H:%M", time.localtime(at))


def _new_job(kind, title, pid, course_id, course_name, **extra):
    return {"id": secrets.token_hex(4), "kind": kind, "title": title, "course": course_id, "platform": pid,
            "course_name": course_name, "cancel": threading.Event(), "state": "queued", "summary": "",
            "started": time.time(), "ended": None, "lines": [], "progress": {}, "resumes": 0, "findings": [], **extra}


def _answer_outcome(overall):
    """Report actual paper outcomes, including papers left in the queue on an early stop."""
    results = overall["results"]
    counts = Counter(row["status"] for row in results)
    done = sum(counts[key] for key in PAPER_DONE)
    total = overall["total"]
    state = "done" if done == total else "partial" if done else "error"
    parts = [f"共 {total} 份试卷"]
    for key in PAPER_DONE:
        if counts[key]:
            parts.append(f"{STATUS_TEXT[key]} {counts[key]} 份")
    if done < len(results):
        parts.append(f"未完成 {len(results) - done} 份")
    if len(results) < total:
        parts.append(f"未开始 {total - len(results)} 份")
    return state, "，".join(parts)


def _manual_study_units(findings, marks):
    """Only flagged, unresolved tasks need attention. Normal skips include previously completed work."""
    pending = []
    for item in findings:
        if not isinstance(item, dict) or item.get("code") not in ("unknown_type", "skipped_unit", "unverified_unit"):
            continue
        # MOOC and 职教云 keep unfamiliar types even when their fallback succeeds. Match by ID, since
        # different resources in the course may have the same name.
        evidence = item.get("evidence")
        unit = evidence.get("unit") if isinstance(evidence, dict) else None
        if item["code"] == "unknown_type" and isinstance(unit, dict) and unit.get("parser") in ("mooc.unit", "zjy.unit"):
            data = unit.get("data")
            source_id = data.get("id") if isinstance(data, dict) else None
            if source_id is not None and marks.get(str(source_id)) == "done":
                continue
        pending.append(item.get("name") or "未命名任务")
    return pending


def _replay_answer_note(tally, unfinished, unstarted):
    """Fit the paper failures in a 120-character timeline note, including the one that stopped the queue."""
    if unstarted:
        tally += "，未开始 %d 份" % unstarted
    full = tally + "".join("；「%s」%s" % row for row in unfinished)
    if len(full) <= 120:
        return full
    if len(unfinished) > 2:
        tally += "，另有 %d 份未完成" % (len(unfinished) - 2)
        unfinished = [unfinished[0], unfinished[-1]]
    limit = (120 - len(tally)) // len(unfinished) - 1
    parts = [tally]
    for name, reason in unfinished:
        title = name if len(name) <= 14 else name[:13] + "…"
        detail = "「%s」%s" % (title, reason)
        parts.append(detail if len(detail) <= limit else detail[:limit - 1] + "…")
    return "；".join(parts)


def _replay_outcome(job, state, summary, findings):
    """How a finished 回放 went, for its report: (True/False/None, one plain sentence), or None when it was stopped. It got
    through when every kept paper was handed in (every kept unit handled) and the code found nothing it couldn't
    read on the way: a stand-in platform takes anything, so a finding is what tells."""
    if state == "stopped":
        return None
    failed = 0
    if job.get("kind") == "answer":
        results = ((job.get("progress") or {}).get("overall") or {}).get("results") or ()
        total = len(job.get("papers") or ())
        done = sum(1 for r in results if isinstance(r, dict) and r.get("status") in PAPER_DONE)
        tally = "%d/%d 份试卷答完" % (done, total)
    else:
        total = job.get("replay_units") or 0
        counts = job.get("unit_counts") or {}
        ignored = min(job.get("replay_ignored") or 0, total)  # not task points: nothing to study is right
        done = (counts.get("done") or 0) + (counts.get("skipped") or 0) + ignored
        failed = counts.get("failed") or 0
        tally = "%d/%d 个资源处理完" % (done, total) + ("（%d 个不是任务点）" % ignored if ignored else "")
    if state == "done" and not findings and not failed and total and done >= total:
        return True, tally
    gaps = job.get("replay_gaps") or []
    if gaps and not findings and len(gaps) + done >= total:
        note = _replay_answer_note(tally, gaps, 0) if job.get("kind") == "answer" else tally
        return None, (note + "，等待重新采集")[:120]
    found = [f for f in findings if isinstance(f, dict) and f.get("code") != "job_error"]
    if state != "done":
        note = summary or tally
    elif job.get("kind") == "answer" and job.get("unfinished"):
        unfinished = job["unfinished"]
        note = unfinished[0][1] if total == 1 else _replay_answer_note(tally, unfinished, total - len(results))
    elif found:
        first = found[0]
        # One paper: its finding already says which question; a unit or one of several papers needs its name.
        named = job.get("kind") != "answer" or total > 1
        note = ("「%s」" % first.get("name") if named and first.get("name") else "") + (first.get("detail") or first.get("label") or "")
        if len(found) > 1:
            note += " 等 %d 个问题" % len(found)
    else:
        note = tally
    return False, " ".join(str(note).split())[:120]


def _order(job):
    """A job's place in its person's queue: when it was started, unless an administrator moved it."""
    return job.get("order", job["started"])


ROUTES = [
    ("GET", r"/api/state", lambda app, m, q, b: app.state()),
    ("POST", r"/api/platforms/(\w+)/login", lambda app, m, q, b: app.login.start(m[1], b.get("here") is True)),
    ("GET", r"/api/platforms/(\w+)/login", lambda app, m, q, b: app.login.status(m[1], (q.get("id") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/logout", lambda app, m, q, b: app.login.logout(m[1])),
    ("GET", r"/api/platforms/(\w+)/courses", lambda app, m, q, b: app.courses.list(m[1])),
    ("GET", r"/api/platforms/(\w+)/units", lambda app, m, q, b: app.courses.units(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("GET", r"/api/platforms/(\w+)/qa", lambda app, m, q, b: app.qa.posts(m[1], (q.get("course") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/qa/peers", lambda app, m, q, b: app.qa.set_peers(m[1], b)),
    ("POST", r"/api/platforms/(\w+)/qa/draft", lambda app, m, q, b: app.qa.draft(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/score", lambda app, m, q, b: app.courses.score(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("GET", r"/api/platforms/(\w+)/exam-captcha", lambda app, m, q, b: app.exam_entry.captcha(m[1], (q.get("course") or [""])[0], (q.get("task") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/exam-captcha", lambda app, m, q, b: app.exam_entry.captcha_check(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/exam-location", lambda app, m, q, b: app.exam_entry.location_status(m[1], (q.get("course") or [""])[0], (q.get("task") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/exam-location", lambda app, m, q, b: app.exam_entry.location_qr(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/tasks", lambda app, m, q, b: app.courses.tasks(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("POST", r"/api/platforms/cx/homework-(preview|save|submit)", lambda app, m, q, b: app.courses.homework(m[1], b)),
    ("GET", r"/api/jobs", lambda app, m, q, b: app.jobs_state()),
    ("POST", r"/api/jobs", lambda app, m, q, b: app.start_job(b)),
    ("POST", r"/api/jobs/stop", lambda app, m, q, b: app.stop_job((b or {}).get("id"))),
    ("POST", r"/api/jobs/(pause|continue|move|timer)", lambda app, m, q, b: app.act_job(m[1], str((b or {}).get("id", "")), b)),
    ("GET", r"/api/settings", lambda app, m, q, b: app.preferences.public()),
    ("POST", r"/api/settings/models", lambda app, m, q, b: app.preferences.add_model(b)),
    ("POST", r"/api/settings/models/activate", lambda app, m, q, b: app.preferences.activate_model(b)),
    ("POST", r"/api/settings/models/([\w-]+)", lambda app, m, q, b: app.preferences.update_model(m[1], b)),
    ("POST", r"/api/settings/models/([\w-]+)/delete", lambda app, m, q, b: app.preferences.delete_model(m[1])),
    ("POST", r"/api/settings/models/([\w-]+)/test", lambda app, m, q, b: app.preferences.test_model(m[1])),
    ("POST", r"/api/settings/concurrency", lambda app, m, q, b: app.preferences.save_concurrency(b)),
    ("POST", r"/api/settings/pace", lambda app, m, q, b: app.preferences.save_pace(b)),
    ("POST", r"/api/settings/issue-report", lambda app, m, q, b: app.preferences.save_issue_report(b)),
]


class Reply:
    """A response other than plain JSON 200: custom status, headers or content type."""

    def __init__(self, body, status=200, headers=None, content_type="application/json; charset=utf-8"):
        self.body, self.status, self.headers, self.content_type = body, status, headers or {}, content_type


NOT_HANDLED = object()


class LocalAccess:
    """One person on this machine: loopback host names and a random token in the URL it prints."""

    mode = "local"

    def __init__(self, app, port):
        self.app = app
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def host_ok(self, host):
        # DNS rebinding: only our own host names; cross-site calls lack the token.
        return host in self.allowed_hosts

    def headers(self):
        return {}

    def public(self, request, method, path, query, body):
        if method == "GET" and path == "/api/mode":
            return {"mode": self.mode}
        return NOT_HANDLED

    def authorize(self, request, method, query):
        token = request.headers.get("X-Studia-Token") or (query.get("t") or [""])[0]
        if not hmac.compare_digest(token.encode(), self.app.token.encode()):
            raise HttpError(403, "访问令牌无效，请从终端给出的地址打开 Studia")
        return {"app": self.app}

    def private(self, request, method, path, query, body, ctx):
        return NOT_HANDLED

def static_build():
    """Changes whenever a file the page loads changes; an open page that no longer matches reloads itself."""
    files = sorted(f for f in STATIC.rglob("*") if f.is_file())  # app/ holds the script's modules
    stamp = "".join("%s:%x:%x;" % (f.relative_to(STATIC).as_posix(), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    return hashlib.sha1(stamp.encode()).hexdigest()[:12]


# Open event streams one person may hold (tabs, devices); a new one beyond this ends their oldest.
STREAMS_PER_PERSON = 6
STREAMS_LOCK = threading.Lock()
STREAM_PING = 15  # seconds between pings, and between checks that the session behind a stream still holds


# Files the page names with "?v=<build>": that URL never changes content, so browsers may keep it for good.
VERSIONED = ("studia.js", "studia.css", "theme.js")
MODULES = STATIC / "app"  # the modules studia.js imports; they are cached the same way
# A script served as "?v=<build>" gets the same "?v=<build>" on its imports of sibling modules, so one page load reads
# one build throughout (a module loaded under two URLs would run twice, each with its own state).
MODULE_IMPORT = re.compile(rb'(\b(?:import|from)\s*)"(\.{1,2}/[\w./-]+\.js)"')
BUILD_NAME = re.compile(r"[\w-]{1,64}")  # what may be written into a script as a build: no quotes, no backslashes
_gzipped = {}  # (path, etag) -> compressed body; the bundle is a handful of files, so this stays small


def gzipped(key, body):
    """The gzip form of a static file, compressed once per version (the script alone shrinks from ~190 KB to ~60 KB)."""
    if key not in _gzipped:
        if len(_gzipped) > 64:
            _gzipped.clear()
        packer = zlib.compressobj(9, zlib.DEFLATED, 31)  # wbits 31: a gzip header, which every browser accepts
        _gzipped[key] = packer.compress(body) + packer.flush()
    return _gzipped[key]


class StudiaServer(ThreadingHTTPServer):
    """The web server: a thread per connection, and room for a burst of new connections."""
    # socketserver listens with a backlog of 5. A burst of new connections (a page load from a few people at once,
    # a proxy opening several) overflows it, and Linux then drops the handshake, so the browser waits a second to
    # try again, or resets the connection.
    request_queue_size = 128


def make_handler(access):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Studia"

        def version_string(self):
            return self.server_version  # not "Studia Python/3.x.y": the interpreter version is nobody's business
        # Keep-alive: behind a proxy every request otherwise pays a fresh TCP + TLS handshake.
        protocol_version = "HTTP/1.1"
        timeout = 30  # a stalled client cannot pin a worker thread forever

        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            headers = dict(access.headers(), **(extra or {}))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", headers.pop("Cache-Control", "no-store"))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in headers.items():
                if isinstance(value, (list, tuple)):
                    for item in value:
                        self.send_header(key, item)
                else:
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _reply(self, result):
            if isinstance(result, Reply):
                body = result.body if isinstance(result.body, (bytes, dict, list)) else str(result.body).encode("utf-8")
                return self._send(result.status, body, result.content_type, result.headers)
            return self._send(200, result)

        def _body(self):
            raw = (self.headers.get("Content-Length") or "0").strip()
            # "-1" would read to the end of the stream (past every size limit); chunked bodies are not read at all.
            # Either way the rest of the connection can't be trusted, so it closes after the answer.
            if not raw.isdigit() or self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                raise HttpError(400, "请求格式不正确")
            length = int(raw)
            if length > 64 * 1024:
                self.close_connection = True  # the unread body would be parsed as the next request
                raise HttpError(413, "请求过大")
            if not length:
                return {}
            # JSON only. A form or text/plain post is one any other site can make a browser send without asking
            # (no CORS preflight), e.g. to sign a visitor into the attacker's account.
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                self.close_connection = True
                raise HttpError(415, "请求格式不正确")
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                raise HttpError(400, "请求格式不正确")
            if not isinstance(body, dict):
                raise HttpError(400, "请求格式不正确")
            return body

        def _static(self, path, query=None):
            target = (STATIC / (path.lstrip("/") or "index.html")).resolve()
            if STATIC not in target.parents or not target.is_file() or target.name == "mock.js":
                raise HttpError(404, "not found")
            # Revalidate instead of downloading the script and styles again on every visit.
            stat = target.stat()
            etag = '"%x-%x"' % (stat.st_mtime_ns, stat.st_size)
            # The page names the build in its script URL, so it changes when any file it loads does.
            build = static_build() if target.name == "index.html" else None
            if build:
                etag = '"%s"' % build
            versioned = (target.parent == STATIC and target.name in VERSIONED) or target.parent == MODULES
            version = (query or {}).get("v", [""])[0]
            version = version if versioned and BUILD_NAME.fullmatch(version) else ""
            stamped = version and target.suffix == ".js"  # its imports carry the build it was asked for
            if stamped:
                etag = etag[:-1] + "-" + version + '"'
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            text = content_type.startswith("text/") or target.suffix in (".js", ".json", ".svg")
            packed = text and stat.st_size > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if packed:  # each encoding is its own representation, with its own tag
                etag = etag[:-1] + '-gz"'
            # "?v=<build>" names this exact version (the page put it there), so it can be cached without asking again;
            # a stale or missing version is revalidated as before.
            cache = "no-cache"
            if version and version == static_build():
                cache = "public, max-age=31536000, immutable"
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                if text:
                    self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
            body = target.read_bytes()
            if build:  # the script reads its build from its own URL; the new URL also skips any stale cache
                for name in (n.encode() for n in VERSIONED):
                    body = body.replace(b'"%s"' % name, b'"%s?v=%s"' % (name, build.encode()))
            if stamped:
                body = MODULE_IMPORT.sub(lambda m: b'%s"%s?v=%s"' % (m[1], m[2], version.encode()), body)
            if content_type.startswith("text/") or target.suffix == ".js":
                content_type = ("text/javascript" if target.suffix == ".js" else content_type) + "; charset=utf-8"
            headers = {
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; "
                                           "img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self'; "
                                           "connect-src 'self'; frame-ancestors 'none'",
                "ETag": etag, "Cache-Control": cache,
            }
            if text:
                headers["Vary"] = "Accept-Encoding"
            if packed:
                body = gzipped((str(target), etag), body)
                headers["Content-Encoding"] = "gzip"
            self._send(200, body, content_type, headers)

        def _events(self, ctx):
            app, alive = ctx["app"], ctx.get("alive") or (lambda: True)
            subscriber = queue.Queue(maxsize=500)
            subscriber.opened, subscriber.evicted, subscriber.missed = time.monotonic(), False, False
            with STREAMS_LOCK:
                # A few tabs per person; opening more ends the oldest instead of holding threads without limit.
                # That tab is told why, so it waits until it is looked at again instead of reconnecting at once
                # (and ending the next oldest, round and round).
                streams = sorted((q for q in list(app.subscribers) if not getattr(q, "evicted", False)),
                                 key=lambda q: getattr(q, "opened", 0))
                for stale in streams[:max(0, len(streams) - (STREAMS_PER_PERSON - 1))]:
                    stale.evicted = True
                    try:
                        stale.put_nowait({"type": "evicted"})
                    except queue.Full:
                        pass
                app.subscribers.add(subscriber)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-transform")
                # Nginx buffers proxied responses by default: events then reached the page in batches, or not at all.
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")  # no length: the stream ends when the socket does
                self.end_headers()
                checked = time.monotonic()
                while not subscriber.evicted:
                    # Signed out, reset or disabled since the stream opened: stop sending this person's events.
                    if time.monotonic() - checked >= STREAM_PING:
                        checked = time.monotonic()
                        if not alive():
                            break
                    try:
                        event = subscriber.get(timeout=STREAM_PING)
                        chunk = "data: %s\n\n" % json.dumps(event, ensure_ascii=False)
                    except queue.Empty:
                        # A real message, not an SSE comment, so the page can tell a live stream from a dead one.
                        chunk = 'data: {"type": "ping"}\n\n'
                    if subscriber.missed:  # events were dropped while this tab wasn't reading: it reads the state again
                        subscriber.missed = False
                        chunk += 'data: {"type": "missed"}\n\n'
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.subscribers.discard(subscriber)

        def _dispatch(self, method):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                if not access.host_ok(self.headers.get("Host")):
                    raise HttpError(403, "不允许用这个地址访问。服务器模式请把 STUDIA_PUBLIC_URL 设成浏览器地址栏里的地址"
                                         "（协议、域名或 IP、端口都要一致），然后重启。")
                if method == "POST" and self.headers.get("Sec-Fetch-Site") == "cross-site":
                    raise HttpError(403, "不接受来自其他网站的请求")
                body = self._body() if method == "POST" else {}
                result = access.public(self, method, url.path, query, body)
                if result is not NOT_HANDLED:
                    return self._reply(result)
                if not url.path.startswith("/api/"):
                    if method != "GET":
                        raise HttpError(405, "method not allowed")
                    return self._static(url.path, query)
                ctx = access.authorize(self, method, query)
                set_request_owner(ctx["app"].owner)
                if method == "GET" and url.path == "/api/events":
                    return self._events(ctx)
                result = access.private(self, method, url.path, query, body, ctx)
                if result is not NOT_HANDLED:
                    return self._reply(result)
                for route_method, pattern, handler in ROUTES:
                    match = re.fullmatch(pattern, url.path)
                    if route_method == method and match:
                        return self._reply(handler(ctx["app"], match, query, body))
                raise HttpError(404, "not found")
            except HttpError as exc:
                if exc.status >= 500 or (exc.status >= 400 and url.path.startswith(("/api/platforms/", "/api/jobs")) and exc.status != 401):
                    logger.warning("网页接口返回 %s · %s %s · %s", exc.status, method, url.path, exc)
                self._send(exc.status, {"error": str(exc)})
            except (PlatformUnavailable, ZHSError) as exc:
                logger.warning("网页接口平台异常 · %s %s · %s", method, url.path, exc)
                self._send(502, {"error": str(exc) or "平台暂时无法访问"})
            except (CaptchaRequired, CxCaptchaRequired) as exc:  # a read hit the platform's verification wall
                logger.warning("网页接口需要验证 · %s %s · %s", method, url.path, exc)
                self._send(409, {"error": str(exc) or "平台要求人工验证，请到平台处理后重试"})
            except RequestRateLimited as exc:
                logger.warning("网页接口限流 · %s %s · %s", method, url.path, exc)
                self._send(503, {"error": str(exc)})
            except AIError as exc:  # e.g. drafting questions: the model timed out or the key was refused
                logger.warning("网页接口 AI 异常 · %s %s · %s", method, url.path, exc)
                self._send(502, {"error": str(exc)})
            except AuthenticationExpired:
                self._send(401, {"error": "登录已过期，请重新登录"})
            except Exception:
                logger.exception("网页接口出错：%s %s", method, url.path)
                self._send(500, {"error": "Studia 内部错误，详情见日志"})
            finally:
                set_request_owner(None)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def serve(port=0, open_browser=True, store=None):
    app = Studia(store)
    logging.getLogger().addHandler(_EventLogHandler(app))
    server = StudiaServer(("127.0.0.1", port), None)
    server.daemon_threads = True
    server.RequestHandlerClass = make_handler(LocalAccess(app, server.server_address[1]))
    url = "http://127.0.0.1:%d/?t=%s" % (server.server_address[1], app.token)
    print("Studia 网页版已启动：%s" % url)
    print("只有本机能访问；按 Ctrl+C 退出。")
    if open_browser:
        webbrowser.open(url)
    threading.Thread(target=app.resume, daemon=True, name="studia-resume").start()
    threading.Thread(target=keep_passports, args=(lambda: [app],), daemon=True, name="studia-keepalive").start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
        drain()
        server.server_close()


def keep_passports(apps, interval=KEEPALIVE, first=60, stop=None):
    """Every interval (the first time after `first` seconds, so a fresh deploy shows its state soon), touch the
    sign-in centre for everyone the apps() callable returns. Runs until stop is set; one person's error is logged
    and the rest carry on."""
    stop = stop or threading.Event()
    wait = first
    while not stop.wait(wait):
        for app in apps():
            try:
                app.keep_passport()
            except Exception:
                logger.warning("智慧树登录中心保活出错", exc_info=True)
        wait = interval


def drain(timeout=20):
    """Give stopping jobs a moment to finish their last request, e.g. saving how far a video got."""
    deadline = time.monotonic() + timeout
    while JOBS and time.monotonic() < deadline:
        time.sleep(0.2)
