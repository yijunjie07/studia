"""职教云作业、测验和考试：列表、取卷、交卷和回查，给 mooc.answer.AnswerRunner 用。

作业 and 测验 carry no attempt id: the page hands the answers in and the platform makes the record. The runner
follows one attempt by id, so each opened paper gets a stand-in id that turns into the platform's record once a new
one shows up. A 考试 is the other way round: opening it makes the record, starts its clock and ties it to this
"device" with a signature (signId) that every later call repeats; an open one can be opened again and goes on."""
import base64
import json
import math
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests

from core.api_client import READ_PAUSES
from core.concurrency import INTERACTIVE_WORKERS
from core.exam_errors import ExamError, ExamServiceError, PlatformRefusal, TaskUnavailableError
from core.log import Logger
from core.observability.events import record_upstream_failure

logger = Logger(__name__).get_log()

PAPER = "/spoc/exam/paper"
HAND_IN = "/spoc/exam/record"
NULL_NUMBER = 'code=500：For input string: "null"'
EXAM = "2"  # categoryId
RETURNED = "-1"  # handed back by the teacher to do again; elsewhere in these lists -1 would read 未开始
UNLIMITED = 10  # a `frequency` above this means no limit
SUBMITTED = ("1", "2")  # handed in, and marked
DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}
# item typeId: 1 题库, 2 登分 (the teacher only enters a score), 3 附件 (core.task_capabilities), 4 数字教材
UNANSWERABLE = {"2": "登分%s由老师直接给分，不用作答。", "4": "数字教材%s请在平台完成。"}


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


def _optional_id(value, fallback=""):
    """Missing ids need not be numeric; keep an actual group 0 distinct from an empty field."""
    return fallback if value in (None, "", "null") else value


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


def _whole(value):
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _plain(body):
    """A body the page does not encode still has its "+" written "%2B" (the signature may hold one)."""
    return {key: value.replace("+", "%2B") if isinstance(value, str) else value for key, value in body.items()}


