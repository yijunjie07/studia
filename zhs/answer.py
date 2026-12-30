"""智慧课程 AI 答题：知识点作业与考试。"""
from __future__ import annotations

import math
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple

import requests

from core.text import clean_html_text
from ai.client import GUESS_RULE, AIError, AIResponseError, AITransientServiceError
from core.auth import AuthenticationExpired, PlatformUnavailable
from core.concurrency import INTERACTIVE_WORKERS
from core.log import Logger, summarize_fields
from core.observability.events import record_paper_summary
from core.observability.findings import make_finding
from core.observability.redact import snapshot
from core.reporting import Reporter, child_thread_name
from core.task_capabilities import task_availability
from core.task_metrics import nonnegative_number
from zhs.api import CaptchaRequired, StudyTimeLimit, ZHSApiError
from core.answer_memory import Scoped

logger = Logger(__name__).get_log()

FORMULA_RETRY_RULE = "请再次检查题目中的公式图片并返回最可能的选项标签。图片仍无法辨认时可以返回 null。"

JOIN = "#@#"
FILL_HOMEWORK = "#@#"
FILL_EXAM = "/"
OPTION_TYPES = {1, 2, 14}
CLOZE_TYPE = 9
CLOZE_CHILD_TYPES = {1, 2}
MEDIA = re.compile(r"<(img|audio|video|iframe|svg|canvas|object|embed|picture|source)\b", re.I)
IMAGE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*['\"]?([^'\" >]+)[^>]*>", re.I)
# Imported equations use two public PNG paths. Keep both the tag and the URL strict:
# the same URL check gates image requests made for an administrator's AI replay.
FORMULA_URL = re.compile(
    r"https://(?:image\.zhihuishu\.com/zhs/question-import/formula/[0-9]{6}/[0-9a-f]{32}"
    r"|hike-export\.oss-cn-hangzhou\.aliyuncs\.com/paper/dev/[0-9]{8}/"
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.png"
)
FORMULA_IMAGE = re.compile(r"""<img\s+src\s*=\s*["'](""" + FORMULA_URL.pattern + r""")["']\s*/?>""")


def _kind(raw):
    kind = raw.get("questionType")
    if isinstance(kind, dict):
        kind = kind.get("id")
    try:
        return int(kind)
    except (TypeError, ValueError):
        raise ValueError("暂不支持题型 %s" % kind) from None


def _text(raw, image_pattern=None, images=None):
    value = str(raw.get("content") or "")
    if image_pattern is not None:
        # A stable named placeholder keeps memory keys distinct per image; the
        # picture itself is sent alongside under the same name when it downloads.
        def placeholder(match):
            url = match.group(1)
            name = url.rsplit("/", 1)[-1].split("?")[0]
            if image_pattern is FORMULA_IMAGE and name in images and images[name] != url:
                raise ValueError("公式图片名称重复，需要人工处理")
            if url.startswith("https://") and name not in images:
                images[name] = url
            return " [图片:%s] " % name
        value = image_pattern.sub(placeholder, value)
    if MEDIA.search(value):
        raise ValueError("包含图片或音视频，需要人工处理")
    return clean_html_text(value)


def prepare(raw, allow_images=False, *, allow_formulas=True):
    """Turn a platform question into the public AI payload plus answer mappings."""
    if not isinstance(raw, dict):
        raise ValueError("题目数据格式异常")
    kind = _kind(raw)
    if kind not in OPTION_TYPES and kind != 3:
        raise ValueError("暂不支持题型 %s" % kind)
    if not allow_images and raw.get("dataFileVos"):
        raise ValueError("包含附件，需要人工处理")
    images = {}
    image_pattern = IMAGE if allow_images else (FORMULA_IMAGE if allow_formulas else None)
    title = _text(raw, image_pattern, images)
    if not title:
        raise ValueError("题干为空")
    options = [option for option in (raw.get("optionVos") or []) if isinstance(option, dict)]
    ids = {}
    public = {"title": title}
    if kind == 3:
        blank_count = max(1, len(options))
        public.update({"type": "填空题", "blank_count": blank_count})
        return {"qid": raw.get("id"), "kind": kind, "public": public,
                "ids": ids, "blank_count": blank_count, "images": images,
                "require_images": bool(images and not allow_images)}

    if len(options) < 2:
        raise ValueError("题目选项不足")
    texts = []
    for index, option in enumerate(options):
        label = chr(ord("A") + index)
        if option.get("id") in (None, ""):
            raise ValueError("选项缺少平台 ID")
        ids[label] = option.get("id")
        texts.append({"label": label, "text": _text(option, image_pattern, images)})
    public["type"] = "多选题" if kind == 2 else "单选题"
    public["options"] = texts
    return {"qid": raw.get("id"), "kind": kind, "public": public,
            "ids": ids, "blank_count": 0, "images": images,
            "require_images": bool(images and not allow_images)}


IMAGE_LIMIT = 2 * 1024 * 1024


def _complete_formula_png(mime, data):
    # A CDN can serve an error body or a partial file with an image Content-Type.
    return (mime.lower() == "image/png" and isinstance(data, bytes)
            and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"))


def _enlarge_formula_png(name, mime, data):
    """Make tiny imported equation glyphs large enough for a vision model to inspect."""
    if not _complete_formula_png(mime, data):
        return name, mime, data
    try:
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        if image is None or image.ndim < 2:
            return name, mime, data
        flattened_alpha = False
        if image.ndim == 3 and image.shape[2] == 4:
            # The imported-equation PNGs use alpha for the glyph mask. A model
            # receiving RGBA directly can treat the transparent background as a
            # black block, so render the image on the same white background as
            # the platform page before enlarging it.
            bgr = image[:, :, :3].astype(np.float32)
            alpha = image[:, :, 3:4].astype(np.float32) / 255.0
            image = np.rint(bgr * alpha + 255.0 * (1.0 - alpha)).clip(0, 255).astype(np.uint8)
            flattened_alpha = True
        height, width = image.shape[:2]
        longest = max(width, height)
        if longest >= 96:
            if flattened_alpha:
                encoded_ok, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 9])
                if encoded_ok:
                    return name, mime, encoded.tobytes()
            return name, mime, data
        scale = min(8, max(2, int(math.ceil(512 / float(longest)))))
        enlarged = cv2.resize(image, (width * scale, height * scale), interpolation=cv2.INTER_CUBIC)
        encoded_ok, encoded = cv2.imencode(".png", enlarged, [cv2.IMWRITE_PNG_COMPRESSION, 9])
        if not encoded_ok:
            return name, mime, data
        logger.info("公式图片已增强 %s：%sx%s → %sx%s", name, width, height,
                    width * scale, height * scale)
        return name, mime, encoded.tobytes()
    except Exception as exc:
        logger.warning("公式图片增强失败 %s（%s）", name, type(exc).__name__)
        return name, mime, data


def download_images(images, get=requests.get):
    """[(name, mime, bytes)] for a question's pictures, or None if any is unusable."""
    pictures = []
    for name, url in images.items():
        picture = _fetch_image(name, url, get)
        if picture is None:
            return None
        pictures.append(picture)
    return pictures


def replay_formula_images(images):
    """Only public formula assets may accompany a replay. Never fetch general homework URLs."""
    if len(images) > 16 or not all(FORMULA_URL.fullmatch(url) and url.rsplit("/", 1)[-1] == name
                                   for name, url in images.items()):
        raise ValueError("回放只支持每题最多 16 张公开公式图片")
    # Reuse the connection for a question's small images, isolated from platform and AI credentials.
    with requests.Session() as session:
        session.trust_env = False
        pictures = download_images(images, get=session.get)
        return [_enlarge_formula_png(name, mime, data) for name, mime, data in pictures] if pictures else None


def _fetch_image(name, url, get):
    # No redirects: a picture that moves elsewhere is not one the platform served. Read in pieces so an
    # oversized file is dropped as soon as it passes the limit instead of being held whole.
    try:
        response = get(url, timeout=(5, 15), allow_redirects=False, stream=True)
    except requests.RequestException as exc:
        logger.warning("下载题目图片失败 %s（%s）", name, type(exc).__name__)
        return None
    try:
        mime = (response.headers.get("Content-Type") or "").partition(";")[0].strip()
        if response.status_code != 200 or not mime.startswith("image/"):
            logger.warning("题目图片不可用 %s：HTTP %s %s", name, response.status_code, mime)
            return None
        data = b""
        for piece in response.iter_content(chunk_size=64 * 1024):
            data += piece
            if len(data) > IMAGE_LIMIT:
                logger.warning("题目图片过大 %s", name)
                return None
        return (name, mime, data) if data else None
    except requests.RequestException as exc:
        logger.warning("下载题目图片失败 %s（%s）", name, type(exc).__name__)
        return None
    finally:
        response.close()


class _ChildParseError(ValueError):
    """A child of a composite shared-course question failed validation."""
    def __init__(self, child_index, child_raw, exc):
        self.child_index = child_index
        self.child_raw = child_raw
        self.exc = exc
        super().__init__("第 %d 小题：%s" % (child_index, exc))


def _has_attachments(raw):
    datas = raw.get("questionDatas")
    has_datas = any(datas) if isinstance(datas, list) else bool(datas)
    return has_datas or bool(raw.get("listenData"))


