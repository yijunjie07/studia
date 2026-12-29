import unittest

from core.exam_errors import ExamError
from mooc.exam_api import ExamAPI
from zjy.exam_api import ZjyExamAPI
from zyk.exam_api import ZykExamAPI

BASE = "https://catalog.invalid"
COURSES = {
    "mooc": {"id": "ci", "courseId": "c"},
    "zyk": {"id": "ci", "courseId": "c"},
    "zjy": {"courseInfoId": "ci", "courseId": "c", "classId": "k"},
}
ENDPOINTS = {
    "mooc": (ExamAPI, "/course/exam/record/getExamListByStudent"),
    "zyk": (ZykExamAPI, "/teacher/homeworkExam/answeredExamList"),
    "zjy": (ZjyExamAPI, "/spoc/exam/answeredExamList"),
}


class Reply:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, kind, page_fn):
        self.kind = kind
        self.page_fn = page_fn
        self.headers = {}
        self.catalog_pages = []
        self.page_sizes = []
        self.info_calls = []

    def request(self, method, url, **kwargs):
        path = url[len(BASE):]
        if path == ENDPOINTS[self.kind][1]:
            params = kwargs["params"]
            self.catalog_pages.append(params["pageNum"])
            self.page_sizes.append(params["pageSize"])
            return Reply(self.page_fn(params["pageNum"]))
        if path == "/spoc/exam/info":
            self.info_calls.append(kwargs["params"]["id"])
            return Reply({"code": 200, "data": {"answerCount": 3}})
        raise AssertionError("unexpected request: %s" % path)


def make_api(kind, page_fn):
    session = FakeSession(kind, page_fn)
    cls = ENDPOINTS[kind][0]
    client = type("Client", (), {"user_id": "u", "access_token": "tok", "default_base_url": BASE})()
    return cls(client, session=session), session


def paper(index, **extra):
    row = {"id": "e%d" % index, "name": "测验 %d" % index, "tag": "tag-%d" % index}
    row.update(extra)
    return row


