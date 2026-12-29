import copy
import threading
import unittest

from cx.decode import decode_chapters
from cx.exam_api import CxExamAPI
from cx.main import CxHandler
from core.exam_errors import PlatformRefusal


COURSE = {"id": "101:202", "courseId": "101", "clazzId": "202", "cpi": "303", "courseName": "闯关课"}


def chap(cid, name=None, locked=False, available=True):
    item = {"id": str(cid), "name": name or ("第%s章" % cid), "jobCount": 1, "available": available}
    if locked:
        item["locked"] = True
        item["available"] = False
        item["lock_reason"] = "请先完成上一章节后解锁"
    return item


def doc_card(jobid, name=None, passed=False):
    return {"type": "document", "jobid": str(jobid), "job": True,
            "isPassed": bool(passed), "jtoken": "jt-" + str(jobid),
            "property": {"name": name or ("任务" + str(jobid))}}


def chapter_html(chapter_id, tip):
    tip_html = ('<span class="bntHoverTips">%s</span>' % tip) if tip else ""
    return (
        '<div class="chapter_item" id="cur%s" title="%s">'
        '<a class="clicktitle"><span class="catalog_sbar">%s </span>%s</a>'
        '<input class="knowledgeJobCount" value="1">%s</div>'
    ) % (chapter_id, chapter_id, chapter_id, chapter_id, tip_html)


class SequentialClient:
    """Offline client returning one chapter snapshot per chapters() call."""

    def __init__(self, stages, cards, fail_cards_for=None):
        self.stages = stages
        self.cards = cards
        self.fail_cards_for = fail_cards_for
        self.chapter_reads = 0
        self.card_calls = []
        self.writes = []
        self.passed = set()
        self.session = None
        self.on_write = None

    def chapters(self, course):
        index = min(self.chapter_reads, len(self.stages) - 1)
        self.chapter_reads += 1
        return copy.deepcopy(self.stages[index])

    def cards_for(self, course, chapter):
        cid = str(chapter["id"])
        self.card_calls.append(cid)
        if cid == self.fail_cards_for:
            raise RuntimeError("卡片读取失败")
        cards = copy.deepcopy(self.cards.get(cid, []))
        return {"knowledgeid": cid, "jtoken": "j"}, cards

    def complete_document(self, course, job, knowledge, jtoken):
        jobid = str(job["jobid"])
        self.writes.append(jobid)
        if self.on_write is not None:
            self.on_write(jobid)
        self.passed.add(jobid)
        return {"isPassed": True}

    def unit_passed(self, course, job):
        return str(job["jobid"]) in self.passed


def stage_groups(chapters):
    return [{"name": "目录", "chapters": chapters}]


class DecodeLockTest(unittest.TestCase):
    def test_hover_tip_locks_without_matching_title_or_positive_words(self):
        items = [
            chapter_html(1, "请先完成上一章节后解锁"),
            chapter_html(2, "未解锁"),
            chapter_html(3, "章节未开放"),
            chapter_html(4, "已解锁"),
            chapter_html(5, "已完成"),
            chapter_html(6, "1个待完成任务点"),
            chapter_html(7, None).replace('title="7"', 'title="如何解锁章节"'),
        ]
        html = '<div class="chapter_unit">%s</div>' % "".join(items)
        chapters = decode_chapters(html)[0]["chapters"]
        self.assertEqual([c["available"] for c in chapters],
                         [False, False, False, True, True, True, True])
        self.assertTrue(all(chapters[i].get("locked") for i in (0, 1, 2)))
        self.assertFalse(any(chapters[i].get("locked") for i in (3, 4, 5, 6)))

    def test_old_li_available_false_stays_legacy(self):
        html = ('<div class="chapter_unit"><h2>一</h2><ul>'
                '<li><span class="bntHoverTips">旧锁定</span></li></ul></div>')
        chapter = decode_chapters(html)[0]["chapters"][0]
        self.assertFalse(chapter["available"])
        self.assertFalse(chapter.get("locked"))


