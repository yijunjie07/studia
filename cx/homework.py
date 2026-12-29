"""Standalone homework list and the plain-text subset of existing Chaoxing drafts."""
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from itertools import chain
from typing import Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

from core.text import clean_html_text
from cx.decode import _Node, _tree


LIST_URL = "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/list"
LIST_PATH = urlsplit(LIST_URL).path
DRAFT_URL = "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/dowork"
DRAFT_PATH = urlsplit(DRAFT_URL).path
SAVE_PATH = "/mooc-ans/work/addStudentWorkNewWeb"
SAVE_URL = "https://mooc1.chaoxing.com" + SAVE_PATH
MAX_PAGES = 10

# Hidden fields and official links have used URL-safe base64 as well as the
# shorter alphanumeric form. Reject delimiters and whitespace while keeping
# padding and escaped characters that requests can safely encode again.
_TOKEN = re.compile(r"[^\s\"'<>#&?]{1,512}")
_DIGITS = re.compile(r"[0-9]+")
_WORK_ID = re.compile(r"[?&](?:workId|workRelationId)=([^&#\"'\s]+)", re.I)
_PAGER_FIELD = re.compile(r"\b(?:totalPages?|pageCount)\s*[:=]\s*['\"]?(\d+)", re.I)
_PAGER_LINK = re.compile(r"goPage\(\s*(\d+)\s*\)|\bpageNum\s*[:=]\s*['\"]?(\d+)", re.I)
_DEADLINE = re.compile(
    r"(?:截止(?:时间)?\s*[:：]?\s*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}(?:日)?(?:\s*\d{1,2}:\d{2})?"
    r"|剩余\s*[^\s，。,;；]+(?:\s*[^\s，。,;；]+)?)")
_EMPTY_MARKERS = ("暂无作业", "没有作业", "暂无任务", "没有任务", "暂无未完成作业")
_FORBIDDEN_MARKERS = ("无权限", "没有权限", "无权访问", "参数错误", "非法请求", "非法访问", "验证失败")
_STATUS_RULES = (
    (("退回", "打回", "重做"), "退回重做"),
    (("已批阅", "已打分", "批阅完成", "已完成批阅"), "已批阅"),
    (("待批阅", "批阅中"), "待批阅"),
    (("已提交", "已交", "已完成", "提交成功"), "已提交"),
    (("暂存", "已保存", "草稿"), "暂存"),
    (("已截止", "已过期", "已结束", "已关闭", "已超时"), "已截止"),
    (("未开放", "未开始", "尚未开始", "未发布", "暂未开放"), "未开放"),
    (("待完成", "未交", "待做", "未完成", "未提交", "进行中"), "待完成"),
)
_LINK_ATTRS = ("href", "src", "data-url", "data", "action")
_QUERY_ATTRS = ("data", "data-url", "href", "onclick")


def _token(value):
    text = unquote(str(value or "").strip())
    return text if _TOKEN.fullmatch(text) else ""


def _input_values(root):
    values = {}
    for node in root.find_all("input"):
        value = _token(node.attrs.get("value"))
        if not value:
            continue
        for attr in ("id", "name"):
            key = node.attrs.get(attr)
            if key:
                values.setdefault(key.lower(), value)
    return values


def _list_link_params(root):
    # Only pick parameters from the official list route. Requests always use LIST_URL.
    for node in root.find_all():
        for attr in _LINK_ATTRS:
            raw = node.attrs.get(attr) or ""
            if LIST_PATH not in raw:
                continue
            url = urlsplit(raw.strip())
            if url.path != LIST_PATH:
                continue
            if url.scheme or url.netloc:
                if url.scheme != "https" or url.netloc.lower() not in ("mooc1.chaoxing.com", "mooc1.chaoxing.com:443"):
                    continue
            params = {}
            for key, value in parse_qsl(url.query):
                key = key.lower()
                if key in params and params[key] != value:
                    raise ValueError("作业列表入口参数冲突")
                params[key] = value
            return params
    return None


