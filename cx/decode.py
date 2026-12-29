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
        # The real list (seen 2026-12-10): the name is a <span> inside <a href="...stucoursemiddle?...&cpi=...">,
        # the course's own person id sits in <input class="curPersonId">, the teacher in <p class="color3" title>.
        # The chapter pages want that cpi; the account's uid instead sends them to the login page.
        person = node.find(class_name="curPersonId")
        cpi = person.attrs.get("value", "") if person is not None else ""
        if not cpi:
            for link in [title] + list(node.find_all("a")):
                found = (parse_qs(urlparse(link.attrs.get("href", "")).query).get("cpi") or [""])[0]
                if found:
                    cpi = found
                    break
        teacher = node.find(class_name="teacher") or node.find(class_name="color3")
        teacher_name = (teacher.attrs.get("title") or teacher.text()) if teacher is not None else ""
        speed = node.find(class_name="course-progress")
        progress = re.search(r"\d+(?:\.\d+)?", speed.text()) if speed is not None else None
        rows.append({
            "courseName": title.attrs.get("title") or title.text(),
            "teacher": teacher_name,
            "courseId": cid.attrs.get("value", ""),
            "clazzId": clazz.attrs.get("value", ""),
            "cpi": cpi,
            "studySpeed": float(progress.group()) if progress else None,
        })
    if not rows and not any(marker in root.text() for marker in ("暂无课程", "没有课程", "您还没有课程")):
        raise ValueError("页面不是可识别的课程列表")
    return rows


# Explicit lock phrases from span.bntHoverTips. Never match bare "解锁" ("已解锁") or titles.
_LOCK_TIPS = (
    "请先完成上一章节后解锁", "完成上一章节后解锁", "请先完成上一章节",
    "请先完成前置", "完成前置章节后解锁", "上一章后解锁",
    "前置章节未完成", "前置任务未完成", "未解锁", "待解锁",
    "章节未开放", "已锁定", "章节锁定",
)


def _lock_tip(item):
    parts = []
    for tip in item.find_all(class_name="bntHoverTips"):
        parts.append(tip.text())
        if tip.attrs.get("title"):
            parts.append(tip.attrs["title"])
    reason = " ".join(" ".join(parts).split()).strip()
    compact = re.sub(r"\s+", "", reason)
    return reason if any(marker in compact for marker in _LOCK_TIPS) else ""


def decode_chapters(text):
    """Chapters by unit. The real page (seen 2026-12-10): each unit is a .chapter_unit whose first .chapter_item
    (no id) holds the unit's title; each chapter is a <div class="chapter_item" id="cur<knowledge id>"
    title="<name>"> with its job count in <input class="knowledgeJobCount">. The hover tip next to the count
    ("1个待完成任务点") is not the name."""
    root = _tree(text)
    result = []
    for group in root.find_all(class_name="chapter_unit"):
        heading = None
        chapters = []
        for item in group.find_all(class_name="chapter_item"):
            raw_id = item.attrs.get("id", "")
            if not raw_id.startswith("cur"):
                if heading is None:
                    span = item.find(class_name="catalog_name")
                    span = span.find("span") if span is not None else None
                    heading = (span.attrs.get("title") if span is not None else "") or (span.text() if span is not None else "")
                continue
            name = item.attrs.get("title", "")
            if not name:
                link = item.find(class_name="clicktitle")
                sbar = link.find(class_name="catalog_sbar") if link is not None else None
                name = link.text() if link is not None else ""
                if sbar is not None and name.startswith(sbar.text()):
                    name = name[len(sbar.text()):]
            count = item.find(class_name="knowledgeJobCount")
            if count is None:
                task = item.find(class_name="catalog_task")
                count = task.find("input") if task is not None else None
            try:
                jobs = int(count.attrs.get("value", "0")) if count is not None else 0
            except ValueError:
                jobs = 0
            lock_reason = _lock_tip(item)
            entry = {"id": raw_id[3:], "name": " ".join(name.split()) or "章节",
                     "jobCount": jobs, "available": not lock_reason, "locked": bool(lock_reason)}
            if lock_reason:
                entry["lock_reason"] = lock_reason
            chapters.append(entry)
        if not chapters:
            # Older pages (the reference projects' generation): the id sits on the <li>, a locked node has none.
            old_heading = group.find("h2") or group.find("h3") or group.find("h4")
            if old_heading is not None:
                heading = old_heading.text()
            for li in group.find_all("li"):
                raw_id = li.attrs.get("id", "")
                title = li.find(class_name="bntHoverTips") or li.find("span")
                task = li.find(class_name="catalog_task")
                count = task.find("input") if task is not None else None
                try:
                    jobs = int(count.attrs.get("value", "0")) if count is not None else 0
                except ValueError:
                    jobs = 0
                chapters.append({"id": raw_id[3:] if raw_id.startswith("cur") else "",
                                 "name": title.text() if title is not None else li.text(),
                                 "jobCount": jobs, "available": bool(raw_id)})
        if chapters or heading:
            result.append({"name": " ".join((heading or "章节").split()), "chapters": chapters})
    if not result and not any(marker in root.text() for marker in ("暂无章节", "没有章节", "暂无课程内容")):
        raise ValueError("页面不是可识别的章节列表")
    return result