class ZjyExamAPI:
    def __init__(self, client, session=None):
        self.user_id = client.user_id
        self.base_url = client.default_base_url.rstrip("/")
        self.session = session or requests.Session()
        # The study site's authenticated request interceptor (b775) sends both, including on /exam/record.
        self.session.headers.update({"Authorization": "Bearer " + (client.access_token or ""), "log-equipment": "3"})
        self._lock = threading.Lock()
        self._items = {}    # exam id -> its row of the list: records and hand-ins need the class it belongs to
        self._papers = {}   # exam id -> {question id: raw question} of the opened paper
        self._attempts = {}  # stand-in id -> group, history before opening, and the record made on hand-in
        self._exams = {}    # exam id -> the opened 考试: its record id, signature, group, seconds already used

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
        if endpoint == HAND_IN and said == NULL_NUMBER:
            raise ExamError("平台解析交卷参数失败（%s）；请在网页核对作答记录" % said)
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
                elif str(category) == EXAM:
                    row["_start"] = True  # opening it starts the exam: never picked for the person
                if str(row.get("isRecovery")) == "1":
                    row["_unavailable"] = ("已归档", "老师已归档，平台不再接受作答。")
                items[str(row.get("id"))] = row
                self.register(row)
            if len(rows) < 100:
                tried = [row for row in items.values() if row.get("status") is not None]
                with ThreadPoolExecutor(INTERACTIVE_WORKERS) as pool:
                    list(pool.map(self._again, tried))
                return sorted(items.values(), key=_paper_number)
        raise ExamError("试卷列表超过分页上限")

    def _info(self, item):
        info = self.request("GET", "/spoc/exam/info", read="试卷详情", params={
            "id": item["id"], "classId": item["classId"]}).get("data")
        if not isinstance(info, dict):
            raise ExamError("试卷详情没读到")
        return info

    def _left(self, item, info=None):
        """How many more times the platform lets this paper be done (None: no limit): its own test for 开始作答."""
        if _whole(item.get("frequency")) > UNLIMITED:
            return None
        if info is None:
            info = self._info(item)
        if info.get("answerCount") is None:
            raise ExamError("剩余作答次数没读到")
        return _whole(info["answerCount"])

    def _again(self, row):
        """A paper with an attempt on it: done with, or open for another one?"""
        returned = str(row["status"]) == RETURNED
        if returned:
            row.update(status=None, _returned=True)
        else:
            row["_handed_in"] = True
        if row.get("_unavailable") or str(row.get("typeId")) == "3" or str(row.get("examStatus")) == "3":  # attachment; over
            return
        if not returned and _whole(row.get("frequency")) <= 1:
            row["answerCount"] = -1
            return
        try:
            left = self._left(row)
        except ExamError as error:
            logger.info("职教云试卷「%s」%s", row.get("name"), error)
            row["_unavailable"] = ("状态未知", "剩余作答次数没读到，请刷新重试。")
            return
        row["answerCount"] = -1 if left == 0 else left
        if left != 0 and returned:
            row["_redo"] = True
        elif left:  # may be done again, but nothing asks for it: never picked for the person
            row["_left"] = left

    @staticmethod
    def _unanswerable(row, category):
        kind = "考试" if str(category) == EXAM else "作业"
        if str(row.get("questionSettingMethod")) == "3":
            return "文档%s请在平台完成。" % kind
        reason = UNANSWERABLE.get(str(row.get("typeId")))
        return reason and reason % kind

    def _records(self, exam_id):
        if not self.user_id:
            raise ExamError("无法确认当前登录用户 ID")
        payload = self.request("GET", "/spoc/exam/record/list", read="作答记录", params={
            "examId": exam_id, "studentId": self.user_id, "classId": self._item(exam_id)["classId"]})
        rows = _rows(payload)
        if not rows and isinstance(payload, dict) and str(payload.get("total", 0)) != "0":
            raise ExamError("平台作答记录与总数不符，停止处理")
        return rows

    def records(self, exam_id):
        """The attempts as the runner knows them: 0 open, 2 handed in; an opened paper's stand-in id among them."""
        found = self._records(exam_id)
        records = [dict(row, status="2") if str(row.get("status")) in SUBMITTED else row for row in found]
        for task_id, attempt in list(self._attempts.items()):
            if attempt["exam"] == str(exam_id):
                self._settle(attempt, found)
                if attempt["real"]:
                    records.append({"id": task_id, "status": "2"})
                elif not attempt.get("sent"):
                    # After a write with no confirmation the stand-in is not evidence of an open draft.
                    records.append({"id": task_id, "status": "0"})
        return records

    @staticmethod
    def _settle(attempt, found):
        """Tie an opened paper to the record its hand-in made: the one submitted record that was not there before."""
        fresh = [_record_id(row) for row in found if str(row.get("status")) in SUBMITTED
                 and _record_id(row) and _record_id(row) not in attempt["before"]]
        if not attempt["real"] and len(fresh) == 1:
            attempt["real"] = fresh[0]

    def can_reopen_unrecorded(self, exam_id, previous):
        """On a later run only, after an empty history, check the website's independent 已答次数 counter.
        An old local id cannot identify a real attempt; never infer a draft from a timeout or a missing row.
        """
        item = self._item(exam_id)
        if (previous.get("status") != "submission_unknown" or NULL_NUMBER not in str(previous.get("message"))
                or str(previous.get("exam_id")) != str(exam_id) or str(previous.get("category")) != "1"
                or not str(previous.get("task_id")).startswith("zjy-new-") or previous.get("submitted_task_ids")
                or str(item.get("categoryId")) != "1" or item.get("status") is not None or item.get("_returned")
                or item.get("_completion_status") not in (None, "not_started")):
            return False
        info = self._info(item)
        return (str(info.get("examStatus")) == "2" and str(info.get("allSubmitCount")) == "0"
                and not info.get("taskId") and self._left(item, info) != 0)

    def completion_status(self, exam_id):
        """Read history only: fetching a paper may start an attempt."""
        if not exam_id:
            return "unknown"
        statuses = {str(row.get("status")) for row in self._records(exam_id)}
        if not statuses:
            return "not_started"
        if statuses & set(SUBMITTED):
            return "submitted"
        if "0" in statuses:
            return "draft"
        return "not_started" if RETURNED in statuses else "unknown"

    # ------------------------------------------------------------ one paper

    def paper(self, exam_id):
        item = self._item(exam_id)
        if item.get("_unavailable"):
            raise TaskUnavailableError(item["_unavailable"][1], "adaptation")
        before = self._records(exam_id)
        statuses = {str(row.get("status")) for row in before}
        # /spocseejob takes the group for opening a random assignment from its details, not classGroupId.
        random_job = str(item.get("categoryId")) == "1" and str(item.get("questionSettingMethod")) == "2"
        info = self._info(item) if random_job else None
        if info and info.get("examStatus") is not None and str(info["examStatus"]) != "2":
            raise TaskUnavailableError("这份作业不在作答时间内，请在平台核对。", "eligibility")
        if info and item.get("status") is None and not item.get("_returned") and (
                statuses & set(SUBMITTED) or _whole(info.get("allSubmitCount")) > 0):
            raise TaskUnavailableError("平台已有作答记录，请刷新后核对。", "eligibility")
        if (statuses - {"0"} or (info and info.get("answerCount") is not None)) and self._left(item, info) == 0:
            raise TaskUnavailableError("这份试卷的作答次数已用完。", "eligibility")
        if str(item.get("categoryId")) == EXAM:
            return self._open_exam(item)
        if "0" in statuses or (info and info.get("taskId")):
            raise TaskUnavailableError("平台上有一份没交的作答，请先在平台核对。", "eligibility")
        group = _optional_id((info or {}).get("groupId"), _optional_id(item.get("groupId")))
        paper = self.request("GET", PAPER, params={
            "id": exam_id, "classId": item["classId"], "groupId": group, "device": "1"})
        if not isinstance(paper.get("questions"), list) and isinstance(paper.get("data"), dict):
            paper = paper["data"]
        questions = paper.get("questions")
        if not isinstance(questions, list) or not questions:
            raise ExamError("平台没有返回题目")
        task_id = "zjy-new-%s" % uuid.uuid4().hex[:12]
        self._keep(exam_id, questions)
        # /spocjobTest replaces the opening group with the one on this draw. Zero is a valid group.
        with self._lock:
            self._attempts[task_id] = {"exam": str(exam_id), "before": {_record_id(row) for row in before}, "real": "",
                                       "group": _optional_id(paper.get("groupId"), group)}
        minutes = _whole(paper.get("duration") or item.get("duration"))
        return dict(paper, questions=[self._question(raw) for raw in questions], tjzt="0",
                    surplusSecond=minutes * 60 if minutes > 0 else None,
                    taskExamRecord={"id": task_id, "status": "0", "userId": self.user_id})

    def _keep(self, exam_id, questions):
        """Every question by id, with its place in the paper: the hand-in repeats both."""
        with self._lock:
            self._papers[str(exam_id)] = {str(part.get("id")): dict(part, _place=place)
                                          for place, raw in enumerate(questions, 1)
                                          for part in [raw] + list(raw.get("questionSubList") or [])}

    def _open_exam(self, item):
        """The page's loadExamPaper (chunk-4dd0f475): makes the record, or goes on with the one left open."""
        exam_id = str(item["id"])
        paper = self.request("POST", "/spoc/exam/loadExamPaper", json={
            "device": "1", "id": exam_id, "resitId": item.get("resitId"), "classId": item["classId"]}).get("data")
        questions = paper.get("questions") if isinstance(paper, dict) else None
        if not isinstance(questions, list) or not questions:
            raise ExamError("平台没有返回题目")
        record = paper.get("taskExamRecord") or {}
        if str(record.get("status")) in SUBMITTED:
            raise TaskUnavailableError("这份试卷已经交过了，不会重复作答。", "eligibility")
        group = paper.get("groupId") or record.get("groupId") or ""
        task_id = _record_id(record)
        if not task_id:  # an exam without a clock is opened first and recorded by a call of its own
            order = [{"id": raw.get("id"), "serialNum": place, "children": [
                {"id": child.get("id"), "serialNum": at} for at, child in enumerate(raw.get("questionSubList") or [])]}
                     for place, raw in enumerate(questions)]
            shuffled = "1" in (str(paper.get("optionDisorder")), str(paper.get("titleDisorder")))
            made = self.request("POST", "/spoc/exam/record/saveInfo", json={
                "classId": item["classId"], "categoryId": 2, "courseId": item.get("courseId"),
                "courseInfoId": item.get("courseInfoId"), "examId": exam_id, "examName": paper.get("name"), "examTime": 0,
                "groupId": group, "questionOrder": json.dumps(order if shuffled else []), "resitId": item.get("resitId")})
            task_id = _record_id(made.get("data") or {})
            if not task_id:
                raise ExamError("平台没有给出作答记录")
        left, minutes = _whole(paper.get("surplusSecond")), _whole(paper.get("duration"))
        self._keep(exam_id, questions)
        with self._lock:
            self._exams[exam_id] = {"id": task_id, "sid": paper.get("signId"), "group": group,
                                    "used": max(0, minutes * 60 - left) if left and minutes else 0,
                                    "shuffled": str(paper.get("optionDisorder")) == "1"}
        return dict(paper, questions=[self._question(raw) for raw in questions], tjzt="0", surplusSecond=left or None,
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
        """The exam page reports 10 seconds every 10 seconds. 作业 have no record to keep alive before the hand-in."""
        exam = self._exams.get(str(exam_id))
        if exam is None:
            return
        try:
            self.request("POST", "/spoc/exam/record/updateExamTime", json=_plain({
                "classId": self._item(exam_id)["classId"], "courseId": course.get("courseId"),
                "courseInfoId": course.get("courseInfoId") or course.get("id"), "examId": str(exam_id), "examTime": 10,
                "groupId": exam["group"], "taskId": exam["id"], "sid": exam["sid"]}))
        except ExamError as error:
            # Only these end the exam on the page; it shrugs off a report that did not get through.
            if any(word in str(error) for word in ("已交卷", "另一台设备", "接口传参异常")):
                raise
            logger.info("职教云考试计时没报上：%s", error)

    def _submit_exam(self, payload, item, exam):
        """The exam page's hand-in: its own record id and signature, questions counted from 1."""
        questions, records = self._papers.get(str(item["id"])) or {}, []
        for record in payload.get("taskExamProblemRecordList") or ():
            raw = questions.get(str(record.get("paperSubId") or record.get("paperId")))
            if raw is None:
                raise ExamError("答案对不上试卷里的题目，停止交卷")
            kind = str(raw.get("typeId"))
            row = {"answer": record.get("answer"), "paperId": record.get("paperId"),
                   "knowledgePointsId": raw.get("knowledgePointsId"), "questionNo": raw["_place"], "typeId": kind}
            if record.get("paperSubId"):
                row["paperSubId"] = record["paperSubId"]
            if kind in ("1", "2"):
                row["optionSort"] = record.get("optionSort") if exam["shuffled"] else None
            elif kind == "6":
                row["fileInfo"] = "[]"
            records.append(row)
        body = {key: payload.get(key) for key in ("courseId", "courseInfoId")}
        body.update(classId=item["classId"], categoryId=2, examId=str(item["id"]), groupId=exam["group"], isLast=True,
                    examTime=exam["used"] + _whole(payload.get("examTime")), status="", updateBy="", updateTime="",
                    userId="", id=exam["id"], device="1", resitId=item.get("resitId"), isAuto=0, sid=exam["sid"],
                    taskExamProblemRecordList=records)
        return self._send(body)

    def _send(self, body):
        return self.request("POST", HAND_IN, data=encode_body(body),
                            headers={"Content-Type": "application/json;charset=UTF-8"})

    def submit(self, payload):
        exam_id = str(payload.get("examId"))
        item, questions = self._item(exam_id), self._papers.get(exam_id) or {}
        if exam_id in self._exams:
            return self._submit_exam(payload, item, self._exams[exam_id])
        attempt = self._attempts.get(str(payload.get("id")))
        if not attempt or attempt["exam"] != exam_id or attempt["real"] or attempt.get("sent"):
            raise ExamError("无法确认本轮作答，停止交卷")
        records = []
        for record in payload.get("taskExamProblemRecordList") or ():
            raw = questions.get(str(record.get("paperSubId") or record.get("paperId")))
            if raw is None:
                raise ExamError("答案对不上试卷里的题目，停止交卷")
            record = dict(record)
            if _optional_id(raw.get("knowledgePointsId")) != "":
                record["knowledgePointsId"] = raw["knowledgePointsId"]
            if str(raw.get("typeId")) == "6":  # 问答题 always carries its attachment list
                record["fileInfo"] = "[]"
            if record.get("optionSort"):
                # The web page stringifies SortOrder (including zero) before serializing optionSort.
                options = json.loads(record["optionSort"])
                for option in options:
                    option["SortOrder"] = str(option["SortOrder"])
                record["optionSort"] = json.dumps(options, ensure_ascii=False, separators=(",", ":"))
            records.append(record)
        body = {key: payload.get(key) for key in ("categoryId", "courseId", "courseInfoId", "examId", "examName", "examTime")}
        body.update(classId=item["classId"], groupId=attempt["group"], resitId=_optional_id(item.get("resitId")),
                    userId="", updateBy="", updateTime="", status="", isLast=True, device="1", taskExamProblemRecordList=records)
        attempt["sent"] = True
        try:
            return self._send(body)
        except PlatformRefusal:
            # Explicit refusals (e.g. minimum working time) still follow the runner's draft check.
            attempt["sent"] = False
            raise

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