def prepare_shared(raw, *, context="", fallback_title=""):
    """Shared-course questions use eid / name / questionOptions instead of the AI shape."""
    if not isinstance(raw, dict):
        raise ValueError("题目数据格式异常")
    if raw.get("eid") in (None, ""):
        raise ValueError("题目缺少平台 ID")
    kind = _kind(raw)
    if kind not in OPTION_TYPES and kind != 3:
        raise ValueError("暂不支持题型 %s" % kind)
    if _has_attachments(raw):
        raise ValueError("包含附件或音视频，需要人工处理")
    content = raw.get("name") or ""
    if fallback_title and not _text({"content": content}):
        content = fallback_title
    prepared = prepare({"id": raw["eid"], "content": content,
                        "questionType": kind,
                        "optionVos": raw.get("questionOptions")}, allow_formulas=False)
    if context:
        prepared["public"]["context"] = context
    return prepared


def prepare_shared_items(raw, *, fallback_eid=False):
    """Expand one shared-course question into [(source_raw, prepared), ...].

    Ordinary questions yield one item. Type 9 (阅读理解（选择）/完型填空, clozetest)
    expands its questionChildrens (single/multi choice) with the parent passage as
    context; each child saves independently under its own eid and questionType.
    """
    if not isinstance(raw, dict):
        raise ValueError("题目数据格式异常")
    kind = _kind(raw)
    if kind != CLOZE_TYPE:
        source = dict(raw, eid=raw.get("eid") or raw.get("id")) if fallback_eid else raw
        return [(raw, prepare_shared(source))]
    if _has_attachments(raw):
        raise ValueError("包含附件或音视频，需要人工处理")
    parent_text = _text({"content": raw.get("name") or ""})
    if not parent_text:
        raise ValueError("题干为空")
    children = raw.get("questionChildrens")
    if not isinstance(children, list) or not children:
        raise ValueError("复合题缺少子题")
    items = []
    for child_index, child in enumerate(children, 1):
        try:
            if not isinstance(child, dict):
                raise ValueError("题目数据格式异常")
            child_kind = _kind(child)
            if child_kind not in CLOZE_CHILD_TYPES:
                raise ValueError("暂不支持题型 %s" % child_kind)
            source = dict(child, eid=child.get("eid") or child.get("id")) if fallback_eid else child
            prepared = prepare_shared(source, context=parent_text,
                                      fallback_title="第 %d 小题" % child_index)
        except ValueError as exc:
            raise _ChildParseError(child_index, child, exc) from exc
        items.append((child, prepared))
    return items


def encode(prepared, answer, *, fill_sep):
    """Map the model answer back to platform option ids or blank text."""
    invalid = ValueError("AI 返回的答案格式不符")
    kind = prepared["kind"]
    ids = prepared["ids"]
    if kind in (1, 14):
        if not isinstance(answer, str) or answer not in ids:
            raise invalid
        return [ids[answer]]
    if kind == 2:
        if (not isinstance(answer, list) or not answer
                or any(not isinstance(label, str) or label not in ids for label in answer)
                or len(set(answer)) != len(answer)):
            raise invalid
        return [ids[label] for label in answer]
    if kind == 3:
        blanks = [answer] if isinstance(answer, str) else answer
        if (not isinstance(blanks, list) or len(blanks) != prepared["blank_count"]
                or any(not isinstance(text, str) or not text.strip() for text in blanks)):
            raise invalid
        return [fill_sep.join(text.strip() for text in blanks)]
    raise invalid


def _answer_texts(prepared, answer):
    """Option labels or blank texts from an AI answer, or None when malformed."""
    kind = prepared["kind"]
    options = {option["label"]: option["text"]
               for option in prepared["public"].get("options") or []}
    if kind in (1, 14):
        if not isinstance(answer, str) or answer not in options:
            return None
        return [options[answer]]
    if kind == 2:
        if not isinstance(answer, list):
            return None
        texts = []
        for label in answer:
            if not isinstance(label, str) or label not in options:
                return None
            texts.append(options[label])
        return texts
    if kind == 3:
        blanks = [answer] if isinstance(answer, str) else answer
        if not isinstance(blanks, list) or any(not isinstance(text, str) for text in blanks):
            return None
        return [text.strip() for text in blanks]
    return None


def _labels_for_texts(prepared, texts):
    """Map stored answer texts back to option labels or blank texts."""
    kind = prepared["kind"]
    texts = [str(text).strip() for text in texts or []]
    if kind == 3:
        return texts if len(texts) == prepared["blank_count"] else None
    by_text = {}
    for option in prepared["public"].get("options") or []:
        by_text.setdefault(str(option["text"]).strip(), []).append(option["label"])
    labels = []
    for text in texts:
        matches = by_text.get(text)
        if not matches:
            return None
        labels.append(matches[0])
    if len(set(labels)) != len(labels):
        return None
    if kind in (1, 14) and len(labels) != 1:
        return None
    return labels


def _same_answer(prepared, first, second):
    if prepared["kind"] == 3:
        return ([text.strip() for text in first]
                == [text.strip() for text in second])
    return {text.strip() for text in first} == {text.strip() for text in second}


def _reuse(prepared, texts, fill_sep):
    labels = _labels_for_texts(prepared, texts)
    if labels is None:
        return None
    answer = labels[0] if prepared["kind"] in (1, 14) else labels
    try:
        return encode(prepared, answer, fill_sep=fill_sep)
    except ValueError:
        return None


def _untried_single(prepared, wrong):
    """Single choice / judgement options not yet known to be wrong."""
    excluded = set()
    for combo in wrong:
        labels = _labels_for_texts(prepared, combo)
        if labels and len(labels) == 1:
            excluded.add(labels[0])
    return [option for option in prepared["public"].get("options") or []
            if option["label"] not in excluded]


def _exclude_single(prepared, wrong, fill_sep):
    """For single choice / judgement, pick the only option not known wrong."""
    if prepared["kind"] not in (1, 14):
        return None
    remaining = _untried_single(prepared, wrong)
    if len(remaining) != 1:
        return None
    return _reuse(prepared, [remaining[0]["text"]], fill_sep)


def _wrong_hint(prepared, wrong):
    parts = []
    for combo in wrong:
        labels = _labels_for_texts(prepared, combo)
        parts.append("、".join(labels if labels is not None else [str(text) for text in combo]))
    return "以下答案已被平台判定为错误，不要再选：" + "；".join(parts)


def _submitted_texts(prepared, encoded, fill_sep):
    if not encoded:
        return None
    if prepared["kind"] == 3:
        return [text for text in str(encoded[0]).split(fill_sep)]
    by_id = {str(pid): label for label, pid in prepared["ids"].items()}
    labels = [by_id.get(str(part)) for part in encoded]
    if any(label is None for label in labels):
        return None
    texts = {option["label"]: option["text"]
             for option in prepared["public"].get("options") or []}
    return [texts[label] for label in labels]


def _shared_texts(prepared, entry, options):
    """Answer texts from a shared-course answer-info entry."""
    answer = entry.get("answer")
    if answer in (None, ""):
        return None
    if prepared["kind"] == 3:
        return [text.strip() for text in str(answer).split("/") if text.strip()]
    by_id = {}
    for option in options:
        if isinstance(option, dict) and option.get("id") not in (None, ""):
            by_id[str(option["id"])] = clean_html_text(option.get("content") or "")
    texts = [by_id.get(str(part).strip()) for part in str(answer).split(",")]
    if any(not text for text in texts):
        return None
    return texts


def _positive_int(value):
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


class _Skipped(Exception):
    """A queued question skipped after another one already failed."""


class _FetchFailed(Exception):
    """Reading one of the paper's questions failed; the message names which."""
    def __init__(self, message, *, failure_class="adaptation", findings=None):
        self.failure_class = failure_class
        self.findings = findings
        super().__init__(message)


MAX_SHARED_SCAN_FINDINGS = 5

_DO_EXAM_REFUSED_CLASS = {
    "3": "risk",
    "4": "eligibility",
    "5": "protocol",
    "7": "eligibility",
    "8": "protocol",
}

_UNAVAILABLE_FAILURE_CLASS = {
    "已满分": "eligibility",
    "无重做次数": "eligibility",
    "已提交": "eligibility",
    "无剩余次数": "eligibility",
    "禁止考试": "eligibility",
    "未开始": "eligibility",
    "已截止": "eligibility",
    "需要验证": "risk",
    "状态未知": "adaptation",
    "时间未知": "adaptation",
    "暂不支持": "adaptation",
}


def _extract_question_type(raw):
    if not isinstance(raw, dict):
        return None, ""
    qt = raw.get("questionType")
    if isinstance(qt, dict):
        tid = qt.get("id")
        tname = qt.get("name")
    else:
        tid = qt
        tname = raw.get("questionTypeName") or raw.get("typeName")
    if tid not in (None, "") and not isinstance(tid, bool):
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            tid = str(tid).strip() or None
    else:
        tid = None
    return tid, str(tname or "").strip()