def decode_homework_entry(text, course_id, clazz_id, cpi):
    """Read the list link or hidden homework fields from this enrollment's course page."""
    root = _tree(text)
    inputs = _input_values(root)
    params = {"courseId": course_id, "classId": clazz_id, "cpi": cpi, "ut": "s"}
    link = _list_link_params(root)
    if link is None:
        if not inputs.get("workenc"):
            raise ValueError("课程主页缺少作业入口参数")
        link = {}
    for key, expected in (("courseid", course_id), ("classid", clazz_id), ("clazzid", clazz_id), ("cpi", cpi)):
        if link.get(key, expected) != expected:
            raise ValueError("作业列表入口参数与当前课程不符")
    for key in ("enc", "stuenc", "openc", "t"):
        # The generic hidden enc on the course page belongs to a different view.
        field = "workenc" if key == "enc" else key
        value = link.get(key) or link.get(field) or inputs.get(field)
        value = _token(value)
        if value:
            params[key] = value
    return params


def _find_class(children, names):
    for name in names:
        wanted = name.lower()
        for child in children:
            if any(cls.lower() == wanted for cls in child.classes):
                return child
    return None


def _clean_work_id(value):
    text = unquote(str(value or "")).strip()
    if text.startswith("work-"):
        text = text[5:]
    return text if _DIGITS.fullmatch(text) else ""


def _work_id(node, children):
    for current in [node] + children:
        for key in ("workid", "data-workid"):
            found = _clean_work_id(current.attrs.get(key))
            if found:
                return found
        if current.tag == "input" and str(current.attrs.get("name") or "").lower() in ("workid", "workrelationid"):
            found = _clean_work_id(current.attrs.get("value"))
            if found:
                return found
        for key in _QUERY_ATTRS:
            value = current.attrs.get(key)
            if not value:
                continue
            match = _WORK_ID.search(str(value))
            if match:
                found = _clean_work_id(match.group(1))
                if found:
                    return found
    return ""


def _draft_params(node, children, work_id, enrollment):
    """Only an existing draft with the exact list-page identity may be read."""
    expected = dict(enrollment, workId=work_id)
    found = None
    for current in [node] + children:
        for key in ("data", "data-url", "href"):
            raw = current.attrs.get(key) or ""
            if DRAFT_PATH not in raw:
                continue
            try:
                url = urlsplit(raw.strip())
            except ValueError:
                continue
            if url.path != DRAFT_PATH or url.fragment:
                continue
            if (url.scheme, url.netloc.lower()) not in (("", ""), ("https", "mooc1.chaoxing.com"),
                                                       ("https", "mooc1.chaoxing.com:443")):
                continue
            fields = parse_qsl(url.query, keep_blank_values=True)
            params = dict(fields)
            # No duplicate fields or extra instructions such as redo/start.
            if len(fields) != len(params) or params.keys() != expected.keys() | {"answerId", "enc"}:
                continue
            if any(params.get(k) != v for k, v in expected.items()):
                continue
            if not re.fullmatch(r"[1-9][0-9]{0,19}", params["answerId"]) or not _TOKEN.fullmatch(params["enc"]):
                continue
            if found and found != params:
                return None
            found = params
    return found


def add_homework(items, row):
    """A work may repeat on adjacent pages. A conflicting draft is unsafe to open."""
    first = items.setdefault(row["id"], row)
    if first.get("_draft") != row.get("_draft"):
        first.pop("_draft", None)
    if first.get("_submitted") != row.get("_submitted"):
        first.pop("_submitted", None)


def _candidates(root):
    items = []
    for node in root.find_all():
        classes = {cls.lower() for cls in node.classes}
        if (node.tag == "li" or classes & {"work-item", "workitem", "work_item"}
                or node.attrs.get("data-workid") or node.attrs.get("workid")):
            items.append(node)
    return items


def _title(node, children):
    found = _find_class(children, ("overHidden2", "workName", "work-title", "workTitle", "title"))
    if found is not None:
        title = found.attrs.get("title") or found.text()
        if title.strip():
            return " ".join(title.split())
    for tag in ("a", "h3", "h4"):
        link = next((child for child in children if child.tag == tag), None)
        if link is not None and link.text().strip():
            return " ".join(link.text().split())
    title = str(node.attrs.get("title") or "").strip()
    return " ".join(title.split())


def _status_text(node, children):
    for key in ("data-status", "status"):
        value = node.attrs.get(key)
        if value and str(value).strip():
            return str(value).strip()
    found = _find_class(children, ("status", "workStatus", "work-status", "pt5"))
    if found is not None:
        value = found.text().strip()
        if value and not _DEADLINE.search(value):
            return value
    return ""


