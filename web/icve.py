"""智慧职教 as one platform: MOOC, 资源库 and 职教云（校内课） share a sign-in, and their courses one list.

Each site keeps its own client, study code and exam protocol; a course row carries the site it came from (`_site`),
and everything done with that course goes there."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import core.log
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.exam_catalog import collect_catalog
from core.exam_errors import ExamError
from mooc.api import AIMoocApi
from mooc.exam_api import ExamAPI
from mooc.main import AIMoocHandler, course_units as mooc_units
from zjy.api import ZjyApi
from zjy.exam_api import ZjyExamAPI
from zjy.main import ZjyHandler, course_units as zjy_units, mark_bare
from zyk.api import ZykApi
from zyk.exam_api import ZykExamAPI
from zyk.main import ZykHandler, course_units as zyk_units

SITES = {
    "mooc": {"name": "MOOC", "api": AIMoocApi, "handler": AIMoocHandler, "units": mooc_units, "exams": ExamAPI,
             "needs_ai": True},
    "zyk": {"name": "资源库", "api": ZykApi, "handler": ZykHandler, "units": zyk_units, "exams": ZykExamAPI,
            "needs_ai": False},
    "zjy": {"name": "职教云", "api": ZjyApi, "handler": ZjyHandler, "units": zjy_units, "exams": ZjyExamAPI,
            "needs_ai": False},
}

logger = core.log.Logger(__name__).get_log()


def offering_key(site, row):
    # A 职教云 enrolment can change id while retaining the same offering and class.
    offering = row.get("courseInfoId") or row.get("id") or row.get("openId") or row.get("courseId")
    if site == "mooc":
        offering = row.get("id") or offering
    return (site, str(row.get("courseId") or ""), str(offering or ""),
            str(row.get("classId") or row.get("className") or ""))


def _paged_course_rows(client, site, page_size, strict):
    def fetch(page):
        if page == 1:
            return client.my_course_list(page_size=page_size, strict=strict)
        return client.my_course_list(page_num=page, page_size=page_size, strict=strict)

    def checked_rows(payload):
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise PlatformUnavailable("课程列表读取失败，请稍后重试")
        return rows

    try:
        return collect_catalog(fetch, checked_rows, lambda row: offering_key(site, row), page_size=None)
    except ExamError as exc:
        raise PlatformUnavailable("课程分页未读全，请稍后重试") from exc


def site_of(row):
    return row.get("_site") or "mooc"


def unpack(access_token):
    """{site: token} of a saved login; empty unless it reaches every site: one login, all three or none."""
    if not (access_token or "").startswith("{"):  # MOOC's token on its own, from before the sites were merged
        return {}
    saved = json.loads(access_token)
    return {site: saved[site] for site in SITES} if all(saved.get(site) for site in SITES) else {}


def drop_partial_session(store):
    """Delete a saved login that does not reach every site (MOOC and 资源库 used to be signed in on their own).
    True if there was one: the person has to sign in once more."""
    old = store.session("zyk")
    if old:
        store.clear_session("zyk")
    saved = store.session("mooc")
    if saved and unpack(saved.get("access_token")):
        return False
    if saved:
        store.clear_session("mooc")
    return bool(saved or old)


def adopt_old_jobs(saved):
    """资源库 used to be a platform of its own: its task history, and the tasks a restart picks up again."""
    for job in [*(saved.get("history") or ()), *(saved.get("active") or ())]:
        if job.get("platform") == "zyk":
            job["platform"] = "mooc"
    last = saved.get("last")
    if isinstance(last, dict):
        saved["last"] = {("mooc:" + key[4:] if key.startswith("zyk:") else key): at for key, at in last.items()}
    return saved


class IcveApi:
    """One sign-in's clients. A site's client is built when it is first needed: building asks that site who this
    is, and a site that is down must not take the others with it."""

    def __init__(self, token=None, *, access_token=None):
        self._lock = threading.RLock()
        self._clients, self._rows = {}, {}
        self.tokens = unpack(access_token)
        if token:
            self._sign_in(token)

    @property
    def access_token(self):
        return json.dumps(self.tokens) if self.tokens else None

    def _sign_in(self, token):
        def connect(site):
            try:
                client = SITES[site]["api"](token=token)
                if not client.access_token:
                    raise PlatformUnavailable("未获取有效的平台登录状态，请重试")
                return client
            except Exception as exc:
                logger.warning("%s没有登录上：%s", SITES[site]["name"], exc)
                return exc

        found = dict(zip(SITES, self._each(SITES, connect)))
        failed = {site: error for site, error in found.items() if isinstance(error, Exception)}
        self._clients = {site: client for site, client in found.items() if site not in failed}
        if failed:
            self.close()
            raise PlatformUnavailable("%s没有登录上，请重试" % "、".join(SITES[site]["name"] for site in failed))
        self.tokens = {site: client.access_token for site, client in self._clients.items()}

    @staticmethod
    def _each(sites, work):
        with ThreadPoolExecutor(len(SITES)) as pool:
            return list(pool.map(work, sites))

    def site(self, site):
        with self._lock:
            client = self._clients.get(site)
            if client is None:
                client = self._clients[site] = SITES[site]["api"](access_token=self.tokens[site])
            return client

    def my_course_list(self, page_size=9999, strict=True):
        """Every site's courses in one list. A site that fails keeps the courses it last gave and is named in
        `unread`; only when none can be read does the list fail."""
        def read(site):
            try:
                rows = _paged_course_rows(self.site(site), site, page_size, strict)
                rows = [dict(row, _site=site) for row in rows]
                if site == "zjy":
                    mark_bare(self.site(site), rows)
                return rows
            except Exception as exc:
                return exc

        sites = list(self.tokens)
        found = dict(zip(sites, self._each(sites, read)))
        failed = {site: result for site, result in found.items() if isinstance(result, Exception)}
        for error in failed.values():
            if isinstance(error, AuthenticationExpired):
                raise error
        if failed and len(failed) == len(found):
            raise next(iter(failed.values()))
        for site, error in failed.items():
            logger.warning("%s课程没读到：%s", SITES[site]["name"], error)
        self._rows.update({site: rows for site, rows in found.items() if site not in failed})
        return {"rows": [row for site in sites for row in self._rows.get(site, ())],
                "unread": [SITES[site]["name"] for site in failed]}

    def signed_in(self):
        """False once any site confirms its login gone: they were handed out together, and one sign-in renews all."""
        def alive(site):
            try:
                client = self.site(site)
                if hasattr(client, "signed_in"):
                    return client.signed_in()
                client.get_info(strict=True)
                return True
            except AuthenticationExpired:
                return False
            except Exception:
                return None

        answers = self._each(list(self.tokens), alive)
        return False if False in answers else None if None in answers else True

    def close(self):
        with self._lock:
            for client in self._clients.values():
                client.close()


def client_of(client, row):
    """The client a course's own code works with: its site's, or the stand-in of a 回放 as it is."""
    return client.site(site_of(row)) if isinstance(client, IcveApi) else client


def course_units(client, row):
    return SITES[site_of(row)]["units"](client_of(client, row), row)


def exam_course(row):
    """The shared answer runner takes course["id"] as the courseInfoId; outside MOOC a row's id is the enrolment."""
    return row if site_of(row) == "mooc" else dict(row, id=row.get("courseInfoId") or row.get("id"))
