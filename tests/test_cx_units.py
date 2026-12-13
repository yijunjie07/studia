import unittest
from pathlib import Path

from cx.api import CxApi
from cx.decode import course_id
from cx.main import CxHandler


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cx"


class Client:
    def __init__(self):
        self.chapter = {"id": "course", "chapterList": [{
            "id": "8001", "name": "视频任务", "jobCount": 1,
        }, {
            "id": "8002", "name": "未知任务", "jobCount": 1,
        }, {
            "id": "8003", "name": "已锁定", "available": False,
        }]}
        self.cards = {
            "8001": ({"knowledgeid": "8001", "clazzId": "202", "cpi": "303", "courseid": "101"},
                     [{"type": "video", "jobid": "v1", "job": True,
                       "property": {"name": "视频任务"}, "isPassed": True}]),
            "8002": ({"knowledgeid": "8002", "clazzId": "202", "cpi": "303", "courseid": "101"},
                     [{"type": "experiment", "jobid": "x1", "job": True,
                       "property": {"name": "未知任务"}, "isPassed": False}]),
            "8003": ({"knowledgeid": "8003", "clazzId": "202", "cpi": "303", "courseid": "101"},
                     [{"type": "video", "jobid": "v3", "job": True,
                       "property": {"name": "已锁定"}, "isPassed": False}]),
        }

    def chapters(self, course):
        return [{"name": "章节", "chapters": self.chapter["chapterList"]}]

    def cards_for(self, course, chapter):
        return self.cards[chapter["id"]]


class UnitsTest(unittest.TestCase):
    def test_units_keep_the_contract_and_unknown_type_records_finding(self):
        handler = CxHandler(Client())
        groups = handler.course_units({"courseId": "101", "clazzId": "202"})
        units = groups[0]["units"]
        self.assertEqual([(u["id"], u["kind"], u["state"]) for u in units],
                         [("v1", "video", "done"), ("x1", "unknown", "skipped"),
                          ("v3", "video", "skipped")])
        self.assertEqual(units[0]["name"], "视频任务")
        self.assertEqual(len(handler.findings), 1)
        finding = handler.findings[0]
        self.assertEqual(finding["evidence"]["unit"]["parser"], "cx.unit")
        self.assertEqual(finding["evidence"]["unit"]["data"]["type"], "experiment")
        self.assertEqual(finding["code"], "unknown_type")
        self.assertEqual(finding["bucket"], "unknown")

    def test_display_only_jobs_and_passed_states(self):
        client = Client()
        client.cards["8001"] = ({"knowledgeid": "8001"}, [
            {"type": "video", "jobid": "same", "job": False, "property": {"name": "仅展示"}},
            {"type": "workid", "property": {"_jobid": "w1", "name": "未提交"}, "isPassed": False},
            {"type": "document", "jobid": "d1", "property": {"name": "已读"}, "isPassed": True},
        ])
        units = CxHandler(client).course_units({"courseId": "1", "clazzId": "2"})[0]["units"]
        # 章节测验由答题处理，学习格子只展示可学习资源。
        self.assertNotIn("w1", [u["id"] for u in units])
        self.assertEqual(next(u for u in units if u["id"] == "d1")["state"], "done")

    def test_pictures_in_the_chapter_text_are_not_task_points(self):
        # 2026-12-12 (形势与政策): mind-map pictures came back as 13 「未适配资源类型」 findings.
        client = Client()
        client.cards["8001"] = ({"knowledgeid": "8001"}, [
            {"aid": 1, "jobid": "1765", "begins": 0, "ends": 0, "mid": "m", "otherInfo": "o",
             "property": {"module": "insertimage", "name": "专题一.png", "objectid": "obj", "size": 1}},
            {"type": "document", "jobid": "d1", "job": True, "property": {"name": "讲义"}},
        ])
        handler = CxHandler(client)
        units = handler.course_units({"courseId": "1", "clazzId": "2"})[0]["units"]
        self.assertNotIn("1765", [u["id"] for u in units])
        self.assertIn("d1", [u["id"] for u in units])
        self.assertFalse([f for f in handler.findings if "专题一" in str(f)])

    def test_discussions_are_read_for_what_they_are(self):
        # 2026-12-13 (毛概): a topic to read (isJob false) and one to reply to (job true) both came back as
        # 「未适配资源类型」. The first is page content; the second is a task point Studia leaves to the student.
        client = Client()
        client.cards["8001"] = ({"knowledgeid": "8001"}, [
            {"aid": 1, "jobid": "b1", "job": True, "name": "马克思主义为何要中国化时代化",
             "property": {"module": "insertbbs", "isJob": True, "title": "马克思主义为何要中国化时代化"}},
            {"aid": 2, "jobid": "b2", "name": "马克思主义何以中国化时代化",
             "property": {"module": "insertbbs", "isJob": False, "title": "马克思主义何以中国化时代化"}},
            {"aid": 3, "jobid": "b3", "name": "已回帖的讨论", "property": {"module": "insertbbs", "isJob": True}},
        ])
        handler = CxHandler(client)
        units = {u["id"]: u for u in handler.course_units({"courseId": "1", "clazzId": "2"})[0]["units"]}
        self.assertEqual(sorted(u for u in units if u.startswith("b")), ["b1", "b3"])
        self.assertEqual((units["b1"]["kind"], units["b1"]["state"]), ("discussion", "skipped"))
        self.assertEqual(units["b3"]["state"], "done")
        [finding] = [f for f in handler.findings if "中国化" in str(f)]
        self.assertEqual((finding["code"], finding["kind"], finding["detail"]),
                         ("skipped_unit", "discussion", "讨论任务点要自己去回帖"))

    def test_a_course_of_pictures_and_chapter_tests_is_not_an_empty_read(self):
        client = Client()
        client.chapter = {"chapterList": [{"id": "8001", "name": "专题一", "available": True}]}
        client.cards = {"8001": ({"knowledgeid": "8001"}, [
            {"jobid": "1765", "property": {"module": "insertimage", "name": "专题一.png"}},
            {"type": "workid", "jobid": "work-9", "job": True, "property": {"title": "专题一测验"}},
        ])}
        handler = CxHandler(client)
        self.assertEqual(list(handler.resources({"courseId": "1", "clazzId": "2", "courseName": "形势与政策"})), [])
        self.assertEqual(handler.findings, [])
        client.cards = {"8001": ({"knowledgeid": "8001"}, [])}
        handler = CxHandler(client)
        list(handler.resources({"courseId": "3", "clazzId": "4", "courseName": "空课"}))
        self.assertEqual([f["code"] for f in handler.findings], ["empty_units"])

    def test_course_id_needs_both_parts(self):
        self.assertEqual(course_id({"courseId": 1, "clazzId": 2}), "1:2")
        self.assertEqual(course_id({"courseId": "1"}), "1")

    def test_missing_jobid_is_not_silently_completed(self):
        client = Client()
        client.cards["8001"] = ({"knowledgeid": "8001"},
                                [{"type": "video", "job": True, "property": {"name": "坏任务"}}])
        handler = CxHandler(client)
        units = handler.course_units({"courseId": "1", "clazzId": "2"})[0]["units"]
        self.assertNotIn("坏任务", [u["name"] for u in units])
        self.assertTrue(any(f["evidence"]["snapshot"]["property"]["name"] == "坏任务" for f in handler.findings))


if __name__ == "__main__":
    unittest.main()
