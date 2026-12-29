"""职教云（校内课，zjy2.icve.com.cn）：登录、课程、目录、课件和学习记录。

Protocol read from the site's own pages and checked on a real account 2026-12-25 (docs/ZJY.md)."""
import base64
import hashlib
import io
import json
import math
import re
import threading
import time
import zipfile
from concurrent.futures import CancelledError
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, NamedTuple, Optional
from urllib.parse import urlsplit

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from core.api_client import READ_PAUSES, BaseAPIClient, RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable, authenticated_get
from core.log import Logger
from core.util import course_page

logging = Logger(__name__).get_log()

BASE_URL = "https://zjy2.icve.com.cn/prod-api"
# The resource centre behind the site's file preview: how long a video plays, how many pages a document has.
RESOURCE_URL = "https://urc.icve.com.cn/stage-api"
RESOURCE_PRODUCT = "86f10208b7aa4d04b36c9600827a8272"
PPTX_TAIL = 1024 * 1024  # only the ZIP directory is needed, even for a deck with large media files


def encrypt_param(payload: Any, access_token: str) -> str:
    """The page's encryptData: AES-128-ECB under the first 16 hex digits of the login token's MD5. The server
    URL-decodes what it gets, so the page sends base64's "+" as "%2B"; sent as it is, it arrives as a space."""
    key = hashlib.md5((access_token or "").encode("utf-8")).hexdigest()[:16].encode("ascii")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sealed = base64.b64encode(AES.new(key, AES.MODE_ECB).encrypt(pad(raw, AES.block_size))).decode("ascii")
    return sealed.replace("+", "%2B")


def platform_message(payload) -> str:
    msg = payload.get("msg") if isinstance(payload, dict) else None
    return str(msg).strip()[:60] if msg else ""


_UNLEARNABLE = re.compile(r"该?(?:资源|课件|文件)类型(?:无法学习|不支持学习)(?:[，,]请核对数据)?[。.!！]?")


class UnlearnableResource(RuntimeError):
    """A courseware type that the platform excludes from study progress."""


def raise_if_unlearnable(payload) -> None:
    if not isinstance(payload, dict) or str(payload.get("code")) != "500":
        return
    message = str(payload.get("msg") or payload.get("message") or "").strip()
    if _UNLEARNABLE.fullmatch("".join(message.split())):
        raise UnlearnableResource(message)


MAX_RETRY_AFTER = 300  # longer or unstated 429 cooldowns stop the task instead of sleeping blindly
MAX_PACE_STRETCH = 4.0  # shared write spacing stretches at most 4x after explicit rate limits
MAX_LIMIT_STREAK = 5  # repeated limits without a clean run stop the task even if retries succeed
CLEAN_RECOVERY = 5  # clean writes before relaxing the shared spacing by one step


class _StudyHttpLimit(NamedTuple):
    """Keep the HTTP header distinct from any fields supplied by a JSON payload."""
    seconds: int


def _checked_delay(seconds: int) -> int:
    # RFC 9110 permits Retry-After: 0. The handler still applies its normal
    # account-wide write spacing in the finally block, so this cannot create a
    # tight retry loop.
    if not 0 <= seconds <= MAX_RETRY_AFTER:
        raise RequestRateLimited("职教云限流等待时间无效或超过 5 分钟，请稍后继续学习")
    return seconds


