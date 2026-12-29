"""Read-only decoding for Chaoxing mobilelearn in-class quizzes."""
import re
import time

ACTIVE_LIST_URL = "https://mobilelearn.chaoxing.com/v2/apis/active/student/activelist"
ACTIVE_DETAIL_URL = "https://mobilelearn.chaoxing.com/v2/apis/quiz/quizDetail2"
ACTIVE_REFERER = "https://mobilelearn.chaoxing.com/page/active/stuActiveList"
_STATUS = {"0": "未开始", "1": "进行中", "2": "已结束"}


def _number(value):
    text = str(value).strip()
    return text if re.fullmatch(r"[0-9]{1,20}", text) else None


def _identifier(value):
    number = _number(value)
    if not number or not int(number):
        raise ValueError("invalid quiz identifier")
    return number


def quiz_list_params(course, cookie_fid):
    clazz_id = _identifier(course.get("clazzId"))
    if course.get("classId") and _number(course["classId"]) != clazz_id:
        raise ValueError("conflicting class identifiers")
    return {"courseId": _identifier(course.get("courseId")), "classId": clazz_id,
            "fid": _number(course.get("fid")) or _number(cookie_fid) or "0",
            "showNotStartedActive": 0, "_": int(time.time() * 1000)}


def decode_quiz_list(data):
    if not isinstance(data.get("activeList"), list):
        raise ValueError("quiz list data")
    rows = {}
    for item in data["activeList"]:
        if not isinstance(item, dict):
            raise ValueError("quiz list item")
        active_type = item.get("activeType") if item.get("activeType") is not None else item.get("type")
        if _number(active_type) != "42":
            continue
        active_id = _identifier(item.get("id"))
        if active_id in rows:
            continue
        name = item["nameOne"].strip() if isinstance(item.get("nameOne"), str) else ""
        deadline = item["nameFour"].strip() if isinstance(item.get("nameFour"), str) else ""
        rows[active_id] = {"id": active_id, "name": (name or "随堂测验")[:160], "deadline": deadline[:80],
                           "status": _STATUS.get(_number(item.get("status")), "状态未知")}
    return list(rows.values())


def decode_quiz_detail(data, active_id):
    active = data.get("pptActive")
    if not isinstance(active, dict):
        raise ValueError("quiz detail data")
    if _number(active.get("id", active_id)) != active_id or _number(active.get("activeType", 42)) != "42":
        raise ValueError("quiz detail mismatch")
    active_status = _number(active.get("status"))
    if active_status is None:
        raise ValueError("quiz detail active status")
    if active_status != "1":
        return _STATUS.get(active_status, "状态未知")
    permission = data.get("hasAnswerPermission", 1)
    if permission in (0, "0"):
        return "不在参与范围内"
    if permission not in (1, "1"):
        raise ValueError("quiz detail permission")
    attend = data.get("pptUserAttend")
    if attend is not None:
        if not isinstance(attend, dict) or _number(attend.get("status")) is None:
            raise ValueError("quiz detail attend")
        if _number(attend["status"]) == "3":
            return "已提交"
    questions = data.get("questionlist")
    if not isinstance(questions, list) or not all(isinstance(q, dict) for q in questions):
        raise ValueError("quiz detail questions")
    return "已保存" if any(_question_saved(q) for q in questions) else "进行中"


def _question_saved(question):
    person = question.get("personAnswer")
    if not isinstance(person, dict):
        return False
    kind = _number(question.get("type"))
    if kind in ("0", "1", "3", "16"):
        return bool(str(person.get("myoption") or "").strip())
    if kind in ("2", "9", "10"):
        blanks = person.get("blankAnswer")
        return isinstance(blanks, list) and any(
            isinstance(b, dict) and str(b.get("content") or "").strip() for b in blanks)
    if kind in ("4", "5", "6", "7", "18"):
        recs = person.get("recs")
        return bool(str(person.get("content") or "").strip()) or (isinstance(recs, list) and bool(recs))
    return False
