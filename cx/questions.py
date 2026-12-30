"""Chapter-work question parsing for Chaoxing.

Only the three answer-sheet question kinds documented in docs/CHAOXING.md are
accepted.  The raw dictionaries are also the fixture format (parser cx.work).
"""
from __future__ import annotations

import logging
import re
from html import escape, unescape
from typing import Any

from core.text import clean_html_text
from cx.decode import _Node, _tree
from cx.font import page_font, read_font

logger = logging.getLogger(__name__)
FONT_ERROR = "字体加密，暂无法读题"
TYPE_IDS = {0: 1, 1: 2, 3: 3}
TYPE_NAMES = {0: "单选", 1: "多选", 3: "判断"}
_ANSWER_NAME = re.compile(r"answer")
# An option's aria-label reads "A. 文字" in older layouts and "C 文字选择" on the real page (2026-12-13):
# its letter is the answer value, and the page may list options out of letter order.
_OPTION_LETTER = re.compile(r"^([A-Za-z])(?:\s*[.、．:：]\s*|\s+)")


def _children(node: _Node, tag="", cls=""):
    if not isinstance(node, _Node):
        return
    if node.tag == tag and (not cls or cls in node.attrs.get("class", "").split()):
        yield node
    for child in node.children:
        yield from _children(child, tag, cls)


def _option(node: _Node, index: int, font=None, lettered=True):
    aria = unescape(node.attrs.get("aria-label", "")).strip()
    text = clean_html_text(aria or node.text())
    if font is not None:
        text = font.decode(text)
    if aria and text.endswith("选择"):
        text = text[:-2].rstrip()  # the screen-reader suffix, not part of the option
    match = _OPTION_LETTER.match(text) if lettered else None
    label = match.group(1).upper() if match else chr(65 + index)
    body = text[match.end():].strip() if match else text
    value = ""
    for child in _children(node, "input"):
        value = child.attrs.get("value", "")
        if value:
            break
    return {"label": label, "value": value or label, "text": body or text}, bool(match)


def _html(node):
    attrs = "".join(' %s="%s"' % (key, escape(str(value), quote=True)) for key, value in node.attrs.items())
    content = "".join(escape(child) if isinstance(child, str) else _html(child) for child in node.children)
    return "<%s%s>%s</%s>" % (node.tag, attrs, content, node.tag)


def _has_secret_class(node):
    if not isinstance(node, _Node):
        return False
    if "font-cxsecret" in node.classes:
        return True
    return any(_has_secret_class(child) for child in node.children)


def _single_questions(node, inherited=False):
    if not isinstance(node, _Node):
        return
    in_secret = inherited or "font-cxsecret" in node.classes
    if node.tag == "div" and "singleQuesId" in node.classes:
        yield node, in_secret
    for child in node.children:
        yield from _single_questions(child, in_secret)


def decode_work_page(page: str):
    """Return (write-safe hidden fields, raw questions) from getWorkThird HTML."""
    root = _tree(page or "")
    fields = {}
    for node in _children(root, "input"):
        name = node.attrs.get("name", "")
        if name and not _ANSWER_NAME.search(name) and name not in fields:
            fields[name] = node.attrs.get("value", "")
    encrypted = 'id="cxSecretStyle"' in (page or "") or "font-cxsecret" in (page or "")
    font = _secret_font(page) if encrypted else None
    any_secret_class = _has_secret_class(root) if encrypted else False
    questions = []
    for node, ancestor_secret in _single_questions(root):
        qid = str(node.attrs.get("data") or node.attrs.get("id") or "").strip()
        timu = next(_children(node, "div", "TiMu"), None)
        if not qid or timu is None:
            continue
        raw_type = timu.attrs.get("data", "")
        try:
            type_id = int(str(raw_type).strip())
        except (TypeError, ValueError):
            type_id = str(raw_type).strip()
        title_node = next(_children(timu, "div", "Zy_TItle"), None)
        title = clean_html_text(title_node.text() if title_node is not None else timu.text())
        raw_html = _html(title_node) if title_node is not None else _html(timu)
        items = list(_children(node, "li"))
        # When the secret font is decoded, scope it to elements that actually carry (or inherit)
        # font-cxsecret so unencrypted questions on the same page don't get plain chars rewritten.
        title_secret = encrypted and (font is None or ancestor_secret or not any_secret_class
                                      or _has_secret_class(title_node if title_node is not None else timu))
        opt_secrets = [encrypted and (font is None or ancestor_secret or not any_secret_class
                                      or _has_secret_class(li))
                       for li in items]
        options, lettered = zip(*[_option(li, i, font if secret else None)
                                  for i, (li, secret) in enumerate(zip(items, opt_secrets))]) if items else ((), ())
        if not all(lettered) or len({o["label"] for o in options}) != len(options):
            # Not one distinct letter each: a leading letter is option text ("X 射线"), not its label.
            options = [_option(li, i, font if secret else None, lettered=False)[0]
                       for i, (li, secret) in enumerate(zip(items, opt_secrets))]
        else:
            # The page may shuffle them; in letter order the AI's A is the platform's A, and an option
            # such as "A和B都对" still points at the right ones.
            options = sorted(options, key=lambda option: option["label"])
        options = list(options)
        question = {"id": qid, "cxQuestionId": qid, "typeId": type_id,
                    "title": title, "raw_html": raw_html, "options": options, "error": ""}
        if encrypted and (font is None or title_secret or any(opt_secrets)):
            # raw_html keeps what the page sent; title and options become what the page shows.
            sent = ((title if title_secret else "")
                    + "".join(clean_html_text(unescape(li.attrs.get("aria-label", "")) or li.text())
                              for li, secret in zip(items, opt_secrets) if secret))
            unreadable = font.unreadable(sent) if font is not None else ""
            # An unknown glyph in an option still leaves a readable stem for the report.
            if font is not None and title_secret:
                question["title"] = font.decode(title)
            if font is None or unreadable:
                question["error"] = FONT_ERROR
                question["cxFont"] = {"unreadable": unreadable}
                if unreadable:
                    question["cxFont"]["diagnostics"] = [font.diagnostics[ch] for ch in unreadable[:3]]
                    question["cxFont"]["glyphs"] = {ch: font.glyphs[ch].tolist() for ch in unreadable[:3]}
            else:
                question["cxFont"] = {"decoded": sum(ch in font.chars for ch in sent)}
        questions.append(question)
    return fields, questions


