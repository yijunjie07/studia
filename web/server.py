"""Local web interface: a 127.0.0.1-only HTTP server for every supported platform."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import queue
import random
import re
import secrets
import socket
import threading
import time
import webbrowser
import zlib
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from concurrent.futures import Future, ThreadPoolExecutor

import core.log
from mooc.api import AIMoocApi
from mooc.exam_api import ExamAPI, ExamError, ExamServiceError, TaskUnavailableError
from mooc.export_questions import paper_display_name, paper_exam_id
from mooc.main import AIMoocHandler, course_units as mooc_units
from ai.client import AIClient, AIConfig, AIError, AIServiceError
from ai.runner import AnswerRunner
from core.api_client import RequestRateLimited
from core.concurrency import INTERACTIVE_WORKERS
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.issue_check import build_issue_check, make_finding, should_report_failure
from mooc.oauth_login import oauth_login
from core.settings import DEFAULT_PROFILE_ID, SettingsError, SettingsStore
from core.task_capabilities import task_availability, task_type_label
from core.task_metrics import completion_with_score, score_text
from zhs.answer import ZHSAnswerRunner, catalog, exam_entry_check
from zhs.api import CaptchaRequired, StudyTimeLimit, ZHSApi, ZHSError, course_offers
from zhs.main import ZHSHandler, course_units as zhs_units
from zhs.memory import AnswerMemory
from zhs.qa import ANSWER_CAP, ASK_PACE, DAILY_ANSWERS, DAILY_ANSWERS_FULL, DAILY_QUESTIONS, QA_PACE, QUESTION_CAP, REFERENCE_ANSWERS, \
    MAX_QUESTION, QaBridge, _clean_question, answer_questions, publish_questions, qa_room, question_flaw, write_questions
from ai.memory import MoocAnswerMemory

STATIC = Path(__file__).resolve().parent / "static"
REVIEW_MINUTES = 30
QR_REFRESHES = 5
QR_WATCH = 15 * 60  # how long the server keeps checking a code nobody is polling
QR_TABS = 3  # QR codes kept open per platform: one per tab or device showing the login page
HISTORY = 20
# Jobs one person runs at once (an administrator can change it in hosted mode); more wait in line.
MAX_JOBS = 4
# ponytail: running plus waiting jobs per person, so one browser cannot pile up threads.
MAX_PENDING = 20
# The platform's unit and paper lists take seconds to tens of seconds; reuse them for a while.
CACHE_TTL = 600
# A list with a paper the student must open on the platform first (智慧树's exams) can change any moment.
WAITING_TTL = 30
LABEL = {"study": "自动学习", "review": "每日复习", "answer": "AI 答题", "qa": "问答区答题", "ask": "问答区提问"}
# Jobs that play course content conflict with each other; answering is separate.
# Answering the board and asking on it are separate lines, so drafting questions never waits out an answering run.
GROUP = {"study": "learn", "review": "learn", "answer": "answer", "qa": "qa", "ask": "ask"}
QA_POSTS = 300  # posts kept per account for the web list
PEER_ANSWERS = 5  # a question with 5 valid answers earns its asker the point; more from us adds nothing
PEER_DELAY = 30 * 60  # seconds a classmate's question waits before people here answer it
PEERS_MARKER = "qa-peers.on"  # present while the person takes part in 站内互答
# How often the Zhihuishu sign-in centre is touched for everyone signed in (Studia.keep_passport). Its ticket
# lapses two hours after last use, taking the Q&A board with it; touching it inside that window keeps it.
KEEPALIVE = 50 * 60
# ...but never past eight hours from the scan: in the keep-alive logs every ticket still held at 7.7–7.9 hours and
# was gone by 8.5–8.8, touched or not (the sign-in centre's defaults: two hours idle, eight at most). Studying
# carries on; the Q&A board needs a fresh scan after this.
PASSPORT_TTL = 8 * 3600
# Set while the sign-in centre says this person's ticket is gone: only a fresh scan brings the Q&A board back, and
# nothing else tells them (studying carries on), so the page asks for one.
PASSPORT_LAPSED = "zhs_passport_lapsed"
DRAFT_TIMEOUT = 300  # reasoning models take one to two minutes to write a single question
# Running job id -> its Studia app. A job thread is named "studia-job-<id>" and passes that
# name on to the helper threads it starts, so a log line can be traced back to its job.
JOBS = {}
# Restarts (an update): jobs that were running are written next to the settings and resumed on the
# next start if it comes within the hour; each job is resumed at most a few times in a row.
RESUME_WINDOW = 3600
RESUME_LIMIT = 3
STEADY = 600  # seconds a resumed job must run before its resume count starts over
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

# Order is the sidebar order. "answer"/"review" mark what the web UI can run today.
PLATFORMS = {
    "mooc": {"name": "MOOC", "short": "MOOC", "login": "browser", "api": AIMoocApi,
             "handler": AIMoocHandler, "units": mooc_units, "answer": True, "review": False, "needs_ai": True},
    "zhs": {"name": "智慧树", "short": "智慧树", "login": "qr", "api": ZHSApi,
            "handler": ZHSHandler, "units": zhs_units, "answer": True, "review": True, "qa": True, "needs_ai": False},
}


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def key_hint(key):
    key = key or ""
    return (key[:3] + "…" + key[-4:]) if len(key) > 10 else "已保存"


class Platform:
    """One platform account: its client, cached courses and an in-flight login."""

    def __init__(self, pid):
        self.id = pid
        self.spec = PLATFORMS[pid]
        self.client = None
        self.rows = []
        self.entries = {}
        # (kind, course id) -> (time, value) for the slow unit and paper lists.
        self.cache = {}
        self.score_reads = {}
        self.cache_lock = threading.Lock()
        # Bumped whenever a job drops cached lists: a read begun before then may have seen the platform from
        # before the job's change, so it is answered but not kept.
        self.epoch = 0
        self.login = None
        # QR login id -> {"client", "qr", "refreshes"}. Each page showing a code polls its own: with one
        # shared code, a second tab starting over swapped the code out under the first, whose scans then
        # never registered and people scanned again and again.
        self.qr = {}
        self.qr_done = None  # the code that signed in, for its page coming back after the server finished it
        self.lapsed = False  # the saved login was deleted as expired, so the page says why it asks to sign in again
        self.captcha = {}  # exam task id -> the key of the entry picture code last shown for it
        self.entry_checked = {}  # exam task id -> when it last passed exam_entry_check, so a new picture skips it

    def public(self, logged_in, rescan=False, rescan_at=None):
        spec = self.spec
        return {"id": self.id, "name": spec["name"], "short": spec["short"], "login": spec["login"],
                "logged_in": logged_in, "lapsed": self.lapsed, "rescan": rescan, "rescan_at": rescan_at,
                "features": {"answer": spec["answer"], "review": spec["review"], "qa": bool(spec.get("qa"))}}


class Studia:
    """All state behind the web UI; one running job at a time across platforms."""

    def __init__(self, store=None, oauth=oauth_login, *, reports_dir="ai_results", oauth_url=None, memory=None, mooc_memory=None,
                 job_limit=None, zhs_parallel=None, answer_pace=None, issue_report=None, on_issue_check=None, peers=None, on_job=None):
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
        # Hosted mode: silently feed post-task adaptation findings into the site-wide radar.
        self.on_issue_check = on_issue_check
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
        saved = self._saved()
        self.history = saved.get("history", [])[:HISTORY]
        # When each course last ran ("platform:course" -> time). The history keeps only the last HISTORY jobs
        # across every course, so a course left alone a while lost its "上次" line on the course cards.
        self.last = saved.get("last") or {}
        for job in self.history:  # newest first; fills it in from files written before it existed
            self.last.setdefault("%s:%s" % (job["platform"], job["course"]), job.get("ended") or job.get("started"))
        # Set while the service shuts down: what was running stays on disk for resume().
        self.closing = False
        self.subscribers = set()

    # ------------------------------------------------------------ events

    def publish(self, event):
        job = self.jobs.get(event.get("job"))
        if job is not None and event.get("type") in ("log", "progress"):
            line = _history_line(event)
            if line:
                job["lines"].insert(0, line)
                del job["lines"][60:]
        if job is not None and event.get("type") == "progress":
            _track(job.setdefault("progress", {}), event)
            if event.get("kind") == "unit" and event.get("status") != "running":
                self._mark_unit(job, event.get("key"), event.get("status"))
        for subscriber in list(self.subscribers):
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                pass
        if event.get("type") == "job" and self.on_job:
            self.on_job()

    def _mark_unit(self, job, unit_id, unit_state):
        """Carry a finished unit into the cached grid. The cache holds the platform's answer from when the job
        began, so a page reloaded mid-run showed every unit learned since then as not started again."""
        platform = self.platforms.get(job["platform"])
        hit = platform and platform.cache.get(("units", job["course"]))
        for chapter in (hit[1] if hit else []):
            for unit in chapter.get("units", []):
                if unit.get("id") == unit_id:
                    unit["state"] = unit_state

    def progress_of(self, job):
        """The on_progress callback for one job's business code."""
        return lambda event: self.publish(dict(asdict(event), type="progress", job=job["id"]))

    def progress_event(self, job, kind, name, *, total=None, status="", unit="项", **extra):
        self.publish({"type": "progress", "kind": kind, "name": name, "total": total,
                      "status": status, "unit": unit, "completed": None, "job": job["id"], **extra})

    # ------------------------------------------------------------ state

    def platform(self, pid):
        platform = self.platforms.get(pid)
        if platform is None:
            raise HttpError(404, "不支持这个平台")
        return platform

    def logged_in(self, platform):
        return platform.client is not None or bool(self.store.session(platform.id))

    def state(self):
        return {"platforms": [p.public(self.logged_in(p), *self.passport(p)) for p in self.platforms.values()],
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
                platform.score_reads = {}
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
                return bool(client.signed_in())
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

    def login_start(self, pid, here=False):
        platform = self.platform(pid)
        with self.lock:
            if platform.spec["login"] == "qr":
                client = platform.spec["api"]()
                qr_token, image = client.login_qr()
                qid = secrets.token_hex(6)
                platform.qr[qid] = {"client": client, "qr": qr_token, "refreshes": 0}
                threading.Thread(target=self._qr_watch, args=(platform, qid), daemon=True).start()
                for old in list(platform.qr)[:-QR_TABS]:
                    platform.qr.pop(old)["client"].close()
                logger.info("%s%s 出了登录二维码（%d 个页面在等扫码）", self.who(), platform.spec["name"], len(platform.qr))
                return {"qr": _data_url(image), "id": qid}
            if self.oauth_url is not None:
                platform.login = {"status": "waiting", "message": "请在职教云页面完成登录，完成后会自动回到这里"}
                return {"status": "waiting", "message": platform.login["message"], "open": self.oauth_url(pid, here)}
            if platform.login and platform.login.get("status") == "waiting":
                return {"status": "waiting", "message": "已在浏览器打开登录页"}
            platform.login = {"status": "waiting", "message": "已在浏览器打开职教云登录页，登录完成后会自动回到这里"}
            threading.Thread(target=self._browser_login, args=(platform,), daemon=True).start()
            return {"status": "waiting", "message": platform.login["message"]}

    def _browser_login(self, platform):
        token = self.oauth(timeout=300)
        if not token:
            platform.login.update(status="failed", message="登录失败或超时，请重试")
            return
        self.finish_browser_login(platform.id, token)

    def finish_browser_login(self, pid, token):
        platform = self.platform(pid)
        if platform.login is None:
            platform.login = {"status": "waiting", "message": ""}
        state = platform.login
        try:
            client = platform.spec["api"](token=token)
            if not client.access_token:
                raise PlatformUnavailable("未获取有效的平台登录状态，请重试")
            client.my_course_list(page_size=9999, strict=True)
            self.drop(platform)
            platform.client = client
            self.store.save_session(platform.id, client)
            state.update(status="done", message="登录成功")
            logger.info("%s%s 登录成功", self.who(), platform.spec["name"])
            self.publish({"type": "account"})
        except Exception as exc:
            logger.exception("%s%s 浏览器登录失败", self.who(), platform.spec["name"])
            state.update(status="failed", message=str(exc) or "登录失败")

    def login_status(self, pid, qid=""):
        platform = self.platform(pid)
        with self.lock:
            if platform.spec["login"] == "browser":
                login = platform.login
                if login is not None and login["status"] == "done" and not self.logged_in(platform):
                    login = platform.login = None  # an earlier login's result, signed out since (logout, expiry)
                if login is None:
                    raise HttpError(409, "请先开始登录")
                if login["status"] != "waiting":
                    platform.login = None
                return {"status": login["status"], "message": login["message"]}
            return self._qr_check(platform, qid)

    def _qr_watch(self, platform, qid):
        # One phone: save the code, go scan it in the 知到 App, come back. The page is frozen (or reloaded) the
        # whole time, so the server takes the confirmation itself before its one-time password lapses.
        deadline = time.time() + QR_WATCH
        while time.time() < deadline:
            time.sleep(2)
            with self.lock:
                if qid not in platform.qr:  # finished, or a newer page took its place
                    return
                if self._qr_check(platform, qid, watching=True)["status"] in ("done", "failed"):
                    return

    def _qr_check(self, platform, qid, watching=False):
        """Called under self.lock, by the page's poll and by _qr_watch."""
        pid, name = platform.id, platform.spec["name"]
        login = platform.qr.get(qid)
        if login is None:  # a newer page took its place, or it already finished
            if qid and qid == platform.qr_done and platform.client is not None:
                return {"status": "done", "message": "登录成功"}
            return {"status": "failed", "message": "这个二维码已失效，请点击刷新"}
        try:
            result = login["client"].login_qr_status(login["qr"])
        except PlatformUnavailable as exc:
            return {"status": "waiting", "message": str(exc)}
        status = result.get("status")
        if watching and status != 1:  # expiry, refresh and cancel are the page's to show
            return {"status": "waiting", "message": ""}
        if status == -1:
            return {"status": "waiting", "message": "等待扫码"}
        if status == 0:
            return {"status": "scanned", "message": "已扫码，请在手机上确认登录"}
        if status == 1:
            client = platform.qr.pop(qid)["client"]
            started = time.monotonic()
            try:
                client.finish_qr_login(result.get("oncePassword", ""))
            except Exception as exc:  # 手机上已确认，但换登录状态失败：说出来，别让页面一直转
                logger.exception("%s%s 扫码已确认，但登录没完成", self.who(), name)
                client.close()
                return {"status": "failed", "message": "扫码已确认，但登录没完成（%s），请刷新二维码重试" % (str(exc) or "平台没响应")}
            for other in platform.qr.values():  # the other pages' codes are moot now
                other["client"].close()
            platform.qr.clear()
            platform.qr_done = qid
            self.drop(platform)
            platform.client = client
            self.store.save_session(platform.id, client)
            logger.info("%s%s 扫码登录成功（换登录状态 %.1f 秒）", self.who(), name, time.monotonic() - started)
            if pid == "zhs":  # a scan hands out a new ticket; its eight hours count from here
                self.store.set("zhs_signed_in_at", time.time())
                self.store.set(PASSPORT_LAPSED, None)
            self.publish({"type": "account"})  # other tabs and devices pick up the login
            # The exam session is set up while the fresh ticket still works, but after the page is told: its
            # redirects took a second or more that people sat watching the code.
            threading.Thread(target=self._exam_sso, args=(platform, client), name="exam-sso", daemon=True).start()
            return {"status": "done", "message": "登录成功"}
        if status == 2:
            login["refreshes"] += 1
            if login["refreshes"] > QR_REFRESHES:
                platform.qr.pop(qid)["client"].close()
                return {"status": "failed", "message": "二维码多次过期，请点击刷新"}
            login["qr"], image = login["client"].login_qr()
            return {"status": "refreshed", "message": "二维码已过期，已自动刷新", "qr": _data_url(image)}
        if status == 3:
            platform.qr.pop(qid)["client"].close()
            logger.info("%s%s 在手机上取消了扫码登录", self.who(), name)
            return {"status": "failed", "message": "已在手机上取消登录"}
        return {"status": "waiting", "message": ""}

    def _exam_sso(self, platform, client):
        try:
            client.shared_exam_sso()
        except (AuthenticationExpired, PlatformUnavailable, ZHSError):
            logger.warning("考试会话初始化失败，进入共享课试卷时将重新尝试")
            return
        except Exception:  # signed out (client closed) or replaced meanwhile
            logger.warning("考试会话初始化失败，进入共享课试卷时将重新尝试", exc_info=True)
            return
        if platform.client is client:  # keep its cookies, so a restart still finds the exam session
            self.save_sessions(platform)

    def logout(self, pid):
        platform = self.platform(pid)
        with self.lock:  # under the lock so save_sessions() cannot write the old cookies back in between
            self.drop(platform)
            self.store.clear_session(pid)
            if pid == "zhs":
                self.store.set(PASSPORT_LAPSED, None)
                self.store.set("zhs_signed_in_at", None)
        logger.info("%s%s 退出登录", self.who(), platform.spec["name"])
        self.publish({"type": "account"})
        return {}

    # ------------------------------------------------------------ courses

    def courses(self, pid):
        platform = self.platform(pid)
        client = self.client(platform)
        try:
            result = client.my_course_list(page_size=9999, strict=True) if pid != "zhs" else client.my_course_list()
        except AuthenticationExpired:
            raise self.expire(platform)
        rows = result.get("rows") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise PlatformUnavailable("课程列表读取失败，请稍后重试")
        shares = self._score_shares(platform, client, rows)
        with self.lock:
            platform.rows = rows
        return {"courses": [_course(pid, row, shares.get(_course_id(pid, row))) for row in rows]}

    def _score_shares(self, platform, client, rows):
        """Each shared course's assessment rule (course id -> shares), read side by side and kept a while.
        A course whose rule cannot be read is left out, so it keeps the platform's features."""
        shared = [row for row in rows if (row.get("zhs") or {}).get("kind") == "shared"]

        def read(row):
            z = row["zhs"]
            try:
                return self._cached(platform, ("shares", z["courseId"]), False,
                                    lambda: client.score_shares(z["courseId"], z["recruitId"]))
            except AuthenticationExpired:
                raise
            except Exception as exc:
                logger.info("读不到「%s」的考核规则：%s", row.get("courseName"), exc)
                return None

        if not shared:
            return {}
        with ThreadPoolExecutor(min(len(shared), INTERACTIVE_WORKERS)) as pool:
            found = list(pool.map(read, shared))
        return {_course_id(platform.id, row): value for row, value in zip(shared, found) if value is not None}

    def score(self, pid, course_id, fresh=False):
        """One shared course's earned points per share (the 成绩分析 page), read when its page opens."""
        platform = self.platform(pid)
        row = self.find_row(platform, course_id)
        z = row.get("zhs") or {}
        if pid != "zhs" or z.get("kind") != "shared":
            raise HttpError(400, "这门课没有考核得分可读")
        client = self.client(platform)
        try:
            return {"earned": self._cached(platform, ("earned", z["courseId"]), fresh,
                                           lambda: client.score_earned(z["courseId"], z["recruitId"]))}
        except AuthenticationExpired:
            raise self.expire(platform)

    def find_row(self, platform, course_id):
        if not platform.rows:
            self.courses(platform.id)
        for row in platform.rows:
            if _course_id(platform.id, row) == course_id:
                return row
        raise HttpError(404, "没有找到这门课程，请刷新课程列表")

    def _cached(self, platform, key, fresh, load):
        with platform.cache_lock:
            hit = platform.cache.get(key)
            if hit and not fresh and time.time() - hit[0] < CACHE_TTL:
                return hit[1]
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
        with platform.cache_lock:
            if (pending is None or platform.score_reads.get(key) is pending) and platform.epoch == epoch:
                platform.cache[key] = (time.time(), value)
            if pending:
                if platform.score_reads.get(key) is pending:
                    del platform.score_reads[key]
                pending.set_result(value)
        return value

    def tasks(self, pid, course_id, fresh=False):
        platform = self.platform(pid)
        if not platform.spec["answer"]:
            raise HttpError(400, "%s 的网页版答题还在接入中，请先用终端版" % platform.spec["name"])
        row = self.find_row(platform, course_id)
        with platform.cache_lock:
            hit = platform.cache.get(("tasks", course_id))
        if hit and time.time() - hit[0] >= WAITING_TTL and any(t.get("waiting") for t in hit[1][1]):
            fresh = True
        listed, result = self._cached(platform, ("tasks", course_id), fresh, lambda: self._read_tasks(platform, row))
        with self.lock:
            platform.entries[course_id] = listed
        return {"tasks": result}

    def _read_tasks(self, platform, row):
        pid = platform.id
        client = self.client(platform)
        try:
            entries = catalog(client, row) if pid == "zhs" else _mooc_catalog(client, row)
        except AuthenticationExpired:
            raise self.expire(platform)
        except CaptchaRequired as exc:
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
            name = (item.get("name") if pid == "zhs" else paper_display_name(item)) or "未命名试卷"
            kind_label = "作业" if pid == "zhs" and category == 1 else "考试" if pid == "zhs" else task_type_label(item, category)
            status_label = ("已提交" if done else availability.label or ("未开考" if item.get("_start") else None)
                            or STATUS_LABEL.get(item.get("_completion_status"), "未作答"))
            unknown_mooc_type = pid == "mooc" and item.get("typeId") not in (None, "", 1, "1", 3, "3", 4, "4")
            if (not availability.available and availability.label in diagnostic_labels) or unknown_mooc_type:
                field_keys = ("id", "examId", "categoryId", "typeId", "questionSettingMethod",
                              "status", "answerCount", "startTime", "endTime", "tjzt", "score") if pid == "mooc" else (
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
                "reason": availability.reason,
                # Opened on the platform, not here: the page reads the list again when the student comes back.
                "waiting": bool(item.get("_waiting")),
                # Entered with the platform's picture code: the page asks for it before starting the job.
                "captcha": bool(item.get("_captcha")),
                "start": bool(item.get("_start")),  # and entering it starts the exam
                "hint": item.get("_hint", ""),
                "redo": bool(item.get("_redo")),
                "redo_left": item.get("answerCount") if item.get("_redo") else None,
            })
        avail_count = sum(1 for r in result if r["available"])
        done_count = sum(1 for r in result if r["done"])
        logger.info("读取试卷列表 · %s · 课程「%s」（%s）· 共 %d 项（可做 %d / 已完成 %d / 不可做 %d）",
                    pname, course_name, course_id, len(result), avail_count, done_count, len(result) - avail_count)
        return listed, result

    def _exam_entry(self, platform, course_id, task_id):
        entry = (platform.entries.get(course_id) or {}).get(task_id)
        if platform.id != "zhs" or not entry or not entry[1].get("_captcha"):
            raise HttpError(404, "没有找到这场考试，请刷新列表")
        return entry[1]

    def _course_name(self, platform, course_id):
        entry = (platform.entries.get(course_id) or {})
        for row, _, _ in entry.values():
            if row and row.get("courseName"):
                return row["courseName"]
        for row in getattr(platform, "rows", ()) or ():
            if _course_id(platform.id, row) == course_id and row.get("courseName"):
                return row["courseName"]
        return course_id or "未知课程"

    def exam_captcha(self, pid, course_id, task_id):
        """A fresh entry picture code for one 智慧树 exam, read with this account's own login. The first one
        follows the platform's own checks (exception, progress, location, face…): when the exam asks for a phone
        location scan first, it returns the location QR code so the student can scan it right here; an exam that
        still needs the platform's page (e.g. face check) gets the reason instead."""
        platform = self.platform(pid)
        item = self._exam_entry(platform, course_id, task_id)
        client = self.client(platform)
        warning = ""
        entry = item.get("_entry") or {}
        course_name = self._course_name(platform, course_id)
        exam_name = item.get("name") or task_id
        try:
            with self.lock:
                checked = time.time() - platform.entry_checked.get(task_id, 0) < CACHE_TTL
            if not checked:
                check = exam_entry_check(client, item)
                if check.blocked:
                    logger.warning("考试入口受阻 · %s · 课程「%s」（%s）· 考试「%s」· 原因：%s · 入口字段：%s",
                                   platform.spec["name"], course_name, course_id, exam_name, check.blocked,
                                   core.log.summarize_fields(entry))
                    raise HttpError(409, check.blocked)
                if check.location:
                    logger.info("考试需要定位扫码 · %s · 课程「%s」（%s）· 考试「%s」",
                                platform.spec["name"], course_name, course_id, exam_name)
                    z = item["zhs"]
                    qr = client.shared_location_qr(z["courseId"], z["examId"])
                    return {"step": "location", "qr": _data_url(qr), "warning": check.warning,
                            "start": bool(item.get("_start")), "remain": entry.get("remain")}
                warning = check.warning
                if warning:
                    logger.warning("考试入口提示 · %s · 课程「%s」（%s）· 考试「%s」· %s",
                                   platform.spec["name"], course_name, course_id, exam_name, warning)
                with self.lock:
                    platform.entry_checked[task_id] = time.time()
            client.shared_exam_sso()
            image, key = client.shared_exam_captcha()
        except AuthenticationExpired:
            raise self.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            logger.warning("取考试验证码失败 · %s · 课程「%s」（%s）· 考试「%s」· %s",
                           platform.spec["name"], course_name, course_id, exam_name, exc)
            raise HttpError(502, "取验证码失败：%s" % exc)
        with self.lock:
            platform.captcha[task_id] = key
        return {"step": "captcha", "image": _data_url(image), "warning": warning, "start": bool(item.get("_start")),
                "remain": entry.get("remain")}

    def exam_location_status(self, pid, course_id, task_id):
        """Whether the student's phone scan in 知到 App enabled location for this exam."""
        platform = self.platform(pid)
        z = self._exam_entry(platform, course_id, task_id)["zhs"]
        client = self.client(platform)
        try:
            client.shared_exam_sso()
            passed = client.shared_location_passed(z["courseId"], z["examId"])
        except AuthenticationExpired:
            raise self.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "查询定位状态失败：%s" % exc)
        return {"passed": bool(passed)}

    def exam_location_qr(self, pid, body):
        """A fresh location QR code for an exam whose phone scan is still waiting."""
        platform = self.platform(pid)
        course_id, task_id = str(body.get("course") or ""), str(body.get("task") or "")
        z = self._exam_entry(platform, course_id, task_id)["zhs"]
        client = self.client(platform)
        try:
            client.shared_exam_sso()
            qr = client.shared_location_qr(z["courseId"], z["examId"])
        except AuthenticationExpired:
            raise self.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "取定位二维码失败：%s" % exc)
        return {"qr": _data_url(qr)}

    def exam_captcha_check(self, pid, body):
        """Hand the typed code to the platform, as its exam page does before opening the paper. A wrong code
        comes back with a new picture to try."""
        platform = self.platform(pid)
        course_id, task_id = str(body.get("course") or ""), str(body.get("task") or "")
        code = str(body.get("code") or "").strip()
        z = self._exam_entry(platform, course_id, task_id)["zhs"]
        if not code:
            raise HttpError(400, "请输入验证码")
        with self.lock:
            key = platform.captcha.pop(task_id, None)
        if not key:
            raise HttpError(409, "验证码过期了，请换一张")
        client = self.client(platform)
        try:
            if client.shared_exam_captcha_check(code, key, z["stuExamId"]):
                with self.lock:
                    platform.entry_checked.pop(task_id, None)  # the next entry walks the checks again
                return {"ok": True}
        except AuthenticationExpired:
            raise self.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "验证失败：%s" % exc)
        return dict(self.exam_captcha(pid, course_id, task_id), ok=False, message="验证码不对，换了一张，请再输一次")

    def units(self, pid, course_id, fresh=False):
        """Every learning unit of one course by chapter, for the course grid."""
        platform = self.platform(pid)
        if platform.spec["units"] is None:
            raise HttpError(400, "%s 暂不支持查看学习单元" % platform.spec["name"])
        row = self.find_row(platform, course_id)
        try:
            return {"chapters": self._cached(platform, ("units", course_id), fresh,
                                             lambda: platform.spec["units"](self.client(platform), row))}
        except AuthenticationExpired:
            raise self.expire(platform)
        except CaptchaRequired as exc:
            raise HttpError(409, str(exc))

    # ------------------------------------------------------------ jobs

    def start_job(self, body, *, minutes=None, resumes=0, paused=False):
        platform = self.platform(str(body.get("platform", "")))
        kind = body.get("type")
        course_id = str(body.get("course", ""))
        allowed = {"study"} | \
                  ({"review"} if platform.spec["review"] else set()) | \
                  ({"answer"} if platform.spec["answer"] else set()) | \
                  ({"qa", "ask"} if platform.spec.get("qa") else set())
        if kind not in allowed:
            raise HttpError(400, "这个平台暂不支持该操作")
        row = self.find_row(platform, course_id)
        room = self.qa_room(platform, row) if kind in ("qa", "ask") else None  # reads the score: before the lock
        shares = (platform.cache.get(("shares", (row.get("zhs") or {}).get("courseId"))) or (0, None))[1]
        if kind in ("review", "qa", "ask"):
            if not course_features(platform.id, row, shares)["qa" if kind == "ask" else kind]:
                raise HttpError(400, "这门课的考核里没有%s，不用%s" % (
                    ("学习习惯分", "每日复习") if kind == "review" else ("问答互动分", "刷问答区")))
        with self.lock:
            self._check_conflicts(platform.id, course_id, kind)
            job = {"id": secrets.token_hex(4), "kind": kind, "title": LABEL[kind], "course": course_id,
                   "platform": platform.id, "course_name": row.get("courseName") or "课程",
                   "cancel": threading.Event(),
                   "state": "queued", "summary": "", "started": time.time(), "ended": None, "lines": [], "progress": {},
                   "resumes": resumes, "findings": [], "_course_meta": _course(platform.id, row, shares)}
            if resumes:
                job["lines"].append({"text": "服务更新后自动继续", "level": "", "time": time.strftime("%H:%M")})
            if kind == "answer":
                selected = self._selected(platform, course_id, body.get("tasks") or [])
                job["papers"] = [(item.get("name") if platform.id == "zhs" else paper_display_name(item)) or "试卷"
                                 for _, item, _ in selected]
                target = lambda: self._answer(platform, selected, bool(body.get("auto_submit")), job)
            elif kind == "qa":
                options = _qa_options(body)
                if not room["answer"]:
                    raise HttpError(400, room["why"]["answer"])
                options["limit"] = min(options["limit"], room["answer"])
                target = lambda: self._qa(platform, row, options, job)
            elif kind == "ask":
                texts = _ask_texts(body)
                if len(texts) > room["ask"]:
                    raise HttpError(400, room["why"]["ask"] if not room["ask"] else "今天还能发 %d 条提问，删掉几条再发" % room["ask"])
                target = lambda: self._ask(platform, row, texts, job)
            else:
                job["minutes"] = (REVIEW_MINUTES if minutes is None else minutes) if kind == "review" else 0
                target = lambda: self._study(platform, row, job["minutes"], job)
            self.jobs[job["id"]] = job
            JOBS[job["id"]] = self
            if paused:  # an administrator's pause, carried over a restart
                job["state"] = "paused"
            self._take_turn(job)
            self._save()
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

    def stop_job(self, job_id=None):
        """Stop one job, or every running job when no id is given."""
        with self.lock:
            for job in list(self.jobs.values()):
                if job_id in (None, job["id"]):
                    job["hold"] = None  # a stop outranks a pause or a step aside on its way
                    job["cancel"].set()
        return {}

    # ------------------------------------------------------------ this person's line of jobs

    def act_job(self, action, job_id, body=None, who=""):
        """pause, continue or move one job, by the person or (who="管理员") an administrator. Stop has its own route."""
        if action == "move":
            return self.move_job(job_id, to=(body or {}).get("to"), swap=(body or {}).get("swap"), who=who)
        return (self.pause_job if action == "pause" else self.continue_job)(job_id, who)

    def pause_job(self, job_id, who=""):
        """Set a job aside: it stays in the list but takes no run slot. A learning job that is running
        stops at once and later carries on from the progress the platform recorded."""
        with self.lock:
            job = self._job(job_id)
            if job["state"] == "paused" or job.get("hold") == "pause":
                return {}
            if job["state"] == "queued":
                job["state"] = "paused"
                self._save()
            elif GROUP[job["kind"]] != "learn":
                raise HttpError(400, "答题和问答在运行中不能暂停，只能停止")
            else:
                job["hold"] = "pause"
                job["cancel"].set()
        self._announce(job, "%s暂停了这个任务" % who)
        return {}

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
        entries = platform.entries.get(course_id) or {}
        selected = [entries[str(task_id)] for task_id in task_ids if str(task_id) in entries]
        if not selected:
            raise HttpError(400, "请先选择试卷（试卷列表可能已过期，请刷新）")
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
        non_adaptation_error = False
        try:
            while True:
                self._wait_turn(job)
                if not started_logged:
                    logger.info("任务开始 · %s · 课程「%s」（%s）· %s%s", pname, course_name, course_id, title, paper_note)
                    started_logged = True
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
        except KeyboardInterrupt:
            state, summary = "stopped", "已停止"
        except (CaptchaRequired, StudyTimeLimit, NeedsRetry) as exc:
            # Only the user can clear these: solve the captcha on the platform, or come back tomorrow.
            state, summary = "waiting", str(exc) or "平台要求验证"
        except AuthenticationExpired:
            state, summary = "waiting", str(self.expire(platform))
        except HttpError as exc:  # e.g. a queued job rebuilt the client and found the login expired
            non_adaptation_error = exc.status in (400, 401, 403, 429)
            state, summary = "waiting" if exc.status == 401 else "error", str(exc)
        except Exception as exc:
            non_adaptation_error = (isinstance(exc, (AIError, PlatformUnavailable, RequestRateLimited))
                                    and getattr(exc, "failure_class", "") != "protocol")
            logger.exception("网页任务失败 · %s · 课程「%s」（%s）· %s", pname, course_name, course_id, title)
            state, summary = "error", str(exc) or "任务失败"
        finally:
            if platform is not None:
                self._forget(platform, job["course"])
                self.save_sessions(platform)
            check_enabled = self.issue_report() if callable(getattr(self, "issue_report", None)) else False
            issue_check = None
            if check_enabled and state not in ("stopped", "waiting"):
                findings = list(job.get("findings") or ())
                if state == "error" and not findings and not non_adaptation_error:
                    findings.append(make_finding("job_error", name=title, kind=job.get("kind") or "", detail=summary))
                issue_check = build_issue_check(
                    dict(job, state=state, summary=summary),
                    findings=findings,
                    course_meta=job.get("_course_meta"),
                )
                if issue_check is not None:
                    # How to run it again once fixed: the same kind of job, and for answering the papers that failed.
                    issue_check["retry"] = {"type": job.get("kind") or "",
                                            "tasks": [str(t) for t in job.get("retry_tasks") or ()][:30]}
            with self.lock:
                if self.closing and state == "stopped":
                    summary = INTERRUPTED
                job.update(state=state, summary=summary, ended=time.time())
                if issue_check is not None:
                    job["issue_check"] = issue_check
                self._remember(job)
                self.jobs.pop(job["id"], None)
                self._save()
            if issue_check is not None and callable(self.on_issue_check):
                try:
                    self.on_issue_check(dict(issue_check))
                except Exception:
                    logger.debug("自动记录适配检查结果失败", exc_info=True)
            log_end = logger.error if state == "error" else logger.warning if state == "waiting" else logger.info
            log_end("任务结束 · %s · 课程「%s」（%s）· %s · 状态：%s · %s",
                    pname, course_name, course_id, title, state, summary or "无")
            self.publish(dict(_job_public(job), type="job"))
            JOBS.pop(job["id"], None)

    def _forget(self, platform, course_id):
        """The job changed this course's progress and papers; read them afresh next time."""
        with platform.cache_lock:
            platform.cache.pop(("units", course_id), None)
            platform.cache.pop(("tasks", course_id), None)
            for stale in [k for k in platform.cache if k[0] == "earned"]:  # points may have moved
                platform.cache.pop(stale, None)
            platform.score_reads.clear()
            platform.epoch += 1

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
                   "paused": j["state"] == "paused" or j.get("hold") == "pause"}
                  # In queue order, so a restart starts them again in the order an administrator left them.
                  for j in sorted(self.jobs.values(), key=lambda j: (j["state"] != "running", _order(j)))]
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
        self.stop_job()

    def resume(self):
        """Start again the jobs a restart interrupted. Learning continues from the progress the platform
        recorded; answering and Q&A posting are left to the person, since a paper may already be in or an answer public."""
        data = self._saved()
        active = [entry for entry in data.get("active") or [] if isinstance(entry, dict) and entry.get("type") in LABEL]
        if not active:
            return
        fresh = time.time() - (data.get("stopped_at") or data.get("saved_at") or 0) < RESUME_WINDOW
        for entry in active:
            kind = entry["type"]
            if kind == "review" and entry.get("minutes", 0) < 1:
                continue
            # A paused job does not run by itself, so it comes back however long the service was down.
            paused = entry.get("paused") is True and kind in ("study", "review")
            if kind in ("answer", "qa", "ask") or (not paused and (not fresh or entry.get("resumes", 0) >= RESUME_LIMIT)):
                self._record(entry, "stopped", INTERRUPTED)
                continue
            body = {"platform": entry.get("platform"), "type": kind, "course": entry.get("course")}
            for attempt in range(3):
                try:
                    self.start_job(body, minutes=max(1, round(entry.get("minutes", 0))),
                                   resumes=0 if paused else entry.get("resumes", 0) + 1, paused=paused)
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
        spec = platform.spec
        kwargs = {"client": self.client(platform), "course_rows": [row], "on_progress": self.progress_of(job),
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
            handler = spec["handler"](**kwargs)
            findings = getattr(handler, "findings", None)
            if isinstance(findings, (list, tuple)) and findings:
                job.setdefault("findings", []).extend(findings)
            blocked = getattr(handler, "blocked", None)
            if blocked is not None:
                raise blocked
        finally:
            if ai is not None:
                ai.session.close()
            if captcha_ai is not None:
                captcha_ai.session.close()
        return "今日复习完成" if minutes else "学习完成"

    def _answer(self, platform, selected, auto_submit, job):
        cancel, on_progress = job["cancel"], self.progress_of(job)
        ai = self._ai("请先在设置里添加 AI 模型")
        try:
            workers = self.store.concurrency()["ai"]
            if platform.id == "zhs":
                runner = ZHSAnswerRunner(
                    self.client(platform), ai, auto_submit=auto_submit, on_progress=on_progress,
                    cancel_event=cancel, max_workers=workers, fast=self.answer_pace() == "fast",
                    memory=self.memory or AnswerMemory(Path(self.store.path).parent / "zhs-answers.json"))
            else:
                # No manual-answer or confirm callbacks: unanswerable papers stay unsubmitted.
                runner = AnswerRunner(ExamAPI(self.client(platform)), ai, output_dir=self.reports_dir,
                                      auto_submit=auto_submit, on_progress=on_progress, max_workers=workers,
                                      memory=self.mooc_memory or MoocAnswerMemory(Path(self.store.path).parent / "mooc-answers.json"))
            names = [(item.get("name") if platform.id == "zhs" else paper_display_name(item)) or "试卷" for _, item, _ in selected]
            # The papers up front, so the page can draw the whole answer sheet before the first one is done.
            self.progress_event(job, "begin", "AI 答题", total=len(selected), unit="份试卷",
                                papers=[{"id": _task_id(platform.id, item, category), "name": name}
                                        for (_, item, category), name in zip(selected, names)])
            done = 0
            pname = platform.spec["name"]
            course_name = job.get("course_name") or "未知课程"
            for (course, item, category), name in zip(selected, names):
                if cancel.is_set():
                    break
                try:
                    result = runner.run_paper(course, item, category)
                except (CaptchaRequired, StudyTimeLimit) as exc:
                    logger.warning("答题受阻 · %s · 课程「%s」· 试卷「%s」· %s", pname, course_name, name, exc)
                    self.progress_event(job, "result", name, status="waiting")
                    raise
                except TaskUnavailableError as exc:
                    result = {"status": "skipped", "message": str(exc),
                              "failure_class": getattr(exc, "failure_class", "") or "eligibility"}
                except AIServiceError as exc:
                    result = {"status": "ai_error", "message": str(exc), "stop_queue": True, "failure_class": "ai"}
                except ExamError as exc:
                    result = {"status": "error", "message": str(exc), "stop_queue": isinstance(exc, ExamServiceError)}
                    if isinstance(exc, ExamServiceError):
                        result["failure_class"] = "transient"
                status = result["status"]
                if status not in ("submitted", "saved", "preview"):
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
                        kind_label = ("作业" if category == 1 else "考试") if platform.id == "zhs" else task_type_label(item, category)
                        field_keys = (
                            ("id", "examId", "categoryId", "typeId", "questionSettingMethod", "status", "answerCount")
                            if platform.id == "mooc"
                            else ("id", "answerCount", "frequency", "zhs")
                        )
                        fields = core.log.summarize_fields(item, keys=field_keys)
                        # The papers to pick again when the person retries after the adapter is fixed.
                        job.setdefault("retry_tasks", []).append(_task_id(platform.id, item, category))
                        runner_findings = [f for f in result.get("findings") or () if isinstance(f, dict)]
                        if runner_findings:
                            # The runner already split the paper by cause, each with its snapshot.
                            job.setdefault("findings", []).extend(
                                dict(f, code=f.get("code") or code, name=f.get("name") or name,
                                     kind=f.get("kind") or kind_label, fields=f.get("fields") or fields)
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
                # Before the event: the page reads the papers again on a handed-in one, and must get its new score.
                self._forget(platform, job["course"])
                self.progress_event(job, "result", name, status=status)
                if result.get("message"):
                    self.publish({"type": "log", "text": f"{name}：{result['message']}", "job": job["id"],
                                  "level": "error" if status in ("error", "ai_error") else ""})
                done += status in ("submitted", "saved", "preview")
                if result.get("stop_queue") or status in ("ai_error", "submission_unknown", "submitting", "paused"):
                    break
            return f"处理完成 {done}/{len(selected)} 份试卷"
        finally:
            ai.session.close()

    def _board(self, platform, row):
        """Open the course's Q&A board, wrapped so what gets posted is remembered for the web list."""
        z = row.get("zhs") or {}
        # 共享课带 recruitId；智慧课程只有 classId，问答区 URL 需要两者之一。
        course_id, recruit_id = z.get("courseId"), z.get("recruitId") or z.get("classId")
        if not course_id or not recruit_id:
            raise HttpError(400, "这门课没有可作答的问答区（缺少课程或班级 ID）")
        record = lambda kind, question, text, post_id, qid=None: self._record_post(
            course_id, kind, question, text, post_id, qid=qid, recruit=recruit_id)
        return _Board(QaBridge(self.client(platform).access_token, course_id=course_id, recruit_id=recruit_id), record,
                      peers=lambda: self.peers(course_id, recruit_id) if self.sharing_qa() else [])

    def _pace(self, job, pace=None):
        return lambda _interval: job["cancel"].wait(random.uniform(*(pace or QA_PACE)))  # wakes at once on stop

    def _qa(self, platform, row, options, job):
        """问答区：取题目 → AI 写回答 → 发布。只在平台返回 200 后计数。"""
        ai = self._ai("请先在设置里添加 AI 模型")
        limit = options["limit"]

        def event(kind, name, status=""):
            if kind == "begin":
                self.progress_event(job, "begin", "问答区答题", total=limit, unit="条")
            elif kind == "result":
                self.progress_event(job, "result", name, status=status)

        try:
            with self._board(platform, row) as board:
                stats = answer_questions(board, ai, max_answers=0, limit=limit, interval=1,
                                         state_path=str(Path(self.store.path).parent / "zhs-qa-answers.json"),
                                         should_stop=job["cancel"].is_set, on_event=event, sleep=self._pace(job),
                                         voice=zlib.crc32((self.owner or "local").encode()))  # one person, one voice
            return _tally("回答了 %d 条提问", stats["answered"], stats["failed"])
        except AuthenticationExpired:
            # 问答区每次进站都靠登录中心的票据认人，它比业务登录短命；被跳到登录页不等于整个登录失效。
            # 只停下这个任务，不删登录：真过期了，学习任务会照常发现。
            raise NeedsRetry(self.board_refused(platform)) from None
        finally:
            ai.session.close()

    def _ask(self, platform, row, texts, job):
        """问答区提问：把用户确认过的提问逐条发布。"""
        def event(kind, name, status=""):
            if kind == "begin":
                self.progress_event(job, "begin", "问答区提问", total=len(texts), unit="条")
            elif kind == "result":
                self.progress_event(job, "result", name, status=status)

        try:
            with self._board(platform, row) as board:
                stats = publish_questions(board, texts, interval=1, should_stop=job["cancel"].is_set,
                                          on_event=event, sleep=self._pace(job, ASK_PACE))
            return _tally("发布了 %d 条提问", stats["published"], stats["failed"])
        except AuthenticationExpired:
            raise NeedsRetry(self.board_refused(platform)) from None

    def qa_room(self, platform, row):
        """How many questions and answers this course can still take: what is left under the caps that score
        and today's share of the daily limit. The platform counts yesterday's posts by this morning; today's
        come from our own record."""
        z = row.get("zhs") or {}
        today = _beijing_day(time.time())
        posted = {"ask": 0, "answer": 0}
        for post in self._posts():
            if str(post.get("course")) == str(z.get("courseId")) and _beijing_day(post.get("at") or 0) == today:
                posted[post.get("kind")] = posted.get(post.get("kind"), 0) + 1
        try:
            counts = self._cached(platform, ("earned", z.get("courseId")), False,
                                  lambda: self.client(platform).score_earned(z["courseId"], z["recruitId"]))["qa"]
        except Exception:  # without the score the daily limit still holds
            counts = {}
        counts = counts if isinstance(counts, dict) else {}
        number = lambda value: value if isinstance(value, (int, float)) else 0
        valid_questions = number(counts.get("questions"))
        valid_answers = number(counts.get("answers"))
        room = {
            "ask": qa_room(valid_questions, posted["ask"], QUESTION_CAP, DAILY_QUESTIONS),
            "answer": qa_room(valid_answers, posted["answer"], ANSWER_CAP, DAILY_ANSWERS, after_cap=DAILY_ANSWERS_FULL),
        }
        why = {
            "ask": ("提问数量分已达上限（含今日待统计）；有效提问获得 5 个有效回答仍可加分"
                    if valid_questions + posted["ask"] >= QUESTION_CAP else "今天问满了，明天再来"),
            "answer": ("回答数量分已满，今天额外 %d 条已答满，明天再来" % DAILY_ANSWERS_FULL
                       if valid_answers >= ANSWER_CAP else "今天答满了，明天再来"),
        }
        return dict(room, posted=posted, why=why)

    def qa_draft(self, pid, body):
        """AI drafts new questions for one course, picking up threads its board has barely answered.
        Nothing is posted: the person reads and edits them, then starts an "ask" job."""
        platform = self.platform(pid)
        course_id = str(body.get("course", ""))
        row = self.find_row(platform, course_id)
        shares = (platform.cache.get(("shares", (row.get("zhs") or {}).get("courseId"))) or (0, None))[1]
        if not course_features(platform.id, row, shares)["qa"]:
            raise HttpError(400, "这门课的考核里没有问答互动分，不用刷问答区")
        # The page asks for one question at a time and shows each as it comes; the ones it already has
        # lead the reference list, so the model steers away from them and a repeat is dropped.
        have = [str(text)[:MAX_QUESTION] for text in body.get("have") or [] if isinstance(text, str)][:5] \
            if isinstance(body.get("have"), list) else []
        ai = self._ai("请先在设置里添加 AI 模型", timeout=DRAFT_TIMEOUT)
        try:
            try:
                reference = self._cached(platform, ("qa_reference", course_id), False, lambda: self._reference(platform, row))
            except AuthenticationExpired:
                raise HttpError(409, self.board_refused(platform)) from None
            try:
                units = self._cached(platform, ("units", course_id), False, lambda: platform.spec["units"](self.client(platform), row))
            except Exception:  # without the lesson list the model asks about the course as a whole
                units = []
            topics = [unit["name"] for chapter in units for unit in chapter.get("units", [])]
            return {"questions": write_questions(ai, have + reference, 1, course_name=row.get("courseName") or "这门课",
                                                 topics=topics)}
        finally:
            ai.session.close()

    def _reference(self, platform, row):
        with self._board(platform, row) as board:
            return [item["content"] for item in board.bridge.questions(max_answers=REFERENCE_ANSWERS, limit=30)]

    def qa_posts(self, pid, course_id):
        platform = self.platform(pid)
        z = self.find_row(platform, course_id).get("zhs") or {}
        row = self.find_row(platform, course_id)
        mine = [p for p in self._posts() if str(p.get("course")) == str(z.get("courseId"))]
        return {"posts": mine[-50:][::-1], "room": self.qa_room(platform, row), "peers": self.sharing_qa()}

    # 站内互答 is opt-in both ways: answer classmates' questions first, and let them answer mine. A marker file next
    # to the person's records, so the site (Hub.peer_questions) can see who takes part without opening their settings.
    def _peers_marker(self):
        return Path(self.store.path).parent / PEERS_MARKER

    def sharing_qa(self):
        return self._peers_marker().exists()

    def set_qa_peers(self, pid, body):
        self.platform(pid)
        marker = self._peers_marker()
        if body.get("on") is True:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        return {"peers": self.sharing_qa()}

    def _posts_path(self):
        return Path(self.store.path).parent / "zhs-qa-posts.json"

    def _posts(self):
        try:
            data = json.loads(self._posts_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _record_post(self, course_id, kind, question, text, post_id, qid=None, recruit=None):
        with self.lock:
            posts = self._posts()
            # recruit and qid let other people on the site find this class's questions and count who answered them.
            posts.append({"course": course_id, "recruit": recruit, "kind": kind, "question": question, "text": text,
                          "id": post_id, "qid": qid, "at": time.time()})
            path = self._posts_path()
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(posts[-QA_POSTS:], ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, path)

    # ------------------------------------------------------------ settings

    def settings(self):
        models = []
        for profile in self.store.ai_profiles():
            config, health = profile.config, self.store.ai_health(profile.config)
            models.append({"id": profile.id, "provider": config.provider_name, "model": config.model,
                           "base_url": config.base_url, "key_hint": key_hint(config.api_key), "active": profile.active,
                           "health": health.get("status") or "", "health_message": health.get("message") or "",
                           "deletable": profile.id != DEFAULT_PROFILE_ID})
        return {"models": models, "concurrency": self.store.concurrency(), "pace": self.answer_pace(),
                "pace_locked": self.pace_locked, "issue_report": self.issue_report(),
                "issue_report_locked": self.issue_report_locked}

    def _profile(self, profile_id):
        for profile in self.store.ai_profiles():
            if profile.id == profile_id:
                return profile
        raise HttpError(404, "没有找到这个模型")

    def _config(self, body, previous=None):
        key = str(body.get("api_key", "")).strip() or (previous.api_key if previous else "")
        try:
            config = AIConfig(str(body.get("base_url", "")), str(body.get("model", "")), key,
                              provider_name=str(body.get("provider_name", "")),
                              api_format=previous.api_format if previous else "auto")
        except ValueError as exc:
            raise HttpError(400, str(exc))
        if self.public_endpoints_only:
            public_endpoint(config.base_url)
        return config

    def add_model(self, body):
        try:
            profile_id = self.store.save_ai_profile(self._config(body))
            if body.get("activate", True):
                self.store.activate_ai_profile(profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"id": profile_id}

    def update_model(self, profile_id, body):
        profile = self._profile(profile_id)
        try:
            self.store.save_ai_profile(self._config(body, profile.config), profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"id": profile_id}

    def delete_model(self, profile_id):
        self._profile(profile_id)
        try:
            self.store.delete_ai_profile(profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def test_model(self, profile_id):
        config = self._profile(profile_id).config
        if self.public_endpoints_only and profile_id != DEFAULT_PROFILE_ID:  # the site's own model is the admin's choice
            public_endpoint(config.base_url)
        client = AIClient(replace(config))
        try:
            client.check_connection()
        except AIError as exc:
            self.store.save_ai_health(config, "error", str(exc))
            return {"health": "error", "message": str(exc)}
        finally:
            client.session.close()
        self.store.save_ai_health(client.config, "ok", previous_config=config)
        return {"health": "ok", "message": "连接正常"}

    def activate_model(self, body):
        try:
            self.store.activate_ai_profile(str(body.get("id", "")))
        except (KeyError, SettingsError, ValueError):
            raise HttpError(404, "没有找到这个模型")
        return {}

    def save_concurrency(self, body):
        try:
            self.store.save_concurrency(body.get("ai"), body.get("study"))
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def save_pace(self, body):
        if self.pace_locked:
            raise HttpError(403, "答题节奏由管理员在管理后台设置")
        try:
            self.store.save_answer_pace(body.get("pace"))
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def save_issue_report(self, body):
        if self.issue_report_locked:
            raise HttpError(403, "适配检查与上报开关由管理员在管理后台设置")
        enabled = (body or {}).get("enabled")
        if not isinstance(enabled, bool):
            raise HttpError(400, "开关参数不正确")
        try:
            self.store.save_issue_report(enabled)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"issue_report": self.issue_report()}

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

    def mark_reported(self, job_id):
        """Mark a finished job's post-task check as reported so refreshes keep the state."""
        with self.lock:
            for job in self.history:
                if job.get("id") == job_id and isinstance(job.get("issue_check"), dict):
                    job["issue_check"]["reported"] = True
                    self._save()
                    return True
        return False


class _EventLogHandler(logging.Handler):
    """Forward course and answer log lines (already redacted at the source) to the page."""

    PREFIXES = ("zhs.", "mooc.", "core.log", "ai.")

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
            app.publish({"type": "log", "text": record.getMessage(), "level": level, "job": match[1]})
        except Exception:
            pass


STATUS_TEXT = {"success": "完成", "skipped": "跳过", "error": "出错", "submitted": "已交卷", "saved": "已保存答案", "preview": "已生成答案", "paused": "已暂停",
               "ai_error": "AI 出错", "submission_unknown": "交卷结果未知", "waiting": "等你操作"}


STATUS_LABEL = {"submitted": "已提交", "draft": "未提交", "not_started": "未作答", "unknown": "状态未知"}


def _task_id(pid, item, category):
    if pid == "zhs":
        return str(item["id"])
    return "%s-%s" % (category, re.sub(r"[^\w-]", "_", paper_exam_id(item)))


def _mooc_catalog(client, row):
    """MOOC homework, exams and quizzes with their completion state, read in parallel."""
    api = ExamAPI(client)

    def status(exam_id):
        try:
            return api.completion_status(exam_id)
        except ExamError:
            return "unknown"

    with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
        categories = (1, 2, 3)
        listed = [(row, item, category) for category, items
                  in zip(categories, pool.map(lambda category: api.catalog(row, category), categories)) for item in items]
        open_ids = list(dict.fromkeys(paper_exam_id(item) for _, item, category in listed
                                      if task_availability(item, category).available))
        statuses = dict(zip(open_ids, pool.map(status, open_ids)))
    # Papers not checked (closed, attempts used up) still count as handed in when they carry a score.
    return [(course, dict(item, _completion_status=completion_with_score(item, statuses.get(paper_exam_id(item), "unknown"))), category)
            for course, item, category in listed]


class NeedsRetry(Exception):
    """A job stops and waits for the person, without the platform sign-in being dropped."""


def _tally(done, count, failed):
    """A Q&A job's summary: what it did, and failures only when there were some."""
    return done % count + ("，失败 %d 条" % failed if failed else "")


def _qa_number(body, name, default, low, high):
    value = body.get(name)
    if value is None or value == "":
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise HttpError(400, "问答区参数 %s 必须是整数" % name)
    if not low <= value <= high:
        raise HttpError(400, "问答区参数 %s 要在 %d–%d 之间" % (name, low, high))
    return value


def _beijing_day(stamp):
    """The platform's day (Beijing time), whatever the server's time zone: daily limits and its morning update follow it."""
    return time.strftime("%Y-%m-%d", time.gmtime(stamp + 8 * 3600))


def _qa_options(body):
    """问答区答题只让人选一次发几条（1–50）；挑哪些题、隔多久由 _Board 和 QA_PACE 决定。"""
    return {"limit": _qa_number(body, "limit", 10, 1, 50)}


def _ask_texts(body):
    """要发布的提问：1–5 条，每条清理后按问答区规则检查（question_flaw），不重复。"""
    raw = body.get("texts")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise HttpError(400, "一次发布 1–5 条提问")
    texts = []
    for number, item in enumerate(raw, 1):
        text = _clean_question(item if isinstance(item, str) else "")
        flaw = question_flaw(text)
        if flaw:  # the board's own rules: it would be judged invalid or deleted, and the answers under it too
            raise HttpError(400, "第 %d 条%s" % (number, flaw))
        if text not in texts:
            texts.append(text)
    return texts


class _Board:
    """The Q&A board for one job. Picks questions nobody has answered first, then those with a few
    answers; remembers each post (question and text) so the web page can list what went out."""

    def __init__(self, bridge, record, peers=lambda: []):
        self.bridge, self.record, self.peers, self.asked = bridge, record, peers, {}

    def __enter__(self):
        self.bridge.__enter__()
        return self

    def __exit__(self, *exc):
        self.bridge.__exit__(*exc)

    def questions(self, max_answers=0, limit=10, **_):
        # Classmates on this site first: each of their questions that gets 5 valid answers earns its asker a point,
        # and it is a real question, not one of the floods the board is full of. Not right after it went up, though:
        # a ring of accounts answering each other within minutes is exactly what the board cleans out.
        now = time.time()
        found = [{"id": q["id"], "content": q["text"], "answers": q["ours"], "at": q["at"] * 1000, "peer": True,
                  "seen": q.get("replies") or []}
                 for q in self.peers() if q["ours"] < PEER_ANSWERS and now - q["at"] > PEER_DELAY][:limit]
        have = {q["id"] for q in found}
        found += [q for q in self.bridge.questions(max_answers=0, limit=limit) if q["id"] not in have]
        if len(found) < limit:
            # Most quiet threads on a busy board are floods or junk that answer_questions passes over;
            # an ordinary thread with a few answers still scores the same.
            have = {q["id"] for q in found}
            found += [q for q in self.bridge.questions(max_answers=5, limit=limit) if q["id"] not in have]
        self.asked.update((q["id"], q["content"]) for q in found)
        return found[:limit]

    def publish(self, question_id, text):
        answer_id = self.bridge.publish(question_id, text)
        if answer_id:
            self.record("answer", self.asked.get(question_id, ""), text, answer_id, qid=question_id)
        return answer_id

    def ask(self, text):
        question_id = self.bridge.ask(text)
        if question_id:
            self.record("ask", text, "", question_id)
        return question_id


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
                                      "summary", "started", "ended", "running_since", "lines", "progress", "hold")} | {"order": _order(job)}
    if job.get("issue_check") is not None:
        data["issue_check"] = job["issue_check"]
    return data


def _order(job):
    """A job's place in its person's queue: when it was started, unless an administrator moved it."""
    return job.get("order", job["started"])


def _data_url(image):
    mime = "image/png" if image[:4] == b"\x89PNG" else "image/gif" if image[:4] == b"GIF8" else "image/jpeg"
    return "data:%s;base64,%s" % (mime, base64.b64encode(image).decode("ascii"))


def _course_id(pid, row):
    if pid == "zhs":
        z = row.get("zhs") or {}
        return "%s-%s" % (z.get("kind"), z.get("courseId") or z.get("secret"))
    for key in ("courseId", "id", "courseInfoId", "openId"):
        if row.get(key) not in (None, ""):
            return re.sub(r"[^\w-]", "_", str(row[key]))
    return re.sub(r"[^\w-]", "_", str(row.get("courseName") or "course"))


def course_features(pid, row, shares=None):
    """What one course can run: the platform's features, narrowed by the course's assessment rule
    (zhs.api.course_offers, shared with the terminal menu)."""
    spec = PLATFORMS[pid]
    offers = course_offers(row, shares) if pid == "zhs" else {"review": False, "qa": False}
    return {"answer": bool(spec["answer"]),
            "review": bool(spec["review"]) and offers["review"],
            "qa": bool(spec.get("qa")) and offers["qa"]}


def _course(pid, row, shares=None):
    z = row.get("zhs") or {}
    progress = row.get("studySpeed", z.get("progress"))
    try:
        progress = round(float(progress))
    except (TypeError, ValueError):
        progress = None
    return {"id": _course_id(pid, row), "platform": pid, "name": row.get("courseName") or "未命名课程",
            "type": row.get("courseInfoName") or "", "kind": z.get("kind") or pid, "progress": progress,
            "features": course_features(pid, row, shares), "shares": shares}


ROUTES = [
    ("GET", r"/api/state", lambda app, m, q, b: app.state()),
    ("POST", r"/api/platforms/(\w+)/login", lambda app, m, q, b: app.login_start(m[1], b.get("here") is True)),
    ("GET", r"/api/platforms/(\w+)/login", lambda app, m, q, b: app.login_status(m[1], (q.get("id") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/logout", lambda app, m, q, b: app.logout(m[1])),
    ("GET", r"/api/platforms/(\w+)/courses", lambda app, m, q, b: app.courses(m[1])),
    ("GET", r"/api/platforms/(\w+)/units", lambda app, m, q, b: app.units(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("GET", r"/api/platforms/(\w+)/qa", lambda app, m, q, b: app.qa_posts(m[1], (q.get("course") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/qa/peers", lambda app, m, q, b: app.set_qa_peers(m[1], b)),
    ("POST", r"/api/platforms/(\w+)/qa/draft", lambda app, m, q, b: app.qa_draft(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/score", lambda app, m, q, b: app.score(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("GET", r"/api/platforms/(\w+)/exam-captcha", lambda app, m, q, b: app.exam_captcha(m[1], (q.get("course") or [""])[0], (q.get("task") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/exam-captcha", lambda app, m, q, b: app.exam_captcha_check(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/exam-location", lambda app, m, q, b: app.exam_location_status(m[1], (q.get("course") or [""])[0], (q.get("task") or [""])[0])),
    ("POST", r"/api/platforms/(\w+)/exam-location", lambda app, m, q, b: app.exam_location_qr(m[1], b)),
    ("GET", r"/api/platforms/(\w+)/tasks", lambda app, m, q, b: app.tasks(m[1], (q.get("course") or [""])[0], (q.get("fresh") or [""])[0] == "1")),
    ("GET", r"/api/jobs", lambda app, m, q, b: app.jobs_state()),
    ("POST", r"/api/jobs", lambda app, m, q, b: app.start_job(b)),
    ("POST", r"/api/jobs/stop", lambda app, m, q, b: app.stop_job((b or {}).get("id"))),
    ("POST", r"/api/jobs/(pause|continue|move)", lambda app, m, q, b: app.act_job(m[1], str((b or {}).get("id", "")), b)),
    ("GET", r"/api/settings", lambda app, m, q, b: app.settings()),
    ("POST", r"/api/settings/models", lambda app, m, q, b: app.add_model(b)),
    ("POST", r"/api/settings/models/activate", lambda app, m, q, b: app.activate_model(b)),
    ("POST", r"/api/settings/models/([\w-]+)", lambda app, m, q, b: app.update_model(m[1], b)),
    ("POST", r"/api/settings/models/([\w-]+)/delete", lambda app, m, q, b: app.delete_model(m[1])),
    ("POST", r"/api/settings/models/([\w-]+)/test", lambda app, m, q, b: app.test_model(m[1])),
    ("POST", r"/api/settings/concurrency", lambda app, m, q, b: app.save_concurrency(b)),
    ("POST", r"/api/settings/pace", lambda app, m, q, b: app.save_pace(b)),
    ("POST", r"/api/settings/issue-report", lambda app, m, q, b: app.save_issue_report(b)),
]


class Reply:
    """A response other than plain JSON 200: custom status, headers or content type."""

    def __init__(self, body, status=200, headers=None, content_type="application/json; charset=utf-8"):
        self.body, self.status, self.headers, self.content_type = body, status, headers or {}, content_type


NOT_HANDLED = object()


class LocalAccess:
    """One person on this machine: loopback host names and a random token from the terminal."""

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
    files = sorted(f for f in STATIC.iterdir() if f.is_file())
    stamp = "".join("%s:%x:%x;" % (f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    return hashlib.sha1(stamp.encode()).hexdigest()[:12]


# Open event streams one person may hold (tabs, devices); a new one beyond this ends their oldest.
STREAMS_PER_PERSON = 6
STREAMS_LOCK = threading.Lock()
STREAM_PING = 15  # seconds between pings, and between checks that the session behind a stream still holds


def resolve_host(host):
    return {info[4][0] for info in socket.getaddrinfo(host, None)}


def public_endpoint(base_url):
    """On a shared server a member's model URL must name a public service: not this machine, its LAN or the
    cloud metadata address, which members could otherwise probe through connection tests and read the answers."""
    try:
        addresses = resolve_host(urlsplit(base_url).hostname or "")
    except (OSError, UnicodeError):
        raise HttpError(400, "找不到这个 API 地址，请检查域名")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise HttpError(400, "API 地址必须是公网上的服务，不能指向服务器本机或内网")


# Files the page names with "?v=<build>": that URL never changes content, so browsers may keep it for good.
VERSIONED = ("studia.js", "studia.css", "theme.js")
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
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            text = content_type.startswith("text/") or target.suffix in (".js", ".json", ".svg")
            packed = text and stat.st_size > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if packed:  # each encoding is its own representation, with its own tag
                etag = etag[:-1] + '-gz"'
            # "?v=<build>" names this exact version (the page put it there), so it can be cached without asking again;
            # a stale or missing version is revalidated as before.
            cache = "no-cache"
            if target.name in VERSIONED and (query or {}).get("v", [""])[0] == static_build():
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
            subscriber.opened, subscriber.evicted = time.monotonic(), False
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
