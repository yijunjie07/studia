"""Validate question identity and convert model answers to current ICVE fields."""
import json
import re

from core.text import clean_html_text


TYPES = {1: "单选题", 2: "多选题", 3: "判断题", 4: "填空题", 5: "主观填空", 6: "问答题",
         7: "匹配题", 9: "完形填空题"}


def _option_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("题目选项数据不完整或格式无效") from None
    if not isinstance(value, list):
        raise ValueError("题目选项格式未知")
    return value


def data_array(raw):
    return _option_list(raw.get("dataJson") or raw.get("dataArr") or [])


def contains_media(raw):
    text = json.dumps(raw, ensure_ascii=False)
    return bool(re.search(r"<(?:img|audio|video|iframe|svg|math)\b|\\(?:frac|sqrt)\b|\.(?:mp3|wav|ogg|m4a|mp4|png|jpe?g)(?:[?\"\s<]|$)", text, re.I)) or any(
        raw.get(k) for k in ("resourcePath", "audioUrl", "videoUrl", "imageUrl", "fileUrl", "attachments")
    )


def _has_trailing_placeholder(items):
    """资源库 sometimes sends a blank last slot after a positional set of text choices."""
    if len(items) < 3 or not isinstance(items[-1], dict) or items[-1].get("Content") != "":
        return False
    return all(isinstance(item, dict) and item.keys() == {"SortOrder", "name", "Content"}
               and str(item["SortOrder"]) == str(index) and item["name"] == chr(65 + index)
               for index, item in enumerate(items))


def _choices(items, content_key="Content", media=False):
    if not isinstance(items, list) or not 2 <= len(items) <= 26:
        raise ValueError("选项数量无效")
    choices, seen = [], set()
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("SortOrder") is None:
            raise ValueError("缺少选项原始 SortOrder")
        value = str(item["SortOrder"])
        if not re.fullmatch(r"\d+", value) or value in seen:
            raise ValueError("选项 SortOrder 无效或重复")
        seen.add(value)
        text = clean_html_text(item.get(content_key, "")) or ("（图片选项）" if media else "")
        if not text:
            raise ValueError("选项内容为空")
        choices.append({"label": chr(65 + index), "text": text, "value": value})
    return choices


def _choice_blanks(kind, raw, slots):
    if not slots:
        raise ValueError("无法确定填空数量")
    instruction = "请按空的顺序返回选项标签数组，每空选择一个标签。"
    if kind == 7:
        bank = _option_list(raw.get("optionAnswer"))
        options = _choices(bank, "optionAnswerContent")
        # The matching widget orders draggable bank entries using numeric SortOrder + 1.
        if any(type(item["SortOrder"]) is not int for item in bank) or len(slots) > len(options):
            raise ValueError("匹配题选项编号或数量无效")
        prompts = []
        for slot in slots:
            prompt = clean_html_text(slot.get("optionContent", "")) if isinstance(slot, dict) else ""
            if not prompt:
                raise ValueError("匹配题缺少待匹配项")
            prompts.append(prompt)
        context = instruction + "每个选项最多使用一次。待匹配项依次为：" + "；".join(prompts)
        groups = [options] * len(slots)
    else:
        groups = [_choices(slot) for slot in slots]
        options = [{"label": "第%d空" % i, "text": "；".join(o["label"] + ". " + o["text"] for o in choices),
                    "value": str(i)} for i, choices in enumerate(groups, 1)]
        context = instruction + "每空只使用该空列出的选项。"
    return options, groups, context


