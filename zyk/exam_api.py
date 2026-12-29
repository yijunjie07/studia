"""Exam, homework, and quiz API for 智慧职教资源库 (zyk.icve.com.cn)."""
import base64
import math
import re
import time
import uuid
from urllib.parse import quote

import requests

from core.api_client import READ_PAUSES
from core.exam_errors import ExamError, ExamServiceError, PlatformRefusal, TaskUnavailableError
from core.log import Logger
from core.observability.events import record_upstream_failure
from core.observability.redact import type_shape
from core.task_metrics import nonnegative_number
from zyk.api import encrypt_zyk_payload
from zyk.diagnostics import (
    detail_stats, detail_summary, grade_fields, question_leaves, sent_answers, zero_grade_note, zero_grade_warning,
)
from zyk.questions import _normalize_memory_questions, _normalize_question_types, platform_records

logger = Logger(__name__).get_log()
_PAPER_DIAGNOSTIC = {"paper_diagnostic": True}
_SUBMISSION = {"paper_diagnostic": "submission"}

DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}


def _paper_number(item):
    match = re.search(r"\d+|[零一二三四五六七八九十]+", str(item.get("name") or ""))
    if not match:
        return math.inf
    text = match.group()
    if text.isdigit():
        return int(text)
    if "十" in text:
        tens, _, ones = text.partition("十")
        return DIGITS.get(tens[-1:], 1) * 10 + DIGITS.get(ones[:1], 0)
    return int("".join(str(DIGITS[c]) for c in text))


def _passing(error):
    error.passing = True
    return error


def _checked_list(payload):
    if isinstance(payload, list):
        if not all(isinstance(x, dict) for x in payload):
            raise ExamError("平台列表包含未知数据")
        return payload
    if isinstance(payload, dict):
        for key in ("rows", "list", "records", "data", "result"):
            value = payload.get(key)
            if isinstance(value, (list, dict)):
                return _checked_list(value)
    raise ExamError("平台列表结构未知，停止处理")


def _unwrap_paper(payload):
    if not isinstance(payload, dict):
        return {}
    if "questions" in payload or "mocPaperDto" in payload:
        return payload
    for key in ("data", "results", "result", "paper"):
        val = payload.get(key)
        if isinstance(val, dict):
            if "questions" in val or "mocPaperDto" in val:
                return val
            for k2 in ("data", "paper", "mocPaperDto"):
                inner = val.get(k2)
                if isinstance(inner, dict):
                    return inner
    return payload


def _is_untimed_paper(res):
    """Return True only when the paper explicitly indicates no time limit."""
    if not isinstance(res, dict) or "duration" not in res:
        return False
    for key in ("limitTime", "timeLimit", "answerTime"):
        val = res.get(key)
        if val not in (None, "", 0, "0", False):
            return False
    return res.get("duration") in (None, "", 0, "0")


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SUBMITTED_STATUSES = {"1", "2"}


def _extract_record_id(res):
    if not isinstance(res, dict):
        return None
    data = res.get("data")
    if isinstance(data, dict):
        val = data.get("id") or data.get("taskId")
        if val not in (None, "") and not isinstance(val, bool):
            return str(val)
    elif isinstance(data, str) and _UUID_RE.match(data.strip()):
        return data.strip()
    msg = res.get("msg")
    if isinstance(msg, str) and _UUID_RE.match(msg.strip()):
        return msg.strip()
    return None


def _graded_zero(record):
    return str(record.get("status")) == "2" and nonnegative_number(record.get("score")) == 0


