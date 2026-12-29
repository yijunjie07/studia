"""Resource rules for 智慧职教资源库 (zyk.icve.com.cn)."""
import random
from dataclasses import dataclass
from typing import Any, Callable, Optional

from core.icve_courseware import MEDIA_TYPES, courseware_total
from core.task_metrics import nonnegative_number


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
    **dict.fromkeys(MEDIA_TYPES, _METADATA),
    # Only these types use the MP3 reader. AAC and other audio use metadata.
    "audio": _AUDIO,
    "音频": _AUDIO,
    "mp3": _AUDIO,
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
    key = str(file_type or "").strip()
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
        total = nonnegative_number(record.get("totalNum"))
        actual = nonnegative_number(record.get("actualNum"))
        return total is not None and total > 0 and actual is not None and actual >= total
    return False


def compute_study_total(
    node: dict,
    rule: ZykUnitRule,
    duration_parser: Callable[[Any], int],
    mp3_duration: Callable[[str], float],
    rng: Optional[random.Random] = None,
) -> Optional[int]:
    return courseware_total(node, rule.strategy, duration_parser, mp3_duration, allow_short_url=True)