class IcveExamCatalogTest(unittest.TestCase):
    def test_capped_pages_read_to_total_and_stop_at_total(self):
        all_rows = [paper(i) for i in range(1, 54)]
        all_rows[0].update(status=1, frequency=2)  # make 职教云 check remaining attempts afterwards

        for kind in ("mooc", "zyk", "zjy"):
            for nested in (False, True):
                with self.subTest(kind=kind, nested=nested):
                    def page_fn(page, kind=kind, nested=nested):
                        batch = all_rows[(page - 1) * 20:page * 20]
                        if nested and kind != "zjy":
                            return {"code": 200, "data": {"rows": batch, "total": "53"}}
                        if nested:
                            return {"code": 200, "rows": batch, "data": {"total": "53"}}
                        return {"code": 200, "rows": batch, "total": 53 if page == 1 else None}

                    api, session = make_api(kind, page_fn)
                    listed = api.catalog(COURSES[kind], 1)
                    self.assertEqual([x["id"] for x in listed], ["e%d" % i for i in range(1, 54)])
                    self.assertEqual([x["tag"] for x in listed], ["tag-%d" % i for i in range(1, 54)])
                    self.assertEqual(session.catalog_pages, [1, 2, 3])
                    self.assertEqual(session.page_sizes, [100, 100, 100])
                    if kind == "zjy":
                        self.assertEqual(len(api._items), 53)
                        self.assertEqual(listed[0]["answerCount"], 3)
                        self.assertEqual(listed[0]["classId"], "k")
                        self.assertEqual(session.info_calls, ["e1"])
                    else:
                        self.assertEqual(session.info_calls, [])

    def test_zero_total_with_empty_first_page_is_complete(self):
        for kind in ("mooc", "zyk", "zjy"):
            with self.subTest(kind=kind):
                api, session = make_api(kind, lambda page: {"code": 200, "rows": [], "total": 0})
                self.assertEqual(api.catalog(COURSES[kind], 1), [])
                self.assertEqual(session.catalog_pages, [1])

    def test_missing_total_keeps_short_page_rule_without_extra_request(self):
        for kind in ("mooc", "zyk", "zjy"):
            with self.subTest(kind=kind):
                api, session = make_api(kind, lambda page: {"code": 200, "rows": [paper(i) for i in range(20)]})
                listed = api.catalog(COURSES[kind], 1)
                self.assertEqual(len(listed), 20)
                self.assertEqual(session.catalog_pages, [1])

    def test_short_page_with_omitted_total_after_full_page_stops(self):
        for kind in ("mooc", "zyk", "zjy"):
            with self.subTest(kind=kind):
                def page_fn(page):
                    if page == 1:
                        return {"code": 200, "rows": [paper(i) for i in range(100)]}
                    return {"code": 200, "rows": [paper(i) for i in range(100, 120)]}

                api, session = make_api(kind, page_fn)
                self.assertEqual(len(api.catalog(COURSES[kind], 1)), 120)
                self.assertEqual(session.catalog_pages, [1, 2])

    def test_incomplete_pages_raise_and_zjy_registers_nothing(self):
        def first_batch():
            return [paper(i, status=1, frequency=2) for i in range(20)]

        cases = {
            "early_empty": lambda page: (
                {"code": 200, "rows": first_batch(), "total": 53} if page == 1
                else {"code": 200, "rows": []}),
            "no_progress": lambda page: (
                {"code": 200, "rows": first_batch(), "total": 53} if page == 1
                else {"code": 200, "rows": first_batch()}),
            "total_conflict": lambda page: (
                {"code": 200, "rows": first_batch(), "total": 53} if page == 1
                else {"code": 200, "rows": [paper(i) for i in range(20, 40)], "total": 50}),
            "over_total": lambda page: {"code": 200, "rows": [paper(1), paper(2), paper(3)], "total": 2},
        }
        for name, page_fn in cases.items():
            for kind in ("mooc", "zyk", "zjy"):
                with self.subTest(case=name, kind=kind):
                    api, session = make_api(kind, page_fn)
                    with self.assertRaises(ExamError):
                        api.catalog(COURSES[kind], 1)
                    if kind == "zjy":
                        self.assertEqual(api._items, {})
                        self.assertEqual(session.info_calls, [])

    def test_overlapping_pages_continue_by_unique_id_count(self):
        def page_fn(page):
            batches = {
                1: ([paper(i) for i in range(1, 21)], 30),
                2: ([paper(i) for i in range(11, 26)], None),  # 5 duplicates, 15 new: 25 unique
                3: ([paper(i) for i in range(26, 31)], None),
            }
            rows, total = batches.get(page, ([], None))
            payload = {"code": 200, "rows": rows}
            if total is not None:
                payload["total"] = total
            return payload

        for kind in ("mooc", "zyk", "zjy"):
            with self.subTest(kind=kind):
                api, session = make_api(kind, page_fn)
                listed = api.catalog(COURSES[kind], 1)
                self.assertEqual({x["id"] for x in listed}, {"e%d" % i for i in range(1, 31)})
                self.assertEqual(session.catalog_pages, [1, 2, 3])

    def test_hundred_page_limit_is_kept(self):
        for kind in ("mooc", "zyk", "zjy"):
            with self.subTest(kind=kind):
                def page_fn(page):
                    start = (page - 1) * 100
                    return {"code": 200, "rows": [paper(i) for i in range(start, start + 100)]}

                api, session = make_api(kind, page_fn)
                with self.assertRaises(ExamError):
                    api.catalog(COURSES[kind], 1)
                self.assertEqual(session.catalog_pages, list(range(1, 101)))
                if kind == "zjy":
                    self.assertEqual(api._items, {})


if __name__ == "__main__":
    unittest.main()
