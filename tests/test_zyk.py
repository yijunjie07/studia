import unittest
from unittest.mock import MagicMock, patch

from core.exam_errors import ExamError
from core.util import parse_duration
from zyk.api import ZykApi
from zyk.exam_api import ZykExamAPI
from zyk.main import ZykHandler, course_units
from zyk.rules import compute_study_total, is_node_completed, resolve_zyk_rule


class ZykCourseListTest(unittest.TestCase):
    def page(self, payload):
        api = object.__new__(ZykApi)
        api.get = MagicMock(return_value=payload)
        return api.my_course_list(strict=False)

    def test_data_list_wrapper_keeps_real_total(self):
        got = self.page({"code": 200, "data": [{"id": "1"}], "total": 37})
        self.assertEqual((got["rows"], got["total"]), ([{"id": "1"}], 37))

    def test_nested_data_page_keeps_rows_and_total(self):
        got = self.page({"code": 200, "data": {"rows": [{"id": "1"}], "total": 37}})
        self.assertEqual((got["rows"], got["total"]), ([{"id": "1"}], 37))

    def test_later_page_without_a_total_does_not_replace_the_first_page_total(self):
        api = object.__new__(ZykApi)
        api.get = MagicMock(return_value={"code": 200, "data": [{"id": "2"}]})
        got = api.my_course_list(page_num=2)
        self.assertEqual(got["rows"], [{"id": "2"}])
        self.assertNotIn("total", got)