def _question_evidence(stage, raw, *, question_no="", extra=None, replay=None):
    """replay: {"parser", "question"} — the whole question a test can feed to the same parser."""
    evidence = {"stage": stage}
    if question_no not in (None, ""):
        evidence["question_no"] = str(question_no)
    if isinstance(raw, dict):
        tid, tname = _extract_question_type(raw)
        if tid not in (None, ""):
            evidence["type_id"] = tid
        if tname:
            evidence["type_name"] = tname
        raw_stem = raw.get("name") if raw.get("name") not in (None, "") else raw.get("content")
        if raw_stem not in (None, ""):
            title = " ".join(clean_html_text(str(raw_stem)).split())
            if title:
                evidence["title"] = title[:80]
    if raw is not None:
        evidence["snapshot"] = snapshot(raw)
    if replay:
        evidence["fixture"] = replay
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value not in (None, ""):
                evidence[key] = value
    return evidence


def _reason_key_for_parse_error(raw, exc):
    if isinstance(exc, _ChildParseError):
        target_raw, inner = exc.child_raw, exc.exc
        child_prefix = True
    else:
        target_raw, inner = raw, exc
        child_prefix = False
    msg = str(inner)
    tid, _ = _extract_question_type(target_raw)
    if "暂不支持题型" in msg:
        suffix = msg.split("暂不支持题型", 1)[1].strip()
        key_id = tid if tid not in (None, "") else (suffix if suffix and suffix != "None" else "unknown")
        return ("qtype:9.child:%s" if child_prefix else "qtype:%s") % key_id
    if "附件" in msg or "音视频" in msg or "图片" in msg:
        return "media"
    if "复合题缺少子题" in msg:
        return "qtype:9.empty_children"
    if "选项缺少平台 ID" in msg:  # before the plain "缺少平台 ID", which it contains
        return "missing_option_id"
    if "缺少平台 ID" in msg:
        return "missing_eid"
    if "题干为空" in msg:
        return "empty_stem"
    if "选项不足" in msg:
        return "bad_options"
    if "数据格式异常" in msg:
        return "bad_shape"
    if child_prefix:
        return "qtype:9.child:%s" % (tid if tid not in (None, "") else type(inner).__name__)
    return "qtype:%s" % tid if tid not in (None, "") else type(inner).__name__


def _platform_failure_class(exc):
    """transient for timeouts/5xx/429, protocol for a 4xx or an unreadable answer (PlatformResponseError)."""
    return getattr(exc, "failure_class", None) or "transient"


def _note_parse_failure(groups, reason_key, qno, qlabel, raw, message, replay, failure_class="adaptation"):
    """Keep one representative question per cause (reason_key), with every question number that hit it;
    at most MAX_SHARED_SCAN_FINDINGS causes per paper."""
    group = groups.get(reason_key)
    if group is None:
        if len(groups) >= MAX_SHARED_SCAN_FINDINGS:
            return
        groups[reason_key] = {"reason_key": reason_key, "qnos": [qno], "qlabels": [qlabel], "first_raw": raw,
                              "first_msg": message, "replay": replay, "failure_class": failure_class}
    elif qno not in group["qnos"]:
        group["qnos"].append(qno)
        group["qlabels"].append(qlabel)


def _grouped_findings(name, paper_kind, groups):
    """(findings, details): one finding per cause, naming all its questions, with the first one as evidence."""
    findings, details = [], []
    for group in groups.values():
        qnos = group["qnos"]
        prefix = group["qlabels"][0] if len(qnos) == 1 else "第 %s 题" % "、".join(qnos)
        detail = "%s：%s" % (prefix, group["first_msg"])
        details.append(detail)
        findings.append(make_finding(
            "paper_error",
            name=name,
            kind=paper_kind,
            detail=detail,
            reason_key=group["reason_key"],
            evidence=_question_evidence("parse_question", group["first_raw"], question_no="、".join(qnos),
                                        replay=group["replay"]),
        ))
    return findings, details


# 快速节奏：拿题、保存之间的停顿缩到四分之一（0.1–0.5 秒）。更快，也更可能触发滑块验证。
FAST_GAP = 0.25


