"""ExamAPI-shaped Chaoxing chapter-work adapter.

A final submit is attempted once; a read timeout is deliberately indistinguishable from a late submission.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlencode, urlsplit

import requests

from core.auth import AuthenticationExpired
from core.exam_errors import ExamError, ExamServiceError, PlatformRefusal, TaskUnavailableError
from core.issue_check import make_finding
from core.text import clean_html_text
from cx.questions import FONT_ERROR, answer_record, decode_work_page, runner_questions
from cx.rules import card_passed

logger = logging.getLogger(__name__)
ROOT = "https://mooc1.chaoxing.com"
ANSWER_URL = ROOT + "/mooc-ans/work/addStudentWorkNew"
_EMPTY_RECORDS = re.compile(r"暂无(?:作答|答题|提交)?记录|没有作答记录")
_SCORE = re.compile(r"viewScore[^>]*>\s*(\d+(?:\.\d+)?)\s*分")


def parse_records(text):
    """record-list rows. Each attempt is a 「第N次」 (`span.viewNum` on the page the reference clients read)
    with its score (`span.viewScore`, "N分") once there is one; older layouts may also name workAnswerIds."""
    headings = [(m.group(1), m.start()) for m in re.finditer(r"viewNum[^>]*>\s*第\s*(\d+)\s*次", text)]
    if not headings:
        headings = [(m.group(1), m.start()) for m in re.finditer(r"第\s*(\d+)\s*次", text)]
    rows, seen = [], set()
    for index, (number, start) in enumerate(headings):
        end = headings[index + 1][1] if index + 1 < len(headings) else len(text)
        if number in seen:
            continue
        seen.add(number)
        block = text[start:end]
        score = _SCORE.search(block)
        # A numbered heading is not proof of a hand-in: the platform makes the row when the page opens.
        status = 2 if "已提交" in block else 0
        rows.append({"id": str(number), "taskExamRecordId": str(number), "times": int(number), "status": status,
                     "score": float(score.group(1)) if score else None,
                     "totalScore": float(score.group(1)) if score else 0.0, "name": "第%s次作答" % number})
    answer_ids = []
    for tag in re.findall(r"<input\b[^>]*>", text, re.I):
        name = re.search(r'\bname=["\']([^"\']+)', tag, re.I)
        value = re.search(r'\bvalue=["\']([^"\']*)', tag, re.I)
        if name and value and name.group(1) == "workAnswerId":
            answer_ids.append((value.group(1), tag))
    for value, tag in answer_ids:
        nearby = text[max(0, text.find(tag) - 1000):text.find(tag) + len(tag) + 1000]
        if any(marker in nearby for marker in ("未提交", "草稿", "暂存")):
            status = 0
        elif "已提交" in nearby:
            status = 2
        else:
            raise ExamError("作答记录状态无法识别，停止交卷")
        rows.append({"id": value, "workAnswerId": value, "taskExamRecordId": value,
                     "status": status, "totalScore": 0.0, "name": "本轮作答"})
    if not rows and not (_EMPTY_RECORDS.search(text)
                         or any(marker in text for marker in ("作答记录", "record-list", "暂存", "草稿"))):
        raise ExamError("作答记录页面结构未知，无法确认交卷状态")
    return rows


def page_shape(response):
    """What an unrecognised page looked like without its contents: path, title, size and CSS classes."""
    text = getattr(response, "text", "") or ""
    path = urlsplit(getattr(response, "url", "") or "").path or "?"
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    if "<" not in text:
        # A bare answer (JSON or a sentence) is usually an error message; digits masked.
        return "HTTP %s %s · %d 字 · 内容：%s" % (getattr(response, "status_code", "?"), path, len(text),
                                               re.sub(r"\d", "#", " ".join(text.split()))[:80] or "空")
    classes = []
    for value in re.findall(r'\bclass=["\']([^"\']+)', text, re.I):
        for name in value.split():
            if name not in classes:
                classes.append(name)
    shape = "HTTP %s %s · 标题「%s」· %d 字 · class：%s" % (
        getattr(response, "status_code", "?"), path, clean_html_text(title.group(1))[:40] if title else "",
        len(text), " ".join(classes[:15]) or "无")
    if any(name.startswith("AlertCon") for name in classes):
        # The platform's message box (seen 2026-12-13 titled 「提交失败」): its words say why, digits masked.
        body = re.sub(r"<(script|style|title)\b.*?</\1>", " ", text, flags=re.I | re.S)
        shape += " · 提示：%s" % (re.sub(r"\d", "#", " ".join(clean_html_text(body).split()))[:80] or "空")
    return shape


def submitted_attempt(rows, result, before, baseline):
    """The attempt number this submit handed in, or None when the record list cannot tell."""
    numbered = [row["times"] for row in rows if row.get("times") is not None]
    current = [row for row in rows if str(row.get("workAnswerId")) == str(result)]
    if current and str(current[-1].get("status")) == "2" and max(numbered, default=0) > before:
        return max(numbered)
    # The list as the reference clients read it: opening the page makes a 0-score row and the submit
    # updates it in place, so exactly one attempt must appear or change its score after the baseline.
    if baseline is None:
        return None
    changed = [row["times"] for row in rows if row.get("times") is not None and (
        row["times"] not in baseline or (row.get("score") is not None and baseline[row["times"]] != row["score"]))]
    return changed[0] if len(changed) == 1 else None


def _value(item, *names):
    for name in names:
        value = item.get(name)
        if value not in (None, ""):
            return str(value)
    return ""


def work_item(course, card, *, enc="", defaults=None):
    """The one supported answer-task projection: an undone work card only."""
    defaults = defaults or {}
    jobid = _value(card, "jobid", "originJobId")
    if str(card.get("type", "")).lower() != "workid" or not jobid:
        return None
    work_id = str(card.get("property", {}).get("workid") or jobid.replace("work-", "")).strip()
    item = dict(card)
    item.update({"id": jobid, "name": card.get("title") or card.get("name") or "章节测验",
                 "workId": work_id,
                 "jobid": jobid, "originJobId": jobid,
                 "courseId": _value(course, "courseId", "id"),
                 "clazzId": _value(course, "clazzId", "classId"),
                 "cpi": _value(course, "cpi"), "enc": card.get("enc") or enc,
                 "knowledgeid": card.get("knowledgeid") or _value(defaults, "knowledgeid", "knowledgeId"),
                 "ktoken": card.get("ktoken") or defaults.get("ktoken", ""),
                 "token": defaults.get("token", "")})
    item["_completion_status"] = "not_started"
    return item


class CxExamAPI:
    def __init__(self, client, catalog_cache=None):
        self.client = client
        self.session = client.session
        # Chapters/cards read once per client (shared with the study handler, cleared by Courses.forget):
        # "courseId:clazzId" -> (("name", [(chapter, defaults, cards), ...]),).
        if catalog_cache is None:
            catalog_cache = getattr(client, "_catalog_cache", None)
            if catalog_cache is None:
                catalog_cache = {}
                setattr(client, "_catalog_cache", catalog_cache)
        self._catalog_cache = catalog_cache
        self._papers = {}
        self._last_records = {}

    @property
    def user_id(self):
        return str(getattr(self.client, "user_id", "") or "")

    def _discover(self, course):
        """Chapters and their cards, read once per client until Courses.forget clears it."""
        key = "%s:%s" % (_value(course, "courseId", "id"), _value(course, "clazzId", "classId"))
        cached = self._catalog_cache.get(key)
        if cached is None:
            groups = []
            for group in self.client.chapters(course):
                chapters = []
                for chapter in group.get("chapters", ()):
                    if not chapter.get("id"):
                        continue
                    defaults, cards = self.client.cards_for(course, chapter)
                    chapters.append((chapter, defaults, cards))
                groups.append({"name": group.get("name") or "章节", "chapters": chapters})
            cached = (groups,)
            self._catalog_cache[key] = cached
        return cached[0]

    def catalog(self, course, category=None):
        """Only chapter task-point work cards; homework and exam entrances stay out of M2."""
        items = []
        for group in self._discover(course):
            for chapter, defaults, cards in group["chapters"]:
                if not chapter.get("available", True):
                    continue
                for card in cards:
                    item = work_item(course, card, defaults=defaults)
                    if item is not None:
                        items.append(item)
        return items

    def heartbeat(self, course, exam_id, task_id, seconds):
        """Chapter work has no exam clock: AttemptClock's deadline and 最短交卷时间 still run locally."""
        return {"status": True}

    def register(self, item):
        """Bind a catalog card before the shared runner opens it."""
        self._papers.setdefault(str(item["id"]), {"item": dict(item), "draft": False})

    def _item(self, exam_id):
        try:
            return self._papers[str(exam_id)]["item"]
        except KeyError:
            raise ExamError("章节测验尚未打开，请先刷新任务列表")

    def _request(self, method, url, *, read=True, **kwargs):
        timeout = kwargs.pop("timeout", 15)
        last = None
        attempts = (getattr(self.client, "_read_retries", 0) + 1) if read else 1
        for _ in range(max(1, attempts)):
            try:
                response = self.session.request(method, url, timeout=timeout, **kwargs)
                break
            except requests.RequestException as exc:
                last = exc
        else:
            raise ExamServiceError("学习通连接失败：%s" % (last or "未知网络错误"))
        body = getattr(response, "text", "") or ""
        url = getattr(response, "url", "") or ""
        location = response.headers.get("Location", "") if hasattr(response, "headers") else ""
        if (response.status_code in (301, 302, 303, 307, 308)
                and ("passport2.chaoxing.com" in location or "/login" in location or "fanyalogin" in location)):
            error = AuthenticationExpired("学习通登录已失效，请重新扫码登录")
            error.confirmed = True
            raise error
        if (response.status_code in (401, 403) or "passport2.chaoxing.com" in body
                or "fanyalogin" in body or "fanyalogin" in url or url.rstrip("/").endswith("/login")):
            error = AuthenticationExpired("学习通登录已失效，请重新扫码登录")
            error.confirmed = True
            raise error
        if response.status_code >= 400:
            raise ExamServiceError("学习通接口不可用（HTTP %d）" % response.status_code)
        return response

    def _records(self, item):
        if not str(item.get("workAnswerId") or ""):
            # record-list answers for one attempt, named by the opened work page's workAnswerId field (both
            # reference clients pass it). Asked without one, it answered with a page that is no record list
            # (seen 2026-12-12), so before the page is opened there is nothing to ask.
            self._last_records[str(item["id"])] = []
            return []
        params = {"courseId": item.get("courseId", ""), "classId": _value(item, "clazzId", "classId"),
                  "workId": _value(item, "workId", "workRelationId"),
                  "workAnswerId": item.get("workAnswerId", ""),
                  "cpi": item.get("cpi", ""), "api": "1", "mooc2": "1", "ut": "s"}
        response = self._request("GET", ROOT + "/mooc-ans/work/record-list", params=params)
        try:
            rows = parse_records(response.text)
        except ExamError:
            logger.warning("学习通作答记录页认不出：%s", page_shape(response))
            raise
        self._last_records[str(item["id"])] = rows
        return rows

    def records(self, exam_id):
        item = self._item(exam_id)
        submitted = self._records(item)
        paper = self._papers.get(str(exam_id), {})
        if paper.get("draft") and not any(str(row.get("workAnswerId")) == str(paper["task_id"]) for row in submitted):
            submitted.append({"id": paper["task_id"], "workAnswerId": str(paper["task_id"]),
                              "taskExamRecordId": paper["task_id"], "status": 0,
                              "totalScore": 0.0, "name": "已保存草稿"})
        return submitted

    def paper(self, exam_id):
        exam_id = str(exam_id)
        item = self._item(exam_id)
        params = {"api": "1", "workId": item.get("workId", ""),
                  "jobid": item.get("jobid", ""), "originJobId": item.get("originJobId", ""),
                  "needRedirect": "true", "skipHeader": "true",
                  "knowledgeid": item.get("knowledgeid", ""), "ktoken": item.get("ktoken", ""),
                  "cpi": item.get("cpi", ""), "ut": "s", "clazzId": _value(item, "clazzId", "classId"),
                  "courseid": item.get("courseId", ""), "type": "",
                  "enc": item.get("enc", ""), "mooc2": "1"}
        response = self._request("GET", ROOT + "/mooc-ans/api/work", params=params)
        if "教师未创建完成该测验" in response.text:
            raise TaskUnavailableError("教师未创建完成该测验", failure_class="eligibility")
        if "我的答案" in response.text and "answerwqbid" not in response.text:
            # A handed-in work opens on its result page, not the answer form; never answer that.
            raise TaskUnavailableError("这次章节测验已经交过", failure_class="eligibility")
        fields, raw = decode_work_page(response.text)
        if not raw:
            raise TaskUnavailableError("没有读到可作答的章节测验题目", failure_class="adaptation")
        secret = [question["cxFont"] for question in raw if question.get("cxFont")]
        stuck = [font for font in secret if "decoded" not in font]
        if stuck:
            chars = "".join(dict.fromkeys("".join(font.get("unreadable", "") for font in stuck)))
            logger.warning("学习通章节测验字体加密：%d/%d 题读不出（%s）", len(stuck), len(raw),
                           "认不出的字：" + chars[:20] if chars else "页面里的加密字体读不出来")
        elif secret:
            logger.info("学习通章节测验字体加密：%d 题按思源黑体还原了 %d 个字", len(raw),
                        sum(font["decoded"] for font in secret))
        # Keep the form's own IDs/answerwqbid when supplied; only fill the documented fallbacks.
        # Record lookup follows docs/CHAOXING.md §1.3: form workId → workRelationId → card workId.
        form_work_id = _value(fields, "workId", "workRelationId")
        fields.setdefault("workId", form_work_id or item.get("workId", ""))
        fields.setdefault("workAnswerId", fields.get("workAnswerId", ""))
        fields.setdefault("answerwqbid", "".join(str(q["id"]) + "," for q in raw))
        submitted = self._last_records.get(exam_id, [])
        current = [row for row in submitted if row.get("workAnswerId")]
        # A current draft is still answerable even when an older attempt was handed in.
        handed_in = any(str(row.get("status")) == "2" for row in (current or submitted))
        task_id = (fields.get("workAnswerId")
                   or next((row.get("workAnswerId") for row in submitted if row.get("workAnswerId")), None)
                   or "cx-work-" + exam_id)
        opened = dict(item, **fields)
        opened["workId"] = form_work_id or item.get("workId", "")
        self._papers[exam_id].update(item=opened, fields=fields, raw=raw,
                                     task_id=task_id, draft=not handed_in,
                                     known_attempts=max((int(r["id"]) for r in submitted if str(r.get("id", "")).isdigit()), default=0),
                                     baseline=self._baseline(opened))
        return {"taskExamRecord": {"id": task_id, "status": 1 if handed_in else 0,
                                    "totalScore": 0.0},
                "questions": runner_questions(raw)}

    def _baseline(self, item):
        """The record list right after the page opened (with this attempt's row): what a submit must change."""
        try:
            rows = self._records(item) if str(item.get("workAnswerId") or "") else None
        except ExamServiceError:
            raise
        except ExamError:
            return None  # answering may go on; the pre-submit check reads the list again and stops there
        if rows is None:
            return None
        return {row["times"]: row.get("score") for row in rows if row.get("times") is not None}

    def _payload(self, exam_id, records):
        paper = self._papers[str(exam_id)]
        raw_by_id = {str(q["id"]): q for q in paper["raw"]}
        data = dict(paper["fields"])
        for record in records:
            raw = raw_by_id.get(str(record.get("paperId")))
            if raw is None:
                raise ExamError("提交题目不在已打开的章节测验中")
            qid = str(raw["id"])
            positions = str(record.get("answer", "")).split(",")
            options = raw.get("options") or []
            if raw.get("typeId") in (0, 1):
                try:
                    values = [str(options[int(p)]["value"]) for p in positions]
                except (ValueError, IndexError):
                    raise ExamError("答案选项超出题目范围")
                answer = "".join(sorted(set(values))) if raw.get("typeId") == 1 else values[0]
            else:
                answer = "true" if str(record.get("answer")) == "1" else "false"
            data["answer" + qid] = answer
            data["answertype" + qid] = str(raw["typeId"])
        data["answerwqbid"] = "".join(str(q["id"]) + "," for q in paper["raw"])
        return data

    def _write(self, data):
        # One POST exactly.  In particular no retry after connect/read timeout.
        try:
            response = self.session.request("POST", ANSWER_URL, data=data, timeout=15)
        except requests.RequestException as exc:
            raise ExamServiceError("学习通写入连接失败，结果需回查：%s" % exc)
        if response.status_code >= 400:
            raise ExamServiceError("学习通写入失败（HTTP %d），结果需回查" % response.status_code)
        try:
            payload = json.loads(response.text)
        except (TypeError, ValueError):
            raise ExamServiceError("学习通写入返回无法确认，结果需回查")
        if not isinstance(payload, dict) or payload.get("status") is not True:
            msg = str((payload or {}).get("msg", "学习通拒绝写入")) if isinstance(payload, dict) else "学习通拒绝写入"
            raise PlatformRefusal(msg, code=payload.get("code") if isinstance(payload, dict) else None, msg=msg)
        return payload

    def submit(self, payload, *, save_only=False):
        exam_id = str(payload["examId"])
        data = self._payload(exam_id, payload["taskExamProblemRecordList"])
        # Saving and submitting are separate platform operations.  A failed save
        # prevents the final write; the final write itself is never repeated.
        data["pyFlag"] = "1"
        self._write(data)
        self._papers[exam_id]["draft"] = True
        if save_only:
            return {"status": "saved"}
        final = dict(data)
        final["pyFlag"] = ""
        result = self._write(final)
        self._papers[exam_id]["draft"] = False
        return result

    def verify_submitted(self, exam_id, result):
        """Require record-list to show this submit (see submitted_attempt) and a readable record-detail page."""
        paper = self._papers[str(exam_id)]
        rows = self._records(self._item(exam_id))
        latest = submitted_attempt(rows, result, paper.get("known_attempts", 0), paper.get("baseline"))
        if latest is None:
            return False
        current = self._item(exam_id)
        params = {"courseId": current.get("courseId", ""), "classId": _value(current, "clazzId", "classId"),
                  "workId": _value(current, "workId", "workRelationId"),
                  "workAnswerId": current.get("workAnswerId", ""),
                  "times": str(latest), "cpi": current.get("cpi", ""), "ut": "s",
                  "isdisplaytable": "0", "firstHeader": "2", "isWork": "false",
                  "workSystem": "0", "api": "1", "archive": "false", "mooc2": "1"}
        detail = clean_html_text(self._request("GET", ROOT + "/mooc-ans/work/record-detail", params=params).text)
        return "我的答案" in detail and "正确答案" in detail

    def completion_status(self, exam_id):
        item = exam_id if isinstance(exam_id, dict) else self._papers.get(str(exam_id), {}).get("item")
        exam_id = str(item.get("id", "")) if isinstance(item, dict) else str(exam_id)
        if item is None:
            raise ExamError("未知章节测验")
        if not str(item.get("workAnswerId") or "") and not self._papers.get(str(item["id"]), {}).get("draft"):
            # Not opened here, so record-list has no attempt to ask about (see _records): the card's own
            # task-point mark decides — 学习通 drops `"job": true` once the task point counts as done.
            return "submitted" if card_passed(item) else "not_started"
        rows = self._records(item)
        if any(str(row.get("status")) == "2" for row in rows):
            return "submitted"
        if any(str(row.get("status")) == "0" for row in rows) or self._papers.get(str(item["id"]), {}).get("draft"):
            return "draft"
        return "not_started"
