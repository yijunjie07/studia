"""Bounded summaries of resource-library exam responses, without answers or personal IDs."""
import re
from collections import Counter

from core.task_metrics import score_text
from zyk.questions import _TYPE_NAME_TO_ID


def _numeric(row, key):
    if key not in row:
        return "缺失"
    value = row[key]
    if value in (None, ""):
        return "空"
    text = str(value).strip()
    if not re.fullmatch(r"-?\d{1,9}(?:\.\d{1,12})?", text):
        return "无效"
    return score_text(row) if key == "score" else text


def grade_fields(row):
    """Status belongs to its own endpoint. A paper-list status is not a record status."""
    fields = ["status", "score"]
    fields.extend(key for key in ("totalScore", "answerCount") if key in row)
    return " ".join(f"{key}={_numeric(row, key)}" for key in fields)


def _answered(value):
    return value is not None and value != [] and value != {} and bool(str(value).strip())


def sent_answers(records):
    if not isinstance(records, list):
        return "未提供题目列表"
    filled = sum(isinstance(r, dict) and _answered(r.get("answer")) for r in records)
    return f"发送 {len(records)} 题，有值 {filled}"


def _detail_leaves(questions):
    if not isinstance(questions, list):
        return
    for q in questions:
        if not isinstance(q, dict):
            continue
        subs = q.get("questionSubList")
        if isinstance(subs, list) and subs:
            yield from _detail_leaves(subs)
        else:
            yield q


def _answer_shape(value):
    text = str(value).strip()
    if re.fullmatch(r"\d+(?:\s*[,，]\s*\d+)*", text):
        return "数字"
    if re.fullmatch(r"[A-Za-z]+(?:\s*[,，]\s*[A-Za-z]+)*", text):
        return "字母"
    return "其他"


def _shapes(counts):
    return "、".join(f"{name}{count}" for name, count in counts.items()) or "无"


def detail_summary(questions):
    """Redacted summary of a paper detail readback, counted before normalization."""
    if not isinstance(questions, list):
        return "未返回题目列表"
    filled = empty = missing = 0
    right = wrong = 0
    student_shapes, standard_shapes = Counter(), Counter()
    for q in _detail_leaves(questions):
        values = [q[key] for key in ("stuAnswer", "recordAnswer", "studentAnswer") if key in q]
        student = next((value for value in values if _answered(value)), None)
        if student is not None:
            filled += 1
        elif values:
            empty += 1
        else:
            missing += 1
        flag = str(q.get("isRight")).strip().lower()
        right += flag in ("1", "true")
        wrong += flag in ("0", "false")
        tname = str(q.get("typeName") or q.get("questionTypeName") or "").strip()
        if _TYPE_NAME_TO_ID.get(tname) in (1, 2, 3):
            if student is not None:
                student_shapes[_answer_shape(student)] += 1
            if _answered(q.get("answer")):
                standard_shapes[_answer_shape(q["answer"])] += 1
    total = filled + empty + missing
    return (f"共 {total} 题 · 本人作答有值 {filled}，空 {empty}，缺字段 {missing} · "
            f"isRight 对 {right}，错 {wrong}，未知 {total - right - wrong} · "
            f"客观题编码 本人 {_shapes(student_shapes)}，标准 {_shapes(standard_shapes)}")
