"""Read-only Chaoxing standalone homework list helpers."""
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from cx.decode import _tree


LIST_URL = "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/list"
LIST_PATH = urlsplit(LIST_URL).path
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


def decode_homework_page(text):
    """Recognize an empty list separately from an error or an unfamiliar page."""
    root = _tree(text)
    items, seen = [], set()
    for node in _candidates(root):
        children = list(node.find_all())
        work_id = _work_id(node, children)
        if not work_id or work_id in seen:
            continue
        seen.add(work_id)
        items.append({
            "id": work_id,
            "name": _title(node, children) or "作业 %s" % work_id,
            "status": normalize_status(_status_text(node, children)),
            "deadline": _deadline(node, children),
        })
    total_pages = _total_pages(root, text)
    if items:
        return {"items": items, "total_pages": total_pages}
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
