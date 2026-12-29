from __future__ import annotations

import base64
import json
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from core.log import Logger
from core.auth import AuthenticationExpired, PlatformResponseError, PlatformUnavailable, StudyAuthenticationExpired
from core.observability.events import record_upstream_failure
from core.observability.redact import clean_message, type_shape
from core.task_metrics import nonnegative_number
from zhs.rules import ZHS_ASSESSMENT_RULES

logger = Logger(__name__).get_log()

IV = b"1g3qqdh4jvbskb9x"
KEYS = {
    "home": b"7q9oko0vqb3la20r",
    "video": b"azp53h0kft7qi78q",
    "ai": b"hw2fdlwcj4cs1mx7",
    "exam": b"onbfhdyvz8x7otrp",
}
EV_KEY = "zzpttjd"
BASE = "https://onlineservice-api.zhihuishu.com"
PASSPORT = "https://passport.zhihuishu.com"
STUONLINE = "https://stuonline.zhihuishu.com"
STUDY = "https://studyservice-api.zhihuishu.com"
AI = "https://kg-ai-run.zhihuishu.com"
AI_TASK = "https://kg-run-student.zhihuishu.com"
EXAM = "https://studentexamtest.zhihuishu.com"
NEWBASE = "https://newbase.zhihuishu.com"
HOMEWORK = "https://studentexam-api.zhihuishu.com"
TAURUS = "https://taurusexam-api.zhihuishu.com"
HIKE_SERVICE = "https://hikeservice.zhihuishu.com"
HIKE_RESOURCES = "https://studyresources.zhihuishu.com"
HIKE_PAGE = "https://hike.zhihuishu.com"
# 共享课试卷请求使用答题页的来源信息。
EXAM_PAGE = "https://onlineexamh5new.zhihuishu.com"

HOMEWORK_GATEWAY = HOMEWORK + "/studentExam/gateway/t/v1"
TAURUS_GATEWAY = TAURUS + "/taurusExam/gateway/t/v1"

HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
    ),
    "Origin": "https://studyh5.zhihuishu.com",
    "Referer": "https://studyh5.zhihuishu.com/",
}

STUDY_GATEWAY = STUDY + "/gateway/t/v1"
AI_GATEWAY = AI + "/run/gateway/t/stu"
AI_STUDY_WRITES = frozenset({
    AI_GATEWAY + "/studyRecord/report",
    AI_GATEWAY + "/studyRecord/completed",
})

# ---------------------------------------------------------------- 失败诊断
# One warning line per failed call, so a log shows which endpoint failed and what the
# platform said. Never the request, the full response, cookies, secretStr or account data.

# Response fields that name the kind of verification, when the platform sends one.
CAPTCHA_TYPE_FIELDS = ("captchaType", "verifyType", "validateType", "checkType")


class _Json(dict):
    """A decoded JSON object that remembers the HTTP status and elapsed ms it came with."""
    http_status = None
    elapsed_ms = None


def _captcha_type(result):
    """The verification type only when the platform names it in a field; never guessed."""
    data = result.get("data") if isinstance(result, dict) else None
    for source in (result, data):
        if isinstance(source, dict):
            for field in CAPTCHA_TYPE_FIELDS:
                value = source.get(field)
                if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
                    return "%s=%s" % (field, clean_message(value, 40))
    return "未知"


class ZHSError(RuntimeError):
    pass


class ZHSApiError(ZHSError):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(f"智慧树接口返回 {code}：{message}")


class CaptchaRequired(ZHSError):
    pass


class StudyTimeLimit(ZHSError):
    pass


def encrypt(text, key):
    cipher = AES.new(key, AES.MODE_CBC, IV)
    data = pad(text.encode("utf-8"), AES.block_size)
    return base64.b64encode(cipher.encrypt(data)).decode("ascii")


def decrypt(text, key):
    cipher = AES.new(key, AES.MODE_CBC, IV)
    data = cipher.decrypt(base64.b64decode(text))
    return unpad(data, AES.block_size).decode("utf-8")


def encode_ev(values):
    text = ";".join(str(value) for value in values)
    parts = []
    for index, char in enumerate(text):
        mixed = ord(char) ^ ord(EV_KEY[index % len(EV_KEY)])
        parts.append(format(mixed, "02x")[-4:])
    return "".join(parts)


def _percent(value):
    """Course progress arrives as 58, "58.3" or "58.3%"; None when absent."""
    try:
        return round(float(str(value).strip().rstrip("%")))
    except (TypeError, ValueError, OverflowError):
        return None


def _shared_key(item):
    return (str(item.get("recruitId") or ""),
            str(item.get("secret") or item.get("recruitAndCourseId") or item.get("id") or item.get("courseId") or ""))


# 考核项 → scoreAssessRuleDto 的字段，按成绩分析页的顺序（统一源自 zhs/rules.py）。
SCORE_SHARES = tuple((rule.key, rule.api_field) for rule in ZHS_ASSESSMENT_RULES)


def course_offers(row, shares=None):
    """这门课用不用得上每日复习、问答区：每日复习只攒学习习惯分，问答区只攒问答互动分，
    所以只给共享课，并且考核规则里这一项大于 0 才开。shares 读不到（None）时不收窄。"""
    shared = (row.get("zhs") or {}).get("kind") == "shared"
    earns = lambda name: shares is None or shares.get(name, 0) > 0
    return {rule.feature: shared and earns(rule.key) for rule in ZHS_ASSESSMENT_RULES if rule.feature}