class LockRespectTest(unittest.TestCase):
    def test_explicit_lock_never_reads_cards_but_legacy_still_does(self):
        legacy_locked = {"id": "legacy", "name": "旧数据锁定", "available": False}
        stages = [stage_groups([chap(1), chap(2, locked=True), legacy_locked])]
        client = SequentialClient(stages, {
            "1": [doc_card("j1")],
            "legacy": [doc_card("j-legacy", passed=True)],
        })
        handler = CxHandler(client)
        groups = handler.course_units(COURSE)
        units = {u["id"]: u for u in groups[0]["units"]}
        self.assertIn("j1", units)
        self.assertIn("j-legacy", units)
        placeholders = [u for u in units.values() if u["state"] == "waiting" and u["id"] not in ("j1", "j-legacy")]
        self.assertEqual(len(placeholders), 1)
        self.assertNotEqual(placeholders[0]["state"], "done")
        self.assertIn("锁", placeholders[0]["note"])
        self.assertNotIn("2", client.card_calls)
        self.assertIn("legacy", client.card_calls)
        list(handler.resources(COURSE))
        self.assertNotIn("empty_units", [f["code"] for f in handler.findings])

    def test_only_locked_course_is_not_reported_empty_and_has_placeholder(self):
        client = SequentialClient([stage_groups([chap(2, locked=True)])], {})
        handler = CxHandler(client)
        groups = handler.course_units(COURSE)
        self.assertTrue(groups[0]["units"])
        self.assertEqual(list(handler.resources(COURSE)), [])
        self.assertEqual(handler.findings, [])
        self.assertEqual(client.card_calls, [])

    def test_exam_api_first_also_skips_locked_cards_and_shares_cache(self):
        client = SequentialClient([stage_groups([chap(1), chap(2, locked=True)])], {
            "1": [dict(doc_card("w1"), type="workid", property={"title": "测验一", "workid": "91"})],
            "2": [dict(doc_card("w2"), type="workid", property={"title": "测验二", "workid": "92"})],
        })
        exam = CxExamAPI(client)
        items = exam.catalog(COURSE)
        self.assertEqual([i["jobid"] for i in items], ["w1"])
        self.assertEqual(client.card_calls, ["1"])

        study = CxHandler(client)
        study.course_units(COURSE)
        self.assertEqual(client.card_calls, ["1"])
        self.assertEqual(client.chapter_reads, 1)


