"""Chaoxing passport, courses, study requests and manual standalone homework."""
import hashlib
import json
import re
import secrets
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from core.api_client import READ_PAUSES, BaseAPIClient, RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.exam_errors import PlatformRefusal
from core.log import Logger
from cx.activities import (ACTIVE_DETAIL_URL, ACTIVE_LIST_URL, ACTIVE_REFERER, decode_quiz_detail,
                           decode_quiz_list, quiz_list_params)
from cx.decode import card_key, decode_cards_page, decode_chapters, decode_course_list, parse_card_count
from cx.homework import (DRAFT_URL, LIST_URL as HOMEWORK_LIST_URL, MAX_PAGES, SAVE_URL, add_homework, decode_homework_draft,
                         decode_homework_entry, decode_homework_page)


# A write refused this way needs the person, not another attempt: picture code, face check,
# double login or the platform's generic "操作异常". Never resend the request behind it.
class CxCaptchaRequired(RuntimeError):
    pass


logger = Logger(__name__).get_log()
PASSPORT = "https://passport2.chaoxing.com"
COURSES = "https://mooc2-ans.chaoxing.com/mooc2-ans"
VISIT = "https://mooc1.chaoxing.com"
COURSE_MIDDLE = VISIT + "/visit/stucoursemiddle"
COURSE_SHELL = COURSES + "/mycourse/stu"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
# The QR sign-in lives on passport2's desktop page: with the phone UA, /login redirects to /mlogin, which has
# no QR code (seen live 2026-12-10).
DESKTOP_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
              "Version/17.0 Safari/605.1.15")
PASSPORT_HEADERS = {"User-Agent": DESKTOP_UA}
# The media endpoints (/ananas/status, multimedia/log) answer 403 unless the request comes "from" the player
# page, as a browser's would (seen live 2026-12-10; the references send the same Referer).
PLAYER_REFERERS = {
    "Video": VISIT + "/ananas/modules/video/index.html?v=2025-0725-1842",
    "Audio": VISIT + "/ananas/modules/audio/index_new.html?v=2025-0725-1842",
}

# Doc §6: the platform answers with its own fields and pages when a person must step in.
# A response like this is a stop for the whole task, never another write behind it.
_RISK_WORDS = ("验证码", "人脸", "操作异常", "滑块", "二次验证")
_RISK_MARKERS = ("validate", "captcha", "fcqrimg", "chaptervideofacemaskdiv", "faceverify", "verify")


def _needs_person(text):
    """Whether a response body, URL or message asks for a picture code, face check or similar."""
    lowered = str(text or "").lower()
    return any(word in lowered for word in _RISK_WORDS) or any(word in lowered for word in _RISK_MARKERS)


