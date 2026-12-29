"""The platforms Studia studies on, and one person's account on each: its client, cached lists and logins in progress."""
import base64
import hashlib
import re
import threading

from core.icve_catalog import offering_key
from cx.api import CxApi
from cx.main import CxHandler
from cx.decode import course_id as cx_course_id
from zhs.api import ZHSApi, course_offers
from zhs.main import ZHSHandler, course_units as zhs_units
from web.icve import IcveApi, course_units as icve_units, site_of
from zjy.main import is_fast

# The platform's unit and paper lists take seconds to tens of seconds; reuse them for a while.
CACHE_TTL = 600
# A list with a paper the student must open on the platform first (智慧树's exams) can change any moment.
WAITING_TTL = 30

# Order is the sidebar order. "answer"/"review" mark what the web UI can run today.
PLATFORMS = {
    # Three sites behind one sign-in (web/icve.py); the id dates from when MOOC was the only one.
    "mooc": {"name": "智慧职教", "short": "智慧职教", "login": "browser", "api": IcveApi,
             "units": icve_units, "study": True, "answer": True, "review": False},
    "zhs": {"name": "智慧树", "short": "智慧树", "login": "qr", "api": ZHSApi,
            "handler": ZHSHandler, "units": zhs_units, "study": True, "answer": True, "review": True, "qa": True,
            "needs_ai": False},
    "cx": {"name": "学习通", "short": "学习通", "login": "qr", "api": CxApi,
           "handler": CxHandler,
           "units": lambda client, row: CxHandler(client).course_units(row),
           "study": True, "answer": True, "review": False, "needs_ai": False},
}
# Ids pages, sign-in links and reports from before the merge still use.
OLD_IDS = {"zyk": "mooc"}


class Platform:
    """One platform account: its client, cached courses and an in-flight login."""

    def __init__(self, pid):
        self.id = pid
        self.spec = PLATFORMS[pid]
        self.client = None
        self.rows = []
        self.offerings = {}
        self.list_sequence = self.list_applied = 0
        self.unread = []  # names of the 智慧职教 sites whose courses the last list could not read
        self.entries = {}
        # (kind, course id) -> (time, value) for the slow unit and paper lists.
        self.cache = {}
        self.score_reads = {}
        self.cache_lock = threading.Lock()
        # A previous login's reads must not populate the new account's cache.
        self.epoch = 0
        # Manual refreshes and finished jobs supersede earlier reads of just that course.
        self.catalog_versions = {}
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
                "features": {"study": bool(spec.get("study")), "answer": spec["answer"],
                             "review": spec["review"], "qa": bool(spec.get("qa"))}}


def _course_id(pid, row):
    if "_web_id" in row:
        return row["_web_id"]
    if pid == "cx":
        return cx_course_id(row)
    if pid == "zhs":
        z = row.get("zhs") or {}
        return "%s-%s" % (z.get("kind"), z.get("courseId") or z.get("secret"))
    if row.get("_site") == "zjy":  # one school course is taught in many offerings: the course id alone is not enough
        return "zjy-" + re.sub(r"[^\w-]", "_", str(row.get("courseInfoId")))
    for key in ("courseId", "id", "courseInfoId", "openId"):
        if row.get(key) not in (None, ""):
            return re.sub(r"[^\w-]", "_", str(row[key]))
    return re.sub(r"[^\w-]", "_", str(row.get("courseName") or "course"))


def identify_courses(platform, rows):
    """Keep legacy links for unique courses. A reused ID must never select the first class by accident."""
    courses = {}
    for raw in rows:
        row = dict(raw)
        row.pop("_web_id", None)
        cid = _course_id(platform.id, row)
        if platform.id == "zhs":
            z = row["zhs"]
            offering = (z.get("kind"), z.get("recruitId"), z.get("classId"), z.get("secret"))
        elif platform.id == "mooc":
            offering = offering_key(site_of(row), row)
        else:
            offering = cid  # Chaoxing's ID already includes the class.
        platform.offerings.setdefault(cid, set()).add(offering)
        courses.setdefault((cid, offering), row)
    for (cid, offering), row in courses.items():
        if len(platform.offerings[cid]) > 1:
            suffix = hashlib.sha256(repr(offering).encode()).hexdigest()[:16]
            row["_web_id"] = "%s-%s" % (cid, suffix)
    return list(courses.values())


def read_only_course(pid, row):
    """A course whose work has to be done on the platform itself (智慧树 翻转课): the catalog is
    shown for reference, but Studia cannot study or answer it."""
    if pid != "zhs":
        return False
    return (row.get("zhs") or {}).get("kind") == "hike"


def course_features(pid, row, shares=None):
    """What one course can run: the platform's features, narrowed by the course's assessment rule
    (zhs.api.course_offers). Read-only courses run nothing here."""
    spec = PLATFORMS[pid]
    if read_only_course(pid, row):
        return {"study": False, "answer": False, "review": False, "qa": False}
    offers = course_offers(row, shares) if pid == "zhs" else {"review": False, "qa": False}
    return {"study": not (site_of(row) == "zjy" and (is_fast(row) or row.get("_bare"))),
            "answer": bool(spec["answer"]),
            "review": bool(spec["review"]) and offers["review"],
            "qa": bool(spec.get("qa")) and offers["qa"]}


def _data_url(image):
    mime = "image/png" if image[:4] == b"\x89PNG" else "image/gif" if image[:4] == b"GIF8" else "image/jpeg"
    return "data:%s;base64,%s" % (mime, base64.b64encode(image).decode("ascii"))