class SequentialUnlockTest(unittest.TestCase):
    def test_refresh_without_available_field_still_opens_a_chapter(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True)]),
            stage_groups([chap(1), {"id": "2", "name": "第2章", "jobCount": 1}]),
        ], {"1": [doc_card("j1")], "2": [doc_card("j2")]})
        handler = CxHandler(client, course_rows=[COURSE], on_progress=lambda *a: None)
        self.assertEqual(client.writes, ["j1", "j2"])

    def test_three_consecutive_unlocks_in_order(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True), chap(3, locked=True), chap(4, locked=True)]),
            stage_groups([chap(1), chap(2), chap(3, locked=True), chap(4, locked=True)]),
            stage_groups([chap(1), chap(2), chap(3), chap(4, locked=True)]),
            stage_groups([chap(1), chap(2), chap(3), chap(4)]),
        ], {str(i): [doc_card("j%d" % i)] for i in range(1, 5)})
        events = []
        handler = CxHandler(client, course_rows=[COURSE], on_progress=events.append)
        self.assertEqual(client.writes, ["j1", "j2", "j3", "j4"])
        progress = [event.completed for event in events if event.kind == "resources"]
        self.assertEqual(progress, sorted(progress))
        self.assertEqual(progress[-1], 4)
        self.assertEqual(client.chapter_reads, 4)  # initial + 3 refreshes, no poll once none locked
        self.assertEqual(client.card_calls.count("2"), 1)
        self.assertEqual(client.card_calls.count("3"), 1)
        self.assertEqual(client.card_calls.count("4"), 1)
        self.assertEqual(handler.findings, [])

    def test_refresh_reorder_keeps_original_chapter_order(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True), chap(3, locked=True)]),
            # Refreshed page lists chapter 3 before chapter 2; both opened together.
            stage_groups([chap(3)]) + stage_groups([chap(1), chap(2)]),
        ], {str(i): [doc_card("j%d" % i)] for i in (1, 2, 3)})
        CxHandler(client, course_rows=[COURSE], on_progress=lambda *a: None)
        self.assertEqual(client.writes, ["j1", "j2", "j3"])

    def test_jobid_dedup_across_refreshes_and_no_unrelated_new_chapter(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True), chap(3, locked=True)]),
            # ch2 opens plus unrelated brand-new ch99; ch3 also opens on the next step.
            stage_groups([chap(1), chap(2), chap(99), chap(3, locked=True)]),
            # ch2's card still claims pending on platform re-read; ch3 carries duplicate j2.
            stage_groups([chap(1), chap(2), chap(3), chap(99)]),
        ], {
            "1": [doc_card("j1")],
            "2": [doc_card("j2")],
            "3": [doc_card("j2"), doc_card("j3")],
            "99": [doc_card("j99")],
        })
        CxHandler(client, course_rows=[COURSE])
        self.assertEqual(client.writes, ["j1", "j2", "j3"])
        self.assertEqual(client.card_calls, ["1", "2", "3"])

    def test_no_progress_stops_without_refresh_or_loop(self):
        # Only an unsupported/skipped visible card: success count stays 0, no refresh.
        skipped = {"type": "experiment", "jobid": "x1", "job": True, "property": {"name": "不支持"}}
        client = SequentialClient([stage_groups([chap(1), chap(2, locked=True)])], {"1": [skipped]})
        handler = CxHandler(client, course_rows=[COURSE], on_progress=lambda *a: None)
        self.assertEqual(client.chapter_reads, 1)
        self.assertEqual(client.writes, [])
        self.assertNotIn("2", client.card_calls)
        self.assertFalse(handler._course_failed)

    def test_still_locked_after_progress_exits_after_single_refresh(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True)]),
            stage_groups([chap(1), chap(2, locked=True)]),
        ], {"1": [doc_card("j1")]})
        handler = CxHandler(client, course_rows=[COURSE], on_progress=lambda *a: None)
        self.assertEqual(client.writes, ["j1"])
        self.assertEqual(client.chapter_reads, 2)
        self.assertNotIn("2", client.card_calls)

    def test_cancel_stops_without_refresh(self):
        cancel = threading.Event()
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True)]),
            stage_groups([chap(1), chap(2)]),
        ], {"1": [doc_card("j1"), doc_card("j1b")]})

        def on_write(jobid):
            cancel.set()
        client.on_write = on_write
        handler = CxHandler(client, course_rows=[COURSE], cancel_event=cancel, on_progress=lambda *a: None)
        self.assertEqual(client.writes, ["j1"])
        self.assertEqual(client.chapter_reads, 1)
        self.assertFalse(handler._course_failed)

    def test_refusal_exception_stops_immediately_without_refresh(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True)]),
            stage_groups([chap(1), chap(2)]),
        ], {"1": [doc_card("j1")]})

        def refuse(course, job, knowledge, jtoken):
            raise PlatformRefusal("平台拒绝")
        client.complete_document = refuse
        handler = CxHandler(client, cancel_event=threading.Event(), on_progress=lambda *a: None)
        with self.assertRaises(PlatformRefusal):
            handler._run_course(COURSE)
        self.assertEqual(client.chapter_reads, 1)
        self.assertNotIn("2", client.card_calls)

    def test_ui_cache_and_exam_preread_feed_continuation_without_recarding(self):
        client = SequentialClient([
            stage_groups([chap(1), chap(2, locked=True)]),
            stage_groups([chap(1), chap(2)]),
        ], {"1": [doc_card("j1")], "2": [doc_card("j2")]})
        shared = {}
        # UI reads grid first (open ch1 cards cached, ch2 locked untouched).
        ui_handler = CxHandler(client, catalog_cache=shared)
        ui_handler.course_units(COURSE)
        self.assertEqual(client.card_calls, ["1"])

        CxHandler(client, course_rows=[COURSE], catalog_cache=shared,
                  on_progress=lambda *a: None)
        self.assertEqual(client.writes, ["j1", "j2"])
        self.assertEqual(client.card_calls, ["1", "2"])
        self.assertEqual(client.chapter_reads, 2)

    def test_failed_refresh_keeps_previous_cache_and_does_not_cross_courses(self):
        other_course = {"courseId": "999", "clazzId": "888", "cpi": "303", "courseName": "另一门"}
        client = SequentialClient([stage_groups([chap(1), chap(2, locked=True)])],
                                  {"1": [doc_card("j1")], "2": [doc_card("j2")]},
                                  fail_cards_for="2")
        shared = {}
        handler = CxHandler(client, catalog_cache=shared)
        handler.course_units(COURSE)
        key = "101:202"
        before = shared[key]

        # Now ch2 claims open but cards_for fails -> cache stays whole old snapshot.
        client.stages.append(stage_groups([chap(1), chap(2)]))
        # Also give another course its own cache entry.
        other_client = SequentialClient([stage_groups([chap(5)])], {"5": [doc_card("j5")]})
        CxHandler(other_client, catalog_cache=shared).course_units(other_course)
        other_before = shared["999:888"]

        with self.assertRaises(RuntimeError):
            CxHandler(client, course_rows=[COURSE], catalog_cache=shared)
        self.assertIs(shared[key], before)
        self.assertIs(shared["999:888"], other_before)


if __name__ == "__main__":
    unittest.main()