class ZHSAnswerRunner:
    def __init__(self, client, ai_client, *, auto_submit, on_progress=None, sleep=time.sleep,
                 rng=None, heartbeat_interval=10, batch_size=5, max_workers=8,
                 cancel_event=None, memory=None, fast=False, fetch_images=None, allow_homework_images=True):
        self.client = client
        self.ai_client = ai_client
        self.auto_submit = auto_submit
        # The whole memory; run_paper() narrows self.memory to the paper's course.
        self.all_memory = memory
        self.memory = memory
        self.reused = 0
        self.capture = None
        self.ai_ok = 0
        self.ai_retries = 0
        self.guessed = 0
        self._stats_lock = threading.Lock()
        self.reporter = Reporter(on_progress)
        self.sleep = sleep
        # Replay restricts even homework to the exam parser's public formula tags.
        self.allow_homework_images = allow_homework_images
        self.fetch_images = fetch_images
        self.rng = rng or random.Random()
        self.gap = FAST_GAP if fast else 1  # scales the pauses between platform requests
        self.heartbeat_interval = heartbeat_interval
        self.batch_size = max(1, int(batch_size))
        self.max_workers = max(1, int(max_workers))
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self._course_name = ""
        self._heartbeat_stop = None
        self._heartbeat_thread = None
        self._heartbeat_error = None

    def _label(self, name):
        return "智慧树 · 课程「%s」· %s" % (self._course_name, name) if self._course_name else name

    # ------------------------------------------------------------------ 入口

    def run_paper(self, course, item, category):
        z = item.get("zhs") or {}
        cz = course.get("zhs") or {}
        self._course_name = course.get("courseName") or ""
        name = item.get("name") or "未命名试卷"
        kind = z.get("kind")
        # The questions of this paper as the platform sent them: the server files them with a 适配上报 so a
        # fix can be replayed against the whole paper (core/observability/runs.py).
        self.capture = None
        self.reused = 0
        self.ai_ok = 0
        self.ai_retries = 0
        self.guessed = 0
        # Answers are shared between the papers of one course, never across courses.
        self.memory = None if self.all_memory is None else Scoped(
            self.all_memory, "%s/%s" % (cz.get("kind"), cz.get("courseId") or cz.get("secret")))
        try:
            if kind == "ai_homework":
                return self._homework(z, cz, name)
            if kind == "ai_exam":
                return self._exam(z, cz, name)
            if kind in ("shared_homework", "shared_exam"):
                return self._shared(course, item, z, name, kind == "shared_exam")
        except KeyError as exc:
            return self._result(name, "error", "试卷缺少必要字段：%s" % exc, failure_class="protocol")
        except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
            raise
        except (PlatformUnavailable, requests.RequestException) as exc:
            return self._result(name, "error", "打开试卷失败：%s" % exc, failure_class=_platform_failure_class(exc))
        except ZHSApiError as exc:
            return self._result(name, "error", "打开试卷失败：%s" % exc, failure_class="protocol")
        except Exception as exc:
            # Opening the paper or reading its sheet failed: nothing was saved, so
            # this paper fails alone and the queue can continue.
            return self._result(name, "error", "打开试卷失败：%s" % exc)
        return self._result(name, "error", "不支持的智慧树试卷类型", failure_class="adaptation")

    def _homework(self, z, cz, name):
        course_id = z.get("courseId", cz.get("courseId"))
        knowledge_id = z["knowledgeId"]
        test_id = int(z["examTestId"])
        paper_id = int(z["paperId"])
        self.client.exam_open({
            "examTestId": test_id,
            "examPaperId": paper_id,
            "courseId": course_id,
        })
        sheet = self.client.exam_sheet(test_id, paper_id, all_parts=False)

        def save_one(entry, prepared, encoded):
            self.client.exam_save_answer({
                "recruitId": course_id,
                "examTestId": test_id,
                "examPaperId": paper_id,
                "questionId": entry["questionId"],
                "dataVos": None,
                "answer": JOIN.join(str(part) for part in encoded),
            })

        def submit():
            self.client.exam_submit({
                "examTestId": test_id,
                "courseId": course_id,
                "courseType": 8,
                "examPaperId": paper_id,
                "aiKnlowledgeId": knowledge_id,
            })

        def after_submit(questions, answers, outcome):
            correct = self._count_correct(test_id, paper_id, sheet, questions, answers,
                                          fill_sep=FILL_HOMEWORK, name=name)
            return {"paper": name, "status": "submitted", "correct": correct,
                    "total": len(sheet), "message": "答对 %d/%d 题" % (correct, len(sheet))}

        # Mastery keeps the best score and the platform reveals correct options after
        # submission, so image questions are attempted here and learned for next time.
        return self._run(name, test_id, paper_id, sheet, fill_sep=FILL_HOMEWORK,
                         save_one=save_one, submit=submit, after_submit=after_submit,
                         allow_images=self.allow_homework_images, paper_kind="作业")

    def _exam(self, z, cz, name):
        course_id = z.get("courseId", cz.get("courseId"))
        class_id = z.get("classId", cz.get("classId"))
        test_id = int(z["examTestId"])
        paper_id = int(z["examPaperId"])
        task_id = z.get("taskId")
        user_id = z.get("userId")
        self.client.ai_exam_pull_paper(course_id, class_id, test_id)
        self.client.exam_open({"examTestId": test_id, "courseId": course_id})
        sheet = self.client.exam_sheet(test_id, paper_id, all_parts=True)

        def item_of(entry, prepared, encoded):
            return {
                "recruitId": course_id,
                "examTestId": test_id,
                "examPaperId": paper_id,
                "questionId": entry["questionId"],
                "answer": JOIN.join(str(part) for part in encoded),
                "questionType": prepared["kind"],
                "dataVos": None,
            }

        def flush(batch):
            self.client.exam_save_batch({
                "examTestId": test_id,
                "examPaperId": paper_id,
                "recruitId": course_id,
                "answerList": batch,
            })

        def submit():
            self.client.exam_submit(
                {"examTestId": test_id, "recruitId": course_id, "examPaperId": paper_id},
                expect_body=False,
            )

        def after_submit(questions, answers, outcome):
            try:
                detail = self.client.ai_exam_detail({
                    "classId": class_id,
                    "courseId": course_id,
                    "examTestId": test_id,
                    "examPaperId": paper_id,
                    "examId": paper_id,
                    "studentId": user_id,
                    "taskId": task_id,
                    "taskType": None,
                })
            except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                raise
            except Exception as exc:
                logger.warning("%s：读取考试详情失败：%s", name, exc)
                detail = {}
            if detail.get("isLookAnswer") == 1 or detail.get("isAllowShowDetail") == 1:
                correct = self._count_correct(test_id, paper_id, sheet, questions, answers,
                                              fill_sep=FILL_EXAM, name=name)
                return {"paper": name, "status": "submitted", "correct": correct,
                        "total": len(sheet),
                        "message": "答对 %d/%d 题" % (correct, len(sheet))}
            return {"paper": name, "status": "submitted",
                    "message": "已交卷；平台未开放答案，成绩以平台为准"}

        return self._run(name, test_id, paper_id, sheet, fill_sep=FILL_EXAM,
                         save_one=None, item_of=item_of, flush=flush,
                         submit=submit, after_submit=after_submit, paper_kind="考试")

    # ------------------------------------------------------------ 共享课试卷

    def _shared(self, course, item, z, name, is_exam):
        zc = course.get("zhs") or {}
        recruit_id = z.get("recruitId", zc.get("recruitId"))
        course_id = z.get("courseId", zc.get("courseId"))
        exam_id = z["examId"]
        stu_exam_id = z["stuExamId"]
        # The catalog may be minutes old; re-check before opening the paper.
        entries = catalog_shared(self.client, course)
        current = next((entry for _, entry, _ in entries if entry.get("id") == item.get("id")), None)
        if current is None:
            return self._result(name, "error", "试卷已不在列表中，请刷新后重试")
        paper_kind = "考试" if is_exam else "作业"
        if current.get("_unavailable"):
            label, reason = current["_unavailable"][0], current["_unavailable"][1]
            return self._result(
                name, "error", reason,
                failure_class=_UNAVAILABLE_FAILURE_CLASS.get(label, "adaptation"),
            )

        self.client.shared_exam_sso()
        school = self.client.shared_school_id()
        redo = bool(current.get("_redo")) and not is_exam
        if redo:
            try:
                self.client.shared_redo_homework(recruit_id, exam_id, course_id)
            except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                raise
            except (PlatformUnavailable, requests.RequestException) as exc:
                return self._result(name, "error", "申请重做失败：%s" % exc, failure_class="transient")
            except Exception as exc:
                return self._result(name, "error", "申请重做失败：%s" % exc, failure_class="protocol")
            logger.info("%s：已申请重做（剩余 %s 次）", name, current.get("answerCount"))
        opener = self.client.shared_do_exam if is_exam else self.client.shared_do_homework
        try:
            rt = opener(recruit_id, exam_id, stu_exam_id, school, course_id)
        except ZHSApiError as exc:
            code = str(exc.message)
            if not is_exam or code not in DO_EXAM_REFUSED:
                raise
            return self._result(
                name, "error", DO_EXAM_REFUSED[code],
                failure_class=_DO_EXAM_REFUSED_CLASS.get(code, "protocol"),
            )
        try:
            parts = rt["examBase"]["workExamParts"]
        except (KeyError, TypeError):
            ev = {"stage": "open", "snapshot": snapshot(rt)} if isinstance(rt, dict) else {"stage": "open"}
            return self._result(
                name, "error", "试卷题目格式异常",
                failure_class="protocol",
                findings=[make_finding(
                    "paper_error",
                    name=name,
                    kind=paper_kind,
                    detail="试卷题目格式异常",
                    reason_key="paper_shape",
                    evidence=ev,
                )],
            )
        raw_sheet = []
        for part in parts or []:
            if isinstance(part, dict):
                raw_sheet.extend(q for q in (part.get("questionDtos") or []) if isinstance(q, dict))
        top_total = len(raw_sheet)
        if top_total == 0:
            return self._result(name, "error", "试卷题目为空", failure_class="adaptation")

        def save_one(entry, prepared, encoded):
            answer = (encoded[0] if prepared["kind"] == 3
                      else ",".join(str(part) for part in encoded))
            self.client.shared_save_answer({
                "examId": exam_id,
                "recruitId": recruit_id,
                "stuExamId": stu_exam_id,
                "eid": prepared["qid"],
                "schoolId": school,
                "deviceId": "",
                "examType": 1 if is_exam else "",
                "fromType": 3,
                "answer": answer,
                "dataIds": "",
                "questionType": prepared["kind"],
            }, recruit_id, exam=is_exam, captcha_vision=self.ai_client)

        def submit():
            if is_exam:
                rt = self.client.shared_submit_exam(recruit_id, exam_id, stu_exam_id, top_total) or {}
            else:
                rt = self.client.shared_submit_homework(recruit_id, exam_id, stu_exam_id, top_total) or {}
            score = rt.get("score")
            total_score = rt.get("totalScore")
            if score in (None, ""):
                message = "已交卷，成绩以平台为准"
            elif total_score in (None, ""):
                message = "已交卷，得分 %s" % score
            else:
                message = "已交卷，得分 %s/%s" % (score, total_score)
            return {"paper": name, "status": "submitted", "message": message}

        def after_submit(questions, answers, outcome):
            if not is_exam:
                self._remember_shared(recruit_id, stu_exam_id, exam_id, school, course_id,
                                      questions, answers, name)
            return outcome

        prepared_sheet, parse_error = self._prepare_shared_sheet(name, raw_sheet, paper_kind=paper_kind)
        if parse_error is not None:
            result = parse_error
        else:
            result = self._run(name, exam_id, stu_exam_id, prepared_sheet, fill_sep="/",
                               save_one=save_one, submit=submit, heartbeat=False,
                               preprepared=True, after_submit=after_submit, paper_kind=paper_kind)
        if redo and result.get("status") in ("error", "ai_error"):
            result["message"] = "%s（已消耗一次重做机会，未交卷；该作业已重置，再次选择它作答不会再消耗重做次数）" % result.get("message", "")
        return result

    @staticmethod
    def _parse_failure_extra(raw):
        if not isinstance(raw, dict):
            return ""
        qt = raw.get("questionType")
        qt_name = qt.get("name") if isinstance(qt, dict) else raw.get("questionTypeName")
        parts = []
        if qt_name:
            parts.append("题型名=%s" % qt_name)
        raw_stem = raw.get("name") if raw.get("name") not in (None, "") else raw.get("content")
        stem = " ".join(clean_html_text(str(raw_stem)).split()) if raw_stem not in (None, "") else ""
        if stem:
            if len(stem) > 60:
                stem = stem[:60] + "…"
            parts.append("题干=%s" % stem)
        parts.append("原始题目字段：%s" % summarize_fields(
            raw, keys=("id", "eid", "questionType", "questionTypeName", "typeName")))
        return " · " + " · ".join(parts)

    def _prepare_shared_sheet(self, name, raw_sheet, *, paper_kind=""):
        items = []
        groups = {}
        self.capture = {"parser": "zhs.shared", "questions": list(raw_sheet)}
        for index, raw in enumerate(raw_sheet, 1):
            try:
                items.extend(prepare_shared_items(raw))
                continue
            except _ChildParseError as exc:
                extra = self._parse_failure_extra(exc.child_raw)
                logger.warning("%s · 第 %d 题第 %d 小题解析失败：%s%s",
                               self._label(name), index, exc.child_index, exc.exc, extra)
                reason_key = _reason_key_for_parse_error(raw, exc)
                qno = "%d.%d" % (index, exc.child_index)
                qlabel = "第 %d 题第 %d 小题" % (index, exc.child_index)
                target_raw = exc.child_raw if isinstance(exc.child_raw, dict) else raw
                err_text = str(exc.exc)
            except Exception as exc:
                extra = self._parse_failure_extra(raw)
                logger.warning("%s · 第 %d 题解析失败：%s%s", self._label(name), index, exc, extra)
                reason_key = _reason_key_for_parse_error(raw, exc)
                qno = "%d" % index
                qlabel = "第 %d 题" % index
                target_raw = raw
                err_text = str(exc)

            # A child is replayed through its whole question.
            _note_parse_failure(groups, reason_key, qno, qlabel, target_raw, err_text,
                                {"parser": "zhs.shared", "question": raw})

        if not groups:
            return items, None

        findings, details = _grouped_findings(name, paper_kind, groups)
        return None, self._result(
            name,
            "error",
            "；".join(details),
            failure_class="adaptation",
            findings=findings,
        )

    # ------------------------------------------------------------------ 流程

    def _run(self, name, test_id, paper_id, sheet, *, fill_sep, save_one=None,
             item_of=None, flush=None, submit=None, after_submit=None,
             heartbeat=True, preprepared=False, allow_images=False, paper_kind=""):
        if not isinstance(sheet, list):
            return self._result(name, "error", "答题卡格式异常", failure_class="protocol")
        total = len(sheet)
        if total == 0:
            return self._result(name, "error", "答题卡为空", failure_class="adaptation")
        self.reused = 0
        self.ai_ok = 0
        self.ai_retries = 0
        self.guessed = 0
        self.reporter.questions(name, 0, total)
        logger.info("开始：%s（%d 题）", self._label(name), total)
        if heartbeat:
            self._start_heartbeat(test_id, paper_id)
        started_at = time.monotonic()
        summary_status = "error"
        summary_message = ""

        def finish(result):
            nonlocal summary_status, summary_message
            summary_status = result.get("status", "error")
            summary_message = result.get("message", "")
            return result

        try:
            # 1. 拿题：顺序请求平台，节奏不变。2. AI 作答：不碰平台，可并发，每拿到一题就开始答，
            # 不等整张卷读完。任何一题失败都不保存、不提交。
            questions = []

            def fetch_all():
                if preprepared:
                    for entry, prepared in sheet:
                        if self.cancel_event.is_set():
                            raise KeyboardInterrupt
                        self._raise_heartbeat_error()
                        questions.append((entry, prepared))
                        yield entry, prepared
                    return
                fetched = False
                captured = []
                self.capture = {"parser": "zhs.exam", "questions": captured, "allow_images": allow_images}
                # After the first question that can't be parsed the paper is not answered, but the rest is
                # still read (no AI) so one report names every problem in it, like the shared pre-scan.
                groups = {}
                stopped = ""
                for index, entry in enumerate(sheet, 1):
                    if self.cancel_event.is_set():
                        raise KeyboardInterrupt
                    self._raise_heartbeat_error()
                    if groups:
                        self.reporter.detail("%s · 有题目无法解析，继续检查其余题目 %d/%d" % (name, index, total))
                    raw = None
                    try:
                        if fetched:
                            self.sleep(self.rng.uniform(0.5, 1) * self.gap)
                        raw = self.client.exam_question(
                            test_id, paper_id, entry["questionId"], entry["version"])
                        fetched = True
                        captured.append(raw)
                        prepared = prepare(raw, allow_images)
                    except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                        raise
                    except Exception as exc:
                        if len(captured) < index:  # not even read: keep the numbers in step with the paper
                            captured.append(raw)
                        extra = self._parse_failure_extra(raw)
                        logger.warning("%s · 第 %d 题解析失败：%s%s", self._label(name), index, exc, extra)
                        if isinstance(exc, (PlatformUnavailable, requests.RequestException)):
                            if not groups:
                                raise _FetchFailed("第 %d 题：%s" % (index, exc),
                                                   failure_class=_platform_failure_class(exc)) from exc
                            stopped = "第 %d 题读取失败（%s），之后的题未检查" % (index, exc)
                            break
                        replay = ({"parser": "zhs.exam", "question": raw, "allow_images": allow_images}
                                  if isinstance(raw, dict) else None)
                        if isinstance(exc, ZHSApiError):
                            reason_key, failure_class = "http_shape", "protocol"
                        else:
                            reason_key, failure_class = _reason_key_for_parse_error(raw, exc), "adaptation"
                        _note_parse_failure(groups, reason_key, str(index), "第 %d 题" % index, raw, str(exc),
                                            replay, failure_class)
                        continue
                    if groups:
                        continue
                    questions.append((entry, prepared))
                    yield entry, prepared
                if groups:
                    findings, details = _grouped_findings(name, paper_kind, groups)
                    classes = {group["failure_class"] for group in groups.values()}
                    raise _FetchFailed("；".join(details + ([stopped] if stopped else [])),
                                       failure_class="adaptation" if "adaptation" in classes else "protocol",
                                       findings=findings)

            try:
                answers, failure = self._ask_all(name, fetch_all(), fill_sep, total)
            except _FetchFailed as exc:
                return finish(self._result(
                    name, "error", str(exc),
                    failure_class=exc.failure_class,
                    findings=exc.findings,
                ))
            if failure is not None:
                return finish(failure)

            # 3. 保存：顺序执行平台请求。
            batch = []
            saved_any = False
            for index, (entry, prepared) in enumerate(questions, 1):
                if self.cancel_event.is_set():
                    raise KeyboardInterrupt
                self._raise_heartbeat_error()
                self.reporter.detail("%s · 保存答案 %d/%d" % (name, index, total))
                try:
                    if save_one is not None:
                        if saved_any:
                            self.sleep(self.rng.uniform(1, 2) * self.gap)
                        save_one(entry, prepared, answers[index - 1])
                        saved_any = True
                    else:
                        batch.append(item_of(entry, prepared, answers[index - 1]))
                        if len(batch) >= self.batch_size:
                            if saved_any:
                                self.sleep(self.rng.uniform(1, 2) * self.gap)
                            flush(batch)
                            batch = []
                            saved_any = True
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    return finish(self._save_failure_result(
                        name, paper_kind, "第 %d 题保存失败：%s" % (index, exc), exc,
                        question_no=str(index), prepared=prepared,
                    ))
            if batch:
                try:
                    if saved_any:
                        self.sleep(self.rng.uniform(1, 2) * self.gap)
                    flush(batch)
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    return finish(self._save_failure_result(
                        name, paper_kind, "保存答案失败：%s" % exc, exc,
                    ))
            logger.info("%s：已保存 %d 题答案", name, total)

            if not self.auto_submit:
                result = self._result(name, "preview", "答案已保存，未交卷")
            else:
                try:
                    outcome = submit()
                except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                    raise
                except (PlatformUnavailable, requests.RequestException) as exc:
                    # Never resubmit: a duplicate attempt is worse than an unknown result.
                    self.reporter.detail("%s · 提交请求失败" % name)
                    return finish(self._result(
                        name, "submission_unknown",
                        "提交结果未知，请到平台核对；未重试",
                        failure_class=_platform_failure_class(exc),
                    ))
                except Exception:
                    self.reporter.detail("%s · 提交请求失败" % name)
                    return finish(self._result(
                        name, "submission_unknown",
                        "提交结果未知，请到平台核对；未重试",
                        failure_class="protocol",
                        findings=[make_finding(
                            "paper_unknown",
                            name=name,
                            kind=paper_kind,
                            detail="提交结果未知，请到平台核对；未重试",
                            reason_key="submit_rejected",
                            evidence={"stage": "submit"},
                        )],
                    ))
                if after_submit is not None:
                    result = after_submit(questions, answers, outcome)
                else:
                    result = outcome or self._result(name, "submitted", "已交卷")
            if self.reused and result.get("status") in ("submitted", "preview"):
                result["message"] = "%s（复用已确认答案 %d 题）" % (
                    result.get("message", ""), self.reused)
            logger.info("%s：%s", name, result.get("message", ""))
            return finish(result)
        except (CaptchaRequired, StudyTimeLimit) as exc:
            summary_status = "waiting"
            summary_message = str(exc)
            raise
        except AuthenticationExpired as exc:
            summary_status = "error"
            summary_message = str(exc)
            raise
        except KeyboardInterrupt:
            summary_status = "cancelled"
            summary_message = "任务已取消"
            raise
        finally:
            self._stop_heartbeat()
            record_paper_summary(
                logger,
                platform="智慧树",
                course=self._course_name or "未知课程",
                paper=name,
                status=summary_status,
                total=total,
                reused=self.reused,
                ai_ok=self.ai_ok,
                ai_retries=self.ai_retries,
                guessed=self.guessed,
                elapsed_s=time.monotonic() - started_at,
                message=summary_message,
            )

    def _ask_all(self, name, questions, fill_sep, total=None):
        """Answer questions concurrently, each as soon as it arrives; keep results in question order.
        `questions` may be a generator reading them one by one: the AI works on the first ones while the
        rest are still being read. Once one fails, the rest are neither read nor answered."""
        total = len(questions) if total is None else total
        answers = [None] * total
        titles = {}
        failures = {}
        reused = 0
        ai_ok = 0
        guessed = 0

        def solve(index, prepared, stop):
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            if stop.is_set():
                raise _Skipped()
            pictures = None
            if prepared.get("require_images"):
                pictures = (self.fetch_images or download_images)(prepared["images"])
                available = {name for name, mime, data in pictures or () if _complete_formula_png(mime, data)}
                if available != set(prepared["images"]):
                    raise _FetchFailed("未能读取全部公式图片，需要人工处理", failure_class="transient")
            encoded, from_memory = self._recall(prepared, fill_sep)
            if encoded is not None:
                logger.info("%s · 复用已确认答案 %d/%d", name, index + 1, total)
                return encoded, from_memory, False
            encoded, is_guessed = self._solve(prepared, fill_sep, stop, pictures)
            return encoded, False, is_guessed

        # Queued work is skipped through this flag rather than Future.cancel():
        # as_completed never wakes for futures cancelled by executor.shutdown.
        stop = threading.Event()
        control_error = None
        completed = 0
        futures = {}

        def collect(future):
            nonlocal control_error, completed, reused, ai_ok, guessed
            index = futures.pop(future)
            try:
                encoded, from_memory, is_guessed = future.result()
            except _Skipped:
                return
            except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt) as exc:
                control_error = control_error or exc
                stop.set()
                return
            except Exception as exc:
                failures[index] = exc
                stop.set()
                return
            if self.cancel_event.is_set() or self._heartbeat_error is not None:
                stop.set()
            answers[index] = encoded
            completed += 1
            if from_memory:
                reused += 1
            elif is_guessed:
                guessed += 1
            else:
                ai_ok += 1
            self.reporter.questions(name, completed, total)
            if not from_memory:
                logger.info("%s · AI 作答 %d/%d：%s", name, index + 1, total, titles[index][:40])

        executor = ThreadPoolExecutor(max_workers=max(1, min(self.max_workers, total)),
                                      thread_name_prefix=child_thread_name('zhs-answer'))
        finished = False
        try:
            for index, (_, prepared) in enumerate(questions):
                titles[index] = prepared["public"]["title"]
                futures[executor.submit(solve, index, prepared, stop)] = index
                for future in [f for f in futures if f.done()]:
                    collect(future)
                if stop.is_set():
                    break
            for future in as_completed(list(futures)):
                collect(future)
            finished = True
        finally:
            if not finished:
                # Reading the paper failed: queued answers are skipped, running ones dropped without waiting.
                stop.set()
            executor.shutdown(wait=finished)
            self.reused = reused
            self.ai_ok = ai_ok
            self.guessed = guessed
        if self._heartbeat_error is not None:
            control_error, self._heartbeat_error = self._heartbeat_error, None
        if control_error is None and self.cancel_event.is_set():
            control_error = KeyboardInterrupt()
        if control_error is not None:
            raise control_error
        if failures:
            index = min(failures)
            exc = failures[index]
            status = "ai_error" if isinstance(exc, AIError) else "error"
            failure_class = "ai" if (isinstance(exc, AIError) or str(exc) == "AI 返回的答案格式不符") else None
            if isinstance(exc, _FetchFailed):
                failure_class = exc.failure_class
            return answers, self._result(
                name, status, "第 %d 题：%s" % (index + 1, exc),
                failure_class=failure_class,
            )
        return answers, None

    def _recall(self, prepared, fill_sep):
        """(encoded answer, whether it came from a confirmed-correct entry)."""
        if self.memory is None:
            return None, False
        try:
            remembered = self.memory.lookup(prepared)
        except Exception as exc:
            logger.warning("读取本机答案记忆失败：%s", exc)
            return None, False
        if remembered.get("correct"):
            encoded = _reuse(prepared, remembered["correct"], fill_sep)
            if encoded is not None:
                return encoded, True
        encoded = _exclude_single(prepared, remembered.get("wrong") or [], fill_sep)
        return encoded, False

    def _solve(self, prepared, fill_sep, stop, images=None):
        if self.cancel_event.is_set():
            raise KeyboardInterrupt
        if stop.is_set():
            raise _Skipped()
        public = prepared["public"]
        wrong = self._wrong(prepared)
        hint = _wrong_hint(prepared, wrong) if wrong else ""
        if hint:
            public = dict(public)
            public["context"] = (public["context"] + "\n" + hint
                                 if public.get("context") else hint)
        if images is None and prepared.get("images"):
            images = (self.fetch_images or download_images)(prepared["images"])
        attempts = 2 if prepared.get("require_images") else 3
        for attempt in range(attempts):
            if self.cancel_event.is_set():
                raise KeyboardInterrupt
            if stop.is_set():
                raise _Skipped()
            if attempt > 0:
                with self._stats_lock:
                    self.ai_retries += 1
            # 第一次没给出可用答案（没把握答了 null，或格式不对），后两次要它必须给出最可能的答案。
            if attempt == 1:
                retry_rule = FORMULA_RETRY_RULE if prepared.get("require_images") else GUESS_RULE
                public = dict(public, context="\n".join(filter(None, [public.get("context"), retry_rule])))
            answer = self._ask(public, images).get("answer")
            if prepared.get("require_images") and answer is None:
                logger.warning("公式题 AI 返回空答案（第 %s 次）", attempt + 1)
            try:
                encoded = encode(prepared, answer, fill_sep=fill_sep)
            except ValueError:
                continue
            texts = _answer_texts(prepared, answer)
            if wrong and texts and any(_same_answer(prepared, texts, combo) for combo in wrong):
                continue
            return encoded, False
        if prepared.get("require_images"):
            raise AIError("AI 未能给出有效的公式题答案，需要人工处理")
        # Still nothing (an image it cannot see, a rule only the school knows): a random untried
        # option. A blank holds back the whole paper; a guess may score, and the memory of
        # wrong ones converges over redos.
        if prepared["kind"] in (1, 2, 14):
            remaining = _untried_single(prepared, wrong)
            if remaining:
                choice = self.rng.choice(remaining)
                logger.info("AI 无法作答，随机选择未试过的选项 %s：%s",
                            choice["label"], prepared["public"]["title"][:40])
                label = [choice["label"]] if prepared["kind"] == 2 else choice["label"]
                return encode(prepared, label, fill_sep=fill_sep), True
        raise ValueError("AI 返回的答案格式不符")

    def _wrong(self, prepared):
        if self.memory is None:
            return []
        try:
            return self.memory.lookup(prepared).get("wrong") or []
        except Exception as exc:
            logger.warning("读取本机答案记忆失败：%s", exc)
            return []

    def _ask(self, public, images=None):
        attempts = 0
        while True:
            try:
                reply = (self.ai_client.answer(public, images=images) if images
                         else self.ai_client.answer(public))
            except (AITransientServiceError, AIResponseError) as exc:
                if attempts >= 2:
                    raise
                attempts += 1
                with self._stats_lock:
                    self.ai_retries += 1
                if isinstance(exc, AIResponseError):
                    instruction = "请重新生成完整 JSON，explanation 用一句纯文本，避免公式转义。"
                    if instruction not in (public.get("context") or ""):
                        public = dict(public, context="\n".join(filter(None, [public.get("context"), instruction])))
                else:
                    self.sleep(2)
                continue
            if not isinstance(reply, dict):
                raise ValueError("AI 返回的答案格式不符")
            return reply

    def _count_correct(self, test_id, paper_id, sheet, questions, answers, *, fill_sep, name):
        correct = 0
        changed = False
        for index, entry in enumerate(sheet):
            try:
                raw = self.client.exam_question(
                    test_id, paper_id, entry["questionId"], entry["version"])
            except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
                raise
            except Exception as exc:
                logger.warning("回查第 %s 题失败：%s", entry.get("questionId"), exc)
                continue
            voices = (raw or {}).get("userAnswerVo") or []
            passed = bool(voices and isinstance(voices[0], dict)
                          and voices[0].get("isCorrect") == 1)
            if passed:
                correct += 1
            if self.memory is None or index >= len(questions) or index >= len(answers):
                continue
            try:
                changed |= self._remember_question(
                    questions[index][1], answers[index], raw or {}, passed, fill_sep)
            except Exception as exc:
                logger.warning("%s：更新答案记忆失败：%s", name, exc)
        if changed:
            self._save_memory(name)
        return correct

    def _remember_question(self, prepared, encoded, raw, passed, fill_sep):
        """Record what the platform marked right/wrong; returns whether memory changed."""
        changed = False
        submitted = _submitted_texts(prepared, encoded, fill_sep)
        if prepared["kind"] == 3:
            if submitted:
                self.memory.remember(prepared, submitted, passed)
                changed = True
            # After submission the platform reveals each blank's standard answer.
            blanks = sorted((option for option in raw.get("optionVos") or []
                             if isinstance(option, dict)), key=lambda option: option.get("sort") or 0)
            right = [clean_html_text(option.get("content") or "") for option in blanks]
            if (not passed and len(right) == prepared["blank_count"] and all(right)
                    and all(option.get("isCorrect") == 1 for option in blanks)):
                self.memory.remember_correct(prepared, right)
                changed = True
            return changed
        right = [clean_html_text(option.get("content") or "")
                 for option in (raw.get("optionVos") or [])
                 if isinstance(option, dict) and option.get("isCorrect") == 1]
        right = [text for text in right if text]
        if right:
            self.memory.remember_correct(prepared, right)
            changed = True
        elif submitted and passed:
            # Judgement options carry no isCorrect mark; a passing verdict is the proof.
            self.memory.remember_correct(prepared, submitted)
            changed = True
        if submitted and not passed:
            self.memory.remember(prepared, submitted, False)
            changed = True
        return changed

    def _remember_shared(self, recruit_id, stu_exam_id, exam_id, school, course_id,
                         questions, answers, name):
        if self.memory is None:
            return
        try:
            rt = self.client.shared_look_homework(recruit_id, stu_exam_id, exam_id,
                                                  school, course_id)
            rows = []
            for part in (rt or {}).get("examBase", {}).get("workExamParts") or []:
                if isinstance(part, dict):
                    rows.extend(q for q in (part.get("questionDtos") or [])
                                if isinstance(q, dict))
            if not rows:
                return
            items = []
            for row in rows:
                try:
                    expanded = prepare_shared_items(row, fallback_eid=True)
                except ValueError:
                    continue
                for leaf, prepared in expanded:
                    if leaf.get("id") not in (None, ""):
                        items.append((leaf, prepared))
            if not items:
                return
            ids = [leaf["id"] for leaf, _ in items]
            info = self.client.shared_answer_info(
                recruit_id, stu_exam_id, exam_id, school, course_id, question_ids=ids) or {}
            changed = False
            for leaf, prepared in items:
                entry = info.get(str(leaf["id"])) if isinstance(info, dict) else None
                if not isinstance(entry, dict):
                    continue
                texts = _shared_texts(prepared, entry, (leaf.get("questionOptions") or []))
                if not texts:
                    continue
                if str(entry.get("isCurrent")) == "1":
                    self.memory.remember_correct(prepared, texts)
                else:
                    self.memory.remember(prepared, texts, False)
                changed = True
            if changed:
                self._save_memory(name)
        except (CaptchaRequired, StudyTimeLimit, AuthenticationExpired, KeyboardInterrupt):
            raise
        except Exception as exc:
            logger.warning("%s：回查共享课作业答案失败：%s", name, exc)

    def _save_memory(self, name):
        try:
            self.memory.save()
        except Exception as exc:
            logger.warning("%s：保存答案记忆失败：%s", name, exc)

    def _save_failure_result(self, name, paper_kind, message, exc, *, question_no=None, prepared=None):
        if isinstance(exc, (PlatformUnavailable, requests.RequestException)):
            return self._result(name, "error", message, failure_class=_platform_failure_class(exc))
        evidence = {"stage": "save_answer"}
        if question_no:
            evidence["question_no"] = question_no
        if isinstance(prepared, dict):
            if prepared.get("kind") is not None:
                evidence["type_id"] = prepared["kind"]
            title = (prepared.get("public") or {}).get("title", "")
            if title:
                evidence["title"] = title
        finding = make_finding(
            "paper_error",
            name=name,
            kind=paper_kind,
            detail=message,
            reason_key="save_rejected",
            evidence=evidence,
        )
        return self._result(name, "error", message, failure_class="protocol", findings=[finding])

    def _result(self, name, status, message, *, failure_class=None, findings=None):
        result = {"paper": name, "status": status, "message": message}
        if failure_class:
            result["failure_class"] = failure_class
        if findings:
            result["findings"] = list(findings)
        if status not in ("submitted", "preview"):
            logger.warning("%s：%s（%s）", self._label(name), message, status)
        return result

    # ---------------------------------------------------------------- 心跳

    def _start_heartbeat(self, test_id, paper_id):
        self._heartbeat_stop = threading.Event()
        self._heartbeat_error = None
        interval = self.heartbeat_interval

        def beat():
            while not self._heartbeat_stop.wait(interval):
                try:
                    self.client.exam_heartbeat(test_id, paper_id, interval)
                except (CaptchaRequired, AuthenticationExpired) as exc:
                    self._heartbeat_error = exc
                    return
                except Exception:
                    continue

        self._heartbeat_thread = threading.Thread(target=beat, daemon=True, name=child_thread_name('heartbeat'))
        self._heartbeat_thread.start()

    def _stop_heartbeat(self):
        if self._heartbeat_stop is not None:
            self._heartbeat_stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=5)
        self._heartbeat_stop = None
        self._heartbeat_thread = None

    def _raise_heartbeat_error(self):
        error = self._heartbeat_error
        if error is not None:
            self._heartbeat_error = None
            raise error


