import json
import tempfile
import unittest
from pathlib import Path

from core.issue_check import build_issue_check, format_issue_markdown, make_finding
from core.observability.findings import FIXTURE_HEADING, MAX_FIXTURES, normalize_fixture
from core.observability.redact import FIXTURE_NUMBER, fixture
from tools.save_fixture import extract, neutralize, replay, save
from tests.test_zhs_shared_answer import COURSE, FakeAI, FakeSharedClient, exam_item, runner, shared_cloze_question, shared_question


def question(**extra):
    raw = {"eid": "d0D6cRJGwAnp95Hel4+MoA==", "id": 1000011214, "name": "<p>阅读 <img src=\"https://oss.example.com/a.png?Signature=s3cr3t&Expires=9\"></p>",
           "questionType": {"id": 9, "name": "阅读理解（选择）/完型填空"}, "userId": 20211234, "createTime": 1764570000000,
           "questionOptions": [{"id": 9000001 + i, "content": "选项 %d" % i} for i in range(8)],
           "stuNo": "2021123456", "token": "tok-secret", "phone": "13800138000", "_local": 1}
    raw.update(extra)
    return raw


class FixtureRedactionTest(unittest.TestCase):
    def test_keeps_every_option_and_the_html_but_nothing_that_names_a_person(self):
        fx = fixture(question())
        self.assertEqual(len(fx["questionOptions"]), 8)
        self.assertEqual(fx["questionOptions"][7], {"id": 9000008, "content": "选项 7"})
        self.assertEqual(fx["id"], 1000011214)
        self.assertEqual(fx["questionType"], {"id": 9, "name": "阅读理解（选择）/完型填空"})
        self.assertIn('<img src="https://oss.example.com/a.png?[redacted]">', fx["name"])
        self.assertRegex(fx["eid"], r"^eid:[0-9a-f]{8}$")
        self.assertEqual((fx["userId"], fx["createTime"]), (FIXTURE_NUMBER, FIXTURE_NUMBER))
        self.assertEqual((fx["stuNo"], fx["token"], fx["phone"]), ("[hidden]",) * 3)
        self.assertNotIn("_local", fx)
        text = json.dumps(fx, ensure_ascii=False)
        for secret in ("d0D6cRJGwAnp95Hel4", "s3cr3t", "20211234", "2021123456", "tok-secret", "13800138000"):
            self.assertNotIn(secret, text)

    def test_is_idempotent_and_keeps_the_same_eid_for_the_same_question(self):
        fx = fixture(question())
        self.assertEqual(fixture(fx), fx)
        self.assertEqual(fixture(question())["eid"], fx["eid"])
        self.assertNotEqual(fixture(question(eid="other"))["eid"], fx["eid"])

    def test_shrinks_long_text_and_lists_to_fit_and_gives_up_cleanly(self):
        big = question(questionOptions=[{"id": i, "content": "长" * 900} for i in range(60)])
        fx = fixture(big)
        self.assertLessEqual(len(json.dumps(fx, ensure_ascii=False, separators=(",", ":"))), 12000)
        self.assertEqual(fixture(fx), fx)
        self.assertIsNone(fixture({"name": "长" * 5000}, max_chars=100))
        loop = {"id": 1}
        loop["self"] = loop
        self.assertEqual(fixture(loop), {"id": 1, "self": None})


class FixtureEvidenceTest(unittest.TestCase):
    def test_normalize_fixture_accepts_only_known_parsers(self):
        self.assertIsNone(normalize_fixture({"parser": "other", "question": {}}))
        self.assertIsNone(normalize_fixture({"parser": "mooc", "question": "x"}))
        self.assertEqual(normalize_fixture({"parser": "mooc", "question": {"id": 1}, "allow_images": True}),
                         {"parser": "mooc", "question": {"id": 1}})
        self.assertTrue(normalize_fixture({"parser": "zhs.exam", "question": {"id": 1}, "allow_images": True})["allow_images"])

    def test_diagnostic_carries_the_fixture_and_save_fixture_reads_it_back(self):
        finding = make_finding("paper_error", name="期末", detail="第 67 题：暂不支持题型 9", reason_key="qtype:9",
                               evidence={"stage": "parse_question", "fixture": {"parser": "zhs.shared", "question": question()}})
        check = build_issue_check({"id": "j", "kind": "answer", "platform": "zhs", "course": "c"}, findings=[finding])
        md = format_issue_markdown(check)
        self.assertIn("   - %s：" % FIXTURE_HEADING, md)
        self.assertNotIn("d0D6cRJGwAnp95Hel4", md)
        found = extract(md)
        self.assertEqual(found, [check["items"][0]["evidence"]["fixture"]])
        self.assertNotIn(FIXTURE_HEADING, format_issue_markdown(dict(check, items=[make_finding("paper_error", name="旧记录")])))

    def test_an_issue_check_keeps_at_most_five_fixtures(self):
        findings = [make_finding("paper_error", name="卷 %d" % i, reason_key="qtype:%d" % i,
                                 evidence={"stage": "parse_question", "fixture": {"parser": "mooc", "question": {"id": i}}})
                    for i in range(MAX_FIXTURES + 3)]
        check = build_issue_check({"id": "j", "kind": "answer", "platform": "mooc", "course": "c"}, findings=findings)
        self.assertEqual(sum("fixture" in it["evidence"] for it in check["items"]), MAX_FIXTURES)