def _header_delay(value: str) -> int:
    text = value.strip() if isinstance(value, str) else ""
    if re.fullmatch(r"[0-9]{1,10}", text):
        return _checked_delay(int(text))
    # RFC HTTP-date, including the older asctime form where UTC is implicit.
    legacy = re.fullmatch(r"[A-Za-z]{3} [A-Za-z]{3} [ 0-9]\d \d\d:\d\d:\d\d \d{4}", text)
    if len(text) <= 64 and (text.endswith(" GMT") or legacy):
        try:
            when = parsedate_to_datetime(text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return _checked_delay(math.ceil(when.timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    raise RequestRateLimited("职教云限流（HTTP 429）的 Retry-After 格式不正确，请稍后重试")


def _message_delay(payload) -> int:
    # Require one unambiguous duration. Do not pick a suffix of a negative or fractional number.
    message = str(payload.get("msg") or payload.get("message") or "") if isinstance(payload, dict) else ""
    compact = "".join(message.split())
    hint = re.search(r"(?:稍等|等待|请在|^|[，,。:：])([0-9]{1,6})(分钟|秒)(?:后(?:再试|重试))?(?=$|[，,。!！])", compact)
    if not hint or not int(hint[1]) or len(re.findall(r"[0-9]+(?:小时|分钟|秒)", compact)) != 1:
        raise RequestRateLimited("职教云操作过于频繁，未给出明确等待时间，请稍后重试")
    return _checked_delay(int(hint[1]) * (60 if hint[2] == "分钟" else 1))


def study_retry_after(payload) -> Optional[int]:
    """Only an explicit refusal with a wait time allows another study write."""
    if isinstance(payload, _StudyHttpLimit):
        return payload.seconds
    if not isinstance(payload, dict):
        return None
    code = str(payload.get("code"))
    if code == "429":
        return _message_delay(payload)
    message = str(payload.get("msg") or payload.get("message") or "")
    if code != "500" or "操作过于频繁" not in message:
        return None
    match = re.search(r"请稍等\s*([0-9]{1,6})\s*(分钟|秒)\s*后再试", message)
    if not match or not int(match[1]) or len(re.findall(r"[0-9]+\s*(?:小时|分钟|秒)", message)) != 1:
        raise RequestRateLimited("职教云操作过于频繁，请稍后重试")
    return _checked_delay(int(match[1]) * (60 if match[2] == "分钟" else 1))


class StudyPace:
    """All courses and worker clones of one login share the same study-write budget."""

    def __init__(self):
        # Reentrant: turn() holds the lock across the write, which defers the next slot.
        self.lock = threading.RLock()
        self.next_write = 0.0
        self.stretch = 1.0
        self.clean_writes = 0
        self.limit_streak = 0

    @contextmanager
    def turn(self, cancel):
        # Sleep outside the lock so another job can be paused independently. Check the
        # deadline again upon waking: another course may just have used the slot.
        while not cancel.is_set():
            with self.lock:
                if cancel.is_set():
                    break
                delay = self.next_write - time.monotonic()
                if delay <= 0:
                    yield
                    return
            if cancel.wait(delay):
                break
        raise CancelledError()

    def defer(self, seconds):
        # Never shorten a cooldown another course already set.
        with self.lock:
            self.next_write = max(self.next_write, time.monotonic() + seconds)

    def spacing(self, base: float) -> float:
        with self.lock:
            return base * self.stretch

    def note_limit(self, seconds: int) -> None:
        """Apply a server-stated cooldown and slow down future writes on this login."""
        with self.lock:
            self.limit_streak += 1
            self.clean_writes = 0
            self.stretch = min(MAX_PACE_STRETCH, round(self.stretch * 1.5, 2))
            self.defer(seconds)  # cooldown stays shared even when we stop below
            if self.limit_streak >= MAX_LIMIT_STREAK:
                raise RequestRateLimited("职教云多次限流（操作过于频繁），请稍后继续学习")

    def note_error(self) -> None:
        """Break the clean-write streak on failures without changing the load level."""
        with self.lock:
            self.clean_writes = 0

    def note_success(self) -> None:
        with self.lock:
            self.clean_writes += 1
            if self.clean_writes >= CLEAN_RECOVERY:
                self.clean_writes = 0
                self.limit_streak = 0
                self.stretch = max(1.0, round(self.stretch - 0.5, 2))


class ZjyApi(BaseAPIClient):
    def __init__(self, token: str = None, *, access_token: str = None):
        super().__init__(BASE_URL)
        self.study_pace = StudyPace()
        self.user_info: Dict[str, Any] = {}
        self.user_id: Optional[str] = None
        if not access_token:
            result = self.get("/auth/passLogin?token=%s" % token)
            access_token = result.get("access_token") if isinstance(result, dict) else None
        if access_token:
            self.set_auth_token(access_token)
            self.get_info(strict=True)

    def get_info(self, strict: bool = True) -> None:
        payload = authenticated_get(self, "/system/user/getInfo")
        user = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user, dict) or not user.get("userId"):
            raise PlatformUnavailable("职教云未返回有效账号信息，登录缓存已保留")
        self.user_info = user
        self.user_id = str(user["userId"])
        logging.info("职教云登录成功：%s", user.get("nickName") or user.get("userName") or "当前账号")

    def signed_in(self) -> bool:
        try:
            self.get_info()
            return True
        except AuthenticationExpired:
            return False
        except PlatformUnavailable:
            return True

    def my_course_list(self, page_num: int = 1, page_size: int = 9999, *, strict: bool = True) -> Dict[str, Any]:
        return course_page(authenticated_get(self, "/spoc/courseInfoStudent/myCourseListNew",
                                             params={"pageNum": page_num, "pageSize": page_size}, unwrap=False))

    # ------------------------------------------------------------ reads

    def read(self, method: str, url: str, what: str, *, cell_detail: bool = False, **kwargs) -> Any:
        """One read, asked again when the platform trips over itself (code 500, a 5xx, a dropped connection).
        A read that keeps failing raises: taken as empty it would show a course without any units."""
        problem, retry = "", True
        for pause in READ_PAUSES + (None,):
            retry, response = True, None
            try:
                response = self.session.request(method, url, timeout=(10, 30), allow_redirects=False, **kwargs)
                status = response.status_code
                payload = response.json() if status == 200 else None
            except requests.RequestException:
                problem = "连不上职教云"
            except ValueError:
                problem = "职教云返回的内容无法解析"
            else:
                code = str(payload.get("code")) if isinstance(payload, dict) and "code" in payload else None
                if status == 429 or code == "429":
                    raise RequestRateLimited("平台请求过于频繁，请稍后重试")
                if status in (401, 403) or code in ("401", "403"):
                    raise AuthenticationExpired("平台登录已过期或无权访问")
                if status == 200 and code in (None, "200"):
                    return payload
                if status != 200:
                    problem, retry = "职教云返回 HTTP %s" % status, status >= 500
                else:
                    if cell_detail:
                        raise_if_unlearnable(payload)
                    message = platform_message(payload)
                    problem, retry = "职教云返回 code=%s%s" % (code, "（%s）" % message if message else ""), code == "500"
            finally:
                if response is not None:
                    response.close()
            if not retry or pause is None:
                break
            logging.info("%s没读到（%s），%.1f 秒后再读", what, problem, pause)
            time.sleep(pause)
        tried = "，连读 %d 次都没成功" % (len(READ_PAUSES) + 1) if retry else ""
        logging.warning("%s没读到：%s%s", what, problem, tried)
        raise PlatformUnavailable("%s没读到：%s%s，请稍后重试" % (what, problem, tried))

    def study_nodes(self, course: Dict[str, Any], parent_id: Any = 0, level: int = 1) -> List[Dict[str, Any]]:
        """One level of the course's directory. Leaves carry `speed`, the platform's own progress in percent."""
        payload = self.read("GET", self.default_base_url + "/spoc/courseDesign/study/record", "课程目录", params={
            "courseId": course["courseId"], "courseInfoId": course["courseInfoId"], "classId": course["classId"],
            "parentId": parent_id, "level": level})
        nodes = payload.get("data", payload.get("rows")) if isinstance(payload, dict) else payload
        if not isinstance(nodes, list):
            raise PlatformUnavailable("课程目录没读到：职教云返回的格式不对，请稍后重试")
        return [node for node in nodes if isinstance(node, dict)]

    def cell_info(self, cell_id: str, class_id: str) -> Dict[str, Any]:
        """One courseware as its page opens it: the file, and this student's record on it (None: never opened)."""
        payload = self.read("GET", self.default_base_url + "/spoc/courseDesign/getCellInfo", "课件",
                            cell_detail=True, params={"id": cell_id, "classId": class_id})
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise PlatformUnavailable("课件没读到：职教云返回的格式不对，请稍后重试")
        return data

    def resource_args(self, short_url: str) -> Dict[str, Any]:
        """What the preview knows about a file: {"duration": "00:03:35"} or {"page_count": 62}."""
        payload = self.read("POST", "%s/%s/status" % (RESOURCE_URL, short_url), "课件时长",
                            params={"userId": self.user_id, "productId": RESOURCE_PRODUCT})
        for holder in (payload, payload.get("data") if isinstance(payload, dict) else None):
            if isinstance(holder, dict) and isinstance(holder.get("args"), dict):
                return holder["args"]
        return {}

    @staticmethod
    def pptx_pages(url: str) -> int:
        """Count slide parts, not masters or notes. Never unpack a file or send the login to the file host."""
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc != "file.icve.com.cn"
                    or not parsed.path.lower().endswith(".pptx")):
                return 0
            response = requests.get(url, headers={"Range": "bytes=-%d" % PPTX_TAIL, "Accept-Encoding": "identity"},
                                    timeout=(5, 15), stream=True, allow_redirects=False)
            try:
                if response.status_code == 429:
                    raise RequestRateLimited("平台请求过于频繁，请稍后重试")
                if response.status_code not in (200, 206):
                    return 0
                data = io.BytesIO()
                for chunk in response.iter_content(64 * 1024):
                    if data.tell() + len(chunk) > PPTX_TAIL:  # host ignored Range
                        return 0
                    data.write(chunk)
            finally:
                response.close()
            with zipfile.ZipFile(data) as archive:
                if "ppt/presentation.xml" not in archive.namelist():
                    return 0
                return sum(1 for part in archive.infolist() if re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", part.filename))
        except (OSError, ValueError, zipfile.BadZipFile, NotImplementedError):
            return 0

    # ------------------------------------------------------------ writes

    def study_record(self, record: Dict[str, Any]) -> Any:
        """Save one study record, sent once: the caller checks what came back and then the cell itself."""
        response = self.session.post(self.default_base_url + "/spoc/studyRecord",
                                     json={"param": encrypt_param(record, self.access_token)},
                                     timeout=(10, 30), allow_redirects=False)
        try:
            if response.status_code in (401, 403):
                raise AuthenticationExpired("平台登录已过期或无权访问")
            try:
                data = response.json()
            except ValueError:
                data = None
            if response.status_code == 429:
                header = response.headers.get("Retry-After")
                if header is not None:
                    return _StudyHttpLimit(_header_delay(header))
                return _StudyHttpLimit(_message_delay(data))
            if response.status_code != 200:
                message = platform_message(data)
                raise RuntimeError("职教云返回 HTTP %s%s" % (response.status_code, "（%s）" % message if message else ""))
            return data
        finally:
            response.close()