# -------------------------------------------------------------------- 目录

def _knowledge_points(basic):
    points = []
    for theme in (basic or {}).get("cakeThemeList") or []:
        if isinstance(theme, dict):
            points.extend(theme.get("knowledgeList") or [])
    return [point for point in points if isinstance(point, dict)]


def catalog(client, course):
    kind = (course.get("zhs") or {}).get("kind")
    if kind == "shared":
        return catalog_shared(client, course)
    return catalog_ai(client, course)


def catalog_ai(client, course):
    """List knowledge-homework and exam papers for the AI course task picker."""
    z = course.get("zhs") or {}
    course_name = course.get("courseName") or "未知课程"
    course_id = z.get("courseId")
    class_id = z.get("classId")
    entries = []
    homework_failed = exam_failed = False

    try:
        basic = client.ai_course_basic(course_id, class_id)
        points = _knowledge_points(basic)
        blocked = threading.Event()  # after a captcha or a lapsed login the rest are not asked

        def read(point):
            if blocked.is_set():
                return None, None
            try:
                return client.ai_homework_info(course_id, class_id, point.get("knowledgeId")), None
            except (CaptchaRequired, AuthenticationExpired):
                blocked.set()
                raise
            except Exception as exc:
                return None, exc

        # One request per knowledge point and a course has dozens: read them side by side, list them in order.
        with ThreadPoolExecutor(max(1, min(len(points), INTERACTIVE_WORKERS))) as pool:
            infos = list(pool.map(read, points))
        for point, (info, error) in zip(points, infos):
            knowledge_id = point.get("knowledgeId")
            knowledge_name = point.get("knowledgeName") or point.get("name") or "知识点"
            if error is not None:
                logger.warning("智慧树 · 课程「%s」· 跳过知识点 %s 的作业：%s", course_name, knowledge_name, error)
                continue
            test_id = _positive_int(info.get("examTestId"))
            paper_id = _positive_int(info.get("paperId"))
            if not test_id or not paper_id:
                logger.warning("智慧树 · 课程「%s」· 跳过缺少试卷标识的知识点：%s · 原始字段：%s",
                               course_name, knowledge_name, summarize_fields(info))
                continue
            score = info.get("highMasteryScore")
            best = nonnegative_number(score) or 0
            done = best > 0
            entry = {
                "id": "hw-%s-%s-%s" % (knowledge_id, test_id, paper_id),
                "name": "%s · 作业" % knowledge_name,
                "score": score,
                "_completion_status": "submitted" if done else "not_started",
                "zhs": {
                    "kind": "ai_homework",
                    "courseId": course_id,
                    "classId": class_id,
                    "knowledgeId": knowledge_id,
                    "examTestId": test_id,
                    "paperId": paper_id,
                },
            }
            # 掌握度只记最高分，作业可以一直重做、不限次数：满分的没必要再做，没满分的可以重做提分。
            if best >= 100:
                entry["_unavailable"] = ("已满分", "已满分。")
            elif done:
                entry["_redo"] = True
                entry["_hint"] = "重做只保留最高分（当前 %s 分）。" % score
            entries.append(entry)
    except (CaptchaRequired, AuthenticationExpired):
        raise
    except Exception as exc:
        homework_failed = True
        logger.warning("智慧树 · 课程「%s」· 读取智慧课程作业目录失败：%s", course_name, exc)

    try:
        tasks = client.ai_exam_tasks(course_id)
        for task in tasks:
            test_id = _positive_int(task.get("examTestId"))
            paper_id = _positive_int(task.get("examPaperId"))
            task_id = task.get("id")
            user_id = task.get("userId")
            if not test_id or not paper_id or task_id in (None, "") or user_id in (None, ""):
                logger.warning("智慧树 · 课程「%s」· 跳过缺少标识的考试任务：%s · 原始字段：%s",
                               course_name, task.get("taskName") or task_id, summarize_fields(task))
                continue
            item = {
                "id": "exam-%s-%s-%s" % (task_id, test_id, paper_id),
                "name": task.get("taskName") or "未命名考试",
                "startTime": task.get("startTime"),
                "endTime": task.get("endTime"),
                "zhs": {
                    "kind": "ai_exam",
                    "courseId": course_id,
                    "classId": class_id,
                    "examTestId": test_id,
                    "examPaperId": paper_id,
                    "taskId": task_id,
                    "userId": user_id,
                },
            }
            if "score" in task:
                item["score"] = task["score"]
            entries.append(item)
    except (CaptchaRequired, AuthenticationExpired):
        raise
    except Exception as exc:
        exam_failed = True
        logger.warning("智慧树 · 课程「%s」· 读取智慧课程考试目录失败：%s", course_name, exc)

    if homework_failed and exam_failed:
        raise PlatformUnavailable("智慧树试卷目录读取失败，请稍后重试")
    return [(course, item, 1 if item["zhs"]["kind"] == "ai_homework" else 2)
            for item in entries]


