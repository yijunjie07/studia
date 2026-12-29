import base64
import json
import time
from typing import Any, Dict, List, Optional

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from core.api_client import READ_PAUSES, BaseAPIClient, RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable, authenticated_get
from core.log import Logger
from core.util import course_page

logging = Logger(__name__).get_log()

BASE_URL = "https://zyk.icve.com.cn/prod-api"
SSO_URL = "https://sso.icve.com.cn/prod-api"
_ZYK_AES_KEY = b"djekiytolkijduey"


def encrypt_zyk_payload(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cipher = AES.new(_ZYK_AES_KEY, AES.MODE_ECB)
    return base64.b64encode(cipher.encrypt(pad(raw, AES.block_size))).decode("ascii")


def platform_message(payload) -> str:
    msg = payload.get("msg") if isinstance(payload, dict) else None
    return str(msg).strip()[:60] if msg else ""


def _parse_jwt_user_id(token: Optional[str]) -> Optional[str]:
    if not token or token.count(".") < 2:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        uid = data.get("user_id") or data.get("userId") or data.get("id")
        return str(uid) if uid not in (None, "") else None
    except Exception:
        return None


class ZykApi(BaseAPIClient):
    def __init__(self, token: str = None, username: str = None, password: str = None, *, access_token=None):
        super().__init__(BASE_URL)
        self.token = token
        self.access_token = None
        self.username = username
        self.password = password
        self.user_info: Dict[str, Any] = {}
        self.user_id: Optional[str] = None
        if access_token:
            self.set_auth_token(access_token)
            self.get_info(strict=True)
        else:
            self.login()

    def login(self) -> None:
        if not self.token:
            logging.info("使用用户名密码登录资源库...")
            self.token = self._get_sso_token()
            if not self.token:
                logging.error("资源库登录失败，未获取到 token")
                return
        else:
            logging.info("使用 OAuth 登录获取的 token 登录资源库...")

        self.access_token = self._get_access_token(self.token)
        if self.access_token:
            self.set_auth_token(self.access_token)
            self.get_info(strict=True)
        else:
            logging.error("资源库登录失败，未获取到 access_token")

    def _get_sso_token(self) -> Optional[str]:
        payload = {
            "type": 1,
            "userName": self.username,
            "password": self.password,
            "webPageSource": 1,
        }
        return self.post("/data/userLogin", json=payload, base_url=SSO_URL)

    def _get_access_token(self, token: str) -> Optional[str]:
        result = self.get(f"/auth/passLogin?token={token}")
        if isinstance(result, dict):
            return result.get("access_token") or result.get("token")
        return None

    def get_info(self, strict: bool = False) -> None:
        endpoint = "/system/user/getInfo"
        payload = authenticated_get(self, endpoint) if strict else self.get(endpoint)
        user = payload.get("user", payload) if isinstance(payload, dict) else {}
        if strict and (not isinstance(user, dict) or not (user.get("userId") or user.get("id") or user.get("userName"))):
            raise PlatformUnavailable("资源库未返回有效账号信息，登录缓存已保留")
        self.user_info = user if isinstance(user, dict) else {}
        self.user_id = _parse_jwt_user_id(self.access_token) or str(
            self.user_info.get("userId") or self.user_info.get("id") or ""
        ) or None
        logging.info(
            "资源库登录成功：%s",
            self.user_info.get("nickName") or self.user_info.get("displayName") or self.user_info.get("userName") or "当前账号",
        )

    def signed_in(self) -> bool:
        try:
            self.get_info(strict=True)
            return True
        except AuthenticationExpired:
            return False
        except PlatformUnavailable:
            return True

    def my_course_list(
        self, page_num: int = 1, page_size: int = 9999, *, strict: bool = False
    ) -> Dict[str, Any]:
        endpoint = "/teacher/courseInfoStudent/myCourseList"
        params = {"pageNum": page_num, "pageSize": page_size}
        res = course_page(authenticated_get(self, endpoint, params=params, unwrap=False) if strict
                          else self.get(endpoint, params=params, origin_response=True))
        if isinstance(res, list):
            res = {"data": res, "rows": res}
        if page_num == 1 and isinstance(res, dict) and isinstance(res.get("data"), list) and res.get("total") is None:
            return {"rows": res["rows"], "total": len(res["rows"])}
        return res if isinstance(res, dict) else {"rows": []}

    def read_list(self, endpoint: str, params: Dict[str, Any], what: str) -> List[Any]:
        problem = ""
        for pause in READ_PAUSES + (None,):
            retry, response = True, None
            try:
                response = self.session.get(
                    self.default_base_url + endpoint,
                    params=params,
                    timeout=(10, 30),
                    allow_redirects=False,
                )
                status = response.status_code
                payload = response.json() if status == 200 else None
            except requests.RequestException:
                problem = "连不上资源库"
            except ValueError:
                problem = "资源库返回的内容无法解析"
            else:
                code = str(payload.get("code")) if isinstance(payload, dict) and "code" in payload else None
                if status == 429 or code == "429":
                    raise RequestRateLimited("平台请求过于频繁，请稍后重试")
                if status in (401, 403) or code in ("401", "403"):
                    raise AuthenticationExpired("平台登录已过期或无权访问")
                if status == 200 and code in (None, "200"):
                    data = payload.get("data", payload.get("rows", payload)) if code else payload
                    if data is None:
                        return []
                    if isinstance(data, list):
                        return data
                    if isinstance(data, dict) and isinstance(data.get("rows"), list):
                        return data["rows"]
                    problem, retry = "资源库返回的格式不对", False
                elif status != 200:
                    problem, retry = f"资源库返回 HTTP {status}", status >= 500
                else:
                    message = platform_message(payload)
                    problem = "资源库返回 code=%s%s" % (code, f"（{message}）" if message else "")
                    retry = code == "500"
            finally:
                if response is not None:
                    response.close()
            if not retry or pause is None:
                break
            logging.info("%s没读到（%s），%.1f 秒后再读", what, problem, pause)
            time.sleep(pause)
        tried = f"，连读 {len(READ_PAUSES) + 1} 次都没成功" if retry else ""
        logging.warning("%s没读到：%s%s", what, problem, tried)
        raise PlatformUnavailable(f"{what}没读到：{problem}{tried}，请稍后重试")

    def study_module_list(self, course_info_id: str) -> List[Dict[str, Any]]:
        return self.read_list(
            "/teacher/courseContent/studyMoudleList",
            {"courseInfoId": course_info_id},
            "课程模块",
        )

    def study_list(self, course_info_id: str, parent_id: str, level: int = 1) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "level": level,
            "parentId": parent_id,
            "courseInfoId": course_info_id,
        }
        return self.read_list("/teacher/courseContent/studyList", params, "章节资源")

    def study_record(
        self,
        course_info_id: str,
        source_id: str,
        parent_id: str,
        study_time: int,
        actual_num: int,
        last_num: int,
        total_num: int,
        record_id: Optional[str] = None,
        student_id: Optional[str] = None,
    ) -> Any:
        params: Dict[str, Any] = {
            "courseInfoId": course_info_id,
            "id": record_id or None,
            "parentId": parent_id or "",
            "studyTime": int(study_time),
            "sourceId": source_id,
            "actualNum": int(actual_num),
            "lastNum": int(last_num),
            "totalNum": int(total_num),
        }
        sid = student_id or self.user_id
        if sid:
            params["studentId"] = sid
        url = self.default_base_url + "/teacher/studyRecord"
        t0 = time.monotonic()
        response = self.session.put(
            url,
            data=encrypt_zyk_payload(params),
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=(10, 30),
            allow_redirects=False,
        )
        try:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if response.status_code == 429:
                raise RequestRateLimited("平台请求过于频繁，请稍后重试")
            if response.status_code in (401, 403):
                raise AuthenticationExpired("平台登录已过期或无权访问")
            try:
                data = response.json()
            except ValueError:
                data = None
            if response.status_code != 200:
                body_preview = response.text.strip()[:500]
                logging.error(
                    "资源库写入失败：PUT %s · HTTP %s · 耗时 %dms · 响应体：%s",
                    url, response.status_code, elapsed_ms, body_preview or "<empty>",
                )
                msg = platform_message(data) or body_preview[:120]
                raise RuntimeError(f"资源库返回 HTTP {response.status_code}" + (f"（{msg}）" if msg else ""))
            return data
        finally:
            response.close()
