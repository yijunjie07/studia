"""How each kind of 职教云 courseware is finished: the page counts seconds of a video, pages of a document, and
one for anything that is simply opened."""
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

CONTAINERS = ("父节点", "子节点", "文件夹")


@dataclass(frozen=True)
class ZjyUnitRule:
    action: str  # "study" | "answered" | "unsupported"
    strategy: str = ""  # "seconds" | "pages" | "instant" | "attachments"
    label: str = ""
    known: bool = True


_SECONDS = ZjyUnitRule("study", "seconds", "音视频")
_PAGES = ZjyUnitRule("study", "pages", "文档")
_INSTANT = ZjyUnitRule("study", "instant", "打开即完成")
_ATTACHMENTS = ZjyUnitRule("study", "attachments", "知识点讲解")
_ANSWERED = ZjyUnitRule("answered", label="在答题里")
_FALLBACK = ZjyUnitRule("study", "instant", "未收录类型（兜底）", known=False)

# The page's own split by file extension (toPre), and the catalog's fileType words.
_KINDS = {
    _SECONDS: "video 视频 m4v mp4 flv avi wmv mov rm rmvb f4v audio 音频 mp3 wav m4a wma aac flac",
    _PAGES: "office word ppt pptx doc docx xls xlsx excel txt pdf 文档 文本",
    _INSTANT: "pic img image 图片 png jpeg jpg gif bmp 模型 3d fbx glb obj stl 3mf amf dae ply hep5 ziph html htm "
              "链接 外链 link linkurl url",
    _ATTACHMENTS: "知识点讲解 图文",
    _ANSWERED: "作业 测验 考试 讨论",
}
RULES = {word: rule for rule, words in _KINDS.items() for word in words.split()}


def resolve_zjy_rule(file_type: Optional[str]) -> ZjyUnitRule:
    return RULES.get(str(file_type or "").strip().lower(), _FALLBACK)


def is_done(node: Dict[str, Any]) -> bool:
    try:
        return float(node.get("speed") or 0) >= 100
    except (TypeError, ValueError):
        return False


def file_of(raw: Any) -> Dict[str, Any]:
    """The courseware's file; the platform sends it as JSON text, now and then inside a list."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    return raw if isinstance(raw, dict) else {}


def file_total(rule: ZjyUnitRule, raw: Any, read_args: Callable[[str], Dict[str, Any]],
               duration_parser: Callable[[Any], int]) -> int:
    """How much there is to learn in one file. Raises when the platform does not say: a made-up total would leave
    the record on the platform out of proportion."""
    if rule.strategy == "instant":
        return 1
    file = file_of(raw)
    args = file
    for asked in (False, True):
        if asked:
            if not file.get("url"):
                break
            args = read_args(str(file["url"]))
        if rule.strategy == "seconds":
            total = duration_parser(args.get("duration")) if args.get("duration") else 0
        else:
            try:
                total = int(args.get("page_count") or args.get("pageCount") or 0)
            except (TypeError, ValueError):
                total = 0
        if total and total > 0:
            return int(total)
    raise RuntimeError("平台没有给出%s" % ("时长" if rule.strategy == "seconds" else "页数"))
