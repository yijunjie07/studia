"""MOOC course activities: fixed API wrappers, entry wiring, and summary wording."""
import unittest
from unittest.mock import Mock


from mooc.api import AIMoocApi

RAW_BODY = {"code": 200, "msg": "ok", "data": {"total": 1, "rows": [{"id": "d1"}]}}


def make_api(body=None):
    """A real AIMoocApi that never logs in; the HTTP session is a fake transport."""
    api = object.__new__(AIMoocApi)
    api.session = Mock()
    api.default_base_url = "https://example.invalid/prod-api"
    api.access_token = None
    api.user_id = "u1"
    response = Mock(status_code=200)
    response.json.return_value = RAW_BODY if body is None else body
    api.session.get.return_value = response
    api.session.post.return_value = response
    return api


class DiscussionApiTests(unittest.TestCase):
    def test_discussion_list_sends_fixed_filters_and_returns_raw_envelope(self):
        api = make_api()
        result = api.discussion_list("c1", "ci1", 3, 50)
        url, = api.session.get.call_args.args
        self.assertTrue(url.endswith("/course/courseInfoDiscuss/list"))
        self.assertEqual(api.session.get.call_args.kwargs["params"], {
            "courseId": "c1", "courseInfoId": "ci1", "pageNum": 3, "pageSize": 50,
            "discussType": 4, "queryUser": 2, "joinStatus": 0,
        })
        # Raw response: the whole envelope, not the unwrapped data field.
        self.assertEqual(result, RAW_BODY)
        self.assertNotEqual(result, RAW_BODY["data"])

    def test_discussion_list_defaults_to_first_page_of_twenty(self):
        api = make_api()
        api.discussion_list("c1", "ci1")
        self.assertEqual(api.session.get.call_args.kwargs["params"]["pageNum"], 1)
        self.assertEqual(api.session.get.call_args.kwargs["params"]["pageSize"], 20)

    def test_discussion_detail_uses_the_id_in_the_path(self):
        api = make_api()
        result = api.discussion_detail("99")
        url, = api.session.get.call_args.args
        self.assertTrue(url.endswith("/course/courseInfoDiscuss/99"))
        self.assertIsNone(api.session.get.call_args.kwargs["params"])
        self.assertEqual(result, RAW_BODY)

    def test_add_discussion_reply_payload(self):
        api = make_api()
        api.add_discussion_reply("ci1", "c1", "d1", "一条回复")
        url, = api.session.post.call_args.args
        self.assertTrue(url.endswith("/course/courseInfoReply/add"))
        self.assertEqual(api.session.post.call_args.kwargs["json"], {
            "courseInfoId": "ci1", "courseId": "c1", "discussId": "d1",
            "content": "一条回复", "typeId": 1,
        })

    def test_course_evaluation_read_and_submit_payloads(self):
        api = make_api()
        api.course_evaluation("ci1")
        url, = api.session.get.call_args.args
        self.assertTrue(url.endswith("/course/courseInfoEvaluation/getEvaluation"))
        self.assertEqual(api.session.get.call_args.kwargs["params"], {"courseInfoId": "ci1"})
        api.submit_course_evaluation("ci1", "c1", "很好", star=5)
        url, = api.session.post.call_args.args
        self.assertTrue(url.endswith("/course/courseInfoEvaluation/add"))
        self.assertEqual(api.session.post.call_args.kwargs["json"], {
            "courseInfoId": "ci1", "courseId": "c1", "star": 5, "content": "很好",
        })


if __name__ == "__main__":
    unittest.main()