def normalize_status(text):
    value = "".join(str(text or "").split())
    if not value:
        return "状态未知"
    for keys, label in _STATUS_RULES:
        if any(key in value for key in keys):
            return label
    return "状态未知"


def _deadline(node, children):
    found = _find_class(children, ("time", "notOver", "deadline", "endTime", "workTime", "end-time", "pt5"))
    if found is not None:
        text = found.attrs.get("title") or found.text()
        if text.strip() and _DEADLINE.search(text):
            return " ".join(text.split())
    match = _DEADLINE.search(node.text())
    return match.group(0).strip() if match else ""


def _total_pages(root, text):
    fields = _input_values(root)
    for key in ("totalpage", "pagecount"):
        value = fields.get(key, "")
        if _DIGITS.fullmatch(value):
            return max(1, int(value))
    match = _PAGER_FIELD.search(text)
    if match:
        return max(1, int(match.group(1)))
    return max((int(a or b) for a, b in _PAGER_LINK.findall(text)), default=1)


def decode_homework_page(text, *, enrollment=None):
    """Recognize an empty list separately from an error or an unfamiliar page."""
    root = _tree(text)
    items = {}
    for node in _candidates(root):
        children = list(node.find_all())
        work_id = _work_id(node, children)
        if not work_id:
            continue
        status = _status_text(node, children)
        item = {
            "id": work_id,
            "name": _title(node, children) or "作业 %s" % work_id,
            "status": normalize_status(status),
            "deadline": _deadline(node, children),
        }
        # Even a never-opened work can have an answerId. Only a saved one is eligible.
        if enrollment and status in ("已保存", "已暂存", "暂存", "草稿"):
            deadline = _find_class(children, ("time", "deadline", "endTime", "workTime"))
            if deadline is None or normalize_status(deadline.text()) == "状态未知":
                item["_draft"] = _draft_params(node, children, work_id, enrollment)
        elif enrollment and status in ("已提交", "已交", "已完成", "提交成功", "已批阅", "待批阅", "批阅中", "已打分", "批阅完成"):
            item["_submitted"] = True
        add_homework(items, item)
    total_pages = _total_pages(root, text)
    if items:
        return {"items": list(items.values()), "total_pages": total_pages}
    compact = re.sub(r"\s+", "", root.text())
    if any(marker in compact for marker in _FORBIDDEN_MARKERS):
        raise ValueError("作业列表访问受限或参数错误")
    if any(marker in compact for marker in _EMPTY_MARKERS):
        return {"items": [], "total_pages": total_pages}
    containers = {"uldiv", "bottomlist", "work-list", "worklist"}
    empty_container = any(
        any(cls.lower() in containers for cls in node.classes) and not node.text()
        for node in root.find_all()
    )
    if empty_container:
        return {"items": [], "total_pages": total_pages}
    raise ValueError("页面不是可识别的作业列表")


_PREVIEW_SKIP = {"script", "style", "textarea", "select", "button", "noscript", "template"}
_PREVIEW_MEDIA = {"iframe", "video", "audio", "img", "svg", "object", "embed"}
_STEM_END = {"clear", "stem_answer", "readComprehensionQues", "B-info", "B-answer-ct", "B-answerCon"}
_COMPOUND_MARKERS = {"readComprehensionQues", "reading_answer", "reader_answer_tit",
                     "B-info", "B-answer-ct", "B-tit", "B-answerCon", "line_wid_half", "lineCt"}
_COMPOUND_TYPES = {"阅读理解", "连线题", "共用选项", "共用备选答案", "共用备选答案题"}
_FORMULA_CLASS = "ans-latex-moudle"
_FORMULA_UNSAFE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]|</|<!--|<[a-z][^<>]*>"
    r"|(?:https?|ftp|file|javascript|data):|//|\bwww\.", re.I)


def _latex_text(image):
    """Only decode inline data. Keep the image as a media blocker on failure."""
    encoded = image.attrs.get("data") or ""
    if not encoded or len(encoded) > 4096 or re.search(r"%(?![0-9a-fA-F]{2})", encoded):
        return None
    try:
        value = unquote(encoded, errors="strict").strip()
        if value.startswith('"'):
            value = json.loads(value).strip()
    except ValueError:
        return None
    if not value or len(value) > 1000 or _FORMULA_UNSAFE.search(value):
        return None
    return "[公式：%s]" % value


