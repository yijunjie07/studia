"""Shared ICVE file metadata. Page counts cannot stand in for media seconds."""
import json
from typing import Optional

from core.task_metrics import nonnegative_number


MEDIA_TYPES = frozenset(
    "video 视频 m4v mp4 webm ogg flv avi wmv mov rm rmvb f4v mkv mpg mpeg 3gp ts "
    "audio 音频 mp3 wav m4a wma aac flac".split()
)


def file_of(raw, *, unwrap=True) -> dict:
    """The platform also wraps the file in JSON text or a one-element list."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if unwrap and isinstance(raw, list):
        raw = raw[0] if raw else None
    return raw if isinstance(raw, dict) else {}


def media_seconds(duration_parser, *sources) -> Optional[int]:
    for field in ("duration", "videoTime"):
        for source in sources:
            value = source.get(field)
            if value is None:
                continue
            seconds = duration_parser(value)
            if seconds and seconds > 0:
                return int(seconds)
    return None


def page_total(*sources) -> Optional[int]:
    for source in sources:
        for key in ("page_count", "pageCount"):
            value = nonnegative_number(source.get(key))
            if value and value == value.to_integral_value() and value <= 2**31 - 1:
                return int(value)
    return None


def courseware_total(node, strategy, duration_parser, mp3_duration, *, allow_short_url=False) -> Optional[int]:
    kind = str(node.get("fileType") or "").strip().lower()
    file = file_of(node.get("fileUrl"))
    if kind in MEDIA_TYPES or strategy == "audio":
        seconds = media_seconds(duration_parser, file, node)
        if seconds or strategy != "audio":
            return seconds
        # Keep the original MP3 lookup limited to the links used by each site.
        links = file_of(node.get("fileUrl"), unwrap=False)
        url = links.get("ossOriUrl") or (links.get("url") if allow_short_url else None)
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return duration_parser(mp3_duration(url)) or None
        return None
    if strategy == "instant" and kind != "ppt":
        return 1
    return page_total(file, node) or 1