def parse_card_count(value):
    """Explicit page count: ints or digit strings in 0..10000; bools and other values rejected."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 10000 else None
    if isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"\d{1,5}", raw):
            parsed = int(raw)
            return parsed if parsed <= 10000 else None
    return None


def _input_card_count(text):
    counts = []
    for node in _tree(text).find_all("input"):
        if (node.attrs.get("id", "").lower() == "cardcount"
                or node.attrs.get("name", "").lower() == "cardcount"):
            parsed = parse_card_count(node.attrs.get("value", ""))
            if parsed is not None:
                counts.append(parsed)
    return max(counts, default=None)


def card_key(card, knowledge_id, position):
    """Keep distinct resources at the same page position without inventing job IDs."""
    kid = str(knowledge_id)
    kind = str(card.get("type") or "")
    jobid = card.get("jobid")
    if jobid not in (None, ""):
        return (kid, kind, "job", str(jobid))
    prop = card["property"]
    resource = (prop.get("objectId") or prop.get("objectid") or card.get("objectId") or card.get("objectid")
                or prop.get("workid") or card.get("workid") or card.get("originJobId") or card.get("id")
                or prop.get("url") or card.get("url"))
    if not resource and card["name"] == "未命名任务":
        return (kid, kind, "position", position)
    return (kid, kind, "resource", str(resource or ""), str(card["name"]))


def decode_cards(text):
    defaults, cards, _, _ = decode_cards_page(text)
    return defaults, cards


def _identity_ids(mapping, keys):
    return {str(mapping[key]).strip() for key in keys
            if mapping.get(key) is not None and str(mapping[key]).strip()}


def decode_cards_page(text, knowledge_id=None, clazz_id=None, course_id=None):
    """Return (defaults, cards, card_count, rendered); `rendered` is False for template placeholders."""
    defaults, cards, seen = {}, [], set()
    payloads = []
    assignments = list(re.finditer(r"\bmArg\s*=\s*", text))
    for match in assignments:
        if text[match.end():].startswith("$mArg"):
            # A page past the last one comes back with the template placeholder unrendered
            # (`try{ mArg = $mArg; }`, seen 2026-12-10): no cards there.
            continue
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[match.end():])
        except (ValueError, TypeError) as exc:
            raise ValueError("任务卡片 JSON 无法解析") from exc
        # The page often declares `var mArg = ""` first and assigns the object later.
        if isinstance(payload, dict):
            payloads.append(payload)
        elif not (isinstance(payload, str) and not payload):
            raise ValueError("任务卡片缺少 defaults")
    card_count = _input_card_count(text)
    if not payloads:
        if assignments:
            return defaults, cards, card_count, False  # `var mArg = "";` or `$mArg` placeholder
        raise ValueError("任务卡片缺少 defaults")
    expected = str(knowledge_id) if knowledge_id not in (None, "") else ""
    expected_clazz = str(clazz_id).strip() if clazz_id is not None else ""
    expected_course = str(course_id).strip() if course_id is not None else ""
    for payload in payloads:
        if not isinstance(payload.get("defaults"), dict):
            raise ValueError("任务卡片缺少 defaults")
        page_defaults = payload["defaults"]
        for candidate in (payload.get("cardcount"), payload.get("cardCount"),
                          page_defaults.get("cardcount"), page_defaults.get("cardCount")):
            parsed = parse_card_count(candidate)
            if parsed is not None:
                card_count = parsed if card_count is None else max(card_count, parsed)
        for keys, wanted, label in (
            (("clazzId", "clazzid", "classId", "classid"), expected_clazz, "班级"),
            (("courseId", "courseid"), expected_course, "课程"),
        ):
            found = _identity_ids(page_defaults, keys)
            if len(found) > 1 or (wanted and found and wanted not in found):
                raise ValueError("任务卡片%s与请求不符" % label)
        chapter_ids = {str(page_defaults[k]) for k in ("knowledgeid", "knowledgeId") if page_defaults.get(k)}
        if len(chapter_ids) > 1 or (expected and chapter_ids and expected not in chapter_ids):
            raise ValueError("任务卡片章节与请求不符")
        if not chapter_ids and payload.get("attachments"):
            raise ValueError("任务卡片缺少章节身份")
        page_id = next(iter(chapter_ids), "")
        if page_id:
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
            # Chapter-test cards name themselves in property.title, not property.name (seen 2026-12-12).
            card["name"] = (prop.get("name") or prop.get("title") or card.get("name") or card.get("title")
                            or "未命名任务")
            key = card_key(card, page_id, position)
            if key not in seen:
                seen.add(key)
                cards.append(card)
    # The last page of cards_for may be a valid empty page (no chapter identity, no attachments).
    return defaults, cards, card_count, True