class ZykExamAPI:
    def __init__(self, client, session=None):
        self.user_id = client.user_id
        self.base_url = client.default_base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + (client.access_token or "")})
        self._synthetic_tasks = {}
        self._pre_submit = {}
        self._submitted_record_ids = {}
        self._verified_receipts = {}  # verified task -> original receipt ID, if supplied
        self._zero_grades = {}
        self._quiz_fields = {}
        self._judgement_maps = {}

    def request(self, method, endpoint, *, read="", **kwargs):
        is_get_info = endpoint == "/course/exam/record/getInfo"
        if is_get_info:
            endpoint = "/teacher/taskExamProblemRecord/examRecordPaperList"
            read = read or "作答记录"
            params = kwargs.get("params")
            grade_key = None
            current = False
            if isinstance(params, dict):
                params = dict(params)
                task_id = str(params.get("taskId") or "")
                current = task_id in self._verified_receipts
                grade_key = (params.get("examId"), task_id)
                if grade_key in self._zero_grades:
                    self._zero_grades[grade_key] = {}  # a failed read is distinct from no read yet
                real_id = self._submitted_record_ids.get(task_id)
                if real_id:
                    params["taskId"] = real_id
                elif task_id in self._synthetic_tasks or task_id.startswith("zyk-new-"):
                    raise ExamError("未取得平台作答记录 ID，无法核对逐题判分")
                kwargs = dict(kwargs, params=params)
        for pause in (READ_PAUSES if read else ()) + (None,):
            try:
                res = self._request(method, endpoint, read, **kwargs)
                if is_get_info and isinstance(res, dict):
                    data = res.get("data")
                    questions = data.get("questions") if isinstance(data, dict) else data
                    exam_id = params.get("examId") if isinstance(params, dict) else None
                    stats = detail_stats(questions)
                    if grade_key in self._zero_grades:
                        self._zero_grades[grade_key] = stats
                    logger.info("资源库%s作答回读 · exam_id=%s · %s", "本次" if current else "历史",
                                exam_id, detail_summary(questions, stats=stats),
                                extra=_SUBMISSION if current else _PAPER_DIAGNOSTIC)
                    if isinstance(questions, list):
                        _normalize_memory_questions(questions)
                    if isinstance(data, list):
                        return {**res, "data": {"questions": data}}
                return res
            except ExamError as error:
                passing = getattr(error, "passing", False)
                if not passing or pause is None:
                    if read:
                        tried = "，连读 %d 次都没成功" % (len(READ_PAUSES) + 1) if passing else ""
                        raise type(error)("%s读取失败：%s%s，请稍后重试" % (read, error, tried)) from None
                    raise
                logger.info("%s没读到（%s），%.1f 秒后再读", read, error, pause)
                time.sleep(pause)

    def _request(self, method, endpoint, read="", **kwargs):
        url = self.base_url + endpoint
        t0 = time.monotonic()
        try:
            response = self.session.request(method, url, timeout=30, allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            record_upstream_failure(
                logger, platform="ZYK", method=method, url=url,
                message=type(exc).__name__, elapsed_ms=elapsed_ms,
            )
            raise _passing(ExamServiceError("网络错误：连不上资源库")) from None
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if response.status_code == 429:
            raise ExamServiceError("平台请求过于频繁，请稍后重试（HTTP 429）")
        if response.status_code in (401, 403):
            raise ExamServiceError("平台登录失效或无权访问（HTTP %s）" % response.status_code)
        if response.status_code >= 500:
            raise _passing(ExamError("平台返回 HTTP %s" % response.status_code))
        if response.status_code != 200:
            logger.warning("资源库试卷接口异常：%s %s · HTTP %s", method, url, response.status_code)
            raise ExamError("平台返回 HTTP %s" % response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise _passing(ExamError("平台返回非 JSON 数据")) from None
        if isinstance(payload, dict) and str(payload.get("code")) in ("401", "429"):
            raise ExamServiceError("平台登录失效或请求受限（code=%s）" % payload["code"])
        if (method == "GET" and endpoint in ("/teacher/exam/paper", "/teacher/homeworkExam/paper")
                and isinstance(payload, dict) and "code" not in payload
                and isinstance(payload.get("questions"), list)):
            return payload
        if not isinstance(payload, dict) or str(payload.get("code")) != "200":
            code = payload.get("code") if isinstance(payload, dict) else "unknown"
            msg = str(payload.get("msg") or "").strip()[:60] if isinstance(payload, dict) else ""
            logger.warning(
                "资源库试卷接口异常：%s %s · HTTP %s · code=%s · 响应字段=%s",
                method, url, response.status_code, code, type_shape(payload),
            )
            if read:
                error = ExamError("资源库返回 code=%s%s" % (code, "（%s）" % msg if msg else ""))
                raise _passing(error) if str(code) == "500" else error
            message = "平台拒绝请求（code=%s%s）；请在网页检查开放时间、权限及作答条件" % (code, "：" + msg if msg else "")
            if isinstance(payload, dict) and payload.get("code") not in (None, "") and str(code) != "500":
                raise PlatformRefusal(message, code=code, msg=msg)
            raise ExamError(message)
        return payload

    def catalog(self, course, category):
        items, seen = [], set()
        info_id = course.get("courseInfoId") or course.get("id")
        course_id = course.get("courseId") or ""
        for page in range(1, 101):
            result = self.request("GET", "/teacher/homeworkExam/answeredExamList", read="试卷列表", params={
                "courseInfoId": info_id,
                "courseId": course_id,
                "categoryId": str(category),
                "flag": "1",
                "pageNum": page,
                "pageSize": 100,
            })
            rows = _checked_list(result)
            fresh = [x for x in rows if str(x.get("id") or x.get("examId")) not in seen]
            if rows and not fresh:
                raise ExamError("试卷列表分页重复，停止处理")
            for row in fresh:
                seen.add(str(row.get("id") or row.get("examId")))
                items.append(row)
            if len(rows) < 100:
                return sorted(items, key=_paper_number)
        raise ExamError("试卷列表超过分页上限")

    def records(self, exam_id):
        if not self.user_id:
            raise ExamError("无法确认当前登录用户 ID")
        result = self.request("GET", "/teacher/exam/record/list", read="作答记录",
                              params={"examId": exam_id, "studentId": self.user_id})
        records = list(_checked_list(result))
        for task_id, task_exam_id in self._synthetic_tasks.items():
            if task_exam_id != str(exam_id):
                continue
            if task_id in self._verified_receipts or self._new_submitted_records(task_id, records):
                records.append({"id": task_id, "status": "2"})
            else:
                records.append({"id": task_id, "status": "0"})
        return records

    def _new_submitted_records(self, task_id, records):
        snapshot = self._pre_submit.get(task_id)
        if snapshot is None:
            return []
        pre_ids, pre_count = snapshot
        submitted = [r for r in records if str(r.get("status")) in _SUBMITTED_STATUSES
                     and str(r.get("id") or r.get("taskId")) not in self._synthetic_tasks]
        current_ids = {
            str(r.get("id") or r.get("taskId"))
            for r in submitted
            if r.get("id") or r.get("taskId")
        }
        fresh = [r for r in submitted
                 if (r.get("id") or r.get("taskId")) and
                 str(r.get("id") or r.get("taskId")) not in pre_ids]
        if not current_ids and len(submitted) > pre_count:
            return submitted[pre_count:]
        return fresh

    def completion_status(self, exam_id, *, course=None, review=None):
        if not exam_id:
            return "unknown"
        records = [r for r in self.records(exam_id)
                   if str(r.get("id") or r.get("taskId")) not in self._synthetic_tasks]
        if not records:
            return "not_started"
        if any(str(r.get("status")) == "0" and (r.get("id") or r.get("taskId")) for r in records):
            return "draft"
        statuses = {str(record.get("status")) for record in records}
        if statuses & _SUBMITTED_STATUSES:
            if review is not None and course and len(records) == 1 and _graded_zero(records[0]):
                task_id = records[0].get("id") or records[0].get("taskId")
                if task_id:
                    review["_grade_note"] = zero_grade_note(self._read_grade(course, exam_id, str(task_id)))
            return "submitted"
        if statuses == {"0"}:
            return "draft"
        return "unknown"

    def log_attempts(self, exam_id, name, item, records, previous):
        """Pair the selected list row with actual hand-ins, never a synthetic or guessed latest grade."""
        submitted = [r for r in records if str(r.get("status")) in _SUBMITTED_STATUSES
                     and str(r.get("id") or r.get("taskId")) not in self._synthetic_tasks]
        history = " / ".join(grade_fields(row) for row in submitted[:3])
        if len(submitted) > 3:
            history += " / …"
        local = ""
        if previous.get("status") == "submitted" and isinstance(previous.get("answers"), list):
            local = " · 上次本地报告已交卷 %d 题" % len(previous["answers"])
        logger.info("资源库「%s」· exam_id=%s · 选卷列表 %s · 已有交卷 %d %s%s",
                    name[:60], exam_id, grade_fields(item), len(submitted), history, local,
                    extra=_PAPER_DIAGNOSTIC)

    def paper(self, exam_id):
        res = None
        try:
            res = _unwrap_paper(self.request("GET", "/teacher/exam/paper", params={"id": exam_id, "groupId": ""}))
        except ExamError:
            res = None
        if not isinstance(res, dict) or not res.get("questions"):
            res = _unwrap_paper(self.request("GET", "/teacher/homeworkExam/paper", params={"id": exam_id}))
        if isinstance(res, dict):
            had_task = bool(res.get("taskExamRecord"))
            logger.info(
                "资源库读取试卷结构：exam_id=%s · duration=%s · surplusSecond=%s · tjzt=%s · 作答记录状态=%s",
                exam_id, res.get("duration"), res.get("surplusSecond"), res.get("tjzt"),
                res["taskExamRecord"].get("status") if isinstance(res.get("taskExamRecord"), dict) else "缺失",
            )
            if res.get("questions"):
                stats = detail_stats(res["questions"])
                logger.info("资源库取卷分值 · exam_id=%s · 共 %d 题，%d 题有分值，合计 %s",
                            exam_id, stats["total"], stats["score_count"], stats["score_sum"] or "未知",
                            extra=_PAPER_DIAGNOSTIC)
                if stats["score_count"] == stats["total"] and stats["score_sum"] == "0":
                    res["_zero_points"] = stats["total"]
                points = {str(q["id"]): q["knowledgePointsId"] for q in question_leaves(res["questions"])
                          if q.get("id") and "knowledgePointsId" in q}
                self._quiz_fields[str(exam_id)] = (res.get("groupId", 0), points)
                _normalize_question_types(res["questions"], self._judgement_maps)
            if res.get("questions") and not had_task:
                pre_recs = self.records(exam_id)
                pre_submitted = [r for r in pre_recs if str(r.get("status")) in _SUBMITTED_STATUSES]
                if pre_submitted:
                    res["tjzt"] = 1
                else:
                    synthetic_id = "zyk-new-%s" % uuid.uuid4().hex[:12]
                    self._synthetic_tasks[synthetic_id] = str(exam_id)
                    pre_ids = {
                        str(r.get("id") or r.get("taskId"))
                        for r in pre_submitted
                        if r.get("id") or r.get("taskId")
                    }
                    self._pre_submit[synthetic_id] = (pre_ids, len(pre_submitted))
                    res["taskExamRecord"] = {
                        "id": synthetic_id,
                        "status": "0",
                        "userId": self.user_id,
                        "_synthetic": True,
                    }
            if res.get("surplusSecond") in (0, "0") and _is_untimed_paper(res):
                res["surplusSecond"] = None
        return res

    def heartbeat(self, course, exam_id, task_id, seconds):
        return None

    def submit(self, payload):
        body = dict(payload)
        raw_task_id = str(body.get("id") or "")
        exam_id = str(body.get("examId") or "")
        is_synthetic = raw_task_id in self._synthetic_tasks or raw_task_id.startswith("zyk-new-")
        if is_synthetic:
            body.pop("id", None)
        elif body.get("id") and str(body.get("id")) == exam_id:
            body.pop("id", None)
        points = None
        cat = str(body.get("categoryId") or "")
        if cat == "3":
            # ZYK seejob opens jobTest for a new quiz, keepTest only for a saved taskId.
            endpoint = "/teacher/exam/record" if body.get("id") else "/teacher/homeworkExam/add"
            group, points = self._quiz_fields.get(exam_id, (body.get("groupId"), {}))
            body.update(status="", userId="", groupId=group)
            body.setdefault("resitId", "")
        else:
            if self.user_id and not body.get("userId"):
                body["userId"] = self.user_id
            body.setdefault("status", "2")
            endpoint = "/teacher/homeworkExam/add" if cat in ("1", "2") else "/teacher/exam/record"
        records_list = body.get("taskExamProblemRecordList")
        if isinstance(records_list, list) and (self._judgement_maps or points):
            body["taskExamProblemRecordList"] = platform_records(records_list, self._judgement_maps, points)
        res = self.request(
            "POST",
            endpoint,
            data=encrypt_zyk_payload(body),
            headers={"Content-Type": "text/plain"},
        )
        if raw_task_id:
            created_id = _extract_record_id(res)
            if created_id:
                self._submitted_record_ids[raw_task_id] = created_id
        logger.info("资源库交卷响应 · exam_id=%s · %s · %s · code=%s", exam_id, endpoint,
                    sent_answers(body.get("taskExamProblemRecordList")), res.get("code"),
                    extra=_PAPER_DIAGNOSTIC)
        return res

    def verify_submitted(self, exam_id, task_id):
        task_key = str(task_id or "")
        expected_id = self._submitted_record_ids.get(task_key)
        is_synthetic = task_key in self._synthetic_tasks or task_key.startswith("zyk-new-")
        pre_snapshot = self._pre_submit.get(task_key)
        recs = []
        for attempt in range(3):
            recs = self.records(exam_id)
            match_id = expected_id or (None if is_synthetic else task_key)
            matched = [r for r in recs if match_id and str(r.get("status")) in _SUBMITTED_STATUSES
                       and str(r.get("id") or r.get("taskId") or "") == match_id]
            if not matched and is_synthetic and pre_snapshot is not None:
                matched = self._new_submitted_records(task_key, recs)
                if len(matched) == 1:
                    real_id = matched[0].get("id") or matched[0].get("taskId")
                    if real_id:
                        self._submitted_record_ids[task_key] = str(real_id)
            if matched:
                self._verified_receipts[task_key] = expected_id
                if len(matched) == 1 and _graded_zero(matched[0]):
                    self._zero_grades[exam_id, task_key] = None
                grade = grade_fields(matched[0]) if len(matched) == 1 else "多条记录，无法唯一对应成绩"
                logger.info("资源库本次交卷回查 · exam_id=%s · %s", exam_id, grade, extra=_SUBMISSION)
                return True
            if attempt < 2:
                time.sleep(1)
        logger.warning(
            "资源库交卷回查未确认 · exam_id=%s · 未匹配本次交卷 · 返回 %d 条记录",
            exam_id, len(recs), extra=_PAPER_DIAGNOSTIC,
        )
        return False

    def _read_grade(self, course, exam_id, task_id):
        key = (exam_id, task_id)
        if self._zero_grades.get(key) is None:
            self._zero_grades[key] = {}
            try:
                self.request("GET", "/course/exam/record/getInfo", params={
                    "courseInfoId": course.get("courseInfoId") or course.get("id"), "taskId": task_id,
                    "examId": exam_id, "studentId": self.user_id, "type": "1"})
            except (ExamError, KeyError, ValueError, TypeError):
                logger.warning("资源库零分明细读取失败 · exam_id=%s", exam_id, extra=_PAPER_DIAGNOSTIC)
        return self._zero_grades.pop(key)

    def grade_review(self, course, exam_id, task_id, expected):
        """Pause on an unexplained zero. File only a conflict confirmed on the same attempt."""
        if (exam_id, task_id) not in self._zero_grades:
            return None
        # A single new row can confirm hand-in even if the platform returned a different ID.
        # In that case it cannot safely establish which attempt earned the zero.
        record_id = self._submitted_record_ids.get(task_id, task_id)
        receipt_id = self._verified_receipts.get(task_id)
        if receipt_id and receipt_id != record_id:
            self._zero_grades.pop((exam_id, task_id))
            return {"message": "平台返回 0 分，交卷回执与作答记录不一致", "conflict": False}
        stats = self._read_grade(course, exam_id, task_id)
        message = zero_grade_warning(stats, expected)
        if not message:
            return None
        pending = {"message": message, "conflict": False}
        if not stats or stats["total"] != expected or stats["filled"] != expected:
            return pending
        if not stats["right_positive"] and stats["fraction_sum"] in (None, "0"):
            return pending

        # The grade can settle between the first receipt and the detail read.
        try:
            latest = [r for r in self.records(exam_id) if str(r.get("id") or r.get("taskId")) == record_id]
        except ExamError:
            return pending
        if len(latest) != 1:
            return pending
        grade = latest[0]
        logger.info("资源库零分复核 · exam_id=%s · %s", exam_id, grade_fields(grade), extra=_SUBMISSION)
        if _graded_zero(grade):
            return {"message": message, "conflict": True}
        if str(grade.get("status")) == "2" and nonnegative_number(grade.get("score")) is not None:
            return None
        return pending
