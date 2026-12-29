"""Bounded summaries of resource-library exam responses, without answers or personal IDs."""
import re
from collections import Counter

from core.task_metrics import nonnegative_number, score_text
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
    if isinstance(value, dict):
        return any(_answered(item) for item in value.values())
    if isinstance(value, list):
        return any(_answered(item) for item in value)
    return value is not None and bool(str(value).strip())


def sent_answers(records):
    if not isinstance(records, list):
        return "未提供题目列表"
    filled = sum(isinstance(r, dict) and _answered(r.get("answer")) for r in records)
    return f"发送 {len(records)} 题，有值 {filled}"


def question_leaves(questions):
    if not isinstance(questions, list):
        return
    for q in questions:
        if not isinstance(q, dict):
            continue
        subs = q.get("questionSubList")
        if isinstance(subs, list) and subs:
            yield from question_leaves(subs)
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


def _stat_number(value):
    if re.fullmatch(r"\d{1,9}(?:\.\d{1,12})?", str(value).strip()):
        return nonnegative_number(value)
    return None


def _detail_integrity(questions):
    """Only distinct leaves can establish a verdict. Older responses omit identifiers."""
    if not isinstance(questions, list):
        return False
    pending = list(questions)
    seen = set()
    while pending:
        item = pending.pop()
        if not isinstance(item, dict):
            return False
        subs = item.get("questionSubList")
        if subs is not None and not isinstance(subs, list):
            return False
        if subs:
            if any(_answered(item.get(key)) for key in
                   ("isRight", "fraction", "stuAnswer", "recordAnswer", "studentAnswer")):
                return False
            pending.extend(subs)
            continue
        number = item.get("questionNo")
        identifier = item.get("id")
        # A shared paperId may describe the whole paper. Only fall back to it
        # on legacy rows without a question number or a separate leaf ID.
        if identifier in (None, "") and number in (None, ""):
            identifier = item.get("paperId")
        for key, value in (("questionNo", number), ("id", identifier)):
            if value is None or value == "":
                continue
            if type(value) not in (str, int, float):
                return False
            text = str(value).strip()
            if not text:
                return False
            if re.fullmatch(r"[0-9]+(?:\.0+)?", text):
                text = text.partition(".")[0].lstrip("0") or "0"
            if (key, text) in seen:
                return False
            seen.add((key, text))
    return True


def detail_stats(questions):
    """Reusable redacted aggregate over detail leaves; never infers a paper score."""
    filled = empty = missing = right = wrong = right_positive = 0
    score_sum = fraction_sum = 0
    score_count = fraction_count = 0
    student_shapes, standard_shapes = Counter(), Counter()
    for q in question_leaves(questions):
        values = [q[key] for key in ("stuAnswer", "recordAnswer", "studentAnswer") if key in q]
        student = next((value for value in values if _answered(value)), None)
        if student is not None:
            filled += 1
        elif values:
            empty += 1
        else:
            missing += 1
        flag = str(q.get("isRight")).strip().lower()
        is_right = flag in ("1", "true")
        right += is_right
        wrong += flag in ("0", "false")
        score = _stat_number(q.get("score"))
        fraction = _stat_number(q.get("fraction"))
        if score is not None:
            score_count += 1
            score_sum += score
            right_positive += is_right and score > 0
        if fraction is not None:
            fraction_count += 1
            fraction_sum += fraction
        tname = str(q.get("typeName") or q.get("questionTypeName") or "").strip()
        if _TYPE_NAME_TO_ID.get(tname) in (1, 2, 3):
            if student is not None:
                student_shapes[_answer_shape(student)] += 1
            if _answered(q.get("answer")):
                standard_shapes[_answer_shape(q["answer"])] += 1
    return {
        "reliable": _detail_integrity(questions),
        "total": filled + empty + missing,
        "filled": filled, "empty": empty, "missing": missing,
        "right": right, "wrong": wrong, "right_positive": right_positive,
        "score_count": score_count, "fraction_count": fraction_count,
        "score_sum": score_text({"score": score_sum}) if score_count else None,
        "fraction_sum": score_text({"score": fraction_sum}) if fraction_count else None,
        "shapes": {"student": dict(student_shapes), "standard": dict(standard_shapes)},
    }


def detail_summary(questions, *, stats=None):
    """Redacted summary of a paper detail readback, counted before normalization."""
    if not isinstance(questions, list):
        return "未返回题目列表"
    if stats is None:
        stats = detail_stats(questions)
    shapes = stats["shapes"]
    total = stats["total"]
    summary = (f"共 {total} 题 · 本人作答有值 {stats['filled']}，空 {stats['empty']}，缺字段 {stats['missing']} · "
               f"isRight 对 {stats['right']}，错 {stats['wrong']}，未知 {total - stats['right'] - stats['wrong']} · "
               f"客观题编码 本人 {_shapes(shapes['student'])}，标准 {_shapes(shapes['standard'])}")
    if not stats.get("reliable", True):
        summary += " · 题目标识重复或判分结构异常"
    scores = []
    if stats["score_count"]:
        scores.append(f"分值 {stats['score_sum']}/{stats['score_count']}题")
    if stats["fraction_count"]:
        scores.append(f"实得 {stats['fraction_sum']}/{stats['fraction_count']}题")
    return summary + (" · " + "，".join(scores) if scores else "")


def zero_grade_warning(stats, expected):
    """Only a complete readback with every answer marked wrong explains a zero."""
    if not stats or not stats["total"]:
        return "平台返回 0 分，未读到本次逐题判分"
    total = stats["total"]
    if not stats.get("reliable", True):
        return f"平台返回 0 分，送交 {expected} 题，回读 {total} 题，题目标识重复或判分结构异常，请核对"
    if (stats["wrong"] == stats["filled"] == total == expected
            and stats["fraction_sum"] in (None, "0")):
        return ""
    parts = [f"平台返回 0 分，送交 {expected} 题，回读 {total} 题，作答有值 {stats['filled']} 题，判对 {stats['right']} 题"]
    if stats["score_count"]:
        parts.append(f"{stats['score_count']} 题分值合计 {stats['score_sum']}，其中有分值且判对 {stats['right_positive']} 题")
    if stats["fraction_count"]:
        parts.append(f"{stats['fraction_count']} 题实得 {stats['fraction_sum']} 分")
    return "，".join(parts)


def zero_grade_note(stats):
    """Explain a historical zero only as far as the platform's details allow."""
    if not stats or not stats["total"] or not stats.get("reliable", True):
        return ""
    if stats["score_count"] == stats["total"] and stats["score_sum"] == "0":
        return "已提交，平台返回的题目分值均为 0"
    if stats["right"]:
        return "已提交，判对 %d 题，平台总分 0 分" % stats["right"]
    if stats["wrong"] == stats["filled"] == stats["total"] and stats["fraction_sum"] in (None, "0"):
        return "已提交，平台判定 %d 题全错" % stats["total"]
    return ""