def _preview_content(node):
    """Remove controls and hidden subtrees before finding titles, choices or material."""
    visible = _Node(node.tag, node.attrs)
    for child in node.children:
        if isinstance(child, str):
            visible.children.append(child)
            continue
        if child.tag == "input":
            # Inputs delimit the stem. Discard all attributes, including saved answer data.
            visible.children.append(_Node("input", {}))
            continue
        style = re.sub(r"\s+", "", child.attrs.get("style") or "").lower()
        if (child.tag in _PREVIEW_SKIP or "asFlagBtn" in child.classes or "hidden" in child.attrs
                or "display:none" in style or "visibility:hidden" in style):
            continue
        if (child.attrs.get("aria-hidden") or "").lower() == "true":
            # Some pages hide only the number. Keep its position, never its contents.
            if child.tag == "h3" and "mark_name" in child.classes:
                visible.children.append(_Node("h3", {"class": "mark_name"}))
            continue
        if child.tag == "img" and _FORMULA_CLASS in child.classes:
            visible.children.append(_latex_text(child) or _Node("img", {}))
            continue
        visible.children.append(_preview_content(child))
    return visible


def _following_texts(root, heading):
    """Rich text may continue in sibling paragraphs after the numbered heading."""
    for parent in chain((root,), root.find_all()):
        if heading not in parent.children:
            continue
        for child in parent.children[parent.children.index(heading) + 1:]:
            if isinstance(child, str):
                yield child
            elif child.tag in ("input", "form") or child.classes & _STEM_END:
                break
            elif text := child.text():
                yield text
        break


def _outer_blocks(root, classes):
    # An option can have both a hoverDiv wrapper and an inner answerBg.
    for child in root.children:
        if isinstance(child, str):
            continue
        if child.classes & classes:
            yield child
        else:
            yield from _outer_blocks(child, classes)


def _option_label(block):
    node = block.find(class_name="num_option") or block.find(class_name="num_option_dx")
    if node is None:
        # Shared and matching rows use a plain label beside the option body.
        labels = [child for child in block.children
                  if isinstance(child, _Node) and child.tag == "span" and child.text()]
        if len(labels) != 1:
            return "", ""
        node = labels[0]
    return node.text().rstrip(".．、:：").upper(), (node.attrs.get("data") or "").strip()


def _option_lines(blocks, text_class):
    """Use printed labels in DOM order. The platform's data values may be unrelated IDs."""
    options = {}
    for block in blocks:
        label, _ = _option_label(block)
        texts = list(block.find_all(class_name=text_class))
        if not re.fullmatch(r"[A-Z]{1,2}|[0-9]+", label) or label in options:
            return None
        if len(texts) != 1 or not texts[0].text():
            return None
        options[label] = texts[0].text()
    return ["%s. %s" % pair for pair in options.items()]


def _shared_options(content):
    # The caption can precede the option container. Only its direct rows are choices.
    groups = []
    for stem in content.find_all():
        if not stem.classes & {"stem_answer", "B-info"}:
            continue
        rows = [child for child in stem.children if isinstance(child, _Node) and "padbtom10" in child.classes]
        if rows:
            groups.append(rows)
    if len(groups) != 1:
        return None
    return _option_lines(groups[0], "p_wid805")


def _matching_groups(node):
    halves = [half for stem in _outer_blocks(node, {"stem_answer"})
              for half in stem.find_all(class_name="line_wid_half")]
    if len(halves) != 2:
        return None
    groups = []
    for side in ("fl", "fr"):
        matches = [half for half in halves if half.classes & {"fl", "fr"} == {side}]
        if len(matches) != 1:
            return None
        lines = _option_lines(matches[0].find_all(class_name="lineCt"), "wid350")
        if not lines:
            return None
        groups.append(lines)
    return groups


def _unique_object(pairs):
    """Reject just the ambiguous JSON object, preserving unrelated subquestions."""
    result = dict(pairs)
    return result if len(result) == len(pairs) else None


