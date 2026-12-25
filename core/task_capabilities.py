"""Task capabilities derived from the platform's catalog type, without API calls."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


PLATFORM_TIMEZONE = timezone(timedelta(hours=8))

_UNAVAILABLE_FAILURE_CLASS = {
    "暂不支持": "adaptation",
    "时间未知": "adaptation",
    "状态未知": "adaptation",
    "次数用完": "eligibility",
    "已归档": "eligibility",
    "未开始": "eligibility",
    "已截止": "eligibility",
    "已满分": "eligibility",
    "无重做次数": "eligibility",
    "无剩余次数": "eligibility",
    "已提交": "eligibility",
    "禁止考试": "eligibility",
    "需要验证": "risk",
}


@dataclass(frozen=True)
class TaskAvailability:
    available: bool
    label: str = ""
    reason: str = ""
    failure_class: str = ""


def _platform_time(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid catalog time")
    result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if result.tzinfo is None:
        result = result.replace(tzinfo=PLATFORM_TIMEZONE)
    return result.astimezone(PLATFORM_TIMEZONE)


def task_time_hint(item):
    """Present known dates without treating missing fields as a deadline."""
    try:
        start, end = (_platform_time(item.get(key)) for key in ("startTime", "endTime"))
    except ValueError:
        return "起止时间无法识别，请刷新或在平台核对。"
    if start is None and end is None:
        return ""
    return "北京时间：%s 至 %s" % (
        start.strftime("%Y-%m-%d %H:%M:%S") if start else "未设开始时间",
        end.strftime("%Y-%m-%d %H:%M:%S") if end else "未设截止时间")


def task_availability(item, category, *, now=None):
    """Use the catalog's opening state; never fetch a paper to classify it.

    Server -1/-2 remain authoritative until the catalog is refreshed. Local
    comparisons additionally catch tasks expiring while waiting in a queue.
    Naive platform timestamps are Beijing time, regardless of host timezone.
    """
    timing = _timing(item, now)
    closed = timing if timing and timing.label == "已截止" else None
    # Over is over: "do it on the platform" would send people to a paper nobody can open any more.
    if is_attachment_task(item, category):
        return closed or TaskAvailability(False, "暂不支持", "附件作业请在平台完成。", failure_class="adaptation")
    unavailable = item.get("_unavailable")
    if unavailable:
        label = unavailable[0]
        if closed and label == "暂不支持":
            return closed
        return TaskAvailability(
            False,
            label,
            unavailable[1],
            failure_class=_UNAVAILABLE_FAILURE_CLASS.get(label, "adaptation"),
        )
    if str(item.get("answerCount")) == "-1":  # the catalog's "no attempt left", for every category
        return TaskAvailability(False, "次数用完", "答题次数已用完。", failure_class="eligibility")
    return timing or TaskAvailability(True)


def _timing(item, now):
    """Why the paper's own dates keep it shut, or None while it is open."""
    server_label = {"-1": "未开始", "-2": "已截止"}.get(str(item.get("status")))
    if server_label:
        return TaskAvailability(
            False,
            server_label,
            server_label + "；" + (task_time_hint(item) or "请刷新或在平台核对开放时间。"),
            failure_class="eligibility",
        )
    try:
        start, end = (_platform_time(item.get(key)) for key in ("startTime", "endTime"))
        if start and end and start > end:
            raise ValueError("Reversed catalog window")
    except ValueError:
        return TaskAvailability(False, "时间未知", "起止时间无法识别，请刷新或在平台核对。", failure_class="adaptation")
    now = now or datetime.now(PLATFORM_TIMEZONE)
    if now.tzinfo is None:
        now = now.replace(tzinfo=PLATFORM_TIMEZONE)
    if start and now < start:
        return TaskAvailability(False, "未开始", "未开始；" + task_time_hint(item), failure_class="eligibility")
    if end and now > end:
        return TaskAvailability(False, "已截止", "已截止；" + task_time_hint(item), failure_class="eligibility")
    return None


def is_attachment_task(item, category):
    """The shared platform task card labels typeId=3 as attachment homework.

    This enum is independent of categoryId and questionSettingMethod. Source: the site's own
    SjCard component on the getExamListByStudent list (checked 2026-10-10) labels typeId 1 题库,
    3 附件作业, 4 数字教材. Unknown types retain existing behavior instead of guessing from names.
    """
    return item.get("typeId") in (3, "3")


def task_type_label(item, category):
    """Preserve ordinary category labels while identifying attachment tasks."""
    if is_attachment_task(item, category):
        return "附件作业"
    return {1: "作业", 2: "考试", 3: "测验"}.get(category, str(category))
