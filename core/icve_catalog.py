"""Shared 智慧职教 course pagination and enrolment identity."""
from core.auth import PlatformUnavailable
from core.exam_catalog import collect_catalog
from core.exam_errors import ExamError


def offering_key(site, row):
    # A 职教云 enrolment can change id while retaining the same offering and class.
    offering = row.get("courseInfoId") or row.get("id") or row.get("openId") or row.get("courseId")
    if site == "mooc":
        offering = row.get("id") or offering
    return (site, str(row.get("courseId") or ""), str(offering or ""),
            str(row.get("classId") or row.get("className") or ""))


def paged_course_rows(client, site, page_size=9999, strict=None):
    """Read complete offerings before exposing a list or starting a standalone run."""
    options = {"page_size": page_size}
    if strict is not None:
        options["strict"] = strict

    def fetch(page):
        if page == 1:
            return client.my_course_list(**options)
        return client.my_course_list(page_num=page, **options)

    def checked_rows(payload):
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise PlatformUnavailable("课程列表读取失败，请稍后重试")
        return rows

    try:
        return collect_catalog(fetch, checked_rows, lambda row: offering_key(site, row), page_size=None)
    except ExamError as exc:
        raise PlatformUnavailable("课程分页未读全，请稍后重试") from exc