class SaveFixtureToolTest(unittest.TestCase):
    def test_neutralize_hides_words_but_keeps_markup_ids_digits_and_type_names(self):
        raw = {"id": 7, "name": "<p>1949年 Beijing 是首都（ ）</p>", "questionType": {"id": 1, "name": "单选题"},
               "dataJson": json.dumps([{"SortOrder": 0, "Content": "北京 A"}], ensure_ascii=False)}
        out = neutralize(raw)
        self.assertEqual(out["name"], "<p>1949字 xxxxxxx 字字字（ ）</p>")
        self.assertEqual(out["questionType"], {"id": 1, "name": "单选题"})
        self.assertEqual(json.loads(out["dataJson"]), [{"SortOrder": 0, "Content": "字字 A"}])

    def test_saved_files_are_canonical_and_still_parse(self):
        with tempfile.TemporaryDirectory() as directory:
            for fx in ({"parser": "zhs.shared", "question": shared_cloze_question()},
                       {"parser": "mooc", "question": {"id": "q", "typeId": 1, "title": "哪项是乐器？", "dataJson": json.dumps(
                           [{"SortOrder": 3, "Content": "钢琴"}, {"SortOrder": 0, "Content": "桌子"}], ensure_ascii=False)}}):
                path, clean = save(fx, directory)
                stored = json.loads(Path(path).read_text(encoding="utf-8"))
                self.assertEqual(stored, clean)
                self.assertEqual(normalize_fixture(stored), stored)
                self.assertNotIn("国防", path.read_text(encoding="utf-8"))
                self.assertTrue(replay(stored))


class ParseFailureFixtureTest(unittest.TestCase):
    def test_a_failing_child_is_reported_with_its_whole_question_and_replays_the_same_failure(self):
        bad = shared_cloze_question(eid="p67", children=[
            {"id": 601, "eid": "c1", "name": "<p>国防仅指军事斗争。</p>", "questionType": {"id": 14, "name": "判断题"},
             "questionOptions": [{"id": 1, "content": "对"}, {"id": 2, "content": "错"}]}])
        client = FakeSharedClient([shared_question("e1"), bad])
        result = runner(client, FakeAI(["B"])).run_paper(COURSE, exam_item(), 2)
        fx = result["findings"][0]["evidence"]["fixture"]
        self.assertEqual(fx["parser"], "zhs.shared")
        self.assertEqual(fx["question"]["questionChildrens"][0]["questionType"], {"id": 14, "name": "判断题"})
        with self.assertRaisesRegex(ValueError, "暂不支持题型 14"):
            replay(fx)



MANIFEST = ('!function(e){n.e=function(e){f.src=n.p+"static/js/"+e+"."+{0:"5d32cbfea73eacf2d536",'
            '5:"b27d7bbcf869eaf10186"}[e]+".js"},n.p="./"}([]);')
PAGE = ('<script src=//cdn.example.com/jquery.min.js></script><script src=./static/js/manifest.ba61.js></script>'
        '<script type=text/javascript src="./static/js/app.3577.js?v=1"></script>')


class PlatformFrontendToolTest(unittest.TestCase):
    BASE = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html"

    def test_finds_the_pages_own_scripts_and_webpack_chunks(self):
        from tools.platform_frontend import chunk_urls, script_urls

        self.assertEqual(script_urls(PAGE, self.BASE), [
            "https://onlineexamh5new.zhihuishu.com/static/js/manifest.ba61.js",
            "https://onlineexamh5new.zhihuishu.com/static/js/app.3577.js?v=1"])
        self.assertEqual(chunk_urls(MANIFEST, self.BASE), [
            "https://onlineexamh5new.zhihuishu.com/static/js/0.5d32cbfea73eacf2d536.js",
            "https://onlineexamh5new.zhihuishu.com/static/js/5.b27d7bbcf869eaf10186.js"])

    def test_fetches_caches_reports_changes_and_greps(self):
        from tools.platform_frontend import fetch_site, grep

        pages = {self.BASE: PAGE, "https://onlineexamh5new.zhihuishu.com/static/js/manifest.ba61.js": MANIFEST,
                 "https://onlineexamh5new.zhihuishu.com/static/js/app.3577.js?v=1": "init()",
                 "https://onlineexamh5new.zhihuishu.com/static/js/0.5d32cbfea73eacf2d536.js": "x",
                 "https://onlineexamh5new.zhihuishu.com/static/js/5.b27d7bbcf869eaf10186.js":
                     'save(){return api.saveStudentAnswer({eid:q.eid,answer:t})}'}

        class Response:
            def __init__(self, text):
                self.content = text.encode("utf-8")

            def raise_for_status(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            index, changes = fetch_site(self.BASE, directory, get=lambda url: Response(pages[url]))
            self.assertIsNone(changes)
            self.assertEqual(len(index["files"]), 5)
            hits = grep(directory, r"saveStudentAnswer\(", context=12)
            self.assertEqual([h[0] for h in hits], ["5.b27d7bbcf869eaf10186.js"])
            self.assertIn("«saveStudentAnswer(»{eid:q.eid", hits[0][2])
            pages["https://onlineexamh5new.zhihuishu.com/static/js/app.3577.js?v=1"] = "init(2)"
            _, changes = fetch_site(self.BASE, directory, get=lambda url: Response(pages[url]))
            self.assertEqual(changes, {"added": [], "removed": [], "changed": ["app.3577.js"]})

if __name__ == "__main__":
    unittest.main()
