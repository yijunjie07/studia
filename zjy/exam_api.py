"""职教云作业和测验：列表、取卷、交卷和回查，给 mooc.answer.AnswerRunner 用。

A paper here carries no attempt id: the page hands the answers in and the platform makes the record. The runner
follows one attempt by id, so each opened paper gets a stand-in id that turns into the platform's record once a new
one shows up. 考试 are listed but never opened: fetching one may start its clock, and that flow is unverified."""
import base64
import json
import math
import re
import threading
import time
import uuid
from urllib.parse import quote

import requests

from core.api_client import READ_PAUSES
from core.exam_errors import ExamError, ExamServiceError, PlatformRefusal, TaskUnavailableError
from core.log import Logger
from core.observability.events import record_upstream_failure

logger = Logger(__name__).get_log()

PAPER = "/spoc/exam/paper"
SUBMITTED = ("1", "2")  # handed in, and marked
DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}
# item typeId: 1 题库, 2 登分 (the teacher only enters a score), 3 附件 (core.task_capabilities), 4 数字教材
UNANSWERABLE = {"2": "登分作业由老师直接给分，不用作答。", "4": "数字教材作业请在平台完成。"}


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


def _record_id(record):
    return str(record.get("id") or record.get("taskId") or "")


def _passing(error):
    error.passing = True
    return error


def _rows(payload):
    """An unknown structure must not read as "no previous attempts"."""
    rows = payload.get("rows", payload.get("data")) if isinstance(payload, dict) else payload
    if rows is None and isinstance(payload, dict) and str(payload.get("total")) == "0":
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ExamError("平台列表结构未知，停止处理")
    return rows


