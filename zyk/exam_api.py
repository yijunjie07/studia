"""Exam, homework, and quiz API for 智慧职教资源库 (zyk.icve.com.cn)."""
import base64
import json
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
from zyk.api import encrypt_zyk_payload

logger = Logger(__name__).get_log()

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


_TYPE_NAME_TO_ID = {
    "单选题": 1,
    "单项选择题": 1,
    "多选题": 2,
    "多项选择题": 2,
    "判断题": 3,
    "是非题": 3,
    "填空题": 4,
    "问答题": 6,
    "简答题": 6,
    "论述题": 6,
    "主观题": 6,
}


def _judgement_mapping_from_question(q):
    """Extract {'1': true_code, '0': false_code} for a ZYK judgement question."""
    raw_arr = q.get("dataJson") or q.get("dataArr")
    if isinstance(raw_arr, str):
        try:
            raw_arr = json.loads(raw_arr)
        except ValueError:
            raw_arr = None
    true_code = false_code = None
    if isinstance(raw_arr, list):
        for item in raw_arr:
            if not isinstance(item, dict):
                continue
            sort_order = item.get("SortOrder")
            if sort_order in (None, ""):
                continue
            code = str(sort_order).strip()
            content = str(item.get("Content") or "").strip()
            if any(w in content for w in ("正确", "对", "是", "True", "true")):
                true_code = code
            elif any(w in content for w in ("错误", "错", "否", "False", "false")):
                false_code = code
    if true_code and false_code:
        return {"1": true_code, "0": false_code}
    # ZYK judgement questions use typeId=4 and grade against "A" (正确) / "B" (错误).
    if str(q.get("typeId")) == "4":
        return {"1": "A", "0": "B"}
    return None


def _normalize_question_types(questions, judgement_maps=None):
    for q in questions or ():
        if not isinstance(q, dict):
            continue
        tname = str(q.get("typeName") or q.get("questionTypeName") or "").strip()
        if tname in _TYPE_NAME_TO_ID:
            if _TYPE_NAME_TO_ID[tname] == 3 and judgement_maps is not None:
                mapping = _judgement_mapping_from_question(q)
                qid = q.get("id") or q.get("paperId")
                if mapping and qid not in (None, ""):
                    judgement_maps[str(qid)] = mapping
            q["typeId"] = _TYPE_NAME_TO_ID[tname]
        if isinstance(q.get("questionSubList"), list):
            _normalize_question_types(q["questionSubList"], judgement_maps)


def _normalize_memory_questions(questions):
    for q in questions or ():
        if not isinstance(q, dict):
            continue
        if not q.get("paperId") and q.get("id") not in (None, ""):
            q["paperId"] = q["id"]
        tname = str(q.get("typeName") or q.get("questionTypeName") or "").strip()
        if tname in _TYPE_NAME_TO_ID:
            if _TYPE_NAME_TO_ID[tname] == 3:
                mapping = _judgement_mapping_from_question(q) or {"1": "A", "0": "B"}
                ans = str(q.get("answer") or "").strip()
                if ans == mapping["1"]:
                    q["answer"] = "1"
                elif ans == mapping["0"]:
                    q["answer"] = "0"
            q["typeId"] = _TYPE_NAME_TO_ID[tname]
        if isinstance(q.get("questionSubList"), list):
            _normalize_memory_questions(q["questionSubList"])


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


