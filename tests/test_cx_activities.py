import json
import unittest
from unittest.mock import patch

import requests

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired, PlatformUnavailable
from cx.api import CxApi, CxCaptchaRequired
from tests.test_cx_homework import Response, Session


COURSE = {"courseId": "101", "clazzId": "202", "cpi": "303", "fid": "404"}
ACTIVE_LIST_URL = "https://mobilelearn.chaoxing.com/v2/apis/active/student/activelist"
ACTIVE_DETAIL_URL = "https://mobilelearn.chaoxing.com/v2/apis/quiz/quizDetail2"
FIELDS = {"id", "name", "status", "deadline"}


def reply(payload, **kwargs):
    return Response(json.dumps(payload, ensure_ascii=False), **kwargs)


def listing(*items):
    return {"result": 1, "data": {"activeList": list(items)}}


def detail(*, permission=1, active_status=1, attend_status=0, questions=()):
    return {"result": 1, "data": {"hasAnswerPermission": permission,
                                  "pptActive": {"status": active_status},
                                  "pptUserAttend": {"status": attend_status},
                                  "questionlist": list(questions)}}


class ClassQuizzesTest(unittest.TestCase):
    def test_filters_dedupes_and_returns_only_public_fields(self):
        session = Session(
            reply(listing(
                {"id": 1, "activeType": 2, "status": 1, "nameOne": "签到"},
                {"id": 11, "activeType": 42, "status": "2", "nameOne": "旧测验", "nameFour": "昨天"},
                {"id": "12", "activeType": "42", "status": "0", "nameOne": "未开放"},
                {"id": 13, "activeType": 42, "status": "1", "nameOne": "进行中测验", "nameFour": "剩余 5 分钟"},
                {"id": "14", "activeType": 42, "status": 1, "nameOne": "草稿测验"},
                {"id": 14, "activeType": "42", "status": "1", "nameOne": "重复测验"},
                {"id": 15, "activeType": 42, "status": 9, "nameOne": "奇怪状态"},
                {"id": 16, "type": "42", "status": 1, "nameOne": "不参与"},
            )),
            reply(detail(attend_status="3")),
            reply(detail(questions=[{"type": "0", "personAnswer": {"myoption": "A"}}])),
            reply(detail(permission="0")),
        )
        with patch("cx.api.time.time", return_value=1234.5):
            rows = CxApi(session=session).class_quizzes(COURSE)
        self.assertEqual([row["id"] for row in rows], ["11", "12", "13", "14", "15", "16"])
        self.assertEqual([row["status"] for row in rows],
                         ["已结束", "未开始", "已提交", "已保存", "状态未知", "不在参与范围内"])
        self.assertEqual(rows[2]["name"], "进行中测验")
        self.assertEqual(rows[2]["deadline"], "剩余 5 分钟")
        self.assertEqual(rows[0]["deadline"], "昨天")
        for row in rows:
            self.assertEqual(set(row), FIELDS)
            self.assertRegex(row["id"], r"^[0-9]+$")

        self.assertEqual(len(session.calls), 4)
        self.assertEqual([c[0] for c in session.calls], ["GET"] * 4)
        self.assertEqual([c[1] for c in session.calls],
                         [ACTIVE_LIST_URL, ACTIVE_DETAIL_URL, ACTIVE_DETAIL_URL, ACTIVE_DETAIL_URL])
        self.assertTrue(all(not c[2]["allow_redirects"] for c in session.calls))
        list_params = session.calls[0][2]["params"]
        self.assertEqual(list_params, {"fid": "404", "courseId": "101", "classId": "202",
                                       "showNotStartedActive": 0, "_": 1234500})
        self.assertEqual(session.calls[1][2]["params"], {
            "activeId": "13", "moreClassAttendEnc": "", "DB_STRATEGY": "PRIMARY_KEY", "STRATEGY_PARA": "activeId",
        })
        detail_ids = [c[2]["params"]["activeId"] for c in session.calls[1:]]
        self.assertEqual(detail_ids, ["13", "14", "16"])

    def test_detail_belongs_to_this_quiz_and_overrides_the_list_status(self):
        for active, expected in [
            ({"id": "21", "status": 2}, "已结束"),
            ({"id": 21, "status": "0"}, "未开始"),
            ({"id": 21, "status": 9}, "状态未知"),
            ({"id": 22, "status": 1}, "读取失败"),
            ({"id": 21, "status": 1, "activeType": 2}, "读取失败"),
        ]:
            with self.subTest(active=active):
                data = detail(attend_status=3)
                data["data"]["pptActive"] = active
                session = Session(reply(listing({"id": 21, "activeType": 42, "status": 1})), reply(data))
                self.assertEqual(CxApi(session=session).class_quizzes(COURSE)[0]["status"], expected)

    def test_saved_looks_only_at_person_answer(self):
        cases = [
            ([{"type": 0, "answer": "A", "isAnswer": 1, "personAnswer": {"myoption": ""}}], "进行中"),
            ([{"type": 2, "personAnswer": {"blankAnswer": [{"content": "  "}]}}], "进行中"),
            ([{"type": "2", "personAnswer": {"blankAnswer": [{"content": "答案"}]}}], "已保存"),
            ([{"type": 4, "personAnswer": {"recs": ["x"]}}], "已保存"),
        ]
        for questions, expected in cases:
            with self.subTest(questions=questions):
                session = Session(
                    reply(listing({"id": 21, "activeType": 42, "status": 1, "nameOne": "测验"})),
                    reply(detail(questions=questions)),
                )
                row = CxApi(session=session).class_quizzes(COURSE)[0]
                self.assertEqual(row["status"], expected)
                self.assertNotIn("questions", row)

    def test_no_attendance_record_is_distinct_from_a_failed_detail(self):
        for permission, expected in [(False, "不在参与范围内"), (True, "进行中"), (1, "进行中")]:
            with self.subTest(permission=permission):
                payload = detail(permission=permission, questions=[{"type": 1, "personAnswer": None}])
                payload["data"]["pptUserAttend"] = None
                session = Session(reply(listing({"id": 21, "activeType": 42, "status": 1})), reply(payload))
                self.assertEqual(CxApi(session=session).class_quizzes(COURSE)[0]["status"], expected)

    def test_a_refused_detail_does_not_expire_the_whole_course(self):
        session = Session(
            reply(listing(*[{"id": n, "activeType": 42, "status": 1} for n in range(1, 4)])),
            Response("", status=403),
            reply({"result": 0, "code": 403, "msg": "无权访问"}),
            reply(dict(detail(attend_status=3), msg="已登录")),
        )
        rows = CxApi(session=session).class_quizzes(COURSE)
        self.assertEqual([row["status"] for row in rows], ["读取失败", "读取失败", "已提交"])

    def test_fid_priority_cookie_and_zero_fallback(self):
        for course_fid, cookie_fid, expected in (
            ("404", "505", "404"), ("bad", "505", "505"), (None, "505", "505"),
            (None, "bad", "0"), (None, None, "0"),
        ):
            with self.subTest(expected=expected):
                session = Session(reply(listing()))
                if cookie_fid is not None:
                    session.cookies.set("fid", cookie_fid)
                course = dict(COURSE)
                course.pop("fid")
                if course_fid is not None:
                    course["fid"] = course_fid
                CxApi(session=session).class_quizzes(course)
                self.assertEqual(session.calls[0][2]["params"]["fid"], expected)

    def test_detail_failures_and_bad_shapes_are_read_failed(self):
        session = Session(
            reply(listing(
                {"id": 31, "activeType": 42, "status": 1},
                {"id": 32, "activeType": 42, "status": 1},
                {"id": 33, "activeType": 42, "status": 1},
            )),
            requests.Timeout(),
            reply({"result": 1, "data": {"pptActive": {"status": 1}}}),
            reply(detail()),
        )
        rows = CxApi(session=session).class_quizzes(COURSE)
        self.assertEqual([r["status"] for r in rows], ["读取失败", "读取失败", "进行中"])
        self.assertEqual(len(session.calls), 4)

    def test_malformed_list_and_invalid_ids_never_become_empty_or_untrusted_gets(self):
        for bad_list in ({"result": 0, "msg": "失败"}, {"result": 1, "data": {}},
                         {"result": 1, "data": {"activeList": None}},
                         listing(None), listing({"id": "abc", "activeType": 42, "status": 1}),
                         listing({"id": 0, "activeType": 42, "status": 1})):
            with self.subTest(payload=bad_list):
                session = Session(reply(bad_list))
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).class_quizzes(COURSE)
                self.assertEqual(len(session.calls), 1)

        for course in (dict(COURSE, courseId="abc"), dict(COURSE, clazzId=""), dict(COURSE, courseId=True),
                       dict(COURSE, classId="999"), dict(COURSE, courseId=0)):
            session = Session(reply(listing()))
            with self.assertRaises(PlatformUnavailable):
                CxApi(session=session).class_quizzes(course)
            self.assertEqual(session.calls, [])

    def test_captcha_login_and_rate_limit_propagate_but_stems_do_not(self):
        stem_session = Session(
            reply(listing({"id": 41, "activeType": 42, "status": 1})),
            reply(detail(questions=[{"type": 0, "title": "验证码 人脸 validate 滑块 操作异常",
                                      "personAnswer": {"myoption": ""}}])),
        )
        self.assertEqual(CxApi(session=stem_session).class_quizzes(COURSE)[0]["status"], "进行中")

        cases = [
            (Response("rate", status=429), RequestRateLimited),
            (Response("", status=302, headers={"Location": "https://captcha.chaoxing.com/validate"}),
             CxCaptchaRequired),
            (Response("", status=401), AuthenticationExpired),
            (Response("", status=302, headers={"Location": "https://passport2.chaoxing.com/login"}),
             AuthenticationExpired),
            (reply({"result": 0, "msg": "请输入验证码"}), CxCaptchaRequired),
            (reply({"result": 0, "msg": "登录已失效"}), AuthenticationExpired),
            (reply({"result": 0, "msg": "请求过于频繁"}), RequestRateLimited),
        ]
        for bad_reply, error in cases:
            with self.subTest(error=error.__name__):
                session = Session(bad_reply)
                with self.assertRaises(error):
                    CxApi(session=session).class_quizzes(COURSE)

        for bad_reply, error in cases[4:]:
            with self.subTest(detail_error=error.__name__):
                session = Session(
                    reply(listing({"id": 42, "activeType": 42, "status": 1})),
                    bad_reply,
                )
                with self.assertRaises(error):
                    CxApi(session=session).class_quizzes(COURSE)


if __name__ == "__main__":
    unittest.main()