def _retry_counts(row):
    """(remaining redos, total redos) from backNum/isMarking, or None if unreadable."""
    total = nonnegative_number(row.get("backNum"))
    used = nonnegative_number(row.get("isMarking"))
    if total is None or total != int(total):
        return None
    used = 0 if used is None else used
    if used != int(used):
        return None
    return max(int(total) - int(used), 0), int(total)


def _is_full_score(row):
    score = nonnegative_number(row.get("score"))
    total = nonnegative_number(row.get("totalScore"))
    return score is not None and total is not None and score >= total


def _shared_homework_items(client, recruit_id, course_id):
    rows = client.shared_homework_list(recruit_id, course_id, 1)
    rows += client.shared_homework_list(recruit_id, course_id, 2)
    items = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        stu_exam_id = row.get("id")
        exam_id = row.get("examId")
        if stu_exam_id in (None, "") or exam_id in (None, ""):
            logger.warning("跳过缺少标识的共享课作业：%s", row.get("examName"))
            continue
        row_course = row.get("courseId")
        if row_course not in (None, "") and str(row_course) != str(course_id):
            logger.warning("跳过课程不符的共享课作业：%s", row.get("examName"))
            continue
        item = {
            "id": "shw-%s-%s" % (stu_exam_id, exam_id),
            "name": row.get("examName") or "未命名作业",
            "startTime": row.get("startTime"),
            "endTime": row.get("endDate"),
            "zhs": {"kind": "shared_homework", "recruitId": recruit_id,
                    "courseId": course_id, "stuExamId": stu_exam_id, "examId": exam_id},
        }
        if "score" in row:
            item["score"] = row["score"]
        retry = _retry_counts(row)
        if retry is not None:
            item["frequency"], item["answerCount"] = retry[1], retry[0]
        state = row.get("state")
        item["_completion_status"] = "submitted" if state == 4 else "not_started"
        if state == 4:
            if _is_full_score(row):
                item["_unavailable"] = ("已满分", "已满分。")
            elif retry is None or retry[0] <= 0:
                item["_unavailable"] = ("无重做次数", "重做次数已用完。")
            else:
                remaining = retry[0]
                item["zhs"]["redo"] = True
                item["_redo"] = True
                item["_hint"] = (
                    "重做成绩会覆盖当前成绩（当前 %s/%s），剩余重做 %d 次。"
                    % (row.get("score"), row.get("totalScore"), remaining))
        elif state not in (1, 4, 5):
            item["_unavailable"] = ("状态未知", "平台状态未知，请到网页核对。")
        items.append(item)
    return items