class ZykExamAPI:
    def __init__(self, client, session=None):
        self.user_id = client.user_id
        self.base_url = client.default_base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + (client.access_token or "")})
        self._synthetic_tasks = {}
        self._pre_submit = {}
        self._submitted_record_ids = {}
        self._verified_tasks = set()
        self._judgement_maps = {}

    def request(self, method, endpoint, *, read="", **kwargs):
        is_get_info = endpoint == "/course/exam/record/getInfo"
        if is_get_info:
            endpoint = "/teacher/taskExamProblemRecord/examRecordPaperList"
            read = read or "作答记录"
            params = kwargs.get("params")
            if isinstance(params, dict):
                params = dict(params)
                real_id = self._submitted_record_ids.get(str(params.get("taskId") or ""))
                if real_id:
                    params["taskId"] = real_id
                kwargs = dict(kwargs, params=params)
        for pause in (READ_PAUSES if read else ()) + (None,):
            try:
                res = self._request(method, endpoint, read, **kwargs)
                if is_get_info and isinstance(res, dict):
                    data = res.get("data")
                    if isinstance(data, list):
                        _normalize_memory_questions(data)
                        return {**res, "data": {"questions": data}}
                    if isinstance(data, dict) and isinstance(data.get("questions"), list):
                        _normalize_memory_questions(data["questions"])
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
            logger.warning(
                "资源库试卷接口异常：%s %s · HTTP %s · body=%s",
                method, url, response.status_code, response.text.strip()[:300],
            )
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
                "资源库试卷接口异常：%s %s · HTTP %s · code=%s · keys=%s · body=%s",
                method, url, response.status_code, code,
                list(payload.keys())[:12] if isinstance(payload, dict) else type(payload).__name__,
                response.text.strip()[:300],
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
            if task_exam_id != str(exam_id) or task_id in self._verified_tasks:
                continue
            if not self._new_submitted_records(task_id, records):
                records.append({"id": task_id, "status": "0"})
        return records

    def _new_submitted_records(self, task_id, records):
        snapshot = self._pre_submit.get(task_id)
        if snapshot is None:
            return []
        pre_ids, pre_count = snapshot
        submitted = [r for r in records if str(r.get("status")) in _SUBMITTED_STATUSES]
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

    def completion_status(self, exam_id):
        if not exam_id:
            return "unknown"
        records = [r for r in self.records(exam_id)
                   if str(r.get("id") or r.get("taskId")) not in self._synthetic_tasks]
        if not records:
            return "not_started"
        statuses = {str(record.get("status")) for record in records}
        if statuses & _SUBMITTED_STATUSES:
            return "submitted"
        if statuses == {"0"}:
            return "draft"
        return "unknown"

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
                "资源库读取试卷结构：exam_id=%s · duration=%s · surplusSecond=%s · tjzt=%s · taskExamRecord=%s",
                exam_id, res.get("duration"), res.get("surplusSecond"), res.get("tjzt"),
                {k: res["taskExamRecord"].get(k) for k in ("id", "status", "userId", "studentId")}
                if isinstance(res.get("taskExamRecord"), dict) else res.get("taskExamRecord"),
            )
            if res.get("questions"):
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
        if self.user_id and not body.get("userId"):
            body["userId"] = self.user_id
        records_list = body.get("taskExamProblemRecordList")
        if isinstance(records_list, list) and self._judgement_maps:
            mapped_records = []
            for rec in records_list:
                if isinstance(rec, dict):
                    qid = str(rec.get("paperSubId") or rec.get("paperId") or "")
                    jmap = self._judgement_maps.get(qid)
                    ans = rec.get("answer")
                    if jmap and str(ans) in jmap:
                        rec = {**rec, "answer": jmap[str(ans)]}
                mapped_records.append(rec)
            body["taskExamProblemRecordList"] = mapped_records
        body.setdefault("status", "2")
        cat = str(body.get("categoryId") or "")
        endpoint = "/teacher/homeworkExam/add" if cat in ("1", "2") else "/teacher/exam/record"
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
        logger.info("资源库交卷响应：%s · exam_id=%s · res=%s", endpoint, body.get("examId"), str(res)[:200])
        return res

    def verify_submitted(self, exam_id, task_id):
        task_key = str(task_id or "")
        expected_id = self._submitted_record_ids.get(task_key)
        is_synthetic = task_key in self._synthetic_tasks or task_key.startswith("zyk-new-")
        pre_snapshot = self._pre_submit.get(task_key)
        recs = []
        for attempt in range(3):
            recs = self.records(exam_id)
            submitted = [x for x in recs if str(x.get("status")) in _SUBMITTED_STATUSES]
            if expected_id:
                if any(str(x.get("id") or x.get("taskId") or "") == expected_id for x in submitted):
                    self._verified_tasks.add(task_key)
                    return True
            elif is_synthetic:
                if pre_snapshot is not None:
                    fresh = self._new_submitted_records(task_key, recs)
                    if fresh:
                        if len(fresh) == 1:
                            real_id = fresh[0].get("id") or fresh[0].get("taskId")
                            if real_id:
                                self._submitted_record_ids[task_key] = str(real_id)
                        self._verified_tasks.add(task_key)
                        return True
            else:
                if task_key and any(str(x.get("id") or x.get("taskId") or "") == task_key for x in submitted):
                    return True
            if attempt < 2:
                time.sleep(1)
        logger.warning(
            "资源库交卷回查未确认：exam_id=%s · task_id=%s · records=%s",
            exam_id, task_id,
            [{k: r.get(k) for k in ("id", "taskId", "examId", "status")} for r in recs[:5]],
        )
        return False