def prepare_question(raw, number, parent=None, child_number=None, *, site="mooc"):
    if not isinstance(raw, dict):
        raise ValueError("题目格式未知")
    # The Chaoxing adapter uses type 99 to keep unreadable questions out of the answer queue.
    if raw.get("cxError") == "字体加密，暂无法读题":
        raise ValueError(raw["cxError"])
    kind = int(raw.get("typeId", 0))
    if kind not in TYPES or (kind in (7, 9) and (parent is not None or site != "mooc")):
        raise ValueError("暂不支持题型 %s" % kind)
    # 有图片、音频、公式的题也照做：把看得到的文字交给 AI，并告诉它有部分看不到、按文字推测。
    media = contains_media(raw) or bool(parent and contains_media(parent))
    paper_id = (parent or raw).get("id")
    if not paper_id or (parent and not raw.get("id")):
        raise ValueError("缺少平台试题 ID")
    title = clean_html_text(raw.get("title") or raw.get("content") or "") or ("（题干是图片或音频）" if media else "")
    if not title:
        raise ValueError("题干为空")
    arr = data_array(raw)
    options = []
    groups, choice_context, blanks = [], "", 0
    if kind in (1, 2):
        if len(arr) > 26:
            raise ValueError("选项数量无效")
        # Keep the entire original array for optionSort and the saved-answer fingerprint.
        items = arr[:-1] if not media and _has_trailing_placeholder(arr) else arr
        options = _choices(items, media=media)
    elif kind in (7, 9):
        if media or raw.get("fileInfo"):
            raise ValueError("匹配或完形题包含媒体，需要人工处理")
        marked = len(re.findall(r"_{2,}", title))
        declared = raw.get("answerNum")
        if (marked and marked != len(arr)) or (declared not in (None, "", 0, "0") and str(declared) != str(len(arr))):
            raise ValueError("题干空数与平台选项组数量不符")
        options, groups, choice_context = _choice_blanks(kind, raw, arr)
        blanks = len(groups)
    elif kind in (4, 5):
        blanks = int(raw.get("answerNum") or len(arr) or 0)
        if blanks < 1:
            raise ValueError("无法确定填空数量")
    return {
        **({"blank_choices": groups} if groups else {}),
        "type_id": kind, "type": TYPES[kind], "title": title,
        "context": "；".join(filter(None, [choice_context, clean_html_text(parent.get("title", "")) if parent else "",
                                           "这道题有图片、音频或公式没法给你看，请按能看到的文字推测最可能的答案" if media else ""])),
        "options": options, "blank_count": blanks,
        "paper_id": str(paper_id), "paper_sub_id": str(raw["id"]) if parent else None,
        "number": number, "child_number": child_number, "raw_options": arr,
    }


def question_fingerprint(q):
    """Identity of a prepared question: any content or position change invalidates saved answers."""
    return {
        "paper_id": q["paper_id"], "paper_sub_id": q.get("paper_sub_id"),
        "number": q["number"], "child_number": q.get("child_number"),
        "type_id": q["type_id"], "title": q["title"], "context": q.get("context", ""),
        "blank_count": q.get("blank_count", 0),
        "options": [[x["label"], x["text"], x["value"]] for x in q.get("options", [])],
        # sorted keys: the string form must not depend on the platform's key order.
        "raw_options": json.dumps(q.get("raw_options", []), ensure_ascii=False, sort_keys=True),
    }


def model_question(q):
    return {**q, "options": [{"label": x["label"], "text": x["text"]} for x in q["options"]]}


def answer_record(q, answer):
    kind = q["type_id"]
    if answer is None:
        raise ValueError("AI 未提供答案")
    if kind in (1, 2):
        labels = [answer] if kind == 1 else answer
        mapping = {x["label"]: x["value"] for x in q["options"]}
        if not isinstance(labels, list) or not labels or any(not isinstance(x, str) or x not in mapping for x in labels):
            raise ValueError("AI 返回了未知选项")
        if len(set(labels)) != len(labels):
            raise ValueError("AI 返回了重复选项")
        encoded = ",".join(mapping[x] for x in labels)
    elif kind in (7, 9):
        if not isinstance(answer, list) or len(answer) != q["blank_count"]:
            raise ValueError("填空答案数量不符")
        values = []
        for label, choices in zip(answer, q["blank_choices"]):
            mapping = {item["label"]: item["value"] for item in choices}
            if not isinstance(label, str) or label not in mapping:
                raise ValueError("AI 返回了未知选项")
            values.append(mapping[label])
        if kind == 7 and len(set(values)) != len(values):
            raise ValueError("匹配题返回了重复选项")
        encoded = ",".join(values)
    elif kind == 3:
        if not isinstance(answer, bool):
            raise ValueError("判断题答案必须为 true/false")
        encoded = "1" if answer else "0"
    elif kind in (4, 5):
        if not isinstance(answer, list) or len(answer) != q["blank_count"] or any(not isinstance(x, str) or not x.strip() for x in answer):
            raise ValueError("填空答案数量不符或存在空答案")
        encoded = json.dumps([x.strip() for x in answer], ensure_ascii=False)
    else:
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("问答题答案为空或格式无效")
        encoded = answer.strip()
    record = {"questionNo": q["number"], "paperId": q["paper_id"], "answer": encoded}
    if q["paper_sub_id"]:
        record.update(paperSubId=q["paper_sub_id"], questionNo=json.dumps([q["number"], q["child_number"]]))
    if kind in (1, 2):
        record["optionSort"] = json.dumps(q["raw_options"], ensure_ascii=False, separators=(",", ":"))
    return record