def _reading_saved_answers(node, qid):
    """Only associate a draft with an unambiguous field and subquestion ID."""
    inputs = [field for field in node.find_all("input") if field.attrs.get("name") == "answer" + qid]
    if len(inputs) != 1 or inputs[0].attrs.get("type") != "hidden":
        return {}
    raw = inputs[0].attrs.get("value") or ""
    if not raw:
        return {}
    try:
        saved = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return {}
    if isinstance(saved, list) and len(saved) == 1:
        saved = saved[0]
    if not isinstance(saved, dict):
        return {}
    counts = Counter(sub.attrs.get("itemid") for sub in node.find_all(class_name="reading_answer"))
    return {key: value for key, value in saved.items() if key.strip() and counts[key] == 1}


def _saved_reading_answer(entry, qtype, blocks):
    if not isinstance(entry, dict) or type(entry.get("type")) is not int or str(entry["type"]) != qtype:
        return None
    answer = entry.get("answer")
    if qtype == "3" and isinstance(answer, bool):
        return "对" if answer else "错"
    if qtype not in ("0", "1") or not isinstance(answer, str) or not answer:
        return None
    if (qtype == "0" and len(answer) != 1) or len(answer) > len(blocks) or len(set(answer)) != len(answer):
        return None
    labels = set()
    for block in blocks:
        label, data = _option_label(block)
        if not re.fullmatch("[A-Z]", label) or (re.fullmatch("[A-Za-z]{1,2}", data) and data.upper() != label):
            return None
        labels.add(label)
    return "".join(sorted(answer)) if set(answer) <= labels else None


def _draft_parts(node, shared, saved):
    part_class, title_class = ("B-answer-ct", "B-tit") if shared else ("reading_answer", "reader_answer_tit")
    parts = []
    for sub in _outer_blocks(node, {part_class}):
        heading = sub.find(class_name=title_class)
        if not heading or not heading.text() or sub.find(class_name=part_class):
            return None
        title = "\n".join([heading.text(), *_following_texts(sub, heading)])
        part = {"title": title, "options": []}
        if not shared:
            qtype = sub.attrs.get("qtype")
            blocks = list(_outer_blocks(sub, {"hoverDiv", "answerBg"}))
            options = _option_lines(blocks, "answer_p")
            if options is None or len(options) == 1 or (not options and qtype in ("0", "1")):
                return None
            part["options"] = options
            answer = _saved_reading_answer(saved.get(sub.attrs.get("itemid")), qtype, blocks)
            if answer:
                part["savedAnswer"] = answer
        parts.append(part)
    # A stray title means one of the subquestions lost its wrapper.
    if len(parts) != len(list(node.find_all(class_name=title_class))):
        return None
    return parts


def _compound_question(node, question, qid):
    content = _preview_content(node)
    heading = content.find(class_name="mark_name")
    if not heading:
        return question
    if any(child.tag in _PREVIEW_MEDIA for child in content.find_all()):
        question["note"] = "此题含图片或其他内容，请在学习通查看"
        return question
    question["title"] = heading.text() or question["title"]
    readings = list(content.find_all(class_name="readComprehensionQues"))
    shared = content.find(class_name="B-info") is not None
    matching = content.find(class_name="line_wid_half") is not None
    if len(readings) + shared + matching != 1:
        return question
    if matching:
        groups = _matching_groups(content)
        if not groups:
            return question
        question["groups"] = groups
    else:
        saved = {} if shared else _reading_saved_answers(node, qid)
        parts = _draft_parts(content if shared else readings[0], shared, saved)
        if not parts:
            return question
        if shared:
            options = _shared_options(content)
            if not options or len(options) < 2:
                return question
            question["options"] = options
        question["parts"] = parts
    material = "\n".join(_following_texts(content, heading))
    if material:
        question["material"] = material
    question["note"] = "暂存答案请在学习通核对"
    if node.find("img", _FORMULA_CLASS):
        question["hasFormula"] = True
    return question


