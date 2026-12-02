"""Opening a 智慧树 exam from the page: the platform's entry checks, the phone location scan and the picture code,
all of which the student gets through here before the answering job starts."""
import time

import core.log
from core.auth import AuthenticationExpired, PlatformUnavailable
from zhs.answer import exam_entry_check
from zhs.api import ZHSError
from web.errors import HttpError
from web.platforms import CACHE_TTL, _course_id, _data_url

# Into the daily log file like the platform modules, so the admin's log export shows blocked exam entries.
logger = core.log.Logger(__name__).get_log()


class ExamEntry:
    """Exam entry for one Studia's person, with that Studia's sign-in and exam lists."""

    def __init__(self, app):
        self.app = app

    def _entry(self, platform, course_id, task_id):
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

    def captcha(self, pid, course_id, task_id):
        """A fresh entry picture code for one 智慧树 exam, read with this account's own login. The first one
        follows the platform's own checks (exception, progress, location, face…): when the exam asks for a phone
        location scan first, it returns the location QR code so the student can scan it right here; an exam that
        still needs the platform's page (e.g. face check) gets the reason instead."""
        platform = self.app.platform(pid)
        item = self._entry(platform, course_id, task_id)
        client = self.app.client(platform)
        warning = ""
        entry = item.get("_entry") or {}
        course_name = self._course_name(platform, course_id)
        exam_name = item.get("name") or task_id
        try:
            with self.app.lock:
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
                with self.app.lock:
                    platform.entry_checked[task_id] = time.time()
            client.shared_exam_sso()
            image, key = client.shared_exam_captcha()
        except AuthenticationExpired:
            raise self.app.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            logger.warning("取考试验证码失败 · %s · 课程「%s」（%s）· 考试「%s」· %s",
                           platform.spec["name"], course_name, course_id, exam_name, exc)
            raise HttpError(502, "取验证码失败：%s" % exc)
        with self.app.lock:
            platform.captcha[task_id] = key
        return {"step": "captcha", "image": _data_url(image), "warning": warning, "start": bool(item.get("_start")),
                "remain": entry.get("remain")}

    def location_status(self, pid, course_id, task_id):
        """Whether the student's phone scan in 知到 App enabled location for this exam."""
        platform = self.app.platform(pid)
        z = self._entry(platform, course_id, task_id)["zhs"]
        client = self.app.client(platform)
        try:
            client.shared_exam_sso()
            passed = client.shared_location_passed(z["courseId"], z["examId"])
        except AuthenticationExpired:
            raise self.app.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "查询定位状态失败：%s" % exc)
        return {"passed": bool(passed)}

    def location_qr(self, pid, body):
        """A fresh location QR code for an exam whose phone scan is still waiting."""
        platform = self.app.platform(pid)
        course_id, task_id = str(body.get("course") or ""), str(body.get("task") or "")
        z = self._entry(platform, course_id, task_id)["zhs"]
        client = self.app.client(platform)
        try:
            client.shared_exam_sso()
            qr = client.shared_location_qr(z["courseId"], z["examId"])
        except AuthenticationExpired:
            raise self.app.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "取定位二维码失败：%s" % exc)
        return {"qr": _data_url(qr)}

    def captcha_check(self, pid, body):
        """Hand the typed code to the platform, as its exam page does before opening the paper. A wrong code
        comes back with a new picture to try."""
        platform = self.app.platform(pid)
        course_id, task_id = str(body.get("course") or ""), str(body.get("task") or "")
        code = str(body.get("code") or "").strip()
        z = self._entry(platform, course_id, task_id)["zhs"]
        if not code:
            raise HttpError(400, "请输入验证码")
        with self.app.lock:
            key = platform.captcha.pop(task_id, None)
        if not key:
            raise HttpError(409, "验证码过期了，请换一张")
        client = self.app.client(platform)
        try:
            if client.shared_exam_captcha_check(code, key, z["stuExamId"]):
                with self.app.lock:
                    platform.entry_checked.pop(task_id, None)  # the next entry walks the checks again
                return {"ok": True}
        except AuthenticationExpired:
            raise self.app.expire(platform)
        except (PlatformUnavailable, ZHSError) as exc:
            raise HttpError(502, "验证失败：%s" % exc)
        return dict(self.captcha(pid, course_id, task_id), ok=False, message="验证码不对，换了一张，请再输一次")
