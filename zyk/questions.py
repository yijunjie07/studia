"""Convert ZYK paper questions and answers to MOOC-compatible values."""
import json
import re
import unicodedata

from core.text import clean_html_text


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

_TRUE_WORDS = {"正确", "对", "是", "√", "T", "True", "true"}
_FALSE_WORDS = {"错误", "错", "否", "不正确", "不对", "不是", "×", "F", "False", "false"}


def _data_array(q):
    raw_arr = q.get("dataJson") or q.get("dataArr")
    if isinstance(raw_arr, str):
        try:
            raw_arr = json.loads(raw_arr)
        except ValueError:
            return None
    return raw_arr if isinstance(raw_arr, list) else None


def _question_id(q):
    qid = q.get("id") or q.get("paperId")
    return None if qid in (None, "") else str(qid)


def _choice_mapping(q):
    """Convert letter option codes to MOOC numbers and return their reverse map."""
    raw_arr = _data_array(q)
    if raw_arr is None:
        return None
    mapping = {}
    for index, item in enumerate(raw_arr):
        if not isinstance(item, dict):
            continue
        sort_order = item.get("SortOrder")
        code = str(sort_order).strip() if sort_order is not None else ""
        if not re.fullmatch(r"[A-Za-z]", code):
            continue
        item["SortOrder"] = index
        mapping[str(index)] = code
    if mapping:
        for item in raw_arr:
            if isinstance(item, dict) and item.get("SortOrder") is not None:
                code = str(item["SortOrder"]).strip()
                mapping.setdefault(code, code)
    if mapping:
        if q.get("dataJson"):
            q["dataJson"] = raw_arr
        else:
            q["dataArr"] = raw_arr
    return mapping or None


def _judgement_mapping_from_question(q):
    """Extract {'1': true_code, '0': false_code} for a ZYK judgement question."""
    true_codes, false_codes = [], []
    for item in _data_array(q) or ():
        if not isinstance(item, dict):
            continue
        sort_order = item.get("SortOrder")
        if sort_order in (None, ""):
            continue
        code = str(sort_order).strip()
        content = "".join(
            char for char in clean_html_text(str(item.get("Content") or ""))
            if not char.isspace()
            and (char in "√✓×✗" or unicodedata.category(char)[0] not in ("P", "S"))
        )
        if content in _TRUE_WORDS:
            true_codes.append(code)
        elif content in _FALSE_WORDS:
            false_codes.append(code)
        elif any(word in content for word in ("错", "否", "不", "×", "✗")):
            false_codes.append(code)
        elif any(word in content for word in ("正确", "对", "是", "√", "✓")):
            true_codes.append(code)
    if len(true_codes) == 1 and len(false_codes) == 1:
        return {"1": true_codes[0], "0": false_codes[0]}
    # ZYK judgement questions use typeId=4 and grade against "A" (正确) / "B" (错误).
    if str(q.get("typeId")) == "4":
        return {"1": "A", "0": "B"}
    return None


def _mapped_answer(answer, mapping):
    parts = str(answer).split(",")
    stripped = [part.strip() for part in parts]
    if not stripped or any(part not in mapping for part in stripped):
        return answer
    return ",".join(mapping[part] for part in stripped)


def _normalize_question_types(questions, judgement_maps=None):
    for q in questions or ():
        if not isinstance(q, dict):
            continue
        tname = str(q.get("typeName") or q.get("questionTypeName") or "").strip()
        if tname not in _TYPE_NAME_TO_ID:
            # MOOC rejects this numeric ID explicitly; typeName retains the ZYK type for reports.
            q["typeId"] = -1
        else:
            kind = _TYPE_NAME_TO_ID[tname]
            mapping = None
            if kind in (1, 2):
                mapping = _choice_mapping(q)
            elif kind == 3:
                mapping = _judgement_mapping_from_question(q)
            qid = _question_id(q)
            if mapping and qid is not None and judgement_maps is not None:
                judgement_maps[qid] = mapping
            q["typeId"] = kind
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
            kind = _TYPE_NAME_TO_ID[tname]
            mapping = None
            if kind in (1, 2):
                mapping = _choice_mapping(q)
            elif kind == 3:
                mapping = _judgement_mapping_from_question(q)
            if mapping and q.get("answer") not in (None, ""):
                reverse_mapping = {platform: mooc for mooc, platform in mapping.items()}
                q["answer"] = _mapped_answer(q["answer"], reverse_mapping)
            q["typeId"] = kind
        else:
            q["typeId"] = -1
        if isinstance(q.get("questionSubList"), list):
            _normalize_memory_questions(q["questionSubList"])


def platform_records(records_list, maps, knowledge_points=None):
    """Restore ZYK option codes and the quiz's original knowledge point references."""
    mapped_records = []
    for rec in records_list:
        if isinstance(rec, dict):
            qid = str(rec.get("paperSubId") or rec.get("paperId") or "")
            mapping = maps.get(qid)
            if mapping and rec.get("answer") is not None:
                rec = {**rec, "answer": _mapped_answer(rec["answer"], mapping)}
            if knowledge_points and qid in knowledge_points:
                rec = dict(rec, knowledgePointsId=knowledge_points[qid])
        mapped_records.append(rec)
    return mapped_records
