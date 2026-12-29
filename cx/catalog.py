"""Chapter cards shared by the Chaoxing study grid and chapter quizzes."""
import threading
from concurrent.futures import Future


_lock = threading.Lock()
_reads = {}


def shared_cache(client, cache):
    if cache is not None:
        return cache
    with _lock:
        if getattr(client, "_catalog_cache", None) is None:
            client._catalog_cache = {}
        return client._catalog_cache


def catalog_key(course):
    cid = course.get("courseId") or course.get("id")
    clazz = course.get("clazzId") or course.get("classId")
    return "%s:%s" % (cid, clazz) if clazz is not None else str(cid)


def load_catalog(client, course, cache):
    """The page preloads quizzes and units concurrently. Share only within this login and snapshot."""
    key = catalog_key(course)
    reading = (id(cache), key)
    with _lock:
        cached = cache.get(key)
        if cached is not None:
            return cached[0]
        pending = _reads.get(reading)
        if pending is None:
            _reads[reading] = future = Future()
    if pending is not None:
        return pending.result()
    try:
        groups = _read_chapters(client, course)
    except BaseException as exc:
        future.set_exception(exc)
        raise
    else:
        cache[key] = (groups,)
        future.set_result(groups)
        return groups
    finally:
        with _lock:
            del _reads[reading]


def _read_chapters(client, course):
    groups = []
    for group in client.chapters(course):
        entries = []
        for chapter in group.get("chapters", ()):
            if not chapter.get("id"):
                continue
            if chapter.get("locked"):
                entries.append((chapter, {}, []))
            else:
                defaults, cards = client.cards_for(course, chapter)
                entries.append((chapter, defaults, cards))
        groups.append({"name": group.get("name") or "章节", "chapters": entries})
    return groups


def newly_opened(client, course, cache, cancel):
    """Check only locked chapters from this run, preserving their original order across groups."""
    key = catalog_key(course)
    previous, = cache[key]
    available = {str(chapter["id"]): chapter for group in client.chapters(course)
                 for chapter in group.get("chapters", ())
                 if chapter.get("id") and chapter.get("available", True) and not chapter.get("locked")}
    updated, opened = [], []
    for group in previous:
        entries = []
        for entry in group["chapters"]:
            old = entry[0]
            chapter = available.get(str(old["id"]))
            if old.get("locked") and chapter is not None:
                if cancel.is_set():
                    return []
                defaults, cards = client.cards_for(course, chapter)
                entry = (chapter, defaults, cards)
                opened.append(entry)
            entries.append(entry)
        updated.append(dict(group, chapters=entries))
    # Publish only after every new read succeeded. Other chapters keep their confirmed marks.
    if opened and not cancel.is_set():
        cache[key] = (updated,)
        return opened
    return []
