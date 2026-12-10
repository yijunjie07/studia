"""Signing in from the page: 智慧职教 through its browser login, 智慧树 by scanning a QR code; and signing out."""
import secrets
import threading
import time

import core.log
from core.auth import AuthenticationExpired, PlatformUnavailable
from zhs.api import ZHSError
from web.errors import HttpError
from web.platforms import _data_url

QR_REFRESHES = 5
QR_WATCH = 15 * 60  # how long the server keeps checking a code nobody is polling
QR_TABS = 3  # QR codes kept open per platform: one per tab or device showing the login page
# Set while the sign-in centre says this person's ticket is gone: only a fresh scan brings the Q&A board back, and
# nothing else tells them (studying carries on), so the page asks for one.
PASSPORT_LAPSED = "zhs_passport_lapsed"

# Into the daily log file like the platform modules, so the admin's log export shows sign-ins.
logger = core.log.Logger(__name__).get_log()


def _record(app, kind, platform="", note="", by=""):
    """登录动作也进全站时间线；审计存储不可用时仍让登录完成。"""
    try:
        event = getattr(app, "_event", None)
        if callable(event):
            event(kind, platform=platform, note=note, by=by)
    except Exception:
        logger.warning("记录登录事件失败", exc_info=True)


class Login:
    """Sign-ins of one Studia's person. The platforms' login state is guarded by that Studia's lock, and a finished
    login hands its client to that Studia."""

    def __init__(self, app):
        self.app = app

    def start(self, pid, here=False):
        platform = self.app.platform(pid)
        with self.app.lock:
            if platform.spec["login"] == "qr":
                client = platform.spec["api"]()
                qr_token, image = client.login_qr()
                qid = secrets.token_hex(6)
                platform.qr[qid] = {"client": client, "qr": qr_token, "refreshes": 0}
                threading.Thread(target=self._qr_watch, args=(platform, qid), daemon=True).start()
                for old in list(platform.qr)[:-QR_TABS]:
                    platform.qr.pop(old)["client"].close()
                logger.info("%s%s 出了登录二维码（%d 个页面在等扫码）", self.app.who(), platform.spec["name"], len(platform.qr))
                return {"qr": _data_url(image), "id": qid}
            if self.app.oauth_url is not None:
                platform.login = {"status": "waiting", "message": "请在职教云页面完成登录，完成后会自动回到这里"}
                return {"status": "waiting", "message": platform.login["message"], "open": self.app.oauth_url(pid, here)}
            if platform.login and platform.login.get("status") == "waiting":
                return {"status": "waiting", "message": "已在浏览器打开登录页"}
            platform.login = {"status": "waiting", "message": "已在浏览器打开职教云登录页，登录完成后会自动回到这里"}
            threading.Thread(target=self._browser, args=(platform,), daemon=True).start()
            return {"status": "waiting", "message": platform.login["message"]}

    def _browser(self, platform):
        token = self.app.oauth(timeout=300)
        if not token:
            platform.login.update(status="failed", message="登录失败或超时，请重试")
            return
        self.finish_browser(platform.id, token)

    def _browser_platforms(self):
        return [p for p in self.app.platforms.values() if p.spec["login"] == "browser"]

    def _connect_browser(self, platform, token):
        client = platform.spec["api"](token=token)
        if not client.access_token:
            raise PlatformUnavailable("未获取有效的平台登录状态，请重试")
        client.my_course_list(page_size=9999, strict=True)
        self.app.drop(platform)
        platform.client = client
        self.app.store.save_session(platform.id, client)
        return client

    def _needs_login(self, platform):
        """Whether a linked sign-in is due: only a platform with no usable login gets one. Connecting over a
        login that still works would drop its client, cached lists and token under running jobs."""
        return platform.lapsed or not self.app.logged_in(platform)

    def finish_browser(self, pid, token):
        platform = self.app.platform(pid)
        if platform.login is None:
            platform.login = {"status": "waiting", "message": ""}
        state = platform.login
        try:
            self._connect_browser(platform, token)
            logger.info("%s%s 登录成功", self.app.who(), platform.spec["name"])
        except Exception as exc:
            logger.exception("%s%s 浏览器登录失败", self.app.who(), platform.spec["name"])
            # A duplicate callback of a sign-in that already went through must not undo it.
            if state.get("status") == "done" and self.app.logged_in(platform):
                return
            state.update(status="failed", message=str(exc) or "登录失败")
            return
        # Done before linking the other platforms: their reads can take up to 30 seconds, and the page should
        # not sit watching a finished login that long.
        state.update(status="done", message="登录成功")
        self.app.publish({"type": "account"})
        for other in self._browser_platforms():
            if other.id == platform.id or not self._needs_login(other):
                continue
            try:
                self._connect_browser(other, token)
                if other.login is not None:
                    other.login.update(status="done", message="登录成功")
                logger.info("%s%s 登录成功（联动职教云）", self.app.who(), other.spec["name"])
            except Exception as exc:
                logger.warning("%s%s 联动登录失败：%s", self.app.who(), other.spec["name"], exc)
        self.app.publish({"type": "account"})
        _record(self.app, "platform_login", platform.id)

    def status(self, pid, qid=""):
        platform = self.app.platform(pid)
        with self.app.lock:
            if platform.spec["login"] == "browser":
                login = platform.login
                if login is not None and login["status"] == "done" and not self.app.logged_in(platform):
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
            with self.app.lock:
                if qid not in platform.qr:  # finished, or a newer page took its place
                    return
                if self._qr_check(platform, qid, watching=True)["status"] in ("done", "failed"):
                    return

    def _qr_check(self, platform, qid, watching=False):
        """Called under the app's lock, by the page's poll and by _qr_watch."""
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
                logger.exception("%s%s 扫码已确认，但登录没完成", self.app.who(), name)
                client.close()
                return {"status": "failed", "message": "扫码已确认，但登录没完成（%s），请刷新二维码重试" % (str(exc) or "平台没响应")}
            for other in platform.qr.values():  # the other pages' codes are moot now
                other["client"].close()
            platform.qr.clear()
            platform.qr_done = qid
            self.app.drop(platform)
            platform.client = client
            self.app.store.save_session(platform.id, client)
            logger.info("%s%s 扫码登录成功（换登录状态 %.1f 秒）", self.app.who(), name, time.monotonic() - started)
            if pid == "zhs":  # a scan hands out a new ticket; its eight hours count from here
                self.app.store.set("zhs_signed_in_at", time.time())
                self.app.store.set(PASSPORT_LAPSED, None)
            self.app.publish({"type": "account"})  # other tabs and devices pick up the login
            _record(self.app, "platform_login", pid)
            # The exam session is set up while the fresh ticket still works, but after the page is told: its
            # redirects took a second or more that people sat watching the code.
            threading.Thread(target=self._exam_sso, args=(platform, client), name="exam-sso", daemon=True).start()
            return {"status": "done", "message": "登录成功"}
        if status == 2:
            login["refreshes"] += 1
            if login["refreshes"] > QR_REFRESHES:
                platform.qr.pop(qid)["client"].close()
                return {"status": "failed", "message": "二维码多次过期，请点击刷新"}
            try:
                login["qr"], image = login["client"].login_qr()
            except PlatformUnavailable:
                return {"status": "waiting", "message": "二维码刷新失败，稍后自动重试"}
            return {"status": "refreshed", "message": "二维码已过期，已自动刷新", "qr": _data_url(image)}
        if status == 3:
            platform.qr.pop(qid)["client"].close()
            logger.info("%s%s 在手机上取消了扫码登录", self.app.who(), name)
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
            self.app.save_sessions(platform)

    def logout(self, pid):
        platform = self.app.platform(pid)
        targets = self._browser_platforms() if platform.spec["login"] == "browser" else [platform]
        with self.app.lock:  # under the lock so save_sessions() cannot write the old cookies back in between
            for target in targets:
                self.app.drop(target)
                self.app.store.clear_session(target.id)
                if target.id == "zhs":
                    self.app.store.set(PASSPORT_LAPSED, None)
                    self.app.store.set("zhs_signed_in_at", None)
        logger.info("%s%s 退出登录", self.app.who(), "职教云" if platform.spec["login"] == "browser" else platform.spec["name"])
        self.app.publish({"type": "account"})
        _record(self.app, "platform_logout", platform.id)
        return {}