def _secret_font(page):
    """The page's encrypted font, read; None when it is missing or unreadable (every question then stops)."""
    data = page_font(page)
    if not data:
        logger.warning("学习通章节测验字体加密，但页面里没有找到加密字体")
        return None
    try:
        return read_font(data)
    except (ValueError, OSError) as exc:
        logger.warning("学习通章节测验字体加密：%s", exc)
        return None


def prepare_question(raw: dict[str, Any], index: int = 1, parent_title="", parent_sublist=None):
    """Validate and normalize one raw cx.work question for AI/replay."""
    type_id = raw.get("typeId")
    if raw.get("error") == FONT_ERROR:
        raise ValueError(FONT_ERROR)
    if type_id not in TYPE_IDS:
        raise ValueError("暂不支持题型 %s" % type_id)
    options = raw.get("options") or []
    if type_id in (0, 1) and not options:
        raise ValueError("选择题没有选项")
    return {"typeId": type_id, "type_name": TYPE_NAMES[type_id],
            "title": raw.get("title") or "第%d题" % index,
            "raw_options": [{"letter": o.get("label"), "text": o.get("text", ""),
                             "value": o.get("value")} for o in options],
            "score": 0.0, "media_list": []}


def runner_questions(raw_questions):
    """Translate to MOOC's existing prepared-question/parallel-runner shape.

    SortOrder is our stable zero-based position, never a guessed platform value.
    The original option values remain in cxOptions for the write adapter.
    """
    result = []
    for raw in raw_questions:
        type_id = raw.get("typeId")
        converted = (99 if raw.get("error") == FONT_ERROR
                     else TYPE_IDS.get(type_id, 99))
        options = raw.get("options") or []
        result.append({"id": str(raw["id"]), "typeId": converted,
                       "typeName": TYPE_NAMES.get(type_id, str(type_id)),
                       "title": raw.get("title") or "", "raw_html": raw.get("raw_html") or "",
                       "dataJson": [{"SortOrder": i, "Content": o.get("text", "")}
                                    for i, o in enumerate(options)],
                       "cxOptions": options, "cxError": raw.get("error", ""),
                       "cxType": type_id})
    return result


def answer_record(question: dict[str, Any], answer, ordered_ids=None):
    """A record for CxExamAPI.submit; positions refer to original option order."""
    raw_type = question.get("typeId")
    if raw_type not in TYPE_IDS:
        raise ValueError("暂不支持题型 %s" % raw_type)
    if raw_type in (0, 1):
        labels = [answer] if raw_type == 0 else (answer.split(",") if isinstance(answer, str) else answer)
        mapping = {o.get("label"): str(i) for i, o in enumerate(question.get("options") or [])}
        if not isinstance(labels, list) or not labels or any(x not in mapping for x in labels):
            raise ValueError("AI 返回了未知选项")
        encoded = ",".join(mapping[x] for x in labels)
    else:
        truth = answer if isinstance(answer, bool) else str(answer).strip().lower() in ("1", "true", "对", "正确")
        encoded = "1" if truth else "0"
    return {"paperId": str(question["id"]), "answer": encoded}
