"""Small, dependency-free readers for the public Chaoxing HTML views."""
import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "wbr"}


class _Node:
    def __init__(self, tag, attrs):
        self.tag, self.attrs = tag, attrs
        self.children = []

    @property
    def classes(self):
        return set(self.attrs.get("class", "").split())

    def find_all(self, tag=None, class_name=None):
        for child in self.children:
            if isinstance(child, _Node):
                if (tag is None or child.tag == tag) and (class_name is None or class_name in child.classes):
                    yield child
                yield from child.find_all(tag, class_name)

    def find(self, tag=None, class_name=None):
        return next(self.find_all(tag, class_name), None)

    def text(self):
        return " ".join(c if isinstance(c, str) else c.text() for c in self.children).strip()


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if data.strip():
            self.stack[-1].children.append(data.strip())


def _tree(text):
    parser = _Tree()
    parser.feed(text)
    return parser.root


def course_id(row):
    """Keep clazzId in the public id: courseId alone identifies several course rows."""
    cid = str(row.get("courseId") or "")
    clazz = row.get("clazzId")
    return "%s:%s" % (cid, clazz) if cid and clazz not in (None, "") else cid


def decode_course_list(text):
    root = _tree(text)
    rows = []
    for node in root.find_all(class_name="course"):
        if "not-open-tip" in node.classes:
            continue
        title = node.find(class_name="course-name")
        cid = node.find(class_name="courseId")
        clazz = node.find(class_name="clazzId")
        if title is None or cid is None or clazz is None:
            continue
        href = title.attrs.get("href", "")
        params = parse_qs(urlparse(href).query)
        teacher = node.find(class_name="teacher")
        speed = node.find(class_name="course-progress")
        progress = re.search(r"\d+(?:\.\d+)?", speed.text()) if speed is not None else None
        rows.append({
            "courseName": title.text(),
            "teacher": teacher.text() if teacher is not None else "",
            "courseId": cid.attrs.get("value", ""),
            "clazzId": clazz.attrs.get("value", ""),
            "cpi": (params.get("cpi") or [""])[0],
            "studySpeed": float(progress.group()) if progress else None,
        })
    if not rows and not any(marker in root.text() for marker in ("暂无课程", "没有课程", "您还没有课程")):
        raise ValueError("页面不是可识别的课程列表")
    return rows


def decode_chapters(text):
    root = _tree(text)
    result = []
    for group in root.find_all(class_name="chapter_unit"):
        heading = group.find("h2") or group.find("h3") or group.find("h4")
        chapters = []
        for item in group.find_all("li"):
            raw_id = item.attrs.get("id", "")
            title = item.find(class_name="bntHoverTips") or item.find("span")
            count = item.find(class_name="catalog_task")
            count = count.find("input") if count is not None else None
            try:
                jobs = int(count.attrs.get("value", "0")) if count is not None else 0
            except ValueError:
                jobs = 0
            chapters.append({
                "id": raw_id[3:] if raw_id.startswith("cur") else "",
                "name": title.text() if title is not None else item.text(),
                "jobCount": jobs,
                "available": bool(raw_id),
            })
        result.append({"name": heading.text() if heading is not None else "章节", "chapters": chapters})
    if not result and not any(marker in root.text() for marker in ("暂无章节", "没有章节", "暂无课程内容")):
        raise ValueError("页面不是可识别的章节列表")
    return result


def decode_cards(text):
    defaults, cards, seen = {}, [], set()
    payloads = []
    assignments = list(re.finditer(r"\bmArg\s*=\s*", text))
    for match in assignments:
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[match.end():])
        except (ValueError, TypeError) as exc:
            raise ValueError("任务卡片 JSON 无法解析") from exc
        # The page often declares `var mArg = ""` first and assigns the object later.
        if isinstance(payload, dict):
            payloads.append(payload)
        elif not (isinstance(payload, str) and not payload):
            raise ValueError("任务卡片缺少 defaults")
    if not payloads:
        if assignments:
            return defaults, cards  # an empty last page (`var mArg = "";`) has no task cards
        raise ValueError("任务卡片缺少 defaults")
    for payload in payloads:
        if not isinstance(payload.get("defaults"), dict):
            raise ValueError("任务卡片缺少 defaults")
        page_defaults = payload["defaults"]
        has_identity = any(str(page_defaults.get(key) or "") for key in ("knowledgeid", "knowledgeId"))
        if not has_identity and payload.get("attachments"):
            raise ValueError("任务卡片缺少章节身份")
        if has_identity:
            defaults.update(page_defaults)
        attachments = payload.get("attachments", [])
        if not isinstance(attachments, list):
            raise ValueError("任务卡片 attachments 格式不对")
        for position, raw in enumerate(attachments):
            if not isinstance(raw, dict):
                continue
            card = dict(raw)
            prop = card.get("property")
            prop = dict(prop) if isinstance(prop, dict) else {}
            card["property"] = prop
            jobid = card.get("jobid") or prop.get("_jobid")
            if jobid not in (None, ""):
                card["jobid"] = str(jobid)
            card["name"] = prop.get("name") or card.get("name") or "未命名任务"
            key = (str(page_defaults.get("knowledgeid") or page_defaults.get("knowledgeId") or ""),
                   str(card.get("type") or ""),
                   str(card.get("jobid")) if card.get("jobid") not in (None, "") else "position:%d" % position)
            if key not in seen:
                seen.add(key)
                cards.append(card)
    # The last page of cards_for may be a valid empty page (no chapter identity, no attachments).
    return defaults, cards