def _draft_question(node, qid, index):
    question = {"title": "第 %d 题" % index, "options": [], "answer": "", "note": "请在学习通查看此题"}
    # Structural markers take precedence over a stale hidden single-choice or judge type.
    if ((node.attrs.get("typename") or "").strip() in _COMPOUND_TYPES
            or any(child.classes & _COMPOUND_MARKERS for child in node.find_all())):
        return _compound_question(node, question, qid)
    has_formula = node.find("img", _FORMULA_CLASS) is not None
    content = _preview_content(node)
    heading = content.find(class_name="mark_name")
    if not heading:
        return question
    if (any(child.tag in _PREVIEW_MEDIA for child in content.find_all())
            or any(child.tag in ("script", "style") for child in node.find_all())):
        question["note"] = "此题含图片或其他内容，请在学习通查看"
        return question
    title = heading.text()
    continuation = list(_following_texts(content, heading))
    if not title and not continuation and not has_formula:
        return question
    question["title"] = "\n".join([title or question["title"], *continuation])
    fields = {}
    for field in node.find_all("input"):
        name = field.attrs.get("name")
        if field.attrs.get("type") == "hidden" and name:
            if name in fields:
                return question
            fields[name] = field.attrs.get("value") or ""
    kind = fields.get("answertype" + qid)
    answer = fields.get("answer" + qid)
    standard = True
    if kind in ("0", "1"):
        options = {}
        blocks = list(_outer_blocks(content, {"hoverDiv", "answerBg"}))
        # Only plain answerBg markup has a verified editing contract.
        standard = content.find(class_name="hoverDiv") is None
        for block in blocks:
            choices = [child for child in block.find_all() if child.classes & {"num_option", "num_option_dx"}]
            texts = list(block.find_all(class_name="answer_p"))
            if len(choices) != 1 or len(texts) != 1 or not texts[0].text():
                return question
            label, data = _option_label(block)
            if standard:
                data = choices[0].attrs.get("data") or ""
                if not re.fullmatch("[A-Z]", data) or (choices[0].text() and label != data):
                    return question
                label = data
            elif re.fullmatch("[A-Za-z]{1,2}", data) and data.upper() != label:
                return question
            if not re.fullmatch("[A-Z]", label) or label in options:
                return question
            options[label] = texts[0].text()
        if (len(options) < 2 or answer is None or set(answer) - options.keys()
                or len(set(answer)) != len(answer) or (kind == "0" and len(answer) > 1)):
            return question
        answer = "".join(sorted(answer))
        question["options"] = ["%s. %s" % pair for pair in options.items()]
    elif kind == "3":
        answer = {"true": "对", "false": "错", "": ""}.get(answer)
    elif kind == "2":
        count = fields.get("tiankongsize" + qid, "")
        blanks = {field.attrs.get("name"): clean_html_text(field.text()) for field in node.find_all("textarea")}
        names = ["answerEditor%s%d" % (qid, n) for n in range(1, len(blanks) + 1)]
        if not blanks or count != str(len(blanks)) or set(names) != blanks.keys():
            return question
        answer = "；".join(blanks[name] or "未填" for name in names)
    elif kind == "4":
        editor = next((field for field in node.find_all("textarea") if field.attrs.get("name") == "answer" + qid), None)
        answer = clean_html_text(editor.text()) if editor else None
    else:
        # Compound questions need their shared material and subquestions together.
        return question
    if answer is not None:
        note = "" if standard else "暂存答案请在学习通核对"
        question.update(answer=answer, note=note if answer else "未作答")
        if has_formula:
            question["hasFormula"] = True
        elif standard and kind in ("0", "1", "3"):
            question["kind"] = {"0": "single", "1": "multiple", "3": "judge"}[kind]
    return question


def _editable_form(form, expected, ids, questions):
    """Only accept the complete desktop form. A different form can still be previewed."""
    if ((form.attrs.get("method") or "").lower() != "post" or any("kind" not in q for q in questions)
            or form.find("textarea") or form.find("select")):
        return None
    action, _, query = (form.attrs.get("action") or "").partition("?")
    if action not in (SAVE_PATH, SAVE_URL) or "#" in query:
        return None
    pairs = parse_qsl(query, keep_blank_values=True)
    params = dict(pairs)
    if (len(pairs) != len(params) or set(params) != {"_classId", "courseid", "token", "totalQuestionNum"}
            or params["_classId"] != expected["classId"] or params["courseid"] != expected["courseId"]
            or params["totalQuestionNum"] != str(len(ids)) or not _TOKEN.fullmatch(params["token"])):
        return None
    fields = {}
    for field in form.find_all("input"):
        attrs = field.attrs
        name = attrs.get("name")
        if attrs.get("type") != "hidden" or not name or name in fields or "disabled" in attrs:
            return None
        fields[name] = attrs.get("value") or ""
    required = set(expected) | {"knowledgeid", "enc_work", "standardEnc", "pyFlag", "answerwqbid", "mooc2"}
    for qid in ids:
        required.update(("answer" + qid, "answertype" + qid))
    if (fields.keys() != required or any(fields[k] != v for k, v in expected.items())
            or fields["knowledgeid"] != "0" or fields["mooc2"] != "1" or fields["pyFlag"] not in ("", "1")
            or fields["answerwqbid"] not in ("", ",".join(ids) + ",")
            or not all(_TOKEN.fullmatch(fields[k]) for k in ("enc_work", "standardEnc"))):
        return None
    fields["answerwqbid"] = ",".join(ids) + ","
    params.update(standardEnc=fields["standardEnc"], ua="pc", formType="post", version="1")
    return params, fields