# doExam's msg when it will not open an exam, worded as the platform's own exam page words them (2026-11-25).
DO_EXAM_REFUSED = {
    "3": "智慧树说这场考试还没通过进入验证码（或已过期）。请重新作答这场考试，按提示输入验证码。",
    "4": "试卷已经交了，不能再打开。",
    "5": "智慧树取不到这场考试的开始、结束时间，请到平台网页核对。",
    "7": "这场考试的作答时间已经用完了。",
    "8": "智慧树说这份试卷不是考试，请到平台网页核对。",
}

# getSaveAnswerLockResult's state, as the platform's own exam list reads it before letting a student in
# (onlineexamh5new stuExamWeb, checked 2026-11-25): 1 go ahead, 2 picked for an identity check, 3 barred.
ANSWER_LOCK = {
    1: None,
    2: ("需要验证", "智慧树抽中你做身份验证：到平台网页点开这场考试，验证通过后回到这里会自动刷新。"),
    3: ("禁止考试", "智慧树显示你已被禁止考试，可到平台网页查看异常记录或申诉。"),
}


def _shared_exam_items(client, recruit_id, course_id, seen=()):
    # Platform's webExamList queries flag=1 (未提交) and flag=2 (已提交, which carries the score).
    rows = client.shared_exam_list(recruit_id, course_id, 1)
    rows += client.shared_exam_list(recruit_id, course_id, 2)
    items, seen = [], set(seen)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        stu_exam_id = row.get("id")
        exam_id = row.get("examId")
        if stu_exam_id in (None, "") or exam_id in (None, ""):
            logger.warning("跳过缺少标识的共享课考试：%s", row.get("examName"))
            continue
        key = (str(stu_exam_id), str(exam_id))
        if key in seen:
            continue
        seen.add(key)
        item = {
            "id": "sex-%s-%s" % (stu_exam_id, exam_id),
            "name": row.get("examName") or "未命名考试",
            "startTime": row.get("startTime"),
            "endTime": row.get("endDate"),
            "zhs": {"kind": "shared_exam", "recruitId": recruit_id,
                    "courseId": course_id, "stuExamId": stu_exam_id, "examId": exam_id},
        }
        # Make-up exams (parentId != None) show oneHundredPont on the platform's exam list.
        score = row.get("oneHundredPont") if row.get("parentId") not in (None, "") else row.get("score")
        if score in (None, "") and row.get("score") not in (None, ""):
            score = row.get("score")
        if score not in (None, ""):
            item["score"] = score
        state = row.get("state")
        if state in (3, 4):
            item["_completion_status"] = "submitted"
            item["_unavailable"] = (
                "已提交", "考试已提交，等待平台公布成绩。" if state == 3 and "score" not in item else "考试已提交。")
            items.append(item)
            continue
        item["_captcha"] = True  # entered with the platform's picture code each time, see ZHSApi.shared_exam_captcha
        starting = not row.get("studentStartTime") and state != 2
        remain = _positive_int(row.get("faStudentExamRemainCount"))
        # What exam_entry_check needs from the row: whether this entry starts the exam, and the platform's own flags.
        item["_entry"] = {"start": starting, "remain": remain, "parentId": row.get("parentId"),
                          "reviewType": row.get("reviewType")}
        if remain <= 0:
            item["_unavailable"] = ("无剩余次数", "考试剩余次数不足或未知。")
        elif starting and not task_availability(item, 2).available:
            pass  # before its window opens or after it closes: task_availability says which
        else:
            try:
                lock = client.shared_answer_lock(exam_id, recruit_id)
            except (CaptchaRequired, AuthenticationExpired):
                raise
            except Exception as exc:
                logger.warning("%s：查询答案锁失败：%s", item["name"], exc)
                item["_unavailable"] = ("状态未知", "答案锁状态查询失败，请刷新重试。")
            else:
                blocked = ANSWER_LOCK.get(lock, ("状态未知", "平台的答题状态未知（%s），请到网页核对。" % lock))
                if blocked:
                    item["_unavailable"] = blocked
                    item["_waiting"] = lock == 2
                elif starting:
                    # Started from here with the picture code, as the platform's page starts it; the page reads
                    # the list again on coming back, in case it was started on the platform instead.
                    item["_start"] = True
                    item["_waiting"] = True
                    item["_hint"] = "还没开考：作答前输入验证码就会开考，开考后开始计时、用掉一次考试机会。"
        items.append(item)
    return items


