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

    def test_two_classes_in_one_offering_can_be_opened_in_either_order(self):
        self.sign_in()
        platform = self.app.platforms["mooc"]
        rows = [ROWS["zjy"], dict(ROWS["zjy"], classId="k4", className="二班")]
        self.clients["zjy"].my_course_list.return_value = {"rows": rows}
        courses = self.app.courses
        one, two = courses.list("mooc")["courses"][-2:]
        self.assertNotEqual(one["id"], two["id"])
        rows.reverse()
        self.assertEqual(courses.list("mooc")["courses"][-2:], [two, one])
        self.assertEqual(courses.find_row(platform, two["id"])["classId"], "k4")
        self.assertEqual(courses.find_row(platform, one["id"])["classId"], "k3")

    def test_the_page_hears_of_a_finished_sign_in(self):
        tab = queue.Queue()
        self.app.subscribers.add(tab)
        self.sign_in()
        self.assertEqual(tab.get_nowait(), {"type": "account"})


class IcveCoursePagesTest(unittest.TestCase):
    def make_api(self, pages_by_site):
        clients = {site: site_client(site) for site in SITES}
        for site, pages in pages_by_site.items():
            clients[site].my_course_list.side_effect = pages
        api = IcveApi(access_token=json.dumps({site: site + "-tok" for site in SITES}))
        api._clients = clients
        return api, clients

    def test_standalone_handlers_read_all_pages_before_processing_courses(self):
        for site in ("mooc", "zyk"):
            handler = SITES[site]["handler"]
            first = ROWS[site]
            second = dict(first, courseId="other", id="other", courseInfoId="other")
            with self.subTest(site=site), patch.object(handler, "process_course") as process:
                client = site_client(site)
                client.my_course_list.side_effect = [{"rows": [first], "total": 2},
                                                     {"rows": [first, second], "total": 2}]
                handler(client=client)
                self.assertEqual([call.args[0] for call in process.call_args_list], [first, second])
                self.assertEqual(client.my_course_list.call_args.kwargs, {"page_num": 2, "page_size": 9999})
                process.reset_mock()
                client.my_course_list.side_effect = [{"rows": [first], "total": 2}, {"rows": [], "total": 2}]
                handler(client=client)
                process.assert_not_called()
                client.my_course_list.reset_mock()
                handler(client=client, course_rows=[second])
                client.my_course_list.assert_not_called()
                process.assert_called_once_with(second)

    def test_late_refresh_cannot_replace_a_newer_site_snapshot(self):
        api, clients = self.make_api({})
        read = clients["mooc"].my_course_list
        new = dict(ROWS["mooc"], courseName="最新课程")

        def slow_read(**kwargs):
            read.side_effect = None
            read.return_value = {"rows": [new]}
            api.my_course_list()
            return {"rows": [ROWS["mooc"]]}

        read.side_effect = slow_read
        api.my_course_list()
        read.side_effect = PlatformUnavailable("暂时不可用")
        snapshot = api.my_course_list()
        self.assertEqual(snapshot["unread"], ["MOOC"])
        self.assertEqual(snapshot["rows"][0]["courseName"], "最新课程")

    def test_pages_until_total_with_overlap_deduped_and_old_first_kwargs(self):
        r1, r2, r3, r4 = (dict(ROWS["mooc"], id=k, courseId=k) for k in ("a", "b", "c", "d"))
        mooc_pages = [
            {"rows": [r1, r2], "total": 4},
            {"rows": [r2, r3], "total": 4},
            {"rows": [r4], "total": 4},
        ]
        api, clients = self.make_api({"mooc": mooc_pages})
        found = api.my_course_list(page_size=2, strict=True)
        mooc_rows = [r for r in found["rows"] if r["_site"] == "mooc"]
        self.assertEqual([r["id"] for r in mooc_rows], ["a", "b", "c", "d"])
        self.assertEqual(found["unread"], [])
        calls = clients["mooc"].my_course_list.call_args_list
        self.assertEqual(calls[0].kwargs, {"page_size": 2, "strict": True})
        self.assertEqual(calls[1].kwargs, {"page_num": 2, "page_size": 2, "strict": True})

    def test_missing_total_keeps_single_page(self):
        api, clients = self.make_api({})
        api.my_course_list()
        for client in clients.values():
            client.my_course_list.assert_called_once_with(page_size=9999, strict=True)

    def test_first_empty_page_and_changing_totals_do_not_replace_the_snapshot(self):
        good = {"rows": [ROWS["mooc"]], "total": 1}
        new = dict(ROWS["mooc"], id="new", courseId="c2")
        for broken in ([{"rows": [], "total": 1}, good],
                       [{"rows": [new], "total": 2}, {"rows": [ROWS["mooc"]], "total": 3}],
                       [{"rows": [new], "total": 0}]):
            with self.subTest(broken=broken):
                api, clients = self.make_api({"mooc": [good] + broken})
                previous = api.my_course_list()
                found = api.my_course_list()
                self.assertEqual(found["unread"], ["MOOC"])
                self.assertEqual(found["rows"], previous["rows"])
                if not broken[0]["rows"]:
                    self.assertEqual(clients["mooc"].my_course_list.call_count, 2)

    def test_zjy_keeps_distinct_classes_and_offerings_deduped(self):
        base = ROWS["zjy"]
        a = dict(base, id="e1", courseInfoId="ci1", classId="k1")
        b = dict(base, id="e1", courseInfoId="ci1", classId="k2")  # another class
        c = dict(base, id="e1", courseInfoId="ci2", classId="k1")  # another offering

        api, _ = self.make_api({"zjy": [{"rows": [a, b], "total": 3}, {"rows": [a, b, c], "total": 3}]})
        zjy_rows = [r for r in api.my_course_list()["rows"] if r["_site"] == "zjy"]
        self.assertEqual([(r["courseInfoId"], r["classId"]) for r in zjy_rows],
                         [("ci1", "k1"), ("ci1", "k2"), ("ci2", "k1")])

    def test_incomplete_site_keeps_snapshot_unread_and_skips_mark_bare(self):
        good = [dict(ROWS["zjy"], id="old", courseInfoId="old-ci")]
        api, clients = self.make_api({"zjy": [{"rows": good, "total": 1}]})
        with patch("web.icve.mark_bare") as bare:
            first = api.my_course_list()
            self.assertEqual(bare.call_count, 1)
        self.assertEqual(len(first["rows"]), 3)

        page = {"rows": [dict(ROWS["zjy"], id="new")], "total": 5}
        for broken in (PlatformUnavailable("page failed"), {"rows": [], "total": 5}, page, None):
            clients["zjy"].my_course_list.side_effect = [page, broken]
            with self.subTest(broken=broken), patch("web.icve.mark_bare") as bare:
                found = api.my_course_list()
                self.assertEqual(bare.call_count, 0)
            zjy_ids = [r["id"] for r in found["rows"] if r["_site"] == "zjy"]
            self.assertEqual(zjy_ids, ["old"])
            self.assertIn("职教云", found["unread"])

    def test_auth_expiry_on_later_page_propagates(self):
        api, _ = self.make_api({"zjy": [{"rows": [ROWS["zjy"]], "total": 3}, AuthenticationExpired("过期")]})
        with self.assertRaises(AuthenticationExpired):
            api.my_course_list()


if __name__ == "__main__":
    unittest.main()
