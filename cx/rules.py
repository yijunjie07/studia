"""Task card classification and the M1 study actions. Unknown types are deliberately not guessable."""
import re

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.exam_errors import PlatformRefusal
from cx.api import CxCaptchaRequired

# Study counts as real viewing: one speed, the interval the card asks for, cancellable waits.
FALLBACK_REPORT_INTERVAL = 60
MAX_REPORT_INTERVAL = 600
# A lost heartbeat is not a lost video: the next one carries a later playing time, as a browser's player
# would send. Only this many unclear reports in a row end the video (seen live 2026-12-10: one dropped
# connection mid-video used to abandon all of it).
MAX_UNCLEAR_REPORTS = 3
AUDIO_MODULE = "insertaudio"

KINDS = {"video": "video", "audio": "video", "document": "document", "workid": "work",
         "read": "read", "book": "book"}
SKIPPED = {"live", "vote", "questionnaire", "insertdocument"}
KNOWN = frozenset(KINDS) | SKIPPED
# Pictures placed in a chapter's text: a jobid, but no type and no job mark (seen 2026-12-12, 形势与政策
# mind maps). Page content, not task points.
CONTENT_MODULES = {"insertimage"}
# A discussion topic (seen 2026-12-13, 毛概): no type either. property.isJob says whether replying is a task point.
DISCUSSION_MODULE = "insertbbs"


def card_kind(card):
    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
    if prop.get("bookname"):
        return "book"
    if prop.get("module") == DISCUSSION_MODULE:
        return "discussion"
    if card.get("type") == "read" and prop.get("read"):
        return "skipped"
    return KINDS.get(card.get("type"), "unknown")


def card_state(card):
    """Cards without a visible job are attachments, not tasks waiting to be learned."""
    if card.get("job") is False:
        return "excluded"
    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
    if prop.get("module") in CONTENT_MODULES and not card.get("type") and card.get("job") is not True:
        return "excluded"
    kind = card_kind(card)
    if kind == "discussion" and card.get("job") is not True and prop.get("isJob") is not True:
        return "excluded"  # a topic to read, not to reply to
    # Even an unfamiliar task can be explicitly marked complete by the platform.
    if card.get("isPassed") is True:
        return "done"
    if card.get("type") in SKIPPED or kind == "skipped":
        return "skipped"
    if kind == "unknown":
        return "unknown"
    if card_passed(card):
        return "done"
    if kind == "discussion":
        return "skipped"  # replying isn't done for 学习通 yet: no reference client posts one, protocol unverified
    return "queued"


def card_passed(card):
    """Whether the platform counts this task point as done. On the real card page (seen 2026-12-10) a task
    still to do carries `"job": true`; once done that key is gone while its jobid stays, and no `isPassed`
    appears at all. `isPassed: true` (older pages, report answers) still counts."""
    if card.get("isPassed") is True:
        return True
    return bool(card.get("jobid")) and card.get("job") is not True


def card_dtype(card):
    """Audio cards look like video cards and only differ in property.module."""
    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
    return "Audio" if prop.get("module") == AUDIO_MODULE else "Video"


def _verified(result, client, course, job):
    """A write the answer cannot confirm is only worth an unverified note, never a second write."""
    if result is not None:
        if not isinstance(result, dict):
            return False
        status = result.get("status")
        acknowledged = result.get("isPassed") is True or status is True or str(status).lower() in {
            "true", "success", "ok", "200"
        }
        if not acknowledged:
            return False
    try:
        return client.unit_passed(course, job) is True
    except (AuthenticationExpired, RequestRateLimited, CxCaptchaRequired, PlatformRefusal):
        raise
    except Exception:
        return False


def _send(client, course, job, playing_time, dtype, isdrag, rt, log=None):
    """One report; an unclear answer is rechecked, never followed by another report."""
    try:
        result = client.video_progress(course, job, job["dtoken"], playing_time, dtype, isdrag, rt)
    except (AuthenticationExpired, RequestRateLimited, CxCaptchaRequired, PlatformRefusal):
        raise
    except Exception as exc:
        if log is not None:
            log.warning("进度上报（%d 秒）结果说不清：%s: %s", int(playing_time), type(exc).__name__, exc)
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


def handle_video(client, course, job, cancel_event, log=None):
    """Report at real playback speed; every wait is cancellable and none is faked."""
    status = client.video_status(job["objectId"], dtype=card_dtype(job))
    duration = int(status.get("duration") or job.get("duration") or 0)
    interval = int(job.get("reportTimeInterval") or FALLBACK_REPORT_INTERVAL)
    interval = max(1, min(interval, MAX_REPORT_INTERVAL))
    job["duration"] = duration
    job["dtoken"] = status["dtoken"]
    playing = int(int(job.get("playTime") or 0) / 1000)
    dtype = card_dtype(job)
    rt = _video_rt(job)
    if log is not None:
        log.info("时长 %d 秒，从 %d 秒播起，每 %d 秒上报一次", duration, playing, interval)

    if playing >= duration:
        return _verified(None, client, course, job)
    isdrag, unclear = 3, 0
    while True:
        outcome = _send(client, course, job, playing, dtype, isdrag, rt, log)
        if outcome is True:
            return True
        if outcome == "unverified":
            if _verified(None, client, course, job):
                return True
            unclear += 1
            if unclear >= MAX_UNCLEAR_REPORTS:
                return False
        else:
            unclear = 0
        if playing >= duration:
            break
        if cancel_event.wait(min(interval, duration - playing)):
            return "cancelled"
        playing = min(duration, playing + interval)
        isdrag = 4 if playing >= duration else 0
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