@dataclass(repr=False)
class HomeworkDraft:
    """Form fields live only for the current request. Keep a digest for comparing later reads."""
    questions: list
    ids: list
    answer_id: str
    form: Optional[Tuple[dict, dict]]

    def fingerprint(self, answers=None):
        questions = self.questions
        if answers is not None:
            questions = [dict(q, answer=a, note="" if a else "未作答") for q, a in zip(questions, answers)]
        data = json.dumps([self.answer_id, self.ids, questions], sort_keys=True)
        return hashlib.sha256(data.encode()).digest()

    def payload(self, answers, *, submit):
        if not self.form:
            raise ValueError("此作业只能在学习通处理")
        params, original = self.form
        fields = original.copy()
        saved = [q["answer"] for q in self.questions]
        if submit:
            if not all(saved):
                raise ValueError("仍有未作答的题目，请先暂存完整答案")
            answers = saved
        elif not isinstance(answers, list) or len(answers) != len(saved) or answers == saved:
            raise ValueError("请核对修改后的答案")
        for qid, q, answer in zip(self.ids, self.questions, answers):
            if not isinstance(answer, str) or (not answer and q["answer"]):
                raise ValueError("请核对答案，已有答案不能清空")
            if q["kind"] == "judge":
                if answer not in ("对", "错", ""):
                    raise ValueError("判断题答案无效")
                value = {"对": "true", "错": "false", "": ""}[answer]
            else:
                labels = {option[0] for option in q["options"]}
                if (len(answer) > len(labels) or set(answer) - labels or answer != "".join(sorted(set(answer)))
                        or (q["kind"] == "single" and len(answer) > 1)):
                    raise ValueError("选择题答案无效")
                value = answer
            fields["answer" + qid] = value
        mode = {"pyFlag": "" if submit else "1", "saveStatus": "1"}
        return dict(params, **mode), dict(fields, **mode)


def decode_homework_draft(text, params):
    """Extract display text and check independently if the form is safe to edit."""
    root = _tree(text)
    forms = [form for form in root.find_all("form") if form.attrs.get("id") == "submitForm"]
    if len(forms) != 1:
        raise ValueError("没有读到暂存作业，请刷新列表")
    form = forms[0]
    expected = {"courseId": params["courseId"], "classId": params["classId"], "cpi": params["cpi"],
                "workRelationId": params["workId"], "workAnswerId": params["answerId"]}
    hidden = [field.attrs for field in root.find_all("input") if field.attrs.get("type") == "hidden"]
    for key, value in expected.items():
        if {f.get("value") for f in hidden if f.get("name") == key} != {value}:
            raise ValueError("作业或草稿信息已变化，请刷新列表")
    if "font-cxsecret" in text or "cxSecretStyle" in text:
        raise ValueError("此份草稿包含加密字体，请在学习通查看")
    nodes = list(form.find_all("div", "questionLi"))
    count = dict(parse_qsl(urlsplit(form.attrs.get("action") or "").query)).get("totalQuestionNum")
    if not nodes or (count is not None and count != str(len(nodes))):
        raise ValueError("作业题目不完整，请在学习通查看")
    questions, ids = [], []
    for index, node in enumerate(nodes, 1):
        qid = node.attrs.get("data") or ""
        if not _DIGITS.fullmatch(qid) or qid in ids:
            raise ValueError("作业题号不明确，请在学习通查看")
        ids.append(qid)
        questions.append(_draft_question(node, qid, index))
    return HomeworkDraft(questions, ids, params["answerId"], _editable_form(form, expected, ids, questions))
