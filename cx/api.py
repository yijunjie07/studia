"""Chaoxing passport and read-only course/chapter requests."""
import json
import re
import time

import requests

from core.api_client import READ_PAUSES, BaseAPIClient, RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.log import Logger
from cx.decode import decode_cards, decode_chapters, decode_course_list


logger = Logger(__name__).get_log()
PASSPORT = "https://passport2.chaoxing.com"
COURSES = "https://mooc2-ans.chaoxing.com/mooc2-ans"
VISIT = "https://mooc1.chaoxing.com"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


class CxApi(BaseAPIClient):
    def __init__(self, access_token=None, *, session=None):
        super().__init__(VISIT)
        self._qr = {}
        self._qr_result = {}
        self.user_id = None
        if session is not None:
            self.session.close()
            self.session = session
        self.session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        if access_token is not None:
            try:
                cookies = json.loads(access_token)
                if not isinstance(cookies, list):
                    raise ValueError("cookies must be a list")
                for cookie in cookies:
                    self.session.cookies.set(
                        cookie["name"], cookie["value"], domain=cookie.get("domain") or None,
                        path=cookie.get("path") or "/",
                    )
            except (ValueError, TypeError, KeyError, AttributeError):
                raise AuthenticationExpired("学习通登录已失效，请重新扫码登录")
        self.user_id = self._uid()
        if access_token is not None and not self.user_id:
            raise AuthenticationExpired("学习通登录已失效，请重新扫码登录")
        self.access_token = self._serialize()

    def _uid(self):
        for cookie in self.session.cookies:
            if cookie.name in ("_uid", "UID") and str(cookie.value):
                return str(cookie.value)
        return None

    def _serialize(self):
        self.user_id = self._uid()
        return json.dumps([
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in self.session.cookies
        ], ensure_ascii=False)

    def _request(self, method, url, *, allow_login=False, **kwargs):
        response = None
        try:
            response = self.session.request(
                method, url, timeout=(10, 30), allow_redirects=False, **kwargs)
            if response.status_code == 429:
                raise RequestRateLimited("平台请求过于频繁，请稍后重试")
            if response.status_code in (401, 403):
                raise AuthenticationExpired("学习通登录已过期或无权访问")
            if response.status_code != 200:
                raise PlatformUnavailable("学习通返回 HTTP %s" % response.status_code)
            final_path = getattr(response, "url", "") or ""
            body = getattr(response, "text", "") or ""
            login_page = ("fanyalogin" in final_path or final_path.rstrip("/").endswith("/login")
                          or "passport2.chaoxing.com" in body or "fanyalogin" in body)
            if not allow_login and login_page:
                error = AuthenticationExpired("学习通登录已失效，请重新扫码登录")
                error.confirmed = True
                raise error
            return response
        except (AuthenticationExpired, PlatformUnavailable, RequestRateLimited):
            if response is not None:
                response.close()
            raise
        except (requests.RequestException, OSError, ValueError) as exc:
            if response is not None:
                response.close()
            raise PlatformUnavailable("学习通暂时无法访问：%s" % type(exc).__name__) from exc

    @staticmethod
    def _text(response):
        try:
            return response.text
        finally:
            response.close()

    def _read(self, method, url, parser, what, **kwargs):
        problem = "未知错误"
        for pause in READ_PAUSES + (None,):
            try:
                return parser(self._text(self._request(method, url, **kwargs)))
            except AuthenticationExpired:
                raise
            except (PlatformUnavailable, ValueError) as exc:
                problem = str(exc)
            if pause is None:
                break
            time.sleep(pause)
        logger.warning("%s读取失败：%s", what, problem)
        raise PlatformUnavailable("%s没读到：%s，请稍后重试" % (what, problem))

    @staticmethod
    def _login_fields(text):
        fields = {}
        for tag in re.findall(r"<input\b[^>]*>", text, re.I):
            ident = re.search(r'\bid=["\']([^"\']+)', tag, re.I)
            value = re.search(r'\bvalue=["\']([^"\']*)', tag, re.I)
            if ident:
                fields[ident.group(1)] = value.group(1) if value else ""
        return fields

    def login_qr(self):
        response = self._request("GET", PASSPORT + "/login", allow_login=True)
        fields = self._login_fields(self._text(response))
        qr = {key: fields.get(key, "") for key in ("uuid", "enc", "doubleFactorLogin", "forbidotherlogin")}
        if not qr["uuid"]:
            raise PlatformUnavailable("学习通登录页没有二维码编号")
        try:
            refreshed = self._request("POST", PASSPORT + "/refreshQRCode")
            try:
                payload = refreshed.json()
            finally:
                refreshed.close()
            if payload.get("uuid") and payload.get("enc"):
                qr.update(uuid=payload["uuid"], enc=payload["enc"])
        except (PlatformUnavailable, ValueError, AttributeError):
            pass  # The fields embedded in /login are a complete fallback.
        image = self._request("GET", PASSPORT + "/createqr", params={"uuid": qr["uuid"], "type": "3"})
        try:
            content = image.content
        finally:
            image.close()
        if not content:
            raise PlatformUnavailable("学习通没有返回二维码图片")
        self._qr, self._qr_result = qr, {}
        return qr["uuid"], content

    def login_qr_status(self, qr_token):
        fields = dict(self._qr)
        if fields.get("uuid") != qr_token:
            raise PlatformUnavailable("这个二维码已失效，请刷新")
        response = self._request("POST", PASSPORT + "/getauthstatus/v2", data=fields)
        try:
            payload = response.json()
        except (ValueError, AttributeError) as exc:
            raise PlatformUnavailable("学习通扫码状态无法解析") from exc
        finally:
            response.close()
        if not isinstance(payload, dict):
            raise PlatformUnavailable("学习通扫码状态格式不对")
        self._qr_result = payload
        if payload.get("status") is True:
            return dict(payload, status=1)
        kind, message = str(payload.get("type") or ""), str(payload.get("mes") or "")
        if "过期" in message or "失效" in message:
            status = 2
        elif "取消" in message or "拒绝" in message:
            status = 3
        else:
            status = {"3": -1, "4": 0, "2": 2, "6": 3, "7": 2}.get(kind, -1)
        return dict(payload, status=status)

    def finish_qr_login(self, once_password=""):
        if self._qr_result.get("containTwoFactorLogin") is True:
            raise RuntimeError("学习通要求双因素认证，请在学习通 App 完成验证后重新扫码")
        if not self._uid():
            raise AuthenticationExpired("学习通登录已失效，请重新扫码登录")
        self.my_course_list()  # Serialize only after a real authenticated read succeeded.
        self.access_token = self._serialize()

    def signed_in(self):
        if not self._uid():
            return False
        try:
            self.my_course_list()
            return True
        except AuthenticationExpired as exc:
            return False if getattr(exc, "confirmed", False) else None
        except PlatformUnavailable:
            return None

    def my_course_list(self):
        return self._read(
            "POST", COURSES + "/visit/courselistdata", decode_course_list, "课程列表",
            data={"courseType": "1", "courseFolderId": "0", "courseFolderSize": "0"},
            headers={"Referer": COURSES + "/visit/stucourselist"},
        )

    def chapters(self, course):
        params = {
            "courseid": course["courseId"], "clazzid": course["clazzId"],
            "cpi": course.get("cpi") or self.user_id or "", "ut": "s",
        }
        return self._read(
            "GET", COURSES + "/mycourse/studentcourse", decode_chapters, "课程章节", params=params,
        )

    def cards_for(self, course, chapter):
        defaults, cards = {}, []
        seen = set()
        for page in range(7):
            params = {
                "clazzid": course["clazzId"], "courseid": course["courseId"],
                "knowledgeid": chapter["id"], "num": page, "cpi": course.get("cpi") or self.user_id or "",
                "ut": "s", "v": "2025-0424-1038-3", "mooc2": "1",
            }
            page_defaults, page_cards = self._read(
                "GET", VISIT + "/mooc-ans/knowledge/cards", decode_cards, "章节任务卡片", params=params,
            )
            defaults.update(page_defaults)
            added = False
            for position, card in enumerate(page_cards):
                key = (str(chapter["id"]), str(card.get("type") or ""),
                       str(card["jobid"]) if card.get("jobid") not in (None, "") else "position:%d" % position)
                if key not in seen:
                    seen.add(key)
                    cards.append(card)
                    added = True
            if not added:
                break
        return defaults, cards

    def shared_exam_sso(self):
        return None

    def close(self):
        self.session.close()