class WatchPoints:
    def __init__(self, start=0):
        self.points = [0, 1]
        self.last = int(start) or 1

    def add(self, end):
        for point in range(self.last, int(end) + 1, 2):
            self.points.append(point // 5 + 2)
        self.last = int(end)

    def text(self):
        return ",".join(str(point) for point in self.points)

    def reset(self, start=0):
        self.__init__(start)


class ZHSApi:
    def __init__(self, access_token=None, token=None, username=None, password=None, session=None):
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        self.username = username
        self.password = password
        self.user_info = None
        self._shared_sso_done = False
        saved = access_token or token
        if saved:
            self.load_cookies(saved)

    @property
    def access_token(self):
        cookies = [
            {"name": cookie.name, "value": cookie.value, "domain": cookie.domain, "path": cookie.path,
             **({"expires": cookie.expires} if cookie.expires is not None else {}),
             **({"secure": True} if cookie.secure else {})}
            for cookie in self.session.cookies
        ]
        return json.dumps(cookies, ensure_ascii=False) if cookies else ""

    def load_cookies(self, text):
        try:
            cookies = json.loads(text)
            for cookie in cookies:
                self.session.cookies.set(
                    cookie["name"],
                    cookie["value"],
                    domain=cookie.get("domain") or "",
                    path=cookie.get("path") or "/",
                    expires=cookie.get("expires"),
                    secure=cookie.get("secure", False),
                )
        except (ValueError, TypeError, KeyError):
            raise AuthenticationExpired("保存的智慧树登录无效，请重新扫码") from None
        account = self.uuid
        if account:
            self.session.cookies.set("exitRecod_" + account, "2", domain="zhihuishu.com")
        self._shared_sso_done = False

    @property
    def uuid(self):
        value = self.session.cookies.get("CASLOGC")
        if not value:
            return None
        try:
            return json.loads(urllib.parse.unquote(value)).get("uuid")
        except (ValueError, AttributeError):
            return None

    def close(self):
        self.session.close()

    def _request(self, method, url, *, params=None, data=None, json_body=None,
                 allow_redirects=True, expect_json=True, origin=None):
        headers = None
        if origin:
            headers = {"Origin": origin, "Referer": origin + "/"}
        t0 = time.monotonic()
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                data=data,
                json=json_body,
                headers=headers,
                timeout=(10, 30),
                allow_redirects=allow_redirects,
            )
        except requests.RequestException as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            # The exception text can contain the full URL with its query; only its class is logged.
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                message=type(exc).__name__,
                elapsed_ms=elapsed_ms,
            )
            raise PlatformUnavailable("暂时无法连接智慧树，请稍后重试") from None
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if response.status_code in (401, 403):
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                status=response.status_code,
                elapsed_ms=elapsed_ms,
            )
            if response.status_code == 401 and url in AI_STUDY_WRITES:
                endpoint = url[len(AI_GATEWAY) + 1:]
                raise StudyAuthenticationExpired(
                    "智慧树学习接口 %s 登录已过期（HTTP 401）" % endpoint,
                    endpoint=endpoint, status=401)
            raise AuthenticationExpired("智慧树登录已过期，请重新扫码",
                                        endpoint=url, status=response.status_code)
        if response.status_code >= 400:
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                status=response.status_code,
                elapsed_ms=elapsed_ms,
            )
            # 5xx/408/429 come and go; any other 4xx means the request itself no longer fits.
            passing = response.status_code >= 500 or response.status_code in (408, 425, 429)
            raise (PlatformUnavailable if passing else PlatformResponseError)(
                f"智慧树返回 HTTP {response.status_code}，请稍后重试",
                endpoint=url, status=response.status_code)
        if not expect_json:
            return response
        try:
            result = response.json()
        except ValueError:
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                status=response.status_code,
                message="响应不是 JSON",
                elapsed_ms=elapsed_ms,
            )
            raise PlatformResponseError("智慧树响应无法解析，请稍后重试") from None
        if not isinstance(result, dict):
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                status=response.status_code,
                message="响应是 %s，不是对象" % type_shape(result),
                elapsed_ms=elapsed_ms,
            )
            raise PlatformResponseError("智慧树返回了未知格式，请稍后重试")
        result = _Json(result)
        result.http_status = response.status_code
        result.elapsed_ms = elapsed_ms
        return result

    def _secure_form(self, payload, key):
        body = dict(payload or {})
        timestamp = int(time.time() * 1000)
        body["dateFormate"] = timestamp
        return {
            "secretStr": encrypt(json.dumps(body), KEYS[key]),
            "dateFormate": str(timestamp),
        }

    def secure(self, url, payload, *, key="video", ok=0, as_json=False, method="POST",
               captcha_ev=None, captcha_vision=None, optional=False):
        form = self._secure_form(payload, key)
        if method.upper() == "GET":
            result = self._request("GET", url, params=form)
        elif as_json:
            result = self._request("POST", url, json_body=form)
        else:
            result = self._request("POST", url, data=form)

        code = result.get("code", ok)
        if code != ok and code == -12:
            # 先把平台真实返回记下来：验证类型决定能不能自动通过，
            # 没这条日志就只能靠猜。
            record_upstream_failure(
                logger,
                platform="智慧树",
                method=method,
                url=url,
                status=getattr(result, "http_status", None),
                biz_code=code,
                message=result.get("message") or result.get("msg") or "",
                payload=result,
                elapsed_ms=getattr(result, "elapsed_ms", None),
                captcha=True,
                captcha_type=_captcha_type(result),
            )
            kind = _captcha_type(result).lower()
            captcha_type = "puzzle" if "jigsaw" in kind or "slide" in kind else "space"
            if (captcha_ev is not None and url.startswith(STUDY_GATEWAY + "/learning/") and
                    self.pass_captcha(captcha_ev, vision=captcha_vision, captcha_type=captcha_type)):
                form = self._secure_form(payload, key)
                if method.upper() == "GET":
                    result = self._request("GET", url, params=form)
                elif as_json:
                    result = self._request("POST", url, json_body=form)
                else:
                    result = self._request("POST", url, data=form)
                code = result.get("code", ok)
        if code != ok:
            message = result.get("message") or result.get("msg") or ""
            # An optional call refused by the platform is expected and handled by its caller;
            # warning about it put a scary line in the user's job log on every run.
            if not optional or code == -12:
                record_upstream_failure(
                    logger,
                    platform="智慧树",
                    method=method,
                    url=url,
                    status=getattr(result, "http_status", None),
                    biz_code=code,
                    message=message,
                    payload=result,
                    elapsed_ms=getattr(result, "elapsed_ms", None),
                    captcha=(code == -12),
                    captcha_type=_captcha_type(result) if code == -12 else None,
                )
            if code == -12:
                raise CaptchaRequired("智慧树要求验证码，请到网页完成验证后重试")
            raise ZHSApiError(code, message)
        return result

    def pass_captcha(self, ev, *, vision=None, captcha_type="space"):
        """验证令牌须经智慧树确认后才允许重试。"""
        from zhs import slider

        if not ev:
            logger.warning("缺少学习验证上下文，需要人工处理")
            return False
        cookies = [
            {"name": c.name, "value": c.value, "domain": c.domain or "", "path": c.path or "/"}
            for c in self.session.cookies
        ]
        try:
            validate, _ = slider.solve(cookies, page_url="https://studyvideoh5.zhihuishu.com/stuStudy",
                                       captcha_type=captcha_type, vision=vision)
        except Exception as exc:
            logger.warning("自动验证未完成：%s", type(exc).__name__)
            return False
        if not validate:
            return False
        try:
            form = self._secure_form({"token": validate, "ev": ev, "checkType": 1}, "video")
            result = self._request("POST", STUDY_GATEWAY + "/learning/validateSlideToken", data=form)
        except (ZHSError, PlatformUnavailable, AuthenticationExpired):
            logger.warning("智慧树未能确认验证结果")
            return False
        data = result.get("data")
        accepted = isinstance(data, dict) and data.get("status") in (200, "200") and data.get("pass") is True
        if accepted:
            logger.info("智慧树已确认验证通过")
        else:
            logger.warning("智慧树未确认验证通过")
        return accepted

    def login_qr(self):
        self._request(
            "GET",
            PASSPORT + "/login",
            params={"service": BASE + "/login/gologin"},
            expect_json=False,
        )
        result = self._request("GET", PASSPORT + "/qrCodeLogin/getLoginQrImg")
        if not result.get("qrToken") or not result.get("img"):
            raise ZHSError("二维码获取失败")
        return result["qrToken"], base64.b64decode(result["img"])

    def login_qr_status(self, qr_token):
        return self._request(
            "GET",
            PASSPORT + "/qrCodeLogin/getLoginQrInfo",
            params={"qrToken": qr_token},
        )

    def finish_qr_login(self, once_password):
        self._request(
            "GET",
            PASSPORT + "/login",
            params={"service": BASE + "/login/gologin", "pwd": once_password},
            allow_redirects=True,
            expect_json=False,
        )
        if len(self.session.cookies) == 0:
            raise ZHSError("登录后未获得 cookie")

    def shared_courses(self):
        url = BASE + "/gateway/t/v1/student/course/share/queryShareCourseInfo"
        courses = []
        total_pages = 1
        page = 1
        seen = set()
        while page <= total_pages:
            result = self.secure(
                url,
                {"status": 0, "pageNo": page, "pageSize": 5},
                key="home",
                ok=200,
            )
            data = result.get("result") if isinstance(result, dict) else None
            if not isinstance(data, dict) or not isinstance(data.get("courseOpenDtos"), list):
                raise PlatformResponseError("智慧树课程列表返回格式异常，请稍后重试")
            items = data["courseOpenDtos"]
            total = self._int_or_zero(data.get("totalCount"))
            total_pages = max(total_pages, (total + 4) // 5)
            if total_pages > 200:
                raise PlatformResponseError("智慧树课程列表页数过多，无法完整读取，请稍后重试")
            if not items and (page > 1 or total > 0):
                raise PlatformResponseError("智慧树课程列表分页不完整，请稍后重试")
            keys = {_shared_key(item) for item in items if isinstance(item, dict)}
            if page > 1 and not keys.difference(seen):
                raise PlatformResponseError("智慧树课程列表分页重复，请稍后重试")
            courses.extend(items)
            seen.update(keys)
            page += 1
        return courses

    def score_shares(self, course_id, recruit_id):
        """共享课考核规则（成绩分析页的 scoreAssessRuleDto）里各项占的分，满分 100。

        habit 是学习习惯分（每日复习攒的），interactive 是问答互动分（问答区攒的）。
        """
        result = self._request(
            "POST", STUONLINE + "/stuonline/json/stuLearnReportNew/loadStuLearingTab/",
            data={"courseId": course_id, "recruitId": recruit_id, "type": "l", "courseTypeEs": 1},
            origin=STUONLINE,
        )
        rule = result.get("scoreAssessRuleDto")
        if not isinstance(rule, dict):
            raise PlatformResponseError("智慧树考核规则返回格式异常")
        return {name: _percent(rule.get(field)) or 0 for name, field in SCORE_SHARES}

    def score_earned(self, course_id, recruit_id):
        """共享课每项已经拿到的分（成绩分析页「我的得分」），和 score_shares 的各项对应；
        另有 usual 平时分、total 当前总分。习惯分和互动分各在自己的标签接口里。"""
        def read(path, **extra):
            return self._request("POST", STUONLINE + "/stuonline/json/stuLearnReportNew/" + path,
                                 data=dict(courseId=course_id, recruitId=recruit_id, **extra), origin=STUONLINE)
        ssd = read("loadStuLearnReport/", stuRankType="classRank").get("ssd")
        if not isinstance(ssd, dict):
            raise PlatformResponseError("智慧树成绩返回格式异常")
        habit = read("loadStuHabit/", type="l", courseTypeEs=1)
        forum = read("loadCourseForum/", type="l", courseTypeEs=1)
        number = lambda value: float(nonnegative_number(value) or 0)
        mine = ((forum.get("qaStatisticsMap") or {}).get("myInteractionDto")) or {}
        count = lambda *names: int(next((number(mine[n]) for n in names if mine.get(n) is not None), 0))
        qualified = nonnegative_number(mine.get("vqHaveVaAllAmount"))
        return {"progress": number(ssd.get("courseScore")), "habit": number(habit.get("learnedHabitScore")),
                "interactive": number(forum.get("learnedInteractiveScore")),
                # 智慧树成绩分析页（stuLearnReport.js）将知识点掌握度得分存放在历史字段 ssd.bbsScore 中
                "knowledge": number(ssd.get("bbsScore")),
                "test": number(ssd.get("examScore")),
                "meet": number(ssd.get("meetScore")), "final": number(ssd.get("finalScore")),
                "usual": number(ssd.get("usualScore")), "total": number(ssd.get("totalScore")),
                # 「我的互动」：有效问答、收到的回答、获得至少 5 个有效回答的提问数
                "qa": {"answers": count("validAnswerAmount", "effectiveAnswer"),
                       "questions": count("validQuestionAmount", "effectiveQuestion"),
                       "received": count("getAnswer"),
                       "qualified": int(qualified) if qualified is not None and qualified == qualified.to_integral_value() else None}}

    def ai_courses(self):
        result = self.secure(
            BASE + "/gateway/t/v1/student/queryStudentAICourseList",
            {"status": 3},
            key="home",
            ok=0,
        )
        courses = result.get("rt")
        if not isinstance(courses, list):
            raise PlatformResponseError("智慧树课程列表返回格式异常，请稍后重试")
        return courses

    def _hike_get(self, url, params):
        params["_"] = int(time.time() * 1000)
        result = self._request("GET", url, params=params, allow_redirects=False, origin=HIKE_PAGE)
        if 300 <= result.http_status < 400:
            raise PlatformResponseError("智慧树翻转课接口发生跳转，请稍后重试")
        message = str(result.get("message") or result.get("msg") or "")
        if str(result.get("code")) == "-12" or any(hint in message for hint in ("滑块验证", "验证码", "请完成安全验证")):
            raise CaptchaRequired("请到智慧树网页完成验证，再刷新翻转课目录")
        for field in ("code", "status"):
            code = result.get(field)
            if code is not None and str(code) not in ("0", "200"):
                raise ZHSApiError(code, clean_message(message))
        return result

    def hike_courses(self):
        account = self.uuid
        if not account:
            return []
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        result = self._hike_get(
            HIKE_SERVICE + "/student/course/aided/getMyCourseList",
            {"uuid": account, "data": stamp},
        )
        payload = result.get("result")
        if not isinstance(payload, dict) or "startInngcourseList" not in payload:
            raise PlatformResponseError("智慧树翻转课列表返回格式异常，请稍后重试")
        courses = payload.get("startInngcourseList")
        if courses is None:
            return []
        if not isinstance(courses, list):
            raise PlatformResponseError("智慧树翻转课列表返回格式异常，请稍后重试")
        return courses

    def hike_resources(self, course_id):
        if not str(course_id).isdigit() or self._int_or_zero(course_id) <= 0:
            raise ZHSError("翻转课标识无效")
        result = self._hike_get(
            HIKE_RESOURCES + "/studyResources/stuResouce/queryResourceMenuTree",
            {"courseId": course_id},
        )
        nodes = result.get("rt")
        if not isinstance(nodes, list):
            raise PlatformResponseError("智慧树翻转课资源目录返回格式异常，请稍后重试")
        return nodes

    def my_course_list(self, page_size=9999, strict=False):
        rows = []
        sources = [("共享课", self.shared_courses, self._shared_row),
                   ("智慧课程", self.ai_courses, self._ai_row)]
        if self.uuid:
            sources.append(("翻转课", self.hike_courses, self._hike_row))
        # Read every source side by side; the page waits on them right after a scan.
        with ThreadPoolExecutor(len(sources)) as pool:
            reads = [(name, pool.submit(read), row_of) for name, read, row_of in sources]
        failed = []
        seen = set()
        for name, read, row_of in reads:
            try:
                items = read.result()
                if not isinstance(items, list):
                    raise PlatformResponseError("智慧树%s列表返回格式异常，请稍后重试" % name)
            except Exception as exc:
                if isinstance(exc, AuthenticationExpired) and name != "翻转课":
                    raise
                failed.append(name)
                logger.warning("读取智慧树%s失败：%s", name, exc)
                continue
            for row in map(row_of, items):
                if not row:
                    continue
                info = row["zhs"]
                key = (info["kind"], _shared_key(info) if info["kind"] == "shared"
                       else (info["courseId"], info.get("classId")))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(row)

        if not rows and "共享课" in failed and "智慧课程" in failed:
            raise PlatformUnavailable("智慧树课程列表读取失败，请稍后重试")
        result = {"rows": rows}
        if failed:
            result["unread"] = failed
        return result

    def _shared_row(self, item):
        if not isinstance(item, dict):
            return None
        # The live list names the course key "secret"; older responses used recruitAndCourseId.
        secret = item.get("secret") or item.get("recruitAndCourseId")
        recruit_id = self._int_or_zero(item.get("recruitId"))
        if not isinstance(secret, str) or not secret.strip() or recruit_id <= 0:
            logger.warning("跳过缺少共享课标识的课程：%s", item.get("courseName"))
            return None
        course_id = self._int_or_zero(item.get("courseId"))
        if course_id <= 0:
            course_info = item.get("courseInfo")
            if not isinstance(course_info, dict):
                course_info = {}
            course_id = self._int_or_zero(course_info.get("courseId"))
        row = {
            "courseName": item.get("courseName") or "未命名课程",
            "courseInfoName": "共享课",
            "zhs": {
                "kind": "shared",
                "secret": secret,
                "recruitId": recruit_id,
                "courseId": course_id,
            },
        }
        progress = _percent(item.get("progress"))
        if progress is not None:
            row["studySpeed"] = progress
        return row

    def _hike_row(self, item):
        if not isinstance(item, dict) or not str(item.get("courseId")).isdigit():
            return None
        course_id = self._int_or_zero(item["courseId"])
        if course_id <= 0:
            logger.warning("跳过缺少翻转课标识的课程：%s", item.get("courseName"))
            return None
        return {
            "courseName": item.get("courseName") or "未命名课程",
            "courseInfoName": "翻转课",
            "zhs": {"kind": "hike", "courseId": course_id},
        }

    def _ai_row(self, item):
        if not isinstance(item, dict):
            return None
        course_id = self._int_or_zero(item.get("courseId"))
        class_id = self._int_or_zero(item.get("classId"))
        if course_id <= 0 or class_id <= 0:
            return None
        row = {
            "courseName": item.get("courseName") or "未命名课程",
            "courseInfoName": "智慧课程",
            "zhs": {"kind": "ai", "courseId": course_id, "classId": class_id},
        }
        progress = _percent(item.get("schedule"))
        if progress is not None:
            row["studySpeed"] = progress
        return row

    @staticmethod
    def _int_or_zero(value):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return 0

    def shared_gologin(self, secret):
        return self._request(
            "GET",
            STUDY + "/login/gologin",
            params={
                "fromurl": "https://studyh5.zhihuishu.com/videoStudy.html#/studyVideo?recruitAndCourseId="
                + secret
            },
            expect_json=False,
        )

    def shared_course(self, secret):
        return self.secure(STUDY_GATEWAY + "/learning/queryCourse", {"recruitAndCourseId": secret})["data"]

    def shared_videos(self, secret):
        return self.secure(STUDY_GATEWAY + "/learning/videolist", {"recruitAndCourseId": secret})["data"]

    def shared_study_info(self, lesson_ids, video_ids, recruit_id):
        return self.secure(
            STUDY_GATEWAY + "/learning/queryStuyInfo",
            {"lessonIds": lesson_ids, "lessonVideoIds": video_ids, "recruitId": recruit_id},
        )["data"]

    def shared_last_video(self, recruit_id):
        try:
            return self.secure(
                STUDY_GATEWAY + "/learning/queryUserRecruitIdLastVideoId",
                {"recruitId": recruit_id},
            )
        except (AuthenticationExpired, CaptchaRequired):
            raise
        except Exception as exc:
            logger.debug("读取上次观看视频失败：%s", exc)
            return None

    def shared_prelearning(self, payload):
        return self.secure(STUDY_GATEWAY + "/learning/prelearningNote", payload)["data"]

    def shared_question_points(self, payload):
        return self.secure(STUDY_GATEWAY + "/popupAnswer/loadVideoPointerInfo", payload)["data"]

    def shared_popup_question(self, payload):
        return self.secure(STUDY_GATEWAY + "/popupAnswer/lessonPopupExam", payload)["data"]

    def shared_save_popup(self, payload):
        return self.secure(STUDY_GATEWAY + "/popupAnswer/saveLessonPopupExamSaveAnswer", payload)

    def shared_courseware(self, video_id):
        try:
            return self.secure(
                STUDY_GATEWAY + "/course/threeDimensionalCourseWare",
                {"videoId": video_id},
                method="GET",
            )
        except (AuthenticationExpired, CaptchaRequired):
            raise
        except Exception as exc:
            logger.debug("读取课件信息失败：%s", exc)
            return None

    def shared_save_cache(self, payload, *, captcha_ev=None, captcha_vision=None):
        try:
            return self.secure(STUDY_GATEWAY + "/learning/saveCacheIntervalTimeV2", payload,
                               captcha_ev=captcha_ev, captcha_vision=captcha_vision, optional=True)
        except (AuthenticationExpired, CaptchaRequired):
            raise
        except Exception as exc:
            logger.debug("保存缓存进度失败：%s", exc)
            return None

    def shared_save_progress(self, payload, *, captcha_ev=None, captcha_vision=None):
        return self.secure(STUDY_GATEWAY + "/learning/saveDatabaseIntervalTimeV2", payload,
                           captcha_ev=captcha_ev, captcha_vision=captcha_vision)

    def ai_course_basic(self, course_id, class_id):
        return self.secure(
            AI_GATEWAY + "/knowledge-study/course-basic",
            {"courseId": course_id, "classId": class_id},
            key="ai",
            ok=200,
            as_json=True,
        )["data"]

    def ai_resources(self, course_id, class_id, knowledge_id):
        data = self.secure(
            AI_GATEWAY + "/resources/list-knowledge-resource",
            {"courseId": course_id, "classId": class_id, "knowledgeId": knowledge_id},
            key="ai",
            ok=200,
            as_json=True,
        )["data"]
        resources = data.get("resourceList") if isinstance(data, dict) else None
        if not isinstance(resources, list):
            raise PlatformResponseError("智慧树课程资源返回格式异常，请稍后重试")
        return resources

    def ai_complete(self, course_id, class_id, knowledge_id, resources_uid):
        return self.secure(
            AI_GATEWAY + "/studyRecord/completed",
            {
                "courseId": course_id,
                "classId": class_id,
                "knowledgeId": knowledge_id,
                "resourcesUid": resources_uid,
                "watchUId": 1,
            },
            key="ai",
            ok=200,
            as_json=True,
        )

    def ai_video_length(self, course_id, class_id, file_id):
        data = self.secure(
            AI_GATEWAY + "/resources-lab/get-video-time",
            {"courseId": course_id, "classId": class_id, "videoIdList": [file_id]},
            key="ai",
            ok=200,
            as_json=True,
        )["data"]
        return int(data[0]["time"])

    def ai_report(self, course_id, class_id, file_id, knowledge_id, position):
        return self.secure(
            AI_GATEWAY + "/studyRecord/report",
            {
                "courseId": course_id,
                "classId": class_id,
                "fileId": file_id,
                "knowledgeId": knowledge_id,
                "lastWatchTime": position,
                "studyTotalTime": 10,
                "shareCourseId": "",
                "nodeType": 0,
                "watchUId": 1,
            },
            key="ai",
            ok=200,
            as_json=True,
        )

    def open_video(self, video_id=None, file_id=None):
        try:
            if video_id:
                response = requests.get(
                    NEWBASE + "/video/initVideo",
                    params={
                        "jsonpCallBack": "result",
                        "videoID": str(video_id),
                        "_": int(time.time() * 1000),
                    },
                    headers=HEADERS,
                    timeout=(10, 30),
                )
                text = response.text
                start = text.find("(")
                end = text.rfind(")")
                if start < 0 or end <= start:
                    return
                data = json.loads(text[start + 1:end])
                lines = (data.get("result") or {}).get("lines") or []
                line_url = lines[0].get("lineUrl") if lines else None
                if not line_url:
                    return
                with requests.get(line_url, headers=HEADERS, stream=True, timeout=(10, 30)) as stream:
                    stream.raw.read(64 * 1024)
            elif file_id:
                requests.get(
                    NEWBASE + "/video/initVideo",
                    params={"fileId": file_id},
                    headers=HEADERS,
                    timeout=(10, 30),
                )
        except Exception as exc:
            logger.debug("视频流预请求失败：%s", exc)

    # ------------------------------------------------------------ 智慧课程试卷

    @staticmethod
    def _exam_url(path):
        return EXAM + "/gateway/t/v1" + path

    def ai_homework_info(self, course_id, class_id, knowledge_id):
        data = self.secure(
            AI + "/run/gateway/t/stu/exam/questions-paper",
            {
                "scMapId": course_id,
                "courseId": class_id,
                "classId": class_id,
                "knowledgeId": knowledge_id,
            },
            key="ai",
            ok=200,
            as_json=True,
        ).get("data")
        if not isinstance(data, dict):
            raise PlatformResponseError("智慧树作业信息返回格式异常，请稍后重试")
        return data

    def ai_exam_tasks(self, course_id):
        data = self.secure(
            AI_TASK + "/student/gateway/t/task/taskList",
            {"courseId": str(course_id), "taskType": 1, "taskName": "", "status": 0},
            key="ai",
            ok=200,
            as_json=True,
        ).get("data")
        if not isinstance(data, list):
            raise PlatformResponseError("智慧树考试任务返回格式异常，请稍后重试")
        return [task for task in data if isinstance(task, dict) and task.get("taskType") == 1]

    def ai_exam_pull_paper(self, course_id, class_id, exam_test_id):
        return self.secure(
            AI + "/run/gateway/t/task/exam/start-pull-paper",
            {
                "courseId": course_id,
                "classId": class_id,
                "examTestId": exam_test_id,
                "pageNumber": 1,
                "pageSize": 10,
            },
            key="ai",
            ok=200,
            as_json=True,
        )

    def ai_exam_detail(self, payload):
        data = self.secure(
            AI + "/run/gateway/t/task/exam/openExamDetail",
            payload,
            key="ai",
            ok=200,
            as_json=True,
        ).get("data")
        return data if isinstance(data, dict) else {}

    def exam_open(self, payload):
        return self.secure(self._exam_url("/exam/user/openExam"), payload, key="exam", ok=0)

    def exam_sheet(self, exam_test_id, exam_paper_id, *, all_parts):
        payload = {"examTestId": exam_test_id, "examPaperId": exam_paper_id}
        if all_parts:
            data = self.secure(
                self._exam_url("/exam/user/getAnswerSheetInformation"),
                payload,
                key="exam",
                ok=0,
                method="GET",
            ).get("data")
            parts = data.get("partSheetVos") if isinstance(data, dict) else None
        else:
            data = self.secure(
                self._exam_url("/exam/user/getExamSheetInfo"),
                payload,
                key="exam",
                ok=0,
                method="GET",
            ).get("data")
            parts = (data.get("partSheetVos") or [])[:1] if isinstance(data, dict) else None
            if isinstance(data, dict) and not parts:
                parts = [{"questionSheetVos": data.get("questionSheetVos")}]
        questions = []
        for part in parts or []:
            if isinstance(part, dict):
                questions.extend(part.get("questionSheetVos") or [])
        result = []
        for question in questions:
            if not isinstance(question, dict):
                continue
            try:
                qid = int(question.get("questionId"))
                version = int(question.get("version") or 1)
            except (TypeError, ValueError):
                continue
            result.append({"questionId": qid, "version": version})
        return result

    def exam_question(self, exam_test_id, exam_paper_id, question_id, version):
        return self.secure(
            self._exam_url("/question/getExamQuestionInfo"),
            {
                "examTestId": exam_test_id,
                "examPaperId": exam_paper_id,
                "questionId": question_id,
                "version": version,
            },
            key="exam",
            ok=0,
            method="GET",
        ).get("data")

    def exam_save_answer(self, payload):
        return self.secure(self._exam_url("/answer/saveAnswer"), payload, key="exam", ok=0)

    def exam_save_batch(self, payload):
        return self.secure(self._exam_url("/answer/saveBatchAnswer"), payload, key="exam", ok=0)

    def exam_heartbeat(self, exam_test_id, exam_paper_id, seconds):
        return self.secure(
            self._exam_url("/exam/user/updateUserUsedTime"),
            {
                "examTestId": exam_test_id,
                "examPaperId": exam_paper_id,
                "heartbeatTime": seconds,
            },
            key="exam",
            ok=0,
        )

    def exam_submit(self, payload, *, expect_body=True):
        if not expect_body:
            # The submit endpoint answers with an empty body; HTTP status is the only signal.
            self._request(
                "POST",
                self._exam_url("/exam/user/submit"),
                data=self._secure_form(payload, "exam"),
                expect_json=False,
            )
            return {}
        return self.secure(self._exam_url("/exam/user/submit"), payload, key="exam", ok=0)

    # ------------------------------------------------------------ 共享课试卷

    def exam_form(self, url, payload, *, extra=None):
        """Shared-course exam endpoints: no dateFormate, plain status "200".

        Use the answering page's origin without changing the study session headers.
        """
        form = {"secretStr": encrypt(json.dumps(dict(payload or {})), KEYS["exam"])}
        if extra:
            form.update(extra)
        result = self._request("POST", url, data=form, origin=EXAM_PAGE)
        if str(result.get("status")) != "200":
            message = result.get("msg") or result.get("message") or ""
            captcha = "滑块" in message or "验证" in message
            record_upstream_failure(
                logger,
                platform="智慧树",
                method="POST",
                url=url,
                status=getattr(result, "http_status", None),
                biz_code=result.get("status"),
                message=message,
                payload=result,
                elapsed_ms=getattr(result, "elapsed_ms", None),
                captcha=captcha,
                captcha_type=_captcha_type(result) if captcha else None,
            )
            if captcha:
                raise CaptchaRequired(
                    "智慧树拒绝了本次作答请求（%s），请到网页打开该试卷完成验证后重试" % message)
            raise ZHSApiError(result.get("status"), message)
        return result

    def passport_alive(self):
        """登录中心（passport）的票据还在不在。问答区每次进站都靠它认人，它过期了问答区就进不去，
        业务登录却照样能用。顺带「用」了它一次：票据像是没用一阵就过期，隔一会儿碰一下能续上。
        连不上抛 PlatformUnavailable。"""
        try:
            response = self._request(
                "GET", PASSPORT + "/cas/login",
                params={"service": HOMEWORK + "/studentExam/gateway/t/v1/student/getStudentHomework"},
                allow_redirects=False, expect_json=False)
        except AuthenticationExpired:
            return False
        return response.status_code == 302 and "ticket=" in (response.headers.get("Location") or "")

    def signed_in(self):
        """这份登录还能不能用：问一个学习时也要用的业务接口，没登录它回 401/403。

        不问 passport 单点登录：那张票据过两三个小时就失效，业务登录却还能用，
        拿它判断会把正在学习的账号当成掉线、删掉登录。连不上时抛 PlatformUnavailable。
        """
        try:
            self.ai_courses()
        except AuthenticationExpired:
            return False
        return True

    def shared_exam_sso(self):
        if self._shared_sso_done:
            return
        response = self._request(
            "GET",
            PASSPORT + "/cas/login",
            params={"service": HOMEWORK + "/studentExam/gateway/t/v1/student/getStudentHomework"},
            allow_redirects=False,
            expect_json=False,
        )
        location = response.headers.get("Location") or ""
        if response.status_code != 302 or "ticket=" not in location:
            # 单点登录的票据比业务登录短命；它过期时，扫码时建好的考试会话通常还能用。
            # 不当成掉线：真不能用了，考试接口自己会回 401/403。
            logger.warning("智慧树单点登录已过期，沿用已有的考试会话")
            self._shared_sso_done = True
            return
        self._request("GET", location, allow_redirects=True, expect_json=False)
        self._shared_sso_done = True

    def shared_homework_list(self, recruit_id, course_id, flag):
        rt = self.exam_form(
            HOMEWORK_GATEWAY + "/student/getStudentHomework",
            {"recruitId": recruit_id, "courseId": course_id, "flag": flag,
             "pageSize": 200, "pageNum": 0},
        ).get("rt")
        if not isinstance(rt, dict):
            raise PlatformResponseError("智慧树作业列表返回格式异常，请稍后重试")
        # An empty page is {"next": ...} with no list at all, not an empty list.
        rows = rt.get("studentHomeworkList")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise PlatformResponseError("智慧树作业列表返回格式异常，请稍后重试")
        return rows

    def shared_exam_list(self, recruit_id, course_id, flag):
        rt = self.exam_form(
            TAURUS_GATEWAY + "/student/getStudentFinalExam",
            {"courseId": course_id, "recruitId": recruit_id, "flag": flag},
        ).get("rt")
        if not isinstance(rt, list):
            raise PlatformResponseError("智慧树考试列表返回格式异常，请稍后重试")
        return rt

    def shared_school_id(self):
        rt = self.exam_form(
            HOMEWORK_GATEWAY + "/exam/getLoginSchoolInfo", {}).get("rt")
        if not isinstance(rt, dict) or rt.get("schoolId") in (None, ""):
            return ""
        return str(rt["schoolId"])

    def shared_answer_lock(self, exam_id, recruit_id):
        rt = self.exam_form(
            HOMEWORK_GATEWAY + "/answer/getSaveAnswerLockResult",
            {"examId": exam_id, "recruitId": recruit_id},
        ).get("rt")
        state = rt.get("state") if isinstance(rt, dict) else None
        try:
            return int(state)
        except (TypeError, ValueError):
            raise PlatformResponseError("智慧树答案锁状态返回异常，请稍后重试") from None

    # What the platform's exam list asks before it shows the entry picture code, in its order (stuExamWeb
    # bindstateChangeLeft → checkLocationAndFace → checkFaceAndGoExam, 2026-11-25). See zhs.answer.exam_entry_check.
    def shared_exception_action(self, recruit_id, school_id):
        rt = self.exam_form(HOMEWORK_GATEWAY + "/appeal/getStuExceptionAction",
                            {"recruitId": recruit_id, "schoolId": school_id}).get("rt")
        return rt if isinstance(rt, dict) else {}

    def shared_limit_time(self, exam_id, recruit_id):
        """Truthy while the student still has time to sit the exam."""
        return self.exam_form(TAURUS_GATEWAY + "/exam/getStuLimitTime",
                              {"examId": exam_id, "recruitId": recruit_id}).get("rt")

    def shared_progress_rule(self, recruit_id, school_id):
        rt = self.exam_form(TAURUS_GATEWAY + "/student/getStuProgressRule",
                            {"recruitId": recruit_id, "schoolId": school_id}).get("rt")
        return rt if isinstance(rt, dict) else {}

    def shared_location_on(self, course_id, recruit_id, school_id):
        return self.exam_form(HOMEWORK_GATEWAY + "/location/queryIsOpenLocation",
                              {"courseId": course_id, "recruitId": recruit_id, "schoolId": school_id}).get("rt") is True

    def shared_location_passed(self, course_id, exam_id):
        """Whether the phone scan that turns on location went through (1 = passed, 0 = waiting)."""
        rt = self.exam_form(HOMEWORK_GATEWAY + "/location/queryEncodeImageIsPass",
                            {"courseId": course_id, "examId": exam_id}).get("rt")
        return rt in (1, "1")

    def _exam_image(self, url, label):
        if not isinstance(url, str) or not url.strip():
            raise PlatformResponseError("智慧树%s返回格式异常，请稍后重试" % label)
        url = url.strip()
        if url.startswith("data:"):
            try:
                image = base64.b64decode(url.split(",", 1)[1])
            except (IndexError, ValueError):
                raise PlatformUnavailable("智慧树%s无法识别，请换一张" % label) from None
            if not image:
                raise PlatformUnavailable("智慧树%s是空的，请换一张" % label)
            return image
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = EXAM_PAGE + url
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise PlatformResponseError("智慧树%s返回格式异常，请稍后重试" % label)
        image = self._request("GET", url, expect_json=False, origin=EXAM_PAGE).content
        if not image:
            raise PlatformUnavailable("智慧树%s是空的，请换一张" % label)
        return image

    def shared_location_qr(self, course_id, exam_id):
        """The QR image the student scans in 知到 App to enable exam location (onlineexamh5new stuExamWeb)."""
        rt = self.exam_form(HOMEWORK_GATEWAY + "/location/createEncodeImage",
                            {"courseId": course_id, "examId": exam_id}).get("rt")
        return self._exam_image(rt, "定位二维码")

    def shared_face_on(self, recruit_id, school_id):
        """Whether the school checks faces before an exam; anything but resultStatus 0 counts as on."""
        rt = self.exam_form(HOMEWORK_GATEWAY + "/common/queryFaceRecognitionSwitchFromWeb",
                            {"recruitId": recruit_id, "schoolId": school_id}).get("rt")
        return str(rt.get("resultStatus") if isinstance(rt, dict) else None) != "0"

    def shared_exam_captcha(self):
        """The picture code the platform asks for each time an exam is entered, as (image bytes, key).

        The exam list page shows it with the honesty pledge and sends it to codeImgIsRight before it opens the
        paper; doExam answers msg 3 for a paper entered without it (onlineexamh5new stuExamWeb, 2026-11-25).
        """
        rt = self.exam_form(TAURUS_GATEWAY + "/common/changeCodeImg", {}).get("rt")
        url = rt.get("url") if isinstance(rt, dict) else None
        key = rt.get("keyCaptchaKey") if isinstance(rt, dict) else None
        if not isinstance(url, str) or not url or not key:
            raise PlatformResponseError("智慧树验证码返回格式异常，请稍后重试")
        return self._exam_image(url, "验证码图片"), key

    def shared_exam_captcha_check(self, code, key, stu_exam_id):
        """Whether the platform took this picture code for entering the exam (stuExamId is the list's "id")."""
        try:
            rt = self.exam_form(TAURUS_GATEWAY + "/common/codeImgIsRight",
                                {"userCode": code, "captchaKey": key, "encryptedStuExamId": stu_exam_id}).get("rt")
        except CaptchaRequired:  # a refusal that talks of 验证码: the code was wrong or the picture went stale
            return False
        return bool(rt) and rt not in ("false", "0")

    def shared_do_homework(self, recruit_id, exam_id, stu_exam_id, school_id, course_id):
        return self.exam_form(
            HOMEWORK_GATEWAY + "/student/doHomework",
            {"recruitId": recruit_id, "examId": exam_id, "studentExamId": stu_exam_id,
             "schoolId": school_id, "courseId": course_id},
        ).get("rt")

    def shared_do_exam(self, recruit_id, exam_id, stu_exam_id, school_id, course_id):
        return self.exam_form(
            TAURUS_GATEWAY + "/student/doExam",
            {"recruitId": recruit_id, "examId": exam_id, "studentExamId": stu_exam_id,
             "schoolId": school_id, "courseId": course_id, "deviceId": ""},
        ).get("rt")

    def shared_save_answer(self, answer_item, recruit_id, *, exam, captcha_vision=None):
        extra = {"source": "1"} if exam else None
        url = HOMEWORK_GATEWAY + "/answer/saveStudentAnswer"
        payload = {"stuExamAnswer": json.dumps([answer_item]), "recruitId": recruit_id}
        try:
            result = self.exam_form(url, payload, extra=extra)
        except ZHSApiError as error:
            if exam and str(error.code) == "-1" and str(error.message) == "2":
                raise ZHSApiError(
                    error.code, "智慧树要求开启定位：请重新进入这场考试，用知到 App 扫码开启定位后再继续") from None
            raise
        except CaptchaRequired as error:
            chapter_id = answer_item.get("examId")
            if exam or captcha_vision is None or not chapter_id or "滑块验证未通过" not in str(error):
                raise
            from zhs import slider

            accepted = False
            try:
                cookies = [{"name": c.name, "value": c.value, "domain": c.domain or "", "path": c.path or "/"}
                           for c in self.session.cookies]
                token, _ = slider.solve(cookies, page_url=EXAM_PAGE + "/stuExamWeb.html",
                                        captcha_type="space", vision=captcha_vision)
                if token:
                    result = self.exam_form(HOMEWORK_GATEWAY + "/answer/validateSlideToken",
                                            {"recruitId": recruit_id, "token": token,
                                             "checkType": 1, "chapterId": chapter_id})
                    accepted = result.get("pass") is True
            except AuthenticationExpired:
                raise
            except Exception as exc:
                logger.warning("作业自动验证未完成：%s", type(exc).__name__)
            if accepted:
                logger.info("智慧树已确认作业验证通过")
                result = self.exam_form(url, payload, extra=extra)
            else:
                raise
        rt = result.get("rt")
        status = rt.get("statu") if isinstance(rt, dict) else None
        if str(status) == "-10":
            raise CaptchaRequired("智慧树要求进一步验证，请到网页完成验证后重试")
        if str(status) != "1":
            raise ZHSApiError(status, "平台未确认答案保存")
        return result

    def shared_redo_homework(self, recruit_id, exam_id, course_id):
        return self.exam_form(
            HOMEWORK_GATEWAY + "/student/saveCourseTran",
            {"recruitId": recruit_id, "examId": exam_id, "description": "",
             "courseId": course_id},
        )

    def shared_submit_homework(self, recruit_id, exam_id, stu_exam_id, count):
        return self.exam_form(
            HOMEWORK_GATEWAY + "/answer/submit",
            {"recruitId": recruit_id, "examId": exam_id, "stuExamId": stu_exam_id,
             "achieveCount": str(count)},
        ).get("rt")

    def shared_submit_exam(self, recruit_id, exam_id, stu_exam_id, count):
        rt = self.exam_form(
            TAURUS_GATEWAY + "/answer/submit",
            {"recruitId": recruit_id, "examId": exam_id, "stuExamId": stu_exam_id,
             "achieveCount": str(count)},
        ).get("rt")
        if not isinstance(rt, dict):
            raise PlatformResponseError("智慧树交卷结果返回格式异常，请稍后重试")
        # Platform's doExamination apiSubmitExam: statu 1 = submitted (score hidden),
        # statu 0 with score = submitted and immediately graded (nowScore = rt.score).
        statu = str(rt.get("statu"))
        if statu != "1" and not (statu == "0" and rt.get("score") not in (None, "")):
            raise ZHSApiError("statu", rt.get("msg"))
        return rt

    def shared_answer_info(self, recruit_id, stu_exam_id, exam_id, school_id, course_id,
                           question_ids):
        return self.exam_form(
            HOMEWORK_GATEWAY + "/answer/getStuAnswerInfo",
            {"recruitId": recruit_id, "stuExamId": stu_exam_id, "examId": exam_id,
             "schoolId": school_id, "courseId": course_id,
             "questionIds": ",".join(str(qid) for qid in question_ids)},
        ).get("rt")

    def shared_look_homework(self, recruit_id, stu_exam_id, exam_id, school_id, course_id):
        return self.exam_form(
            HOMEWORK_GATEWAY + "/student/lookHomework",
            {"recruitId": recruit_id, "studentExamId": stu_exam_id, "examId": exam_id,
             "schoolId": school_id, "courseId": course_id},
        ).get("rt")
