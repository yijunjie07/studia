"""Chaoxing chapter-work adapter for mooc.answer.AnswerRunner.

No code here shares the homework/exam endpoints.  A final submit is attempted
once; a read timeout is deliberately indistinguishable from a late submission.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

import requests

from core.exam_errors import ExamError, ExamServiceError, PlatformRefusal, TaskUnavailableError
from core.issue_check import make_finding
from core.text import clean_html_text
from cx.questions import FONT_ERROR, answer_record, decode_work_page, runner_questions
from mooc.answer import AnswerRunner

logger = logging.getLogger(__name__)
ROOT = "https://mooc1.chaoxing.com"
ANSWER_URL = ROOT + "/mooc-ans/work/addStudentWorkNew"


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
    def __init__(self, client):
        self.client = client
        self.session = client.session
        self._papers = {}
        self._last_records = {}

    @property
    def user_id(self):
        return str(getattr(self.client, "user_id", "") or "")

    def catalog(self, course, category=None):
        """Only chapter task-point work cards; homework and exam entrances stay out of M2."""
        items = []
        for group in self.client.chapters(course):
            for chapter in group.get("chapters", ()):
                if not chapter.get("available", True):
                    continue
                defaults, cards = self.client.cards_for(course, chapter)
                for card in cards:
                    item = work_item(course, card, defaults=defaults)
                    if item is not None:
                        items.append(item)
        return items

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
        if response.status_code in (401, 403):
            raise ExamServiceError("学习通登录已失效，请重新登录")
        if response.status_code >= 400:
            raise ExamServiceError("学习通接口不可用（HTTP %d）" % response.status_code)
        return response

    def _records(self, item):
        params = {"courseId": item.get("courseId", ""), "classId": _value(item, "clazzId", "classId"),
                  "workId": item.get("workId", ""), "workAnswerId": item.get("workAnswerId", ""),
                  "cpi": item.get("cpi", ""), "api": "1", "mooc2": "1", "ut": "s"}
        response = self._request("GET", ROOT + "/mooc-ans/work/record-list", params=params)
        text = response.text
        times = [int(n) for n in re.findall(r"第\s*(\d+)\s*次", text)]
        rows = [{"id": str(n), "taskExamRecordId": str(n), "status": 1,
                 "totalScore": 0.0, "name": "第%d次作答" % n} for n in sorted(set(times), reverse=True)]
        self._last_records[str(item["id"])] = rows
        return rows

    def records(self, exam_id):
        item = self._item(exam_id)
        submitted = self._records(item)
        if submitted:
            return submitted
        paper = self._papers.get(str(exam_id), {})
        if paper.get("draft"):
            return [{"id": paper["task_id"], "taskExamRecordId": paper["task_id"],
                     "status": 0, "totalScore": 0.0, "name": "已保存草稿"}]
        return []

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
        fields, raw = decode_work_page(response.text)
        if not raw:
            raise TaskUnavailableError("没有读到可作答的章节测验题目", failure_class="adaptation")
        # Keep the form's own IDs/answerwqbid when supplied; only fill the two documented fallbacks.
        fields.setdefault("workId", item.get("workId", ""))
        fields.setdefault("workAnswerId", fields.get("workAnswerId", ""))
        fields.setdefault("answerwqbid", "".join(str(q["id"]) + "," for q in raw))
        submitted = self._last_records.get(exam_id, [])
        task_id = fields.get("workAnswerId") or "cx-work-" + exam_id
        self._papers[exam_id].update(item=dict(item, **fields), fields=fields, raw=raw,
                                     task_id=task_id, draft=not submitted,
                                     known_attempts=max((int(r["id"]) for r in submitted), default=0))
        return {"taskExamRecord": {"id": task_id, "status": 1 if submitted else 0,
                                    "totalScore": 0.0},
                "questions": runner_questions(raw)}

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
                    answer = ",".join(str(options[int(p)]["value"]) for p in positions)
                except (ValueError, IndexError):
                    raise ExamError("答案选项超出题目范围")
            else:
                answer = "TRUE" if str(record.get("answer")) == "1" else "FALSE"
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
        """Require a new record-list attempt and a readable record-detail page."""
        before = self._papers[str(exam_id)].get("known_attempts", 0)
        rows = self._records(self._item(exam_id))
        latest = max((int(r["id"]) for r in rows), default=0)
        if not rows or latest <= before:
            return False
        current = self._item(exam_id)
        params = {"courseId": current.get("courseId", ""), "classId": _value(current, "clazzId", "classId"),
                  "workId": current.get("workId", ""), "workAnswerId": current.get("workAnswerId", ""),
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
        rows = self._records(item)
        if rows:
            return "submitted"
        if self._papers.get(str(item["id"]), {}).get("draft"):
            return "draft"
        return "not_started"


class CxAnswerRunner(AnswerRunner):
    """Reuse the proven runner while keeping cx.work captures and preview saves."""

    def __init__(self, client, ai, output_dir=None, **kwargs):
        super().__init__(client if isinstance(client, CxExamAPI) else CxExamAPI(client), ai,
                         output_dir=output_dir, **kwargs)

    def run_paper(self, course, item, category=None):
        course = dict(course)
        course.setdefault("id", "%s:%s" % (course.get("courseId", ""), _value(course, "clazzId", "classId")))
        self.api._papers.setdefault(str(item["id"]), {"item": dict(item), "draft": False})
        report = super().run_paper(course, item, category)
        paper = self.api._papers.get(str(item["id"]), {})
        raw = paper.get("raw") or []
        if self.capture:
            self.capture.update(parser="cx.work", questions=raw)
        encrypted = [q for q in raw if q.get("error") == FONT_ERROR]
        if encrypted:
            findings = report.get("findings") or []
            for index, finding in enumerate(findings):
                raw_question = encrypted[min(index, len(encrypted) - 1)]
                finding.update(code="paper_error", detail=FONT_ERROR, reason_key="font_decrypt_failed")
                fixture = (finding.get("evidence") or {}).get("fixture")
                if fixture:
                    fixture.update(parser="cx.work", questions=[raw_question])
            report.update(status="needs_review", message=FONT_ERROR, failure_class="adaptation",
                          findings=findings, answers=None)
            return report
        for finding in report.get("findings") or []:
            fixture = (finding.get("evidence") or {}).get("fixture")
            if fixture:
                fixture["parser"] = "cx.work"
                qid = str(finding.get("question_id") or "")
                match = next((q for q in raw if str(q["id"]) == qid), None)
                if match is not None:
                    fixture["questions"] = [match]
                if finding.get("reason_key", "").startswith("ValueError") and match is not None:
                    finding["reason_key"] = "qtype:%s" % match.get("typeId")
                    finding["detail"] = "暂不支持题型 %s" % match.get("typeId")
        if report.get("status") == "preview":
            try:
                self.api.submit({"examId": item["id"],
                                 "taskExamProblemRecordList": [r["record"] for r in report["answers"]
                                                               if r.get("record", {}).get("answer") != ""]},
                                save_only=True)
            except ExamError as exc:
                report.update(status="error", message=str(exc), failure_class="eligibility")
            else:
                report.update(status="saved", message="答案已保存到学习通草稿，未自动交卷")
        return report