def encode_body(body):
    """The page's btoa(encodeURIComponent(JSON.stringify(body)))."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return base64.b64encode(quote(text, safe="~()*!.'-").encode("ascii")).decode("ascii")


class ZjyExamAPI:
    def __init__(self, client, session=None):
        self.user_id = client.user_id
        self.base_url = client.default_base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + (client.access_token or "")})
        self._lock = threading.Lock()
        self._items = {}    # exam id -> its row of the list: records and hand-ins need the class it belongs to
        self._papers = {}   # exam id -> {question id: raw question} of the opened paper
        self._attempts = {}  # stand-in attempt id -> {"exam", "before": record ids from before, "real": record id}

    # ------------------------------------------------------------ requests

    def request(self, method, endpoint, *, read="", **kwargs):
        """read names a read ("试卷列表"), asked again when the platform trips over itself. Writes are sent once."""
        if endpoint == "/course/exam/record/getInfo":  # mooc.memory.learn asks for a handed-in paper's answers
            return self._answers(kwargs.get("params") or {})
        for pause in (READ_PAUSES if read else ()) + (None,):
            try:
                return self._request(method, endpoint, read, **kwargs)
            except ExamError as error:
                passing = getattr(error, "passing", False)
                if not passing or pause is None:
                    if read:
                        tried = "，连读 %d 次都没成功" % (len(READ_PAUSES) + 1) if passing else ""
                        raise type(error)("%s没读到：%s%s，请稍后重试" % (read, error, tried)) from None
                    raise
            time.sleep(pause)

    def _request(self, method, endpoint, read, **kwargs):
        url, started = self.base_url + endpoint, time.monotonic()

        def failed(**facts):
            record_upstream_failure(logger, platform="ZJY", method=method, url=url,
                                    elapsed_ms=int((time.monotonic() - started) * 1000), **facts)

        try:
            response = self.session.request(method, url, timeout=(10, 30), allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            failed(message=type(exc).__name__)
            if read:
                raise _passing(ExamServiceError("连不上职教云（超时或连接断开）")) from None
            raise ExamServiceError("平台请求超时或连接失败；写入结果可能未知，请在网页核对，程序不会自动重试") from None
        status = response.status_code
        if status != 200:
            failed(status=status)
            if status >= 500:
                raise _passing(ExamServiceError("平台服务不可用（HTTP %s）" % status))
            if status in (401, 403, 429):
                raise ExamServiceError("平台登录失效或请求受限（HTTP %s）" % status)
            raise ExamError("平台返回 HTTP %s" % status)
        try:
            payload = response.json()
        except ValueError:
            failed(status=status, message="响应不是 JSON")
            raise _passing(ExamError("平台返回非 JSON 数据")) from None
        # The paper itself comes without the usual code/data envelope.
        if endpoint == PAPER and isinstance(payload, dict) and "code" not in payload \
                and isinstance(payload.get("questions"), list):
            return payload
        code = payload.get("code") if isinstance(payload, dict) else "unknown"
        if str(code) == "200":
            return payload
        message = str(payload.get("msg") or "").strip()[:60] if isinstance(payload, dict) else ""
        failed(status=status, biz_code=code, message=message, payload=payload)
        if str(code) in ("401", "429"):
            raise ExamServiceError("平台登录失效或请求受限（code=%s）" % code)
        said = "code=%s%s" % (code, "：" + message if message else "")
        if read:
            error = ExamError("职教云返回 " + said)
            raise _passing(error) if str(code) == "500" else error
        refusal = "平台拒绝请求（%s）；请在网页检查开放时间、权限及作答条件" % said
        # Code 500 is the platform failing midway: it leaves a write's outcome open, so it is no definite refusal.
        if isinstance(payload, dict) and code not in (None, "") and str(code) != "500":
            raise PlatformRefusal(refusal, code=code, msg=message)
        raise ExamError(refusal)

    # ------------------------------------------------------------ lists

    def register(self, item):
        """Remember a listed paper: a runner built later knows it only by its id."""
        with self._lock:
            self._items[str(item.get("id"))] = item

    def _item(self, exam_id):
        item = self._items.get(str(exam_id))
        if item is None:
            raise ExamError("没有这份试卷的列表信息，请刷新后重试")
        return item

    def catalog(self, course, category):
        items = {}
        for page in range(1, 101):
            rows = _rows(self.request("GET", "/spoc/exam/answeredExamList", read="试卷列表", params={
                "courseInfoId": course["courseInfoId"], "courseId": course["courseId"], "classId": course["classId"],
                "categoryId": str(category), "flag": "-1", "name": "", "pageNum": page, "pageSize": 100}))
            fresh = [row for row in rows if str(row.get("id")) not in items]
            if rows and not fresh:
                raise ExamError("试卷列表分页重复，停止处理")
            for row in fresh:
                row = dict(row, classId=row.get("classId") or course["classId"])
                reason = self._unanswerable(row, category)
                if reason:
                    row["_unavailable"] = ("暂不支持", reason)
                items[str(row.get("id"))] = row
                self.register(row)
            if len(rows) < 100:
                return sorted(items.values(), key=_paper_number)
        raise ExamError("试卷列表超过分页上限")

    @staticmethod
    def _unanswerable(row, category):
        if str(category) == "2":
            return "职教云的考试请在平台完成。"
        if str(row.get("questionSettingMethod")) == "3":
            return "文档作业请在平台完成。"
        return UNANSWERABLE.get(str(row.get("typeId")))

    def _records(self, exam_id):
        if not self.user_id:
            raise ExamError("无法确认当前登录用户 ID")
        return _rows(self.request("GET", "/spoc/exam/record/list", read="作答记录", params={
            "examId": exam_id, "studentId": self.user_id, "classId": self._item(exam_id)["classId"]}))

    def records(self, exam_id):
        """The attempts as the runner knows them: 0 open, 2 handed in; an opened paper's stand-in id among them."""
        found = self._records(exam_id)
        records = [dict(row, status="2") if str(row.get("status")) in SUBMITTED else row for row in found]
        for task_id, attempt in list(self._attempts.items()):
            if attempt["exam"] == str(exam_id):
                self._settle(attempt, found)
                records.append({"id": task_id, "status": "2" if attempt["real"] else "0"})
        return records

    @staticmethod
    def _settle(attempt, found):
        """Tie an opened paper to the record its hand-in made: the one submitted record that was not there before."""
        fresh = [_record_id(row) for row in found if str(row.get("status")) in SUBMITTED
                 and _record_id(row) and _record_id(row) not in attempt["before"]]
        if not attempt["real"] and len(fresh) == 1:
            attempt["real"] = fresh[0]

    def completion_status(self, exam_id):
        """Read history only: fetching a paper may start an attempt."""
        if not exam_id:
            return "unknown"
        statuses = {str(row.get("status")) for row in self._records(exam_id)}
        if not statuses:
            return "not_started"
        if statuses & set(SUBMITTED):
            return "submitted"
        return "draft" if statuses == {"0"} else "unknown"

    # ------------------------------------------------------------ one paper

    def paper(self, exam_id):
        item = self._item(exam_id)
        if str(item.get("categoryId")) == "2" or item.get("_unavailable"):
            raise TaskUnavailableError((item.get("_unavailable") or ("", "职教云的考试请在平台完成。"))[1], "adaptation")
        before = self._records(exam_id)
        statuses = {str(row.get("status")) for row in before}
        if statuses & set(SUBMITTED):
            raise TaskUnavailableError("这份试卷已经交过了，不会重复作答。", "eligibility")
        if statuses:
            raise TaskUnavailableError("平台上有一份没交的作答，请先在平台交掉。", "eligibility")
        paper = self.request("GET", PAPER, params={"id": exam_id, "groupId": item.get("groupId") or ""})
        if not isinstance(paper.get("questions"), list) and isinstance(paper.get("data"), dict):
            paper = paper["data"]
        questions = paper.get("questions")
        if not isinstance(questions, list) or not questions:
            raise ExamError("平台没有返回题目")
        task_id = "zjy-new-%s" % uuid.uuid4().hex[:12]
        with self._lock:
            self._papers[str(exam_id)] = {str(part.get("id")): part for raw in questions
                                          for part in [raw] + list(raw.get("questionSubList") or [])}
            self._attempts[task_id] = {"exam": str(exam_id), "before": {_record_id(row) for row in before}, "real": ""}
        try:
            minutes = int(paper.get("duration") or item.get("duration") or 0)
        except (TypeError, ValueError):
            minutes = 0
        return dict(paper, questions=[self._question(raw) for raw in questions], tjzt="0",
                    surplusSecond=minutes * 60 if minutes > 0 else None,
                    taskExamRecord={"id": task_id, "status": "0", "userId": self.user_id})

    @staticmethod
    def _question(raw):
        """A 填空题 may wrap its blanks as {"options": [...]}; the shared parser reads the list."""
        data = raw.get("dataJson")
        if isinstance(data, str) and data.lstrip().startswith("{"):
            try:
                data = json.loads(data)
            except ValueError:
                return raw
        return dict(raw, dataJson=data["options"]) if isinstance(data, dict) and isinstance(data.get("options"), list) else raw

    def heartbeat(self, course, exam_id, task_id, seconds):
        return None  # there is no record to keep alive before the hand-in

    def submit(self, payload):
        exam_id = str(payload.get("examId"))
        item, questions = self._item(exam_id), self._papers.get(exam_id) or {}
        records = []
        for record in payload.get("taskExamProblemRecordList") or ():
            raw = questions.get(str(record.get("paperSubId") or record.get("paperId"))) or {}
            record = dict(record, knowledgePointsId=raw.get("knowledgePointsId"))
            if str(raw.get("typeId")) == "6":  # 问答题 always carries its attachment list
                record["fileInfo"] = "[]"
            records.append(record)
        body = {key: payload.get(key) for key in ("categoryId", "courseId", "courseInfoId", "examId", "examName", "examTime")}
        body.update(classId=item["classId"], groupId=item.get("groupId") or "", resitId=item.get("resitId") or "",
                    userId=self.user_id, status="", isLast=True, device=1, taskExamProblemRecordList=records)
        return self.request("POST", "/spoc/exam/record", data=encode_body(body),
                            headers={"Content-Type": "application/json;charset=UTF-8"})

    def verify_submitted(self, exam_id, task_id):
        for attempt in range(3):
            if any(str(row.get("id")) == str(task_id) and str(row.get("status")) == "2" for row in self.records(exam_id)):
                return True
            if attempt < 2:
                time.sleep(1)
        return False

    def _answers(self, params):
        """A handed-in paper with its published answers, in the shape mooc.memory reads."""
        task_id = str(params.get("taskId") or "")
        payload = self.request("GET", "/spoc/taskExamProblemRecord/examRecordPaperList", read="作答记录", params={
            "taskId": (self._attempts.get(task_id) or {}).get("real") or task_id, "examId": params.get("examId")})
        rows = payload.get("data") if isinstance(payload, dict) else None
        return {"code": 200, "data": {"questions": [
            dict(row, paperId=row.get("paperId") or row.get("id")) for row in rows or () if isinstance(row, dict)]}}