class CxApi(BaseAPIClient):
    def __init__(self, access_token=None, *, session=None):
        super().__init__(VISIT)
        self._qr = {}
        self._qr_result = {}
        self._draft_lock = threading.Lock()
        self._draft_versions = {}
        self._closed = False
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

    def _fid(self, default="1024"):
        """Doc §1.3: the media status k comes from the cookie, 1024 only as the last resort."""
        for cookie in self.session.cookies:
            if cookie.name == "fid" and str(cookie.value):
                return str(cookie.value)
        return default

    def _serialize(self):
        self.user_id = self._uid()
        return json.dumps([
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in self.session.cookies
        ], ensure_ascii=False)

    def _request(self, method, url, *, allow_login=False, write=False, **kwargs):
        response = None
        try:
            response = self.session.request(
                method, url, timeout=(10, 30), allow_redirects=False, **kwargs)
            if response.status_code == 429:
                raise RequestRateLimited("平台请求过于频繁，请稍后重试")
            location = ""
            try:
                location = response.headers.get("Location", "")
            except AttributeError:
                pass
            if response.status_code in (301, 302, 303, 307, 308) and _needs_person(location):
                raise CxCaptchaRequired("学习通把请求转到了验证页，请到学习通 App 处理验证后再试")
            if (response.status_code in (301, 302, 303, 307, 308)
                    and ("passport2.chaoxing.com" in location or "/login" in location)):
                error = AuthenticationExpired("学习通登录已失效，请重新扫码登录")
                error.confirmed = True
                raise error
            if response.status_code in (401, 403):
                if write:
                    # A 403 on a write is the study rate guard; resending would dig deeper.
                    raise CxCaptchaRequired("学习通拒绝了这次学习写入，请到学习通 App 处理验证后再试")
                if response.status_code == 403 and url in (ACTIVE_LIST_URL, ACTIVE_DETAIL_URL):
                    # An activity may be restricted to only part of the class.
                    if _needs_person(response.text):
                        raise CxCaptchaRequired("学习通要求验证，请先在学习通处理")
                    raise PlatformUnavailable("学习通拒绝读取随堂测验")
                raise AuthenticationExpired("学习通登录已过期或无权访问")
            if method == "GET" and url == COURSE_MIDDLE and response.status_code == 302:
                return response  # _homework_entry checks the one allowed destination.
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
        except (AuthenticationExpired, PlatformUnavailable, RequestRateLimited, CxCaptchaRequired):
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
        response = self._request("GET", PASSPORT + "/login", allow_login=True, headers=PASSPORT_HEADERS)
        fields = self._login_fields(self._text(response))
        qr = {key: fields.get(key, "") for key in ("uuid", "enc", "doubleFactorLogin", "forbidotherlogin")}
        if not qr["uuid"]:
            raise PlatformUnavailable("学习通登录页没有二维码编号")
        try:
            refreshed = self._request("POST", PASSPORT + "/refreshQRCode", headers=PASSPORT_HEADERS)
            try:
                payload = refreshed.json()
            finally:
                refreshed.close()
            if payload.get("uuid") and payload.get("enc"):
                qr.update(uuid=payload["uuid"], enc=payload["enc"])
        except (PlatformUnavailable, ValueError, AttributeError):
            pass  # The fields embedded in /login are a complete fallback.
        image = self._request("GET", PASSPORT + "/createqr", params={"uuid": qr["uuid"], "type": "3"},
                              headers=PASSPORT_HEADERS)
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
        response = self._request("POST", PASSPORT + "/getauthstatus/v2", data=fields, headers=PASSPORT_HEADERS)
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

    def homeworks(self, course):
        """Read standalone homework summaries without opening an individual assignment."""
        rows = self._homework_items(course)
        for row in rows.values():
            row.pop("_submitted", None)
            if row.pop("_draft", None):
                row["preview"] = True
        return list(rows.values())

    def class_quizzes(self, course):
        """Read in-class quiz summaries without opening any answering page."""
        try:
            params = quiz_list_params(course, self._fid(default="0"))
        except ValueError:
            raise PlatformUnavailable("课程或班级编号无效") from None
        try:
            rows = decode_quiz_list(self._quiz_data(ACTIVE_LIST_URL, params))
        except ValueError:
            raise PlatformUnavailable("随堂测验列表格式异常") from None
        for row in rows:
            if row["status"] != "进行中":
                continue
            detail_params = {"activeId": row["id"], "moreClassAttendEnc": "",
                             "DB_STRATEGY": "PRIMARY_KEY", "STRATEGY_PARA": "activeId"}
            try:
                detail = self._quiz_data(ACTIVE_DETAIL_URL, detail_params)
                row["status"] = decode_quiz_detail(detail, row["id"])
            except (PlatformUnavailable, ValueError):
                row["status"] = "读取失败"
        return rows

    def _quiz_data(self, url, params):
        text = self._text(self._request("GET", url, params=params, headers={"Referer": ACTIVE_REFERER}))
        try:
            payload = json.loads(text)
        except ValueError:
            if _needs_person(text):
                raise CxCaptchaRequired("学习通要求验证，请先在学习通处理") from None
            raise PlatformUnavailable("随堂测验响应无法解析") from None
        if not isinstance(payload, dict):
            raise PlatformUnavailable("随堂测验响应格式不对")
        # Only envelope messages signal checks; question stems may mention captchas.
        code = str(payload.get("code") or "")
        msg = " ".join(str(payload.get(k)) for k in ("msg", "message", "errorMsg")
                       if isinstance(payload.get(k), str))
        if code == "429" or "频繁" in msg or "限流" in msg:
            raise RequestRateLimited("平台请求过于频繁，请稍后重试")
        if _needs_person(msg):
            raise CxCaptchaRequired("学习通要求验证，请先在学习通处理")
        success = str(payload.get("result")) == "1"
        if code == "401" or (not success and ("登录" in msg or "登陆" in msg)):
            raise AuthenticationExpired("学习通登录已过期，请重新扫码登录")
        if code == "403" or not success or not isinstance(payload.get("data"), dict):
            raise PlatformUnavailable("学习通未返回随堂测验数据")
        return payload["data"]

    def _read_draft(self, course, work_id):
        """Recheck the list on demand. Read an existing draft once and never follow a redirect."""
        if not re.fullmatch(r"[0-9]+", str(work_id)):
            raise PlatformUnavailable("作业编号无效，请刷新列表")
        row = self._homework_items(course).get(str(work_id))
        params = row.get("_draft") if row else None
        if not params:
            raise PlatformUnavailable("没有可预览的暂存作业，请刷新列表")
        headers = {"Referer": HOMEWORK_LIST_URL, "User-Agent": DESKTOP_UA}
        text = self._text(self._request("GET", DRAFT_URL, params=params, headers=headers))
        if _needs_person(text):
            raise CxCaptchaRequired("学习通要求验证，请先在学习通处理")
        try:
            return decode_homework_draft(text, params), params
        except ValueError as exc:
            raise PlatformUnavailable(str(exc)) from exc

    def _preview(self, key, draft):
        result = {"questions": draft.questions}
        self._draft_versions.pop(key, None)
        if draft.form:
            version = secrets.token_urlsafe(24)
            self._draft_versions[key] = (version, time.monotonic() + 900, draft.fingerprint())
            result["version"] = version
        return result

    def homework_preview(self, course, work_id):
        with self._draft_lock:
            draft, params = self._read_draft(course, work_id)
            key = (params["courseId"], params["classId"], params["cpi"], params["workId"])
            return self._preview(key, draft)

    def homework_save(self, course, work_id, version, answers):
        return self._write_draft(course, work_id, version, answers, submit=False)

    def homework_submit(self, course, work_id, version, *, confirmed):
        if confirmed is not True:
            raise ValueError("请确认提交已暂存的作业")
        return self._write_draft(course, work_id, version, None, submit=True)

    def _write_draft(self, course, work_id, version, answers, *, submit):
        key = (str(course["courseId"]), str(course["clazzId"]), str(course["cpi"]), str(work_id))
        with self._draft_lock:
            current = self._draft_versions.get(key)
            if not current or current[0] != version or self._closed or time.monotonic() >= current[1]:
                raise ValueError("草稿已过期，请重新预览")
            # Consume before doing any I/O. A timed-out POST may have reached the platform.
            _, expires, fingerprint = self._draft_versions.pop(key)
            draft, params = self._read_draft(course, work_id)
            if time.monotonic() >= expires or draft.fingerprint() != fingerprint:
                raise ValueError("草稿已变化或已过期，请重新预览")
            query, fields = draft.payload(answers, submit=submit)
            headers = {"User-Agent": DESKTOP_UA, "Origin": VISIT, "X-Requested-With": "XMLHttpRequest",
                       "Referer": DRAFT_URL + "?" + urlencode(params)}
            if self._closed:
                raise ValueError("登录已更新，请重新预览")
            try:
                response = self._request("POST", SAVE_URL, write=True, params=query, data=fields, headers=headers)
                text = self._text(response)
                if _needs_person(text):
                    raise CxCaptchaRequired("请先在学习通完成验证并核对作业状态")
                result = json.loads(text)
            except (ValueError, PlatformUnavailable) as exc:
                raise PlatformUnavailable("作业写入结果未知，请到学习通核对") from exc
            if not isinstance(result, dict) or result.get("status") is not True:
                raise PlatformUnavailable("学习通未确认本次操作，请到平台核对")
            if submit:
                row = self._homework_items(course).get(str(work_id))
                if not row or not row.get("_submitted"):
                    raise PlatformUnavailable("未查到交卷记录，请到学习通核对")
                return {"submitted": True}
            updated, _ = self._read_draft(course, work_id)
            if not updated.form or updated.fingerprint() != draft.fingerprint(answers):
                raise PlatformUnavailable("暂存答案回查不一致，请到学习通核对")
            return self._preview(key, updated)

    def _homework_entry(self, course_id, clazz_id, cpi):
        # studentcourse only contains chapters. The desktop homework tab gets its own workEnc.
        enrollment = {"courseid": course_id, "clazzid": clazz_id, "cpi": cpi}
        params = dict(enrollment, vc="1", ismooc2="1", v="2", pageHeader="8")
        response = self._request("GET", COURSE_MIDDLE, params=params, headers={"User-Agent": DESKTOP_UA})
        if response.status_code == 302:
            target = response.headers.get("Location") or ""
            response.close()
            if not target.startswith(COURSE_SHELL + "?") or "#" in target:
                raise PlatformUnavailable("学习通作业入口跳转异常")
            fields = parse_qsl(urlsplit(target).query, keep_blank_values=True)
            values = dict(fields)
            if len(fields) != len(values) or any(values.get(k) != v for k, v in enrollment.items()):
                raise PlatformUnavailable("学习通作业入口与当前课程不符")
            response = self._request("GET", target, headers={"User-Agent": DESKTOP_UA})
        try:
            return decode_homework_entry(self._text(response), course_id, clazz_id, cpi)
        except ValueError as exc:
            raise PlatformUnavailable(str(exc)) from exc

    def _homework_items(self, course):
        course_id = str(course.get("courseId") or "").strip()
        clazz_id = str(course.get("clazzId") or "").strip()
        cpi = str(course.get("cpi") or "").strip()
        if not all(value.isdigit() for value in (course_id, clazz_id, cpi)):
            raise PlatformUnavailable("课程缺少有效的课程、班级或选课信息")
        if course.get("classId") and str(course["classId"]) != clazz_id:
            raise PlatformUnavailable("课程班级参数不一致")
        entry = self._homework_entry(course_id, clazz_id, cpi)
        enrollment = {"courseId": course_id, "classId": clazz_id, "cpi": cpi}
        items = {}
        total_pages = 1
        for page in range(1, MAX_PAGES + 1):
            params = dict(entry, pageNum=page)
            data = self._read("GET", HOMEWORK_LIST_URL, lambda text: decode_homework_page(text, enrollment=enrollment),
                              "作业列表", params=params, headers={"User-Agent": DESKTOP_UA, "Referer": COURSE_SHELL})
            total_pages = max(total_pages, data["total_pages"])
            if total_pages > MAX_PAGES:
                raise PlatformUnavailable("作业超过 %d 页，请在学习通查看" % MAX_PAGES)
            for row in data["items"]:
                add_homework(items, row)
            if not data["items"] or page >= total_pages:
                break
        return items

    def cards_for(self, course, chapter):
        defaults, cards = {}, []
        seen = set()
        hints = (parse_card_count(chapter.get(key)) for key in ("cardcount", "cardCount"))
        known_count = max((hint for hint in hints if hint is not None), default=None)
        for page in range(7):
            if known_count is not None and page >= max(1, known_count):
                break
            params = {
                "clazzid": course["clazzId"], "courseid": course["courseId"],
                "knowledgeid": chapter["id"], "num": page, "cpi": course.get("cpi") or self.user_id or "",
                "ut": "s", "v": "2025-0424-1038-3", "mooc2": "1",
            }
            page_defaults, page_cards, page_count, rendered = self._read(
                "GET", VISIT + "/mooc-ans/knowledge/cards",
                lambda text: decode_cards_page(text, knowledge_id=chapter["id"],
                                               clazz_id=course["clazzId"], course_id=course["courseId"]),
                "章节任务卡片", params=params,
            )
            if not rendered:
                if known_count is not None and known_count > 1 and page < known_count:
                    raise PlatformUnavailable("章节任务卡片读取不完整：第 %d 页缺少卡片数据" % (page + 1))
                break
            defaults.update(page_defaults)
            if page_count is not None:
                known_count = page_count if known_count is None else max(known_count, page_count)
            added = False
            for position, card in enumerate(page_cards):
                key = card_key(card, chapter["id"], position)
                if key not in seen:
                    seen.add(key)
                    cards.append(card)
                    added = True
            if known_count is not None and page + 1 >= known_count:
                break
            if known_count is None and not added:
                break
        return defaults, cards

    # ------------------------------------------------------------ M1 study writes

    @staticmethod
    def video_enc(clazz_id, user_id, jobid, object_id, playing_time, duration):
        """Documented §4.4 formula; the platform may still reject it, which only a real run can confirm."""
        raw = "[%s][%s][%s][%s][%d][d_yHJ!$pdA~5][%d][0_%s]" % (
            clazz_id, user_id, jobid, object_id, int(playing_time) * 1000,
            int(duration) * 1000, int(duration))
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def video_status(self, object_id, fid=None, dtype="Video"):
        """Media status before any write: no dtoken/duration, no report."""
        params = {"k": fid or self._fid(), "flag": "normal"}
        payload = self._write_payload("视频状态", "GET", "%s/ananas/status/%s" % (VISIT, object_id),
                                      params=params, write=True,
                                      headers={"Referer": PLAYER_REFERERS.get(dtype, PLAYER_REFERERS["Video"])})
        if payload.get("status") != "success":
            raise PlatformUnavailable("视频状态读取失败：%s" % (payload.get("status") or "未知"))
        if not payload.get("dtoken") or not payload.get("duration"):
            raise PlatformUnavailable("视频状态缺少播放凭据或时长")
        return payload

    def video_progress(self, course, job, dtoken, playing_time, dtype="Video", isdrag=0, rt="0.9"):
        """One progress report; writes are never repeated, so a lost answer is rechecked elsewhere."""
        duration = int(job.get("duration") or 0)
        # Doc §4.2 note 4: everything behind the first `&` is card noise the player never sends.
        other_info = str(job.get("otherInfo") or "").split("&", 1)[0]
        params = {
            "clazzId": course["clazzId"], "playingTime": int(playing_time), "duration": duration,
            "clipTime": "0_%d" % duration, "objectId": job["objectId"],
            "otherInfo": other_info, "courseId": course["courseId"],
            "jobid": job["jobid"], "userid": self.user_id, "isdrag": isdrag, "view": "pc",
            "enc": self.video_enc(course["clazzId"], self.user_id, job["jobid"], job["objectId"],
                                  playing_time, duration),
            "dtype": dtype, "rt": rt, "_t": int(time.time() * 1000),
        }
        for key in ("videoFaceCaptureEnc", "attDuration", "attDurationEnc"):
            if job.get(key):
                params[key] = job[key]
        return self._write_payload(
            "视频进度", "GET", "%s/mooc-ans/multimedia/log/a/%s/%s" % (VISIT, course.get("cpi") or "", dtoken),
            params=params, write=True, headers={"Referer": PLAYER_REFERERS.get(dtype, PLAYER_REFERERS["Video"])})

    def _complete(self, kind, path, course, job, knowledge, jtoken):
        # Doc §1.3/§4.3 and the references: courseid/clazzid come from the course row,
        # not from the card defaults, whose keys differ between card generations.
        params = {
            "jobid": job["jobid"], "knowledgeid": knowledge, "courseid": course["courseId"],
            "clazzid": course["clazzId"], "jtoken": jtoken, "_dc": int(time.time() * 1000),
        }
        return self._write_payload("%s完成" % kind, "GET", VISIT + path, params=params, write=True)

    def complete_document(self, course, job, knowledge, jtoken):
        return self._complete("文档", "/ananas/job/document", course, job, knowledge, jtoken)

    def complete_read(self, course, job, knowledge, jtoken):
        return self._complete("阅读", "/ananas/job/readv2", course, job, knowledge, jtoken)

    def complete_book(self, course, job, knowledge, jtoken):
        return self._complete("图书", "/ananas/job", course, job, knowledge, jtoken)

    def unit_passed(self, course, job):
        """Read the card again after a write: only the platform's own view of the card confirms the unit
        (`cx.rules.card_passed`: its `job` mark gone, or `isPassed`)."""
        from cx.rules import card_passed  # rules imports this module

        _, cards = self.cards_for(course, {"id": job["knowledgeid"]})
        for card in cards:
            if str(card.get("jobid")) == str(job["jobid"]) and card.get("type") == job.get("type"):
                return card_passed(card)
        return False

    def _write_payload(self, what, method, url, **kwargs):
        """One HTTP attempt, then parse; no read retries and no write retries."""
        response = self._request(method, url, **kwargs)
        try:
            body = response.text
            try:
                payload = response.json()
            except (ValueError, AttributeError) as exc:
                if _needs_person(body):
                    raise CxCaptchaRequired("学习通要求人工处理：返回了验证页") from exc
                raise PlatformUnavailable("%s响应无法解析" % what) from exc
        finally:
            response.close()
        if not isinstance(payload, dict):
            raise PlatformUnavailable("%s响应格式不对" % what)
        # The video report answers with isPassed and no `status` key, so the whole
        # payload is screened too: its fields and messages all mean the same stop.
        if _needs_person(body) or _needs_person(json.dumps(payload, ensure_ascii=False)):
            raise CxCaptchaRequired("学习通要求人工处理：%s" % str(
                payload.get("msg") or payload.get("message") or "平台要求验证"))
        if payload.get("status") is False:
            message = str(payload.get("msg") or "")
            raise PlatformRefusal("学习通拒绝了%s：%s" % (what, message or "未知原因"))
        return payload

    def shared_exam_sso(self):
        return None

    def close(self):
        self._closed = True
        self.session.close()
