"""The platforms Studia studies on, and one person's account on each: its client, cached lists and logins in progress."""
import base64
import re
import threading

from cx.api import CxApi
from cx.main import CxHandler
from cx.decode import course_id as cx_course_id
from mooc.api import AIMoocApi
from mooc.main import AIMoocHandler, course_units as mooc_units
from zhs.api import ZHSApi, course_offers
from zhs.main import ZHSHandler, course_units as zhs_units
from zyk.api import ZykApi
from zyk.main import ZykHandler, course_units as zyk_units

# The platform's unit and paper lists take seconds to tens of seconds; reuse them for a while.
CACHE_TTL = 600
# A list with a paper the student must open on the platform first (智慧树's exams) can change any moment.
WAITING_TTL = 30

# Order is the sidebar order. "answer"/"review" mark what the web UI can run today.
PLATFORMS = {
    "mooc": {"name": "MOOC", "short": "MOOC", "login": "browser", "api": AIMoocApi,
             "handler": AIMoocHandler, "units": mooc_units, "answer": True, "review": False, "needs_ai": True},
    "zhs": {"name": "智慧树", "short": "智慧树", "login": "qr", "api": ZHSApi,
            "handler": ZHSHandler, "units": zhs_units, "answer": True, "review": True, "qa": True, "needs_ai": False},
    "zyk": {"name": "资源库", "short": "资源库", "login": "browser", "api": ZykApi,
            "handler": ZykHandler, "units": zyk_units, "answer": True, "review": False, "needs_ai": False},
    "cx": {"name": "学习通", "short": "学习通", "login": "qr", "api": CxApi,
           "handler": CxHandler,
           "units": lambda client, row: CxHandler(client).course_units(row),
           "answer": False, "review": False, "needs_ai": False},
}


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
                "features": {"study": bool(spec.get("handler")), "answer": spec["answer"],
                             "review": spec["review"], "qa": bool(spec.get("qa"))}}


def _course_id(pid, row):
    if pid == "cx":
        return cx_course_id(row)
    if pid == "zhs":
        z = row.get("zhs") or {}
        return "%s-%s" % (z.get("kind"), z.get("courseId") or z.get("secret"))
    for key in ("courseId", "id", "courseInfoId", "openId"):
        if row.get(key) not in (None, ""):
            return re.sub(r"[^\w-]", "_", str(row[key]))
    return re.sub(r"[^\w-]", "_", str(row.get("courseName") or "course"))


def course_features(pid, row, shares=None):
    """What one course can run: the platform's features, narrowed by the course's assessment rule
    (zhs.api.course_offers)."""
    spec = PLATFORMS[pid]
    offers = course_offers(row, shares) if pid == "zhs" else {"review": False, "qa": False}
    return {"answer": bool(spec["answer"]),
            "review": bool(spec["review"]) and offers["review"],
            "qa": bool(spec.get("qa")) and offers["qa"]}


def _data_url(image):
    mime = "image/png" if image[:4] == b"\x89PNG" else "image/gif" if image[:4] == b"GIF8" else "image/jpeg"
    return "data:%s;base64,%s" % (mime, base64.b64encode(image).decode("ascii"))
