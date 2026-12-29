"""How each kind of 职教云 courseware is finished: the page counts seconds of a video, pages of a document, and
one for anything that is simply opened."""
import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from core.task_capabilities import PLATFORM_TIMEZONE

CONTAINERS = ("父节点", "子节点", "文件夹", "章", "节", "单元", "模块", "项目", "任务", "篇", "节点", "dir", "folder")
_TIMED = (("controlType", "fixedPublishTime"), ("topicControlType", "topicFixedPublishTime"),
          ("cellControlType", "cellFixedPublishTime"))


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
_TEXTBOOK = ZjyUnitRule("unsupported", label="数字教材请在平台学习")
_ARCHIVE = ZjyUnitRule("unsupported", label="压缩包请在平台下载")
_OTHER = ZjyUnitRule("unsupported", label="其他资源请在平台查看")
_FALLBACK = ZjyUnitRule("study", "instant", "未收录类型（兜底）", known=False)

# The page's own split by file extension (toPre), and the catalog's fileType words.
_KINDS = {
    _SECONDS: "video 视频 m4v mp4 flv avi wmv mov rm rmvb f4v audio 音频 mp3 wav m4a wma aac flac",
    _PAGES: "office word ppt pptx doc docx xls xlsx excel txt pdf 文档 文本",
    _INSTANT: "pic img image 图片 png jpeg jpg gif bmp 模型 3d fbx glb obj stl 3mf amf dae ply hep5 ziph html htm "
              "链接 外链 link linkurl url",
    _ATTACHMENTS: "知识点讲解 图文",
    _ANSWERED: "作业 测验 考试 讨论",
    _TEXTBOOK: "szjc",
    _ARCHIVE: "压缩包",
}
RULES = {word: rule for rule, words in _KINDS.items() for word in words.split()}


def is_container(node: Dict[str, Any]) -> bool:
    """Only probe directory rows. Some file and activity rows also carry isLeaf=0."""
    kind = str(node.get("fileType") or "").strip().lower()
    if node.get("examId") or resolve_zjy_rule(kind) in (_ATTACHMENTS, _ANSWERED):
        return False
    has_file = node.get("fileUrl") or node.get("linkUrl")
    if kind in CONTAINERS and not (has_file and node.get("isLeaf") in (1, "1")):
        return True
    return node.get("isLeaf") in (0, "0") and not has_file


def resolve_zjy_rule(file_type: Optional[str], raw: Any = None) -> ZjyUnitRule:
    """The rule for one courseware; `raw` is its file. A 虚拟仿真 says nothing about how it is learned (it may be a
    plain video), nor does a type not seen before: those go by the file itself."""
    kind = str(file_type or "").strip().lower()
    if kind in ("exam", "homework"):
        return _ANSWERED
    if kind in ("other", "其他", "其它"):
        return _OTHER
    if kind in RULES:
        return RULES[kind]
    by_file = RULES.get(str(file_of(raw).get("url") or "").rsplit(".", 1)[-1].lower())
    if kind == "虚拟仿真":
        return by_file or _INSTANT
    return replace(by_file, label=_FALLBACK.label, known=False) if by_file else _FALLBACK


def opens_at(node: Dict[str, Any], now: Optional[datetime] = None) -> str:
    """When a chapter or courseware the teacher timed opens; empty once it is open. The page checks all three levels."""
    now = (now or datetime.now(PLATFORM_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")
    times = [str(node.get(time) or "") for control, time in _TIMED if str(node.get(control)) == "2"]
    return max([time for time in times if time > now], default="")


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
               duration_parser: Callable[[Any], int], *, pptx_pages: Optional[Callable[[str], int]] = None) -> int:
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
    if rule.strategy == "pages" and pptx_pages and file.get("ossOriUrl"):
        total = pptx_pages(str(file["ossOriUrl"]))
        if total > 0:
            return total
    raise RuntimeError("平台没有给出%s" % ("时长" if rule.strategy == "seconds" else "页数，未能从原文件确认"))
