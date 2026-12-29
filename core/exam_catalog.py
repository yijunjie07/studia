"""Complete pagination for exam and course catalogs."""
from core.exam_errors import ExamError


def _as_total(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text and all("0" <= ch <= "9" for ch in text):
            return int(text)
    return None


def _find_total(payload):
    if not isinstance(payload, dict):
        return None
    total = _as_total(payload.get("total"))
    if total is not None:
        return total
    for key in ("data", "result"):
        if isinstance(payload.get(key), dict):
            total = _find_total(payload[key])
            if total is not None:
                return total
    return None


def collect_catalog(fetch_page, rows_of, row_key, page_size=100, max_pages=100):
    """Without a total, stop on a short page or keep a single page when page_size is None."""
    items, seen = [], set()
    total = None
    for page in range(1, max_pages + 1):
        payload = fetch_page(page)
        rows = rows_of(payload)
        page_total = _find_total(payload)
        if page == 1 and page_total is None and page_size is None:
            return rows
        if page_total is not None:
            if total is not None and page_total != total:
                raise ExamError("试卷列表总数前后不一致，停止处理")
            total = page_total

        fresh = []
        for row in rows:
            key = row_key(row)
            if key not in seen:
                seen.add(key)
                fresh.append(row)
        items.extend(fresh)

        if total is not None:
            if len(items) > total:
                raise ExamError("试卷列表数量与平台总数不符，停止处理")
            if len(items) == total:
                return items
            if not rows:
                raise ExamError("试卷列表提前返回空页，未读全目录")
            if not fresh:
                raise ExamError("试卷列表分页重复，停止处理")
            continue

        if rows and not fresh:
            raise ExamError("试卷列表分页重复，停止处理")
        if len(rows) < page_size:
            return items
    raise ExamError("试卷列表超过分页上限")