class EntryCheck(NamedTuple):
    blocked: str = ""
    warning: str = ""
    location: bool = False


def exam_entry_check(client, item):
    """Walk the checks the platform's exam list makes before it shows the entry picture code, in its order:
    exception record, time left, study progress (starting only), old exam system, location scan, face check.

    Returns EntryCheck(blocked, warning, location): blocked says why this exam cannot be entered here; location
    means the student must scan the platform's location QR in 知到 App before continuing to face check and the
    picture code; warning is a notice to show alongside either step.
    """
    z, entry = item["zhs"], item.get("_entry") or {}
    recruit_id, exam_id, course_id = z["recruitId"], z["examId"], z["courseId"]
    enter = "开考" if entry.get("start") else "进入考试"
    client.shared_exam_sso()
    school = client.shared_school_id()
    warning = ""
    action = client.shared_exception_action(recruit_id, school)
    status = action.get("examStatus" if entry.get("parentId") in (None, "") else "makeUpExamStatus")
    if str(status) == "2":  # the platform still lets them in, after this notice
        warning = "智慧树检测到这场考试有异常行为，已清空作答、退回重做；再被发现会直接 0 分。"
    elif str(status) != "1":
        return EntryCheck(blocked="智慧树把这场考试标成了异常（状态 %s），请到平台网页查看异常记录。" % status)
    if not client.shared_limit_time(exam_id, recruit_id):
        return EntryCheck(blocked="这场考试的作答时间已经结束，平台会在次日凌晨自动交卷。")
    if entry.get("start"):
        rule = client.shared_progress_rule(recruit_id, school)
        if str(rule.get("progress")) == "0":
            return EntryCheck(blocked="学校规定学习进度达到 %s%% 才能参加期末考试，你的进度还没达到。" % rule.get("progressRule"))
    if str(entry.get("reviewType")) == "1":
        return EntryCheck(blocked="这场考试在智慧树的旧版考试系统里，只能到平台网页%s。" % enter)
    if client.shared_location_on(course_id, recruit_id, school) and not client.shared_location_passed(course_id, exam_id):
        return EntryCheck(warning=warning, location=True)
    if client.shared_face_on(recruit_id, school):
        return EntryCheck(blocked="学校开了人脸识别，只能到平台网页%s。" % enter)
    return EntryCheck(warning=warning)


def catalog_shared(client, course):
    """List shared-course homework and exams with their reasons for being unusable."""
    z = course.get("zhs") or {}
    course_name = course.get("courseName") or "未知课程"
    recruit_id = z.get("recruitId")
    course_id = z.get("courseId")
    entries = []
    homework_failed = exam_failed = False

    client.shared_exam_sso()
    try:
        entries.extend(_shared_homework_items(client, recruit_id, course_id))
    except (CaptchaRequired, AuthenticationExpired):
        raise
    except Exception as exc:
        homework_failed = True
        logger.warning("智慧树 · 课程「%s」· 读取共享课作业目录失败：%s", course_name, exc)

    try:
        listed = {(str(e["zhs"]["stuExamId"]), str(e["zhs"]["examId"])) for e in entries}
        entries.extend(_shared_exam_items(client, recruit_id, course_id, listed))
    except (CaptchaRequired, AuthenticationExpired):
        raise
    except Exception as exc:
        exam_failed = True
        logger.warning("智慧树 · 课程「%s」· 读取共享课考试目录失败：%s", course_name, exc)

    if homework_failed and exam_failed:
        raise PlatformUnavailable("智慧树试卷目录读取失败，请稍后重试")
    return [(course, item, 1 if item["zhs"]["kind"] == "shared_homework" else 2)
            for item in entries]
