"""Task card classification and the M1 study actions. Unknown types are deliberately not guessable."""
import re

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.exam_errors import PlatformRefusal
from cx.api import CxCaptchaRequired

# Study counts as real viewing: one speed, the interval the card asks for, cancellable waits.
FALLBACK_REPORT_INTERVAL = 60
MAX_REPORT_INTERVAL = 600
AUDIO_MODULE = "insertaudio"

KINDS = {"video": "video", "audio": "video", "document": "document", "workid": "work",
         "read": "read", "book": "book"}
SKIPPED = {"live", "vote", "questionnaire", "insertdocument"}
KNOWN = frozenset(KINDS) | SKIPPED


def card_kind(card):
    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
    if prop.get("bookname"):
        return "book"
    if card.get("type") == "read" and prop.get("read"):
        return "skipped"
    return KINDS.get(card.get("type"), "unknown")


def card_state(card):
    """Cards without a visible job are attachments, not tasks waiting to be learned."""
    if card.get("job") is False:
        return "excluded"
    kind = card_kind(card)
    if card.get("type") in SKIPPED or kind == "skipped":
        return "skipped"
    if kind == "unknown":
        return "unknown"
    if card.get("isPassed") is True:
        return "done"
    return "queued"


def card_dtype(card):
    """Audio cards look like video cards and only differ in property.module."""
    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
    return "Audio" if prop.get("module") == AUDIO_MODULE else "Video"


def _verified(result, client, course, job):
    """A write the answer cannot confirm is only worth an unverified note, never a second write."""
    if isinstance(result, dict) and result.get("isPassed") is True:
        return True
    try:
        return client.unit_passed(course, job) is True
    except (AuthenticationExpired, RequestRateLimited, CxCaptchaRequired, PlatformRefusal):
        raise
    except Exception:
        return False


def _send(client, course, job, playing_time, dtype, isdrag, rt):
    """One report; an unclear answer is rechecked, never followed by another report."""
    try:
        result = client.video_progress(course, job, job["dtoken"], playing_time, dtype, isdrag, rt)
    except (AuthenticationExpired, RequestRateLimited, CxCaptchaRequired, PlatformRefusal):
        raise
    except Exception:
        return "unverified"
    if isinstance(result, dict) and result.get("isPassed") is True:
        return True
    return False


def _video_rt(job):
    """Doc §4.5: only the documented 0.9/1 speeds; an odd card value falls back to otherInfo."""
    prop = job.get("property") if isinstance(job.get("property"), dict) else {}
    rt = str(prop["rt"]) if prop.get("rt") in ("0.9", "1", 0.9, 1) else None
    if rt in ("0.9", "1"):
        return rt
    match = re.search(r"-rt_([1d])", str(job.get("otherInfo") or ""))
    return "0.9" if match and match.group(1) == "d" else "1" if match else "0.9"


def handle_video(client, course, job, cancel_event):
    """Report at real playback speed; every wait is cancellable and none is faked."""
    status = client.video_status(job["objectId"])
    duration = int(status.get("duration") or job.get("duration") or 0)
    interval = int(job.get("reportTimeInterval") or FALLBACK_REPORT_INTERVAL)
    interval = max(1, min(interval, MAX_REPORT_INTERVAL))
    job["duration"] = duration
    job["dtoken"] = status["dtoken"]
    playing = int(int(job.get("playTime") or 0) / 1000)
    dtype = card_dtype(job)
    rt = _video_rt(job)

    if playing < duration:
        outcome = _send(client, course, job, playing, dtype, 3, rt)
        if outcome is True:
            return True
        if outcome == "unverified":
            return _verified(None, client, course, job)
        while playing < duration and not cancel_event.is_set():
            if cancel_event.wait(min(interval, duration - playing)):
                return "cancelled"
            playing = min(duration, playing + interval)
            isdrag = 4 if playing >= duration else 0
            outcome = _send(client, course, job, playing, dtype, isdrag, rt)
            if outcome is True:
                return True
            if outcome == "unverified":
                return _verified(None, client, course, job)
    return _verified(None, client, course, job)


def _complete_unclear(complete, client, course, job, knowledge, jtoken):
    """Like a video report: a lost answer is worth one read-back, never another write (§6.3)."""
    try:
        result = complete(course, job, knowledge, jtoken)
    except (AuthenticationExpired, RequestRateLimited, CxCaptchaRequired, PlatformRefusal):
        raise
    except Exception:
        return _verified(None, client, course, job)
    return _verified(result, client, course, job)


def handle_document(client, course, job, knowledge, jtoken):
    return _complete_unclear(client.complete_document, client, course, job, knowledge, jtoken)


def handle_read(client, course, job, knowledge, jtoken):
    return _complete_unclear(client.complete_read, client, course, job, knowledge, jtoken)


def handle_book(client, course, job, knowledge, jtoken):
    return _complete_unclear(client.complete_book, client, course, job, knowledge, jtoken)
