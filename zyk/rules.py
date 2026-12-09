"""Resource rules for 智慧职教资源库 (zyk.icve.com.cn)."""
import json
import random
from dataclasses import dataclass
from typing import Any, Callable, Optional


@dataclass(frozen=True)
class ZykUnitRule:
    action: str          # "study" | "answered" | "skip"
    strategy: str = ""   # "audio" | "instant" | "metadata" | "fallback"
    label: str = ""
    known: bool = True


_AUDIO = ZykUnitRule(action="study", strategy="audio", label="音频资源")
_INSTANT = ZykUnitRule(action="study", strategy="instant", label="即时完成资源")
_METADATA = ZykUnitRule(action="study", strategy="metadata", label="音视频/文档资源")
_ANSWERED = ZykUnitRule(action="answered", label="测验/作业/考试")
_FALLBACK = ZykUnitRule(action="study", strategy="fallback", label="未收录类型（兜底）", known=False)

ZYK_UNIT_RULES = {
    "video": _METADATA,
    "视频": _METADATA,
    "mp4": _METADATA,
    "webm": _METADATA,
    "ogg": _METADATA,
    "flv": _METADATA,
    "avi": _METADATA,
    "mov": _METADATA,
    "m4v": _METADATA,
    "audio": _AUDIO,
    "音频": _AUDIO,
    "mp3": _AUDIO,
    # aac/m4a/flac/wav 不是 MPEG Layer III，get_mp3_duration 读不对，改走元数据时长
    "wav": _METADATA,
    "m4a": _METADATA,
    "aac": _METADATA,
    "flac": _METADATA,
    "office": _METADATA,
    "word": _METADATA,
    "ppt": _METADATA,
    "pptx": _METADATA,
    "doc": _METADATA,
    "docx": _METADATA,
    "pdf": _METADATA,
    "文档": _METADATA,
    "文本": _METADATA,
    "pic": _INSTANT,
    "png": _INSTANT,
    "jpg": _INSTANT,
    "jpeg": _INSTANT,
    "gif": _INSTANT,
    "webp": _INSTANT,
    "bmp": _INSTANT,
    "svg": _INSTANT,
    "ziph": _INSTANT,
    "3D": _INSTANT,
    "3d": _INSTANT,
    "知识点讲解": _INSTANT,
    "图文": _INSTANT,
    "富文本": _INSTANT,
    "实训中心": _INSTANT,
    "虚拟仿真": _INSTANT,
    "zip": _INSTANT,
    "rar": _INSTANT,
    "7z": _INSTANT,
    "tar": _INSTANT,
    "下载资料": _INSTANT,
    "psd": _INSTANT,
    "ai": _INSTANT,
    "eps": _INSTANT,
    "cdr": _INSTANT,
    "xd": _INSTANT,
    "dwg": _INSTANT,
    "3ds": _INSTANT,
    "swf": _INSTANT,
    "flash": _INSTANT,
    "图片": _INSTANT,
    "链接": _INSTANT,
    "外链": _INSTANT,
    "微课": _INSTANT,
    "动画": _INSTANT,
    "作业": _ANSWERED,
    "测验": _ANSWERED,
    "考试": _ANSWERED,
    "讨论": _ANSWERED,
    "homework": _ANSWERED,
    "exam": _ANSWERED,
    "test": _ANSWERED,
}


def resolve_zyk_rule(file_type: Optional[str]) -> ZykUnitRule:
    key = (file_type or "").strip()
    if key in ZYK_UNIT_RULES:
        return ZYK_UNIT_RULES[key]
    low = key.lower()
    if low in ZYK_UNIT_RULES:
        return ZYK_UNIT_RULES[low]
    return _FALLBACK


def is_node_completed(node: dict) -> bool:
    if node.get("isStudy") in (1, "1", True) or node.get("studyStatus") in (1, "1"):
        return True
    record = node.get("studentStudyRecord")
    if isinstance(record, dict):
        if record.get("status") in (1, "1") or record.get("isComplete") in (1, "1", True):
            return True
        try:
            total = float(record.get("totalNum") or 0)
            actual = float(record.get("actualNum") or 0)
            if total > 0 and actual >= total:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _parse_file_url(raw_content: Any) -> Optional[dict]:
    if isinstance(raw_content, dict):
        return raw_content
    if isinstance(raw_content, str) and raw_content.strip():
        try:
            parsed = json.loads(raw_content)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def compute_study_total(
    node: dict,
    rule: ZykUnitRule,
    duration_parser: Callable[[Any], int],
    mp3_duration: Callable[[str], float],
    rng: Optional[random.Random] = None,
) -> int:
    chooser = rng or random
    if rule.strategy == "instant":
        return 1

    course_content = _parse_file_url(node.get("fileUrl"))
    if rule.strategy == "audio" and isinstance(course_content, dict):
        oss_url = course_content.get("ossOriUrl") or course_content.get("url")
        if oss_url and str(oss_url).startswith(("http://", "https://")):
            dur = int(mp3_duration(str(oss_url)))
            if dur > 0:
                return dur

    if isinstance(course_content, dict):
        duration = course_content.get("duration")
        if duration:
            parsed = duration_parser(duration)
            if parsed and parsed > 0:
                return int(parsed)
        page_count = course_content.get("page_count") or course_content.get("pageCount")
        if page_count:
            try:
                val = int(page_count)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass

    return chooser.randint(1, 5)
