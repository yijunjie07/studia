"""智慧树的答案记忆：题目按智慧树的题型、题干和选项认，存取在 core/answer_memory.py。"""
import hashlib
import json

from core.answer_memory import AnswerMemory, DatabaseAnswerMemory


def zhs_key(prepared):
    public = prepared.get("public") or {}
    payload = {
        "kind": prepared.get("kind"),
        "title": public.get("title") or "",
        "options": sorted(str(option.get("text") or "")
                          for option in public.get("options") or []),
        "blanks": prepared.get("blank_count") or 0,
    }
    if public.get("context"):
        payload["context"] = public["context"]
    if prepared.get("scope"):
        # Scoped to one course (see core.answer_memory.Scoped).
        payload["scope"] = prepared["scope"]
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def zhs_ordered(prepared):
    """填空题（kind 3）按空的顺序比答案，其他题型不看顺序。"""
    return prepared.get("kind") == 3


class ZhsAnswerMemory(AnswerMemory):
    key = staticmethod(zhs_key)
    ordered = staticmethod(zhs_ordered)


class ZhsDatabaseAnswerMemory(DatabaseAnswerMemory):
    TABLE = "zhs_answers"
    key = staticmethod(zhs_key)
    ordered = staticmethod(zhs_ordered)
