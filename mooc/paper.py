# -*- coding: utf-8 -*-
"""智慧职教试卷：试卷名和 id、取出试卷里的题目和选项，供 AI 答题（mooc/answer.py）用。"""

import json
import re
from typing import Any, Dict, List

from core.text import clean_html_text


def paper_display_name(item: Dict[str, Any], fallback: str = "") -> str:
    return clean_html_text(_first(
        item, "name", "examName", "title", "paperName", "workExamTitle", default=fallback or "未命名"
    ))


def paper_exam_id(item: Dict[str, Any]) -> str:
    val = _first(item, "id", "examId", "testId", "paperId", "recordId", default="")
    return str(val) if val not in (None, "") else ""


def safe_filename(name: str) -> str:
    """文件名安全化"""
    name = re.sub(r'[\\/:*?"<>|]+', '_', name or "未命名")
    name = re.sub(r'\s+', '_', name).strip("._")
    return name[:80] or "未命名"


def unwrap_paper(payload: Any) -> Dict[str, Any]:
    """从 paper 响应中取出试卷主体"""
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


def get_questions_from_paper(paper: Dict[str, Any]) -> List[Dict[str, Any]]:
    """兼容多种试卷结构，取出题目列表"""
    if not paper:
        return []
    if isinstance(paper.get("questions"), list):
        return paper["questions"]
    moc = paper.get("mocPaperDto")
    if isinstance(moc, dict):
        obj = moc.get("objectiveQList") or []
        sub = moc.get("subjectiveQList") or []
        merged = []
        if isinstance(obj, list):
            merged.extend(obj)
        if isinstance(sub, list):
            merged.extend(sub)
        return [x for x in merged if isinstance(x, dict)]
    for key in ("questionList", "problemList", "tmList", "data"):
        val = paper.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def _first(d: Dict[str, Any], *keys, default=None):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def parse_options(raw: Any) -> List[Dict[str, Any]]:
    """解析选项：兼容 dataJson 字符串 / dataArr / optionDtos / options"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    if isinstance(raw, dict):
        # 有时包一层
        for key in ("options", "optionDtos", "dataArr", "dataJson", "list"):
            if key in raw:
                return parse_options(raw.get(key))
        raw = [raw]
    if not isinstance(raw, list):
        return []

    options = []
    for idx, opt in enumerate(raw):
        if isinstance(opt, dict):
            content = clean_html_text(_first(
                opt, "Content", "content", "text", "Text", "title", "name", default=""
            ))
            label = _first(opt, "label", "Label", "SortOrder", "sortOrder", "key", default=None)
            sort_order = _first(opt, "SortOrder", "sortOrder", default=None)
            if label is None:
                label = chr(65 + idx)
            else:
                label = str(label).strip().upper()
                # SortOrder 常是 0/1/2 → A/B/C
                if re.fullmatch(r"\d+", label):
                    label = chr(65 + int(label))
            is_answer = bool(_first(
                opt, "IsAnswer", "isAnswer", "answer", "isRight", "isCorrect", default=False
            ))
            options.append({
                "label": label,
                "text": content,
                "is_answer": is_answer,
                "sort_order": sort_order,
            })
        else:
            options.append({
                "label": chr(65 + idx),
                "text": clean_html_text(str(opt)),
                "is_answer": False,
                "sort_order": idx,
            })
    return options