class ZykRulesTest(unittest.TestCase):
    def test_rules_and_completion(self):
        self.assertEqual(resolve_zyk_rule("video").strategy, "metadata")
        self.assertEqual(resolve_zyk_rule("audio").strategy, "audio")
        self.assertEqual(resolve_zyk_rule("ppt").strategy, "metadata")
        self.assertEqual(resolve_zyk_rule("富文本").strategy, "instant")
        self.assertEqual(resolve_zyk_rule("作业").action, "answered")
        self.assertFalse(resolve_zyk_rule("未知类型XYZ").known)

        self.assertTrue(is_node_completed({"isStudy": 1}))
        self.assertTrue(is_node_completed({"studentStudyRecord": {"actualNum": 10, "totalNum": 10}}))
        self.assertFalse(is_node_completed({"studentStudyRecord": {"actualNum": 3, "totalNum": 10}}))

    def test_compute_study_total(self):
        node_doc = {"fileType": "ppt", "fileUrl": '{"pageCount": 12}'}
        self.assertEqual(compute_study_total(node_doc, resolve_zyk_rule("ppt"), parse_duration, lambda _: 0), 12)

        node_txt = {"fileType": "富文本"}
        self.assertEqual(compute_study_total(node_txt, resolve_zyk_rule("富文本"), parse_duration, lambda _: 0), 1)

    def test_course_units_and_handler(self):
        client = MagicMock()
        client.study_module_list.return_value = [{"id": "m1", "name": "第一章", "parentId": 0}]
        client.study_list.side_effect = lambda info_id, parent_id, level=1: (
            [
                {"id": "c1", "name": "子章节", "fileType": "章节"},
                {"id": "n3", "name": "第三节 图文", "fileType": "图文", "isStudy": 1},
            ]
            if parent_id == "m1" and level == 1
            else [
                {"id": "n1", "name": "第一节 视频", "fileType": "video", "fileUrl": '{"duration": 10}'},
                {"id": "n2", "name": "第二节 作业", "fileType": "作业"},
            ]
            if parent_id == "c1" and level == 2
            else []
        )
        client.study_record.return_value = {"code": 200, "msg": "操作成功"}

        course = {"id": "ci1", "courseInfoId": "ci1", "courseId": "c1", "courseName": "测试资源库课程"}
        chapters = course_units(client, course)
        self.assertEqual(len(chapters), 1)
        self.assertEqual([u["id"] for u in chapters[0]["units"]], ["n1", "n3"])
        self.assertEqual(chapters[0]["units"][0]["state"], "queued")
        self.assertEqual(chapters[0]["units"][1]["state"], "done")

        client.user_id = "u1"
        handler = ZykHandler(client=client, course_rows=[course])
        self.assertEqual(handler.findings, [])
        client.study_record.assert_called_once_with(
            course_info_id="ci1",
            source_id="n1",
            parent_id="m1",
            study_time=10,
            actual_num=10,
            last_num=10,
            total_num=10,
            record_id=None,
            student_id="u1",
        )

    def test_exam_api(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)

        resp_list = MagicMock(status_code=200)
        resp_list.json.return_value = {"code": 200, "rows": [{"id": "e2", "name": "第二次作业"}, {"id": "e1", "name": "第一次作业"}]}
        session.request.return_value = resp_list
        items = api.catalog({"id": "ci1", "courseId": "c1"}, 1)
        self.assertEqual([x["id"] for x in items], ["e1", "e2"])

        resp_paper = MagicMock(status_code=200)
        resp_paper.json.return_value = {
            "questions": [{"id": "q1", "typeId": 4, "typeName": "判断题"}],
            "taskExamRecord": {"id": "tr1"},
        }
        session.request.return_value = resp_paper
        paper = api.paper("e1")
        self.assertEqual(paper["taskExamRecord"]["id"], "tr1")
        self.assertEqual(paper["questions"][0]["typeId"], 3)

    def test_verify_submitted_does_not_false_positive_on_old_submission(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        api = ZykExamAPI(client, session=MagicMock())
        # Previous submission exists for exam e1 (id="old-rec"), current attempt is "new-rec"
        api.records = MagicMock(return_value=[{"id": "old-rec", "examId": "e1", "status": "2"}])
        with patch("zyk.exam_api.time.sleep"):
            self.assertFalse(api.verify_submitted("e1", "new-rec"))
            self.assertTrue(api.verify_submitted("e1", "old-rec"))

    def test_synthetic_homework_redo_gets_unique_task_id_and_verifies_new_record(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)

        def make_paper_resp():
            r = MagicMock(status_code=200)
            r.json.return_value = {
                "id": "e1",
                "duration": 0,
                "surplusSecond": 0,
                "questions": [{"id": "q1", "typeId": 1}],
            }
            return r

        session.request.side_effect = [make_paper_resp(), make_paper_resp(), make_paper_resp()]
        api.records = MagicMock(return_value=[])
        p1 = api.paper("e1")
        p2 = api.paper("e1")
        t1 = p1["taskExamRecord"]["id"]
        t2 = p2["taskExamRecord"]["id"]
        self.assertNotEqual(t1, t2)
        self.assertNotEqual(t1, "e1")
        self.assertIsNone(p1["surplusSecond"])

        # Without a platform attempt record a redo cannot be told apart from a double submit:
        # a paper already handed in gets no synthetic attempt and is marked as not answerable.
        api.records = MagicMock(return_value=[{"id": "old-rec", "examId": "e1", "status": "2"}])
        p3 = api.paper("e1")
        self.assertNotIn("taskExamRecord", p3)
        self.assertEqual(p3["tjzt"], 1)

        # A submit is confirmed only by a record that was not there when the paper opened.
        api.records = MagicMock(return_value=[])
        resp_submit = MagicMock(status_code=200)
        resp_submit.json.return_value = {"code": 200, "msg": "操作成功"}
        session.request.side_effect = [resp_submit]
        api.submit({"id": t2, "examId": "e1", "categoryId": 1, "taskExamProblemRecordList": []})
        with patch("zyk.exam_api.time.sleep"):
            self.assertFalse(api.verify_submitted("e1", t2))
        api.records = MagicMock(return_value=[{"id": "new-rec", "examId": "e1", "status": "2"}])
        self.assertTrue(api.verify_submitted("e1", t2))

    def test_timed_paper_is_not_treated_as_untimed(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)

        # Case 1: duration > 0 and surplusSecond == 0 without taskExamRecord -> stays 0
        r1 = MagicMock(status_code=200)
        r1.json.return_value = {"id": "e1", "duration": 60, "surplusSecond": 0, "questions": [{"id": "q1", "typeId": 1}]}
        # Case 2: duration key missing and surplusSecond == 0 -> stays 0
        r2 = MagicMock(status_code=200)
        r2.json.return_value = {"id": "e2", "surplusSecond": 0, "questions": [{"id": "q1", "typeId": 1}]}
        # Case 3: duration == 0 explicitly -> normalized to None
        r3 = MagicMock(status_code=200)
        r3.json.return_value = {"id": "e3", "duration": 0, "surplusSecond": 0, "questions": [{"id": "q1", "typeId": 1}]}
        # Case 4: duration is explicitly None (real zyk untimed homework shape) -> normalized to None
        r4 = MagicMock(status_code=200)
        r4.json.return_value = {"id": "e4", "duration": None, "surplusSecond": 0, "questions": [{"id": "q1", "typeId": 1}]}

        session.request.side_effect = [r1, r2, r3, r4]
        api.records = MagicMock(return_value=[])
        self.assertEqual(api.paper("e1")["surplusSecond"], 0)
        self.assertEqual(api.paper("e2")["surplusSecond"], 0)
        self.assertIsNone(api.paper("e3")["surplusSecond"])
        self.assertIsNone(api.paper("e4")["surplusSecond"])

    def test_records_empty_returns_empty_and_failure_raises(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)

        # Unattempted paper returns empty list directly without calling any extra endpoint
        empty_resp = MagicMock(status_code=200)
        empty_resp.json.return_value = {"code": 200, "rows": []}
        session.request.return_value = empty_resp
        self.assertEqual(api.records("e1"), [])
        self.assertEqual(session.request.call_count, 1)

        # Platform error raises ExamError instead of returning []
        fail_resp = MagicMock(status_code=200, text='{"code": 500, "msg": "error"}')
        fail_resp.json.return_value = {"code": 500, "msg": "error"}
        session.request.side_effect = [fail_resp, fail_resp, fail_resp]
        with patch("zyk.exam_api.time.sleep"):
            with self.assertRaises(ExamError):
                api.records("e1")

    def test_get_info_normalizes_list_data_for_answer_memory(self):
        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)
        api._submitted_record_ids["zyk-new-abc"] = "real-rec-1"

        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "code": 200,
            "data": [{
                "id": "q1",
                "typeId": 4,
                "typeName": "判断题",
                "dataJson": '[{"SortOrder":"A","Content":"正确"},{"SortOrder":"B","Content":"错误"}]',
                "answer": "B",
            }],
        }
        session.request.return_value = resp
        res = api.request("GET", "/course/exam/record/getInfo", params={"taskId": "zyk-new-abc", "examId": "e1"})
        self.assertEqual(res["data"]["questions"][0]["paperId"], "q1")
        self.assertEqual(res["data"]["questions"][0]["typeId"], 3)
        self.assertEqual(res["data"]["questions"][0]["answer"], "0")
        self.assertEqual(session.request.call_args.kwargs["params"]["taskId"], "real-rec-1")

    def test_submit_translates_judgement_answers_to_zyk_ab_codes(self):
        import base64
        import json
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad

        client = MagicMock(user_id="u1", access_token="tok", default_base_url="https://zyk.icve.com.cn/prod-api")
        session = MagicMock()
        api = ZykExamAPI(client, session=session)

        resp_paper = MagicMock(status_code=200)
        resp_paper.json.return_value = {
            "id": "e1",
            "duration": None,
            "surplusSecond": 0,
            "questions": [
                {
                    "id": "q_true",
                    "typeId": 4,
                    "typeName": "判断题",
                    "dataJson": '[{"SortOrder":"A","Content":"正确"},{"SortOrder":"B","Content":"错误"}]',
                },
                {
                    "id": "q_false",
                    "typeId": 4,
                    "typeName": "判断题",
                    "dataJson": '[{"SortOrder":"A","Content":"正确"},{"SortOrder":"B","Content":"错误"}]',
                },
            ],
        }
        resp_submit = MagicMock(status_code=200)
        resp_submit.json.return_value = {"code": 200, "msg": "rec-new-1"}
        session.request.side_effect = [resp_paper, resp_submit]

        api.records = MagicMock(return_value=[])
        paper = api.paper("e1")
        task_id = paper["taskExamRecord"]["id"]
        api.submit({
            "id": task_id,
            "examId": "e1",
            "categoryId": 1,
            "taskExamProblemRecordList": [
                {"questionNo": 0, "paperId": "q_true", "answer": "1"},
                {"questionNo": 1, "paperId": "q_false", "answer": "0"},
            ],
        })
        enc = session.request.call_args.kwargs["data"]
        cipher = AES.new(b"djekiytolkijduey", AES.MODE_ECB)
        sent = json.loads(unpad(cipher.decrypt(base64.b64decode(enc)), AES.block_size).decode("utf-8"))
        self.assertEqual(sent["taskExamProblemRecordList"][0]["answer"], "A")
        self.assertEqual(sent["taskExamProblemRecordList"][1]["answer"], "B")


if __name__ == "__main__":
    unittest.main()
