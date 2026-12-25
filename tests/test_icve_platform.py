"""智慧职教：MOOC、资源库、职教云三站一次登录、一份课表，课程各走各站。"""
import json
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from core.auth import AuthenticationExpired, PlatformUnavailable
from core.settings import SettingsStore
from web.errors import HttpError
from web.icve import SITES, IcveApi, drop_partial_session, exam_course
from web.platforms import _course_id
from web.server import Studia

ROWS = {"mooc": {"id": "i1", "courseId": "c1", "courseName": "网络课"},
        "zyk": {"id": "e2", "courseId": "c2", "courseInfoId": "i2", "courseName": "资源库课"},
        "zjy": {"id": "e3", "courseId": "c3", "courseInfoId": "i3", "classId": "k3", "className": "一班",
                "courseName": "校内课", "courseInfoName": "校内课", "studySpeed": 40, "isCriteria": 1}}


def site_client(site):
    client = Mock(access_token=site + "-tok")
    client.my_course_list.return_value = {"rows": [dict(ROWS[site])]}
    client.signed_in.return_value = True
    return client


class IcveTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SettingsStore(directory.name)
        self.clients = {site: site_client(site) for site in SITES}
        for site in SITES:
            patcher = patch.dict(SITES[site], {"api": Mock(return_value=self.clients[site])})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = self.studia()

    def studia(self):
        return Studia(self.store, oauth_url=lambda pid, here=False: "https://sso.example/")

    def sign_in(self, pid="mooc"):
        self.app.login.start(pid)
        self.app.login.finish_browser(pid, "shared-sso-token")

    def public(self):
        return next(p for p in self.app.state()["platforms"] if p["id"] == "mooc")

    def test_one_sign_in_reaches_all_three_sites(self):
        self.sign_in()
        for site in SITES:
            SITES[site]["api"].assert_called_once_with(token="shared-sso-token")
        self.assertEqual(json.loads(self.store.session("mooc")["access_token"]),
                         {site: site + "-tok" for site in SITES})
        self.assertTrue(self.public()["logged_in"])
        found = self.app.courses.list("mooc")
        self.assertEqual([(c["id"], c["name"], c["kind"]) for c in found["courses"]],
                         [("c1", "网络课", "mooc"), ("c2", "资源库课", "zyk"), ("zjy-i3", "校内课", "zjy")])
        self.assertEqual((found["courses"][2]["type"], found["unread"]), ("一班", []))
        self.app.login.logout("mooc")
        self.assertIsNone(self.store.session("mooc"))

    def test_courses_with_nothing_to_learn_and_courses_named_alike_can_be_told_apart(self):
        self.sign_in()
        row = dict(ROWS["zjy"], studySpeed=0, presidingTeacher="甲")
        self.clients["zjy"].my_course_list.return_value = {"rows": [row, dict(row, courseInfoId="i4", presidingTeacher="乙")]}
        self.clients["zjy"].study_nodes.side_effect = lambda course: [] if course["courseInfoId"] == "i3" else [{"id": "a"}]
        bare, other = self.app.courses.list("mooc")["courses"][-2:]
        self.assertEqual((bare["type"], other["type"]), ("一班 · 甲", "一班 · 乙"))
        self.assertEqual((bare["bare"], bare["progress"], bare["features"]["study"]), (True, None, False))
        self.assertEqual(("bare" in other, other["progress"], other["features"]["study"]), (False, 0, True))

    def test_one_site_refusing_the_sign_in_fails_all_of_it(self):
        SITES["zyk"]["api"].side_effect = PlatformUnavailable("维护中")
        self.sign_in()
        self.assertEqual(self.app.platforms["mooc"].login, {"status": "failed", "message": "资源库没有登录上，请重试"})
        self.assertFalse(self.public()["logged_in"])
        self.assertIsNone(self.store.session("mooc"))
        for site in ("mooc", "zjy"):
            self.clients[site].close.assert_called_once()

    def test_a_failed_sign_in_leaves_the_working_login_alone(self):
        self.sign_in()
        SITES["zjy"]["api"].side_effect = PlatformUnavailable("维护中")
        self.sign_in()
        self.assertEqual(self.app.platforms["mooc"].login["status"], "failed")
        self.assertTrue(self.public()["logged_in"])
        self.assertEqual(len(self.app.courses.list("mooc")["courses"]), 3)

    def test_a_failing_duplicate_callback_does_not_undo_a_finished_sign_in(self):
        self.sign_in()
        for site in SITES:
            SITES[site]["api"].side_effect = RuntimeError("授权码已用过")
        self.app.login.finish_browser("mooc", "shared-sso-token")
        self.assertTrue(self.public()["logged_in"])

    def test_a_site_that_cannot_be_read_keeps_its_last_courses_and_is_named(self):
        self.sign_in()
        self.clients["zjy"].my_course_list.side_effect = PlatformUnavailable("内部服务器错误")
        found = self.app.courses.list("mooc")
        self.assertEqual((len(found["courses"]), found["unread"]), (3, ["职教云"]))
        # After a restart there is nothing to fall back on: say it could not be read, not that it does not exist.
        self.app = self.studia()
        self.assertEqual(len(self.app.courses.list("mooc")["courses"]), 2)
        with self.assertRaises(HttpError) as caught:
            self.app.courses.find_row(self.app.platforms["mooc"], "zjy-i3")
        self.assertEqual(caught.exception.status, 503)

    def test_no_site_readable_is_a_failed_read(self):
        self.sign_in()
        for client in self.clients.values():
            client.my_course_list.return_value = {"rows": None}
        with self.assertRaises(PlatformUnavailable):
            self.app.courses.list("mooc")

    def test_any_one_site_expiring_signs_all_three_out(self):
        for site in SITES:
            with self.subTest(site=site):
                self.sign_in()
                self.clients[site].my_course_list.side_effect = AuthenticationExpired("过期")
                self.clients[site].signed_in.return_value = False
                self.clients[site].get_info.side_effect = AuthenticationExpired("过期")
                with self.assertRaises(HttpError) as caught:
                    self.app.courses.list("mooc")
                self.assertEqual(caught.exception.status, 401)
                self.assertEqual((self.public()["logged_in"], self.public()["lapsed"]), (False, True))
                self.assertIsNone(self.store.session("mooc"))
                self.clients[site].my_course_list.side_effect = self.clients[site].get_info.side_effect = None
                self.clients[site].signed_in.return_value = True

    def test_a_login_from_before_the_merge_is_asked_for_again_and_history_stays(self):
        self.store.save_session("mooc", Mock(access_token="old-mooc"))
        self.store.save_session("zyk", Mock(access_token="old-zyk"))
        self.app._jobs_path().write_text(json.dumps({
            "history": [{"id": "h1", "platform": "zyk", "course": "c2", "title": "自动学习", "kind": "study",
                         "state": "done", "started": 4, "ended": 5}],
            "last": {"zyk:c2": 5, "zhs:x": 6}}), encoding="utf-8")
        self.app = self.studia()
        self.assertEqual((self.store.session("mooc"), self.store.session("zyk")), (None, None))
        self.assertEqual((self.public()["logged_in"], self.public()["lapsed"]), (False, True))
        self.assertEqual(self.app.history[0]["platform"], "mooc")
        self.assertEqual(self.app.last, {"mooc:c2": 5, "zhs:x": 6})
        self.assertIs(self.app.platform("zyk"), self.app.platform("mooc"))  # links from before

    def test_a_whole_login_survives_a_restart(self):
        self.sign_in()
        self.app = self.studia()
        self.assertEqual((self.public()["logged_in"], self.public()["lapsed"]), (True, False))
        self.assertEqual(len(self.app.courses.list("mooc")["courses"]), 3)

    def test_only_a_login_to_every_site_counts(self):
        self.assertFalse(drop_partial_session(self.store))  # nothing saved: nothing expired
        for token in ("abc", json.dumps({"mooc": "a", "zyk": "b"}), json.dumps({"mooc": "a", "zyk": "b", "zjy": ""})):
            self.assertEqual(IcveApi(access_token=token).tokens, {})
            self.store.save_session("mooc", Mock(access_token=token))
            self.assertTrue(drop_partial_session(self.store))
            self.assertIsNone(self.store.session("mooc"))

    def test_each_course_is_studied_and_answered_on_its_own_site(self):
        self.sign_in()
        platform = self.app.platforms["mooc"]
        self.app.courses.list("mooc")
        self.app._ai = Mock()
        self.app._run_handler = Mock()
        for row in platform.rows:
            site = row["_site"]
            self.app._study(platform, row, 0, {"id": "j", "cancel": threading.Event()})
            handler, kwargs, _ = self.app._run_handler.call_args.args
            self.assertIs(handler, SITES[site]["handler"])
            self.assertIs(kwargs["client"], self.clients[site])
            self.assertEqual("activity_ai" in kwargs, site == "mooc")
            with patch.dict(SITES[site], {"exams": Mock()}), patch("web.server.AnswerRunner"), \
                    patch.object(self.app, "_answer_papers"):
                self.app._answer(platform, [(row, {"id": "e"}, 1)], False, {"cancel": threading.Event()})
                SITES[site]["exams"].assert_called_once_with(self.clients[site])
        self.assertEqual([exam_course(row)["id"] for row in platform.rows], ["i1", "i2", "i3"])

    def test_a_fast_course_offers_no_study(self):
        self.clients["zjy"].my_course_list.return_value = {"rows": [dict(ROWS["zjy"], isCriteria=0)]}
        self.sign_in()
        course = self.app.courses.list("mooc")["courses"][-1]
        self.assertEqual((course["features"]["study"], course["features"]["answer"]), (False, True))
        with self.assertRaises(HttpError) as caught:
            self.app.start_job({"platform": "mooc", "type": "study", "course": course["id"]})
        self.assertEqual(caught.exception.status, 400)

    def test_a_school_exam_is_never_opened_just_for_a_look(self):
        self.sign_in()
        course = self.app.courses.list("mooc")["courses"][-1]["id"]
        exam = {"id": "e", "name": "期末", "_start": True}
        row = self.app.platforms["mooc"].rows[-1]
        self.app._ai = Mock()
        with patch.object(self.app, "_selected", return_value=[(row, exam, 2)]):
            with self.assertRaises(HttpError) as caught:
                self.app.start_job({"platform": "mooc", "type": "answer", "course": course, "tasks": ["e"]})
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.app.jobs, {})

    def test_two_offerings_of_one_school_course_stay_apart(self):
        rows = [dict(ROWS["zjy"], _site="zjy"), dict(ROWS["zjy"], _site="zjy", courseInfoId="i4")]
        self.assertEqual([_course_id("mooc", row) for row in rows], ["zjy-i3", "zjy-i4"])

    def test_the_page_hears_of_a_finished_sign_in(self):
        tab = queue.Queue()
        self.app.subscribers.add(tab)
        self.sign_in()
        self.assertEqual(tab.get_nowait(), {"type": "account"})


if __name__ == "__main__":
    unittest.main()
