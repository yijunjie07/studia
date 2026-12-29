import html
import json
import unittest
from unittest.mock import patch

import requests

from core.auth import AuthenticationExpired, PlatformUnavailable
from cx.api import CxApi, CxCaptchaRequired
from cx.homework import decode_homework_draft


HOME_URL = "https://mooc1.chaoxing.com/visit/stucoursemiddle"
SHELL_URL = "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu"
LIST_URL = "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/list"
DRAFT_URL = "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/dowork"
COURSE = {"courseId": "101", "clazzId": "202", "cpi": "303"}


class Response:
    status_code = 200
    content = b""
    headers = {}
    url = HOME_URL

    def __init__(self, text="", *, status=200, headers=None, url=None):
        self.text = text
        self.status_code = status
        self.headers = headers or {}
        self.url = url or HOME_URL

    def close(self):
        pass


class Session:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if callable(reply):
            reply = reply(kwargs.get("params") or {})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        pass


def home(work_enc="enc-abc", extra=""):
    return ('<html><body><input id="workEnc" name="workEnc" value="%s">%s</body></html>'
            % (work_enc, extra))


def item(work_id, title, status, deadline="", *, data_url=None):
    url = data_url or ("https://mooc1.chaoxing.com/mooc-ans/mooc2/work/dowork?"
                       "courseId=101&classId=202&workId=%s" % work_id)
    deadline_html = '<p class="time fl">%s</p>' % deadline if deadline else ""
    return ('<li onclick="goTask(this);" data="%s">'
            '<p class="overHidden2 fl">%s</p>'
            '<p class="status fl">%s</p>%s</li>' % (url, title, status, deadline_html))


def page(*items, total_pages=None, pager="", empty_marker=""):
    if total_pages is not None:
        pager = '<input type="hidden" id="totalPage" value="%d">' % total_pages
    return "<html><body><ul class='ulDiv'>%s</ul>%s%s</body></html>" % (
        "".join(items), pager, empty_marker)


def draft_item(status="已保存", link=None):
    target = link or (DRAFT_URL + "?courseId=101&classId=202&cpi=303&workId=9001&answerId=404&enc=private")
    return item("9001", "实验", status, data_url=target.replace("&", "&amp;"))


def draft_form():
    return """
    <form id="submitForm" action="/mooc-ans/work/addStudentWorkNewWeb?token=secret&amp;totalQuestionNum=3">
      <input type="hidden" name="courseId" value="101">
      <input type="hidden" name="classId" value="202">
      <input type="hidden" name="cpi" value="303">
      <input type="hidden" name="workRelationId" value="9001">
      <input type="hidden" name="workAnswerId" value="404">
      <input type="hidden" name="enc_work" value="secret">
      <div class="questionLi singleQuesId" data="10">
        <h3 class="mark_name">1. <span>(多选题)</span>选出偶数</h3>
        <div class="stem_answer">
          <div class="answerBg"><span class="num_option_dx" data="C">C</span><div class="answer_p">4</div></div>
          <div class="answerBg"><span class="num_option_dx" data="A">A</span><div class="answer_p">2</div></div>
          <div class="answerBg"><span class="num_option_dx" data="B">B</span><div class="answer_p">1</div></div>
        </div>
        <input type="hidden" name="answertype10" value="1">
        <input type="hidden" name="answer10" value="AC">
      </div>
      <div class="questionLi singleQuesId" data="11">
        <h3 class="mark_name">2. (判断题) 2 是奇数</h3>
        <input type="hidden" name="answertype11" value="3">
        <input type="hidden" name="answer11" value="false">
      </div>
      <div class="questionLi singleQuesId" data="12">
        <h3 class="mark_name">3. (文件上传题) 实验报告</h3>
        <input type="hidden" name="answertype12" value="17">
        <input type="hidden" name="answer12" value="secret">
      </div>
    </form>"""


def choice_draft(answer="AC"):
    form = draft_form().split('<div class="questionLi singleQuesId" data="12">')[0] + "</form>"
    form = form.replace('id="submitForm"', 'id="submitForm" method="post"')
    form = form.replace('token=secret&amp;totalQuestionNum=3',
                        '_classId=202&amp;courseid=101&amp;token=secret&amp;totalQuestionNum=2')
    form = form.replace('value="AC"', 'value="%s"' % answer)
    return form.replace('</form>', """
        <input type="hidden" name="standardEnc" value="original">
        <input type="hidden" name="pyFlag" value="">
        <input type="hidden" name="answerwqbid" value="">
        <input type="hidden" name="knowledgeid" value="0">
        <input type="hidden" name="mooc2" value="1"></form>""")


def draft_read(form):
    return [Response(home()), Response(page(draft_item())), Response(form)]


def choice_layout_draft(blocks_html, kind="0", answer="B"):
    form = choice_draft().replace('name="answertype10" value="1"', 'name="answertype10" value="%s"' % kind)
    form = form.replace('name="answer10" value="AC"', 'name="answer10" value="%s"' % answer)
    start = form.index('<div class="stem_answer">')
    end = form.index('<input type="hidden" name="answertype10"')
    return form[:start] + '<div class="stem_answer">\n' + blocks_html + '\n        </div>\n        ' + form[end:]


def hover_row(label, text, data=None, cls="hoverDiv"):
    data = label if data is None else data
    span_cls = "num_option_dx" if label in ("C", "D") else "num_option"
    return ('<div class="%s"><span class="%s" data="%s">%s</span>'
            '<div class="answer_p">%s</div></div>' % (cls, span_cls, data, label, text))


def matching_draft():
    form = choice_draft().replace("2. (判断题) 2 是奇数", "2. (连线题) 连接城市和省份")
    start = form.index('<input type="hidden" name="answertype11"')
    end = form.index('</div>', start)
    return form[:start] + """
        <input type="hidden" name="answertype11" value="11">
        <div class="stem_answer">
          <div class="line_wid_half fr">
            <div class="lineCt"><span data="internal-2">B．</span><div class="wid350">浙江</div></div>
            <div class="lineCt"><span data="internal-1">A.</span><div class="wid350"><p>广东</p></div></div>
          </div>
          <div class="line_wid_half fl">
            <div class="lineCt"><span data="internal-3">1、</span><div class="wid350">杭州</div></div>
            <div class="lineCt"><span data="internal-4">2.</span><div class="wid350">广州</div></div>
          </div>
          <input type="hidden" name="answer11" value="private-pairs">
        </div>""" + form[end:]


def compound_draft():
    head = choice_draft().split('<div class="questionLi singleQuesId" data="11">')[0]
    head = head.replace("totalQuestionNum=2", "totalQuestionNum=4")
    head = head.replace('name="answertype10" value="1"', 'name="answertype10" value="0"')
    head = head.replace('value="AC"', 'value="A"')
    return head + """
      <div class="questionLi" data="20" typename="阅读理解">
        <h3 class="mark_name">2. <span class="colorShallow">(阅读理解)</span>阅读下文</h3>
        <p>材料第一段</p>
        <h3>材料小标题</h3>
        <p>材料第二段 <input type="hidden" value="hidden-token"></p>
        <div class="clear"></div>
        <p>不在材料里</p>
        <input type="hidden" name="answertype20" value="0">
        <input type="hidden" name="answer20" value="secret-answer-json">
        <div class="readComprehensionQues">
          <div class="reading_answer" data="201" itemid="item-secret" qtype="0">
            <div class="reader_answer_tit">(1) <span class="read_type">(单选题)</span>第一问</div>
            <p>题干补充段落</p>
            <div class="stem_answer">
              <div class="hoverDiv"><span class="num_option" data="A">A</span><div class="answer_p">甲</div></div>
              <div class="answerBg"><span class="num_option" data="B">B</span><div class="answer_p">乙</div></div>
              <script>var secret = 1;</script>
            </div>
          </div>
          <div class="reading_answer" data="202" itemid="item-secret2" qtype="1">
            <div class="reader_answer_tit">(2) 第二问</div>
            <div class="stem_answer">
              <div class="answerBg"><span class="num_option_dx" data="C">C</span><div class="answer_p">丙</div></div>
              <div class="answerBg"><span class="num_option_dx" data="D">D</span><div class="answer_p">丁</div></div>
            </div>
          </div>
        </div>
      </div>
      <div class="questionLi" data="21" typename="共用选项">
        <h3 class="mark_name">3. (共用选项) 选择对应项</h3>
        <p>共用材料</p>
        <div class="B-info">
          <div class="stem_answer padleft20">
            <div class="padbtom10"><span>A.</span><div class="p_wid805">选项甲</div></div>
            <div class="padbtom10"><span>B.</span><div class="p_wid805">选项乙</div></div>
          </div>
          <div class="B-answer-ct">
            <div class="B-tit">(1) 子题甲</div>
            <div class="B-answerCon"><span choice_name="A" class="check_answer">A</span></div>
            <input type="hidden" name="answer211" value="A">
          </div>
          <div class="B-answer-ct">
            <div class="B-tit">(2) 子题乙</div>
            <div class="B-answerCon"><span choice_name="B">B</span></div>
            <input type="hidden" name="answer212" value="B">
          </div>
        </div>
        <input type="hidden" name="answertype21" value="1">
        <input type="hidden" name="answer21" value="A">
      </div>
      <div class="questionLi singleQuesId" data="30" typename="连线题">
        <h3 class="mark_name">4. (连线题) 配对</h3>
        <input type="hidden" name="answertype30" value="11">
        <input type="hidden" name="answer30" value="">
      </div>
        <input type="hidden" name="standardEnc" value="original">
        <input type="hidden" name="pyFlag" value="">
        <input type="hidden" name="answerwqbid" value="">
        <input type="hidden" name="knowledgeid" value="0">
        <input type="hidden" name="mooc2" value="1">
      </form>"""


def reading_saved_draft(value):
    form = compound_draft().replace('name="answertype20" value="0"', 'name="answertype20" value="15"')
    form = form.replace('itemid="item-secret"', 'itemid="ia-secret"')
    form = form.replace('itemid="item-secret2"', 'itemid="ib-secret"')
    form = form.replace("secret-answer-json", html.escape(value, quote=True))
    last_choice = '<div class="answer_p">丁</div></div>'
    return form.replace(last_choice, last_choice + """
              <div class="answerBg"><span class="num_option_dx" data="E">E</span><div class="answer_p">戊</div></div>
            </div>
          </div>
          <div class="reading_answer" itemid="ic-secret" qtype="3">
            <div class="reader_answer_tit">(3) 判断小题</div>
            <div class="stem_answer">
              <div class="hoverDiv"><span class="num_option" data="true">A</span><div class="answer_p">对</div></div>
              <div class="hoverDiv"><span class="num_option" data="false">B</span><div class="answer_p">错</div></div>""")


@patch("cx.api.time.sleep")
class CxHomeworkTest(unittest.TestCase):
    def test_matching_preview_shows_separate_groups_in_display_order_only(self, _sleep):
        session = Session(*draft_read(matching_draft()))
        result = CxApi(session=session).homework_preview(COURSE, "9001")
        first, second = result["questions"]
        self.assertEqual(first["answer"], "AC")
        self.assertEqual(second.get("groups"), [["1. 杭州", "2. 广州"], ["B. 浙江", "A. 广东"]])
        self.assertEqual(second["answer"], "")
        self.assertIn("学习通", second["note"])
        self.assertNotIn("kind", second)
        self.assertNotIn("version", result)
        self.assertNotIn("internal-", str(result))
        self.assertNotIn("private-pairs", str(result))
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)

    def test_ambiguous_or_media_matching_groups_fall_back_as_a_whole(self, _sleep):
        form = matching_draft()
        for changed in (form.replace("half fr", "half fl"), form.replace("A.", "B."),
                        form.replace("杭州", ""), form.replace("广州", '<img src="private">'),
                        form.replace("杭州", "<textarea>private</textarea>")):
            with self.subTest():
                session = Session(*draft_read(changed))
                result = CxApi(session=session).homework_preview(COURSE, "9001")
                item = result["questions"][1]
                self.assertNotIn("groups", item)
                self.assertNotIn("private", str(item))
                self.assertTrue(item["note"])
                self.assertNotIn("version", result)

    def test_matching_labels_must_be_unambiguous_across_both_columns(self, _sleep):
        form = matching_draft().replace('<div class="line_wid_half fl">',
                                        '</div><div class="stem_answer"><div class="line_wid_half fl">')
        label = '<span data="internal-3">'
        for prefix, expected in (("<span></span>", ["1. 杭州", "2. 广州"]), ("<span>9.</span>", None)):
            with self.subTest(prefix=prefix):
                session = Session(*draft_read(form.replace(label, prefix + label)))
                preview = CxApi(session=session).homework_preview(COURSE, "9001")
                question = preview["questions"][1]
                self.assertNotIn("version", preview)
                if expected:
                    self.assertEqual(question.get("groups"), [expected, ["B. 浙江", "A. 广东"]])
                else:
                    self.assertNotIn("groups", question)

    def test_matching_markup_prevents_reusing_an_editable_version(self, _sleep):
        original = choice_draft()
        changed = original.replace("2 是奇数</h3>", '2 是奇数</h3><div class="line_wid_half fl"></div>')
        session = Session(*draft_read(original), *draft_read(changed), *draft_read(changed))
        api = CxApi(session=session)
        version = api.homework_preview(COURSE, "9001")["version"]
        with self.assertRaises(ValueError):
            api.homework_submit(COURSE, "9001", version, confirmed=True)
        self.assertNotIn("version", api.homework_preview(COURSE, "9001"))
        self.assertTrue(all(method == "GET" for method, _, _ in session.calls))

    def test_partial_compound_markup_overrides_stale_judge_type(self, _sleep):
        base = choice_draft()
        cases = [base.replace("2 是奇数</h3>", '配对</h3><div class="%s"></div>' % marker)
                 for marker in ("reading_answer", "B-answer-ct", "lineCt")]
        cases.append(base.replace('data="11"', 'data="11" typename="阅读理解"'))
        for index, form in enumerate(cases):
            with self.subTest(case=index):
                result = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
                self.assertNotIn("version", result)
                self.assertNotIn("kind", result["questions"][1])
                self.assertEqual(result["questions"][1]["answer"], "")

    def test_manual_save_then_confirm_the_reread_version(self, _sleep):
        form = choice_draft()
        saved = choice_draft("A").replace('value="false"', 'value="true"')
        accepted = Response('{"status":true}')
        session = Session(*draft_read(form), *draft_read(form), accepted, *draft_read(saved),
                          *draft_read(saved), accepted, Response(home()), Response(page(draft_item("已提交"))))
        api = CxApi(session=session)
        preview = api.homework_preview(COURSE, "9001")
        self.assertEqual([q["kind"] for q in preview["questions"]], ["multiple", "judge"])
        self.assertNotIn("secret", str(preview))
        updated = api.homework_save(COURSE, "9001", preview["version"], ["A", "对"])
        self.assertNotEqual(preview["version"], updated["version"])
        self.assertEqual([q["answer"] for q in updated["questions"]], ["A", "对"])
        with self.assertRaises(ValueError):
            api.homework_submit(COURSE, "9001", updated["version"], confirmed=False)
        self.assertEqual(api.homework_submit(COURSE, "9001", updated["version"], confirmed=True),
                         {"submitted": True})
        writes = [(url, kwargs) for method, url, kwargs in session.calls if method == "POST"]
        self.assertEqual(len(writes), 2)
        for (url, kwargs), flag in zip(writes, ["1", ""]):
            self.assertEqual(url, "https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNewWeb")
            self.assertFalse(kwargs["allow_redirects"])
            for fields in (kwargs["data"], kwargs["params"]):
                self.assertEqual(fields["pyFlag"], flag)
                self.assertEqual(fields["saveStatus"], "1")
            self.assertEqual(kwargs["data"]["answerwqbid"], "10,11,")
            self.assertEqual(kwargs["data"]["answer11"], "true")
            self.assertEqual(kwargs["data"]["answer10"], "A")
            self.assertEqual(kwargs["params"]["token"], "secret")

    def test_ambiguous_or_incomplete_forms_stay_read_only(self, _sleep):
        form = choice_draft()
        for changed in (draft_form(), form.replace('action="/', 'action="https://evil.example/'),
                        form.replace("_classId=202", "_classId=303"), form.replace("post", "get"),
                        form.replace("token=secret", "token=secret&amp;pyFlag=1"),
                        form.replace("</form>", '<input type="hidden" name="answer11" value="true"></form>'),
                        form.replace("</form>", '<input type="hidden" name="extra" value="1"></form>')):
            session = Session(*draft_read(changed))
            self.assertNotIn("version", CxApi(session=session).homework_preview(COURSE, "9001"))

    def test_submit_requires_the_same_session_complete_answers_and_a_confirmed_list_row(self, _sleep):
        form = choice_draft()
        for incomplete in (choice_draft(""), form.replace('value="false"', 'value=""')):
            session = Session(*draft_read(incomplete), *draft_read(incomplete))
            api = CxApi(session=session)
            version = api.homework_preview(COURSE, "9001")["version"]
            with self.assertRaisesRegex(ValueError, "未作答"):
                api.homework_submit(COURSE, "9001", version, confirmed=True)
            self.assertTrue(all(m == "GET" for m, _, _ in session.calls))

        session = Session(*draft_read(form), *draft_read(form), Response('{"status":true}'),
                          Response(home()), Response(page(draft_item("已提交"), draft_item())))
        api = CxApi(session=session)
        version = api.homework_preview(COURSE, "9001")["version"]
        with self.assertRaises(ValueError):
            CxApi(session=session).homework_submit(COURSE, "9001", version, confirmed=True)
        with self.assertRaises(PlatformUnavailable):
            api.homework_submit(COURSE, "9001", version, confirmed=True)
        with self.assertRaises(ValueError):
            api.homework_submit(COURSE, "9001", version, confirmed=True)
        self.assertEqual(sum(m == "POST" for m, _, _ in session.calls), 1)

    def test_expired_and_superseded_versions_cannot_trigger_requests(self, _sleep):
        session = Session(*draft_read(choice_draft()), *draft_read(choice_draft()))
        api = CxApi(session=session)
        with patch("cx.api.time.monotonic", return_value=0):
            old, current = [api.homework_preview(COURSE, "9001")["version"] for _ in range(2)]
            with self.assertRaises(ValueError):
                api.homework_save(COURSE, "9001", old, ["A", "对"])
        with patch("cx.api.time.monotonic", return_value=901), self.assertRaises(ValueError):
            api.homework_submit(COURSE, "9001", current, confirmed=True)
        self.assertEqual(len(session.calls), 6)

    def test_save_and_submit_fail_closed_and_consume_version_before_writing(self, _sleep):
        form = choice_draft()
        for newer, answers in ((choice_draft("C"), None), (form.replace("偶数", "奇数"), None),
                               (form, ["AC", "true"]), (form, ["Z", "对"]), (form, ["AC"]),
                               (form, ["AA", "错"]), (form, ["", "错"]), (choice_draft(""), None)):
            session = Session(*draft_read(form), *draft_read(newer))
            api = CxApi(session=session)
            version = api.homework_preview(COURSE, "9001")["version"]
            with self.assertRaises(ValueError):
                if answers is None:
                    api.homework_submit(COURSE, "9001", version, confirmed=True)
                else:
                    api.homework_save(COURSE, "9001", version, answers)
            self.assertFalse(any(m == "POST" for m, _, _ in session.calls))
        for reply, error in ((requests.Timeout(), PlatformUnavailable), (Response("验证码"), CxCaptchaRequired),
                             (Response('{"status":"false"}'), PlatformUnavailable),
                             (Response('{"status":true}'), PlatformUnavailable)):
            session = Session(*draft_read(form), *draft_read(form), reply, *draft_read(form))
            api = CxApi(session=session)
            version = api.homework_preview(COURSE, "9001")["version"]
            with self.assertRaises(error):
                api.homework_save(COURSE, "9001", version, ["A", "对"])
            with self.assertRaises(ValueError):
                api.homework_save(COURSE, "9001", version, ["A", "对"])
            self.assertEqual(sum(m == "POST" for m, _, _ in session.calls), 1)

    def test_preview_reads_only_a_current_draft_and_keeps_platform_fields_private(self, _sleep):
        listing = Response(page(draft_item()))
        session = Session(Response(home()), listing, Response(home()), listing, Response(draft_form()))
        client = CxApi(session=session)
        rows = client.homeworks(COURSE)
        self.assertEqual(rows, [{"id": "9001", "name": "实验", "status": "暂存", "deadline": "", "preview": True}])
        self.assertEqual(len(session.calls), 2)
        preview = client.homework_preview(COURSE, "9001")
        first, second, last = preview["questions"]
        self.assertEqual(first["title"], "1. (多选题) 选出偶数")
        self.assertEqual(first["options"], ["C. 4", "A. 2", "B. 1"])
        self.assertEqual(first["answer"], "AC")
        self.assertEqual(second["answer"], "错")
        self.assertTrue(last["note"])
        self.assertEqual(last["answer"], "")
        self.assertNotIn("secret", str(preview))
        self.assertNotIn("private", str(preview))
        self.assertEqual([call[1] for call in session.calls], [HOME_URL, LIST_URL, HOME_URL, LIST_URL, DRAFT_URL])
        self.assertTrue(all(method == "GET" and not kwargs["allow_redirects"] for method, _, kwargs in session.calls))
        self.assertEqual(session.calls[-1][2]["params"]["answerId"], "404")

    def test_plain_stem_includes_visible_sibling_paragraphs_and_stays_editable(self, _sleep):
        form = choice_draft().replace(
            "选出偶数</h3>",
            '选出偶数</h3><p>第一段 <span hidden>hidden-secret</span></p>'
            '<p style="display:none">style-secret</p><p>第二段</p>'
        ).replace(
            "2 是奇数</h3>",
            "2 是奇数</h3><p>判断补充</p>",
        )
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertIn("version", preview)
        first, second = preview["questions"]
        self.assertEqual(first["title"], "1. (多选题) 选出偶数\n第一段\n第二段")
        self.assertEqual(first["kind"], "multiple")
        self.assertEqual(first["answer"], "AC")
        self.assertEqual(second["title"], "2. (判断题) 2 是奇数\n判断补充")
        self.assertEqual(second["kind"], "judge")
        self.assertEqual(second["answer"], "错")
        for leaked in ("hidden-secret", "style-secret"):
            self.assertNotIn(leaked, str(preview))
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)

    def test_conflicting_option_data_and_visible_label_makes_whole_draft_read_only(self, _sleep):
        form = choice_draft().replace('data="C">C</span>', 'data="C">D</span>')
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertNotIn("version", preview)
        first = preview["questions"][0]
        self.assertNotIn("kind", first)
        self.assertEqual(first["options"], [])
        self.assertEqual(first["answer"], "")
        self.assertTrue(first["note"])
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)

    def test_sibling_paragraph_change_invalidates_old_version_without_writing(self, _sleep):
        original = choice_draft().replace("选出偶数</h3>", "选出偶数</h3><p>原条件</p>")
        changed = original.replace("<p>原条件</p>", "<p>新条件</p>")
        for submit in (False, True):
            with self.subTest(submit=submit):
                session = Session(*draft_read(original), *draft_read(changed))
                api = CxApi(session=session)
                version = api.homework_preview(COURSE, "9001")["version"]
                with self.assertRaisesRegex(ValueError, "草稿已变化"):
                    if submit:
                        api.homework_submit(COURSE, "9001", version, confirmed=True)
                    else:
                        api.homework_save(COURSE, "9001", version, ["A", "错"])
                self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 6)

    def test_plain_stem_after_hidden_question_number_is_still_visible(self, _sleep):
        form = choice_draft().replace('<h3 class="mark_name">2. (判断题) 2 是奇数</h3>',
                                      '<h3 class="mark_name" aria-hidden="true">2.</h3><p>判断正误</p>')
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertIn("判断正误", preview["questions"][1]["title"])

    def test_preview_rejects_non_drafts_and_untrusted_or_ambiguous_links(self, _sleep):
        target = DRAFT_URL + "?courseId=101&classId=202&cpi=303&workId=9001&answerId=404&enc=private"
        cases = [draft_item(label) for label in ("未交", "已过期", "已完成", "未开始", "已保存，已关闭", "未知状态")]
        cases.extend(draft_item(link=url) for url in (
            target.replace("mooc1.chaoxing.com", "evil.example"),
            target.replace("mooc1.chaoxing.com", "bad@mooc1.chaoxing.com"),
            target.replace("mooc1.chaoxing.com", "mooc1.chaoxing.com:8888"),
            target.replace("https:", "http:"), target.replace("/dowork", "/exam/start"),
            target.replace("101", "999"), target.replace("202", "999"), target.replace("303", "999"),
            target.replace("404", "0"), target.replace("&answerId=404", ""),
            target + "&answerId=999", target + "&redo=1", target + "&workId=888",
        ))
        for row in cases:
            with self.subTest(row=row):
                session = Session(Response(home()), Response(page(row)))
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homework_preview(COURSE, "9001")
                self.assertEqual([call[1] for call in session.calls], [HOME_URL, LIST_URL])

    def test_preview_rechecks_saved_status_and_does_not_reopen_submitted_work(self, _sleep):
        session = Session(Response(home()), Response(page(draft_item())),
                          Response(home()), Response(page(draft_item("已提交"))))
        client = CxApi(session=session)
        self.assertTrue(client.homeworks(COURSE)[0]["preview"])
        with self.assertRaises(PlatformUnavailable):
            client.homework_preview(COURSE, "9001")
        self.assertEqual(len(session.calls), 4)

    def test_preview_stops_on_conflicting_rows_even_across_pages(self, _sleep):
        draft = draft_item()
        submitted = draft_item("已提交")
        for replies in ([page(draft, submitted)], [page(draft, total_pages=2), page(submitted)]):
            session = Session(Response(home()), *map(Response, replies))
            with self.assertRaises(PlatformUnavailable):
                CxApi(session=session).homework_preview(COURSE, "9001")
            self.assertNotIn(DRAFT_URL, [call[1] for call in session.calls])

    def test_text_answers_follow_the_numbered_fields_and_media_needs_the_platform(self, _sleep):
        form = draft_form().replace("选出偶数", '<img src="https://example.com/?secret">')
        form = form.replace('name="answertype11" value="3"', 'name="answertype11" value="2"')
        form = form.replace('<input type="hidden" name="answer11" value="false">', """
            <input type="hidden" name="tiankongsize11" value="2">
            <textarea name="answerEditor112">乙</textarea>
            <textarea name="answerEditor111">&lt;p&gt;甲&lt;/p&gt;</textarea>""")
        form = form.replace('name="answertype12" value="17"', 'name="answertype12" value="4"')
        form = form.replace('<input type="hidden" name="answer12" value="secret">',
                            '<textarea name="answer12">翻译结果</textarea>')
        session = Session(Response(home()), Response(page(draft_item())), Response(form))
        first, second, last = CxApi(session=session).homework_preview(COURSE, "9001")["questions"]
        self.assertTrue(first["note"])
        self.assertFalse(first["answer"])
        self.assertNotIn("secret", str(first))
        self.assertEqual(second["answer"], "甲；乙")
        self.assertEqual(last["answer"], "翻译结果")

    def test_compound_preview_splits_reading_and_shared_options_read_only(self, _sleep):
        form = compound_draft()
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertNotIn("version", preview)
        self.assertEqual(len(preview["questions"]), 4)
        normal, reading, shared, matching = preview["questions"]
        self.assertEqual(normal["kind"], "single")
        self.assertNotIn("parts", matching)
        self.assertEqual(matching["options"], [])

        self.assertEqual(reading["title"], "2. (阅读理解) 阅读下文")
        self.assertEqual(reading["material"], "材料第一段\n材料小标题\n材料第二段")
        self.assertEqual(reading["options"], [])
        self.assertEqual(reading["answer"], "")
        self.assertEqual(reading["note"], "暂存答案请在学习通核对")
        self.assertNotIn("kind", reading)
        self.assertEqual(reading["parts"], [
            {"title": "(1) (单选题) 第一问\n题干补充段落", "options": ["A. 甲", "B. 乙"]},
            {"title": "(2) 第二问", "options": ["C. 丙", "D. 丁"]},
        ])

        self.assertEqual(shared["material"], "共用材料")
        self.assertEqual(shared["options"], ["A. 选项甲", "B. 选项乙"])
        self.assertEqual(shared["answer"], "")
        self.assertEqual(shared["note"], "暂存答案请在学习通核对")
        self.assertNotIn("kind", shared)
        self.assertEqual(shared["parts"], [
            {"title": "(1) 子题甲", "options": []},
            {"title": "(2) 子题乙", "options": []},
        ])
        for leaked in ("hidden-token", "answer20", "answer21", "check_answer", "choice_name",
                       "item-secret", "var secret", "不在材料里"):
            self.assertNotIn(leaked, str(preview))

        draft = decode_homework_draft(form, {
            "courseId": "101", "classId": "202", "cpi": "303", "workId": "9001", "answerId": "404",
        })
        self.assertIsNone(draft.form)
        with self.assertRaisesRegex(ValueError, "只能在学习通处理"):
            draft.payload(["B", "", "", ""], submit=False)
        self.assertTrue(all(m == "GET" for m, _, _ in session.calls))

    def test_saved_reading_choices_with_formulas_remain_bound_to_their_part(self, _sleep):
        formula = '<img class="ans-latex-moudle" data="%22x%2By%22" src="https://example.org/hidden">'
        answers = ('[{"item-secret2":{"type":1,"answer":"CD"},'
                   '"item-secret":{"type":0,"answer":"B"}}]')
        form = compound_draft().replace("secret-answer-json", answers.replace('"', "&quot;"))
        form = form.replace("材料第一段", "变量" + formula).replace("乙</div>", formula + "</div>", 1)
        session = Session(*draft_read(form))
        result = CxApi(session=session).homework_preview(COURSE, "9001")
        reading = result["questions"][1]
        self.assertEqual([p.get("savedAnswer") for p in reading["parts"]], ["B", "CD"])
        self.assertIn("[公式：x+y]", reading["material"])
        self.assertEqual(reading["parts"][0]["options"][1], "B. [公式：x+y]")
        self.assertNotIn("version", result)
        self.assertNotIn("item-secret", str(result))
        self.assertNotIn("example.org", str(result))
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)

    def test_aria_hidden_reading_number_still_delimits_visible_material(self, _sleep):
        form = compound_draft().replace(
            '<h3 class="mark_name">2. <span class="colorShallow">(阅读理解)</span>阅读下文</h3>',
            '<h3 class="mark_name" aria-hidden="true">private</h3>')
        result = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        reading = result["questions"][1]
        self.assertEqual(reading["title"], "第 2 题")
        self.assertEqual(reading.get("material"), "材料第一段\n材料小标题\n材料第二段")
        self.assertEqual([len(part["options"]) for part in reading["parts"]], [2, 2])
        self.assertNotIn("private", str(result))
        self.assertNotIn("version", result)

    def test_shared_option_marker_can_precede_the_options_and_split_question_titles(self, _sleep):
        form = compound_draft().replace('<div class="B-info">',
                                        '<div class="stem_answer"><p class="B-info">共用选项</p>')
        form = form.replace('<div class="B-tit">(1) 子题甲</div>', '<p class="B-tit">(1)</p><p>子题甲</p>')
        form = form.replace('name="answer21" value="A">',
                            'name="answer21" value="A"><span class="asFlagBtn"><svg></svg>标记</span>')
        result = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        row = result["questions"][2]
        self.assertEqual(row["options"], ["A. 选项甲", "B. 选项乙"])
        self.assertEqual(row["parts"][0], {"title": "(1)\n子题甲", "options": []})
        self.assertEqual(row["material"], "共用材料")
        self.assertNotIn("version", result)

    def test_only_the_shared_option_container_provides_choices(self, _sleep):
        for label in ("A", "C"):
            with self.subTest(label=label):
                extra = '<div class="padbtom10"><span>%s.</span><div class="p_wid805">注释</div></div>' % label
                form = compound_draft().replace("<p>共用材料</p>", "<p>共用材料</p>" + extra)
                session = Session(*draft_read(form))
                preview = CxApi(session=session).homework_preview(COURSE, "9001")
                row = preview["questions"][2]
                self.assertEqual(row["options"], ["A. 选项甲", "B. 选项乙"])
                self.assertEqual(len(row["parts"]), 2)
                self.assertNotIn("version", preview)

    def test_shared_options_also_work_without_the_padding_class(self, _sleep):
        form = compound_draft().replace('class="stem_answer padleft20"', 'class="stem_answer"')
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertEqual(preview["questions"][2]["options"], ["A. 选项甲", "B. 选项乙"])
        self.assertNotIn("version", preview)

    def test_draft_omits_hidden_text_controls_and_scripts_from_all_compound_fields(self, _sleep):
        hidden = ('<script>private()</script><p hidden>private</p><textarea>private</textarea>'
                  '<span style="display: none">private</span><span aria-hidden="true">private</span>')
        reading = compound_draft().replace("<p>材料第一段", hidden + "<p>材料第一段")
        reading = reading.replace("第一问", "第一问" + hidden).replace("选项乙", "选项乙" + hidden)
        matching = matching_draft().replace("杭州", '杭州<span hidden>private</span>')
        for form, expected in ((reading, "材料第一段"), (matching, "1. 杭州")):
            with self.subTest(expected=expected):
                result = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
                self.assertIn(expected, str(result))
                self.assertNotIn("private", str(result))
                self.assertNotIn("version", result)

    def test_incomplete_compound_and_media_stay_read_only(self, _sleep):
        base = compound_draft()
        # Missing answer_p in one subquestion: never show partial options or answers.
        broken_reading = base.replace('<div class="answer_p">乙</div>', "")
        # Media inside material must fall back to platform note.
        media_reading = base.replace("材料第一段", '<img src="https://example.com/x.png">材料第一段')
        # The second subquestion is intact but the first lost its wrapper.
        broken_shared = base.replace('<div class="B-answer-ct">', '<div>', 1)
        second = '<div class="reading_answer" data="202"'
        duplicate_reading = base.replace(second, '</div><div class="readComprehensionQues">' + second)
        # Missing shared option text.
        broken_opt = base.replace('<div class="p_wid805">选项乙</div>', "")
        missing_choice = base.replace('<div class="answerBg"><span class="num_option" data="B">B</span>'
                                      '<div class="answer_p">乙</div></div>', "")
        cases = ((broken_reading, 1), (media_reading, 1), (broken_shared, 2), (broken_opt, 2),
                 (missing_choice, 1), (duplicate_reading, 1))
        for html, target in cases:
            with self.subTest(target=target, html=html[:40]):
                session = Session(*draft_read(html))
                preview = CxApi(session=session).homework_preview(COURSE, "9001")
                self.assertNotIn("version", preview)
                self.assertEqual(len(preview["questions"]), 4)
                q = preview["questions"][target]
                self.assertEqual(q["answer"], "")
                self.assertEqual(q["options"], [])
                self.assertNotIn("kind", q)
                self.assertNotIn("parts", q)
                self.assertNotIn("material", q)
                self.assertIn("请在学习通查看", q["note"])

    def reading_preview(self, form):
        session = Session(*draft_read(form))
        preview = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)
        self.assertNotIn("version", preview)
        question = preview["questions"][1]
        self.assertNotIn("kind", question)
        self.assertEqual(question["answer"], "")
        self.assertEqual(question["note"], "暂存答案请在学习通核对")
        self.assertNotIn("savedAnswer", question)
        return question

    def test_reading_saved_answers_align_by_itemid_not_order_or_position(self, _sleep):
        raw = json.dumps([{
            "ic-secret": {"type": 3, "answer": False},
            "ib-secret": {"type": 1, "answer": "ED"},
            "ia-secret": {"type": 0, "answer": "B"},
        }])
        question = self.reading_preview(reading_saved_draft(raw))
        self.assertEqual([part.get("savedAnswer") for part in question["parts"]], ["B", "DE", "错"])
        for leaked in ("ia-secret", "ib-secret", "ic-secret", "answer20"):
            self.assertNotIn(leaked, str(question))

        plain = json.dumps({"ib-secret": {"type": 1, "answer": "D"},
                            "ic-secret": {"type": 3, "answer": True}})
        parts = self.reading_preview(reading_saved_draft(plain))["parts"]
        self.assertNotIn("savedAnswer", parts[0])
        self.assertEqual([part.get("savedAnswer") for part in parts[1:]], ["D", "对"])

        draft = decode_homework_draft(reading_saved_draft(raw), {
            "courseId": "101", "classId": "202", "cpi": "303", "workId": "9001", "answerId": "404",
        })
        self.assertIsNone(draft.form)
        with self.assertRaisesRegex(ValueError, "只能在学习通处理"):
            draft.payload([""], submit=False)

    def test_normal_choice_hover_only_layout_shows_all_options_read_only(self, _sleep):
        rows = "\n".join((
            hover_row("C", "丙"),
            hover_row("A", "甲"),
            hover_row("B", "乙"),
        ))
        form = choice_layout_draft(rows, kind="1", answer="AC")
        preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        self.assertNotIn("version", preview)
        first = preview["questions"][0]
        self.assertEqual(first["options"], ["C. 丙", "A. 甲", "B. 乙"])
        self.assertEqual(first["answer"], "AC")
        self.assertNotIn("kind", first)
        self.assertTrue(first["note"])
        # The other plain answerBg question must not make the form editable either.
        self.assertEqual(preview["questions"][1]["kind"], "judge")

        draft = decode_homework_draft(form, {
            "courseId": "101", "classId": "202", "cpi": "303", "workId": "9001", "answerId": "404",
        })
        self.assertIsNone(draft.form)
        with self.assertRaisesRegex(ValueError, "只能在学习通处理"):
            draft.payload(["AC", "对"], submit=False)

    def test_normal_choice_mixed_hover_and_answer_bg_shows_all_options_read_only(self, _sleep):
        rows = "\n".join((
            hover_row("B", "乙", cls="hoverDiv"),
            hover_row("D", "丁", cls="answerBg"),
            hover_row("A", "甲", cls="hoverDiv"),
            hover_row("C", "丙", cls="answerBg"),
        ))
        for answer in ("B", "D"):
            with self.subTest(answer=answer):
                form = choice_layout_draft(rows, kind="0", answer=answer)
                preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
                self.assertNotIn("version", preview)
                first = preview["questions"][0]
                self.assertEqual(first["options"], ["B. 乙", "D. 丁", "A. 甲", "C. 丙"])
                self.assertEqual(first["answer"], answer)
                self.assertNotIn("kind", first)

        # Only the answerBg subset (D, B) used to be parsed and marked editable.
        editable_trap = "\n".join((
            hover_row("A", "甲", cls="hoverDiv"),
            hover_row("D", "丁", cls="answerBg"),
            hover_row("C", "丙", cls="hoverDiv"),
            hover_row("B", "乙", cls="answerBg"),
        ))
        preview = CxApi(session=Session(*draft_read(
            choice_layout_draft(editable_trap, kind="0", answer="B")))).homework_preview(COURSE, "9001")
        self.assertNotIn("version", preview)
        self.assertEqual(preview["questions"][0]["options"], ["A. 甲", "D. 丁", "C. 丙", "B. 乙"])

        # A hoverDiv wrapper around answerBg must not duplicate options either.
        nested = ('<div class="hoverDiv"><div class="answerBg">'
                  '<span class="num_option" data="A">A</span><div class="answer_p">甲</div>'
                  '</div></div>' + hover_row("B", "乙", cls="answerBg"))
        preview = CxApi(session=Session(*draft_read(
            choice_layout_draft(nested, kind="0", answer="A")))).homework_preview(COURSE, "9001")
        self.assertEqual(preview["questions"][0]["options"], ["A. 甲", "B. 乙"])
        self.assertNotIn("version", preview)

    def test_normal_choice_new_layouts_hide_answer_on_label_conflict_or_missing(self, _sleep):
        bad_rows = {
            "conflict": hover_row("A", "甲", data="B") + hover_row("B", "乙", cls="answerBg"),
            "missing_label": '<div class="hoverDiv"><div class="answer_p">甲</div></div>' + hover_row("B", "乙"),
            "empty_label": hover_row("A", "甲").replace(">A</span>", "></span>") + hover_row("B", "乙"),
            "duplicate": hover_row("A", "甲", data="A") + hover_row("A", "乙", data="A"),
            "missing_text": hover_row("A", "") + hover_row("B", "乙"),
            "bad_answer": hover_row("A", "甲") + hover_row("B", "乙"),
            "multi_for_single": hover_row("A", "甲") + hover_row("B", "乙"),
        }
        cases = [
            (bad_rows["conflict"], "0", "A"),
            (bad_rows["missing_label"], "1", "A"),
            (bad_rows["empty_label"], "0", "B"),
            (bad_rows["duplicate"], "0", "A"),
            (bad_rows["missing_text"], "0", "B"),
            (bad_rows["bad_answer"], "0", "Z"),
            (bad_rows["multi_for_single"], "0", "AB"),
        ]
        for rows, kind, answer in cases:
            with self.subTest(rows=rows[:40], answer=answer):
                form = choice_layout_draft(rows, kind=kind, answer=answer)
                preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
                self.assertNotIn("version", preview)
                first = preview["questions"][0]
                self.assertEqual(first["options"], [])
                self.assertEqual(first["answer"], "")
                self.assertNotIn("kind", first)
                self.assertTrue(first["note"])

    def test_answer_bg_needs_unique_platform_labels_and_answer_fields(self, _sleep):
        for form in (
                *(choice_draft().replace('data="C">C', 'data="%s">C' % value)
                  for value in ("", "1", "c", " C", "C1")),
                choice_draft().replace('>4</div>', '>4</div><div class="answer_p">5</div>'),
                choice_draft().replace('>C</span>', '>C</span><span class="num_option" data="D">D</span>'),
                choice_draft().replace('value="AC">', 'value="AC"><input type="hidden" name="answer10" value="B">')):
            with self.subTest(form=form):
                preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
                self.assertNotIn("version", preview)
                self.assertEqual(preview["questions"][0]["answer"], "")

    def test_standard_answer_bg_can_have_a_data_only_label(self, _sleep):
        form = choice_draft().replace('data="C">C</span>', 'data="C"></span>')
        preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        self.assertIn("version", preview)
        self.assertEqual(preview["questions"][0]["answer"], "AC")

    def test_pure_answer_bg_choice_remains_editable(self, _sleep):
        rows = "\n".join((
            hover_row("B", "乙", cls="answerBg"),
            hover_row("A", "甲", cls="answerBg"),
        ))
        form = choice_layout_draft(rows, kind="0", answer="A")
        preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        self.assertIn("version", preview)
        first = preview["questions"][0]
        self.assertEqual(first["options"], ["B. 乙", "A. 甲"])
        self.assertEqual(first["kind"], "single")
        self.assertEqual(first["answer"], "A")

    def test_duplicate_itemid_on_same_type_reading_parts_never_shares_saved_answer(self, _sleep):
        raw = json.dumps({"dup-item": {"type": 0, "answer": "B"},
                          "item-secret2": {"type": 1, "answer": "C"}})
        form = compound_draft().replace(
            "secret-answer-json", html.escape(raw, quote=True)).replace(
            'itemid="item-secret"', 'itemid="dup-item"')
        second_sub = ('<div class="reading_answer" itemid="dup-item" qtype="0">'
                      '<div class="reader_answer_tit">(2) 另一个单选</div>'
                      '<div class="stem_answer">'
                      '<div class="hoverDiv"><span class="num_option" data="A">A</span><div class="answer_p">丙</div></div>'
                      '<div class="hoverDiv"><span class="num_option" data="B">B</span><div class="answer_p">丁</div></div>'
                      '</div></div>')
        form = form.replace('<div class="reading_answer" data="202" itemid="item-secret2" qtype="1">',
                            second_sub + '<div class="reading_answer" data="202" itemid="item-secret2" qtype="1">')
        question = self.reading_preview(form)
        self.assertEqual([p.get("savedAnswer") for p in question["parts"]], [None, None, "C"])

    def test_reading_saved_answers_confirm_valid_parts_and_skip_others(self, _sleep):
        raw = json.dumps({
            "ia-secret": {"type": 0, "answer": "A"},
            "ib-secret": {"type": 1, "answer": "CC"},
            "ic-secret": {"type": 3, "answer": True},
            "unrelated-item": {"type": 0, "answer": "C"},
        })
        question = self.reading_preview(reading_saved_draft(raw))
        self.assertEqual(question["parts"][0].get("savedAnswer"), "A")
        self.assertNotIn("savedAnswer", question["parts"][1])
        self.assertEqual(question["parts"][2].get("savedAnswer"), "对")
        self.assertNotIn("unrelated-item", str(question))

    def test_reading_saved_answers_reject_untrusted_json_entries(self, _sleep):
        malformed = ["{broken", "[" * 1200 + "]" * 1200, "", "null", "123", '"B"', "true", "[]",
                     "[{}, {}]", "[1]", '{"ia-secret":{"type":0,"answer":"A"},"ia-secret":{"type":0,"answer":"B"}}']
        for raw in malformed:
            with self.subTest(raw=raw[:80]):
                self.assertNotIn("savedAnswer", str(self.reading_preview(reading_saved_draft(raw))))

        # Duplicate keys inside one entry invalidate only that subquestion.
        duplicate = ('{"ia-secret":{"type":0,"answer":"B","answer":"C"},'
                     '"ib-secret":{"type":1,"answer":"CD"},"ic-secret":{"type":3,"answer":false}}')
        parts = self.reading_preview(reading_saved_draft(duplicate))["parts"]
        self.assertEqual([part.get("savedAnswer") for part in parts], [None, "CD", "错"])

        invalid = [
            ("ia-secret", 0, ["AB", "Z", "", 1, True]),
            ("ib-secret", 1, ["DD", "CZ", "cd", "", ["C", "D"]]),
            ("ic-secret", 3, ["true", 1, 0, "对"]),
        ]
        for key, kind, answers in invalid:
            for answer in answers:
                with self.subTest(kind=kind, answer=answer):
                    raw = json.dumps({key: {"type": kind, "answer": answer}})
                    self.assertNotIn("savedAnswer", str(self.reading_preview(reading_saved_draft(raw))))

        for wrong_type in (1, 2, 99, "0", False, None):
            with self.subTest(wrong_type=wrong_type):
                raw = json.dumps({"ia-secret": {"type": wrong_type, "answer": "B"}})
                self.assertNotIn("savedAnswer", str(self.reading_preview(reading_saved_draft(raw))))

    def test_reading_saved_answers_dom_identity_and_option_data_checks(self, _sleep):
        raw = json.dumps({
            "ia-secret": {"type": 0, "answer": "B"},
            "ib-secret": {"type": 1, "answer": "CD"},
            "ic-secret": {"type": 3, "answer": False},
        })
        base = reading_saved_draft(raw)

        def saved_map(html_text):
            parts = self.reading_preview(html_text)["parts"]
            return [part.get("savedAnswer") for part in parts]

        self.assertEqual(saved_map(base), ["B", "CD", "错"])
        # Duplicate DOM itemid: ambiguous for both duplicates, unrelated one still confirmable.
        dup_item = base.replace('itemid="ib-secret"', 'itemid="ia-secret"')
        self.assertEqual(saved_map(dup_item), [None, None, "错"])
        # Missing DOM itemid.
        no_item = base.replace('itemid="ia-secret"', '')
        self.assertEqual(saved_map(no_item), [None, "CD", "错"])
        hidden_item = base.replace('itemid="ib-secret"', 'itemid="ia-secret" hidden')
        self.assertEqual(saved_map(hidden_item), [None, "错"])
        for field_type in ("hidden", "text"):
            duplicate = '<input type="%s" name="answer20" value="{}">' % field_type
            form = base.replace('<div class="readComprehensionQues">', duplicate + '<div class="readComprehensionQues">')
            self.assertEqual(saved_map(form), [None, None, None])
        text_input = base.replace('type="hidden" name="answer20"', 'type="text" name="answer20"')
        self.assertEqual(saved_map(text_input), [None, None, None])
        # Printed label conflicts with a letter in data: do not guess.
        conflict = base.replace('<span class="num_option" data="A">A</span>',
                                '<span class="num_option" data="B">A</span>')
        self.assertEqual(saved_map(conflict), [None, "CD", "错"])
        # Unrelated non-letter internal IDs are fine, and are never accepted as answers.
        internal = base.replace('data="A">A</span>', 'data="id-opt-9">A</span>')
        self.assertEqual(saved_map(internal), ["B", "CD", "错"])
        raw_id_answer = json.dumps({"ia-secret": {"type": 0, "answer": "id-opt-9"}})
        id_answer_form = reading_saved_draft(raw_id_answer).replace('data="B">B</span>',
                                                                    'data="id-opt-9">B</span>')
        self.assertEqual(saved_map(id_answer_form), [None, None, None])
        # Never fall back to inputs with another qid's name.
        other_qid = base.replace('name="answer20"', 'name="answer29"')
        self.assertEqual(saved_map(other_qid), [None, None, None])

    def test_saved_answers_never_leak_to_shared_matching_or_incomplete_compound(self, _sleep):
        payload = html.escape(json.dumps({"x": {"type": 0, "answer": "A"}}), quote=True)
        form = compound_draft()
        form = form.replace('name="answer21" value="A"', 'name="answer21" value="%s"' % payload)
        form = form.replace('name="answer30" value=""', 'name="answer30" value="%s"' % payload)
        preview = CxApi(session=Session(*draft_read(form))).homework_preview(COURSE, "9001")
        self.assertNotIn("savedAnswer", str(preview))
        self.assertNotIn(payload, str(preview))

        raw = json.dumps({"item-secret": {"type": 0, "answer": "A"}})
        broken = compound_draft().replace('<div class="answer_p">乙</div>', '')
        broken = broken.replace('name="answer20" value="secret-answer-json"',
                                'name="answer20" value="%s"' % html.escape(raw, quote=True))
        result = CxApi(session=Session(*draft_read(broken))).homework_preview(COURSE, "9001")
        self.assertNotIn("parts", result["questions"][1])
        self.assertNotIn("savedAnswer", str(result))

    def test_preview_checks_identity_and_never_retries_the_draft_request(self, _sleep):
        form = draft_form()
        replies = [Response(form.replace(value, "999")) for value in ("101", "202", "303", "9001", "404")]
        replies.extend([
            Response(form.replace("totalQuestionNum=3", "totalQuestionNum=4")),
            Response(form.replace('data="11"', 'data="10"')),
            Response(form.replace("mark_name", "mark_name font-cxsecret")),
            Response(form.replace('name="workAnswerId"', 'name="missing"')),
            Response("我的答案"),
            Response(status=302, headers={"Location": "https://evil.example/"}),
            requests.Timeout("timeout"),
        ])
        for reply in replies:
            with self.subTest(reply=reply):
                session = Session(Response(home()), Response(page(draft_item())), reply)
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homework_preview(COURSE, "9001")
                self.assertEqual(len(session.calls), 3)

    def test_preview_stops_on_authentication_and_captcha(self, _sleep):
        for page_text, error in (("需要验证码", CxCaptchaRequired), ("fanyalogin", AuthenticationExpired)):
            session = Session(Response(home()), Response(page(draft_item())), Response(page_text))
            with self.assertRaises(error):
                CxApi(session=session).homework_preview(COURSE, "9001")
            self.assertEqual(len(session.calls), 3)

    def test_course_shell_redirect_only_accepts_current_enrollment(self, _sleep):
        query = "?courseid=101&clazzid=202&cpi=303&enc=from-course&t=100&pageHeader=8&v=2&hideHead=0"
        redirect = Response(status=302, headers={"Location": SHELL_URL + query})
        session = Session(redirect, Response(home()), Response(page(empty_marker="暂无作业")))
        self.assertEqual(CxApi(session=session).homeworks(COURSE), [])
        self.assertEqual([call[1] for call in session.calls], [HOME_URL, SHELL_URL + query, LIST_URL])
        self.assertEqual(session.calls[-1][2]["params"]["enc"], "enc-abc")
        self.assertTrue(all(not kwargs["allow_redirects"] for _, _, kwargs in session.calls))
        for target in ("https://evil.example/" + query, SHELL_URL + query.replace("101", "109"),
                       SHELL_URL + query + "&cpi=303", SHELL_URL + "dentcourse" + query, SHELL_URL):
            with self.subTest(target=target):
                session = Session(Response(status=302, headers={"Location": target}))
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homeworks(COURSE)
                self.assertEqual({call[1] for call in session.calls}, {HOME_URL})

    def test_reads_fixed_pages_and_normalizes_items(self, _sleep):
        session = Session(
            Response(home("enc-abc",
                          '<a href="https://evil.example/mooc-ans/mooc2/work/list?courseId=999">外链</a>')),
            Response(page(
                item("9001", "第一次作业", "已完成", "截止时间：2026-01-01 23:59"),
                item("9002", "第二次作业", "未交"),
            )),
        )
        client = CxApi(session=session)
        rows = client.homeworks(COURSE)

        self.assertEqual(rows, [
            {"id": "9001", "name": "第一次作业", "status": "已提交",
             "deadline": "截止时间：2026-01-01 23:59"},
            {"id": "9002", "name": "第二次作业", "status": "待完成", "deadline": ""},
        ])
        self.assertEqual([call[1] for call in session.calls], [HOME_URL, LIST_URL])
        for method, _url, kwargs in session.calls:
            self.assertEqual(method, "GET")
            self.assertFalse(kwargs.get("allow_redirects", True))
        self.assertEqual(session.calls[0][2]["params"],
                         {"courseid": "101", "clazzid": "202", "cpi": "303", "vc": "1",
                          "ismooc2": "1", "v": "2", "pageHeader": "8"})
        list_params = session.calls[1][2]["params"]
        self.assertEqual(list_params["courseId"], "101")
        self.assertEqual(list_params["classId"], "202")
        self.assertEqual(list_params["cpi"], "303")
        self.assertEqual(list_params["ut"], "s")
        self.assertEqual(list_params["enc"], "enc-abc")
        self.assertEqual(list_params["pageNum"], 1)

    def test_preserves_padded_and_escaped_homework_tokens(self, _sleep):
        token = "a+b/c=="
        session = Session(
            Response(home(token)),
            Response(page(item("9001", "作业", "未交"))),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001"])
        self.assertEqual(session.calls[1][2]["params"]["enc"], token)

    def test_multi_page_deduplicates_by_work_id(self, _sleep):
        session = Session(
            Response(home()),
            Response(page(item("9001", "一", "未交"), total_pages=2)),
            Response(page(item("9001", "一", "未交"), item("9002", "二", "已完成"), total_pages=2)),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001", "9002"])
        self.assertEqual([call[2]["params"]["pageNum"] for call in session.calls[1:]], [1, 2])

    def test_page_count_over_limit_raises_platform_unavailable(self, _sleep):
        session = Session(
            Response(home()),
            Response(page(item("9001", "作业1", "未交"), total_pages=39)),
        )
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks(COURSE)
        self.assertEqual([call[1] for call in session.calls], [HOME_URL, LIST_URL])

    def test_explicit_empty_page_returns_an_empty_list(self, _sleep):
        session = Session(Response(home()), Response("<div>暂无作业</div>"))
        self.assertEqual(CxApi(session=session).homeworks(COURSE), [])
        self.assertEqual(len(session.calls), 2)

    def test_empty_later_page_stops_cleanly(self, _sleep):
        session = Session(
            Response(home()),
            Response(page(item("9001", "一", "未交"), total_pages=3)),
            Response("<div>暂无作业</div>"),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001"])
        self.assertEqual(len(session.calls), 3)

    def test_unrecognised_or_forbidden_pages_raise_platform_unavailable(self, _sleep):
        for reply in ("<html><h1>服务器错误</h1></html>",
                      "<div class='bottomList'>服务器错误</div>",
                      "<div>无权限访问该课程作业</div>"):
            with self.subTest(reply=reply):
                session = Session(Response(home()), Response(reply))
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homeworks(COURSE)

    def test_missing_homework_entry_raises_platform_unavailable(self, _sleep):
        session = Session(Response(home(work_enc="")))
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks(COURSE)
        self.assertEqual({call[1] for call in session.calls}, {HOME_URL})

    def test_wrong_or_missing_course_class_parameters_are_rejected_before_requests(self, _sleep):
        for course in ({"courseId": "101", "cpi": "303"},
                       {"courseId": "101", "clazzId": "", "cpi": "303"},
                       {"courseId": "101", "clazzId": "abc", "cpi": "303"}):
            with self.subTest(course=course):
                session = Session()
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homeworks(course)
                self.assertEqual(session.calls, [])

    def test_redirect_is_not_followed(self, _sleep):
        session = Session(
            Response(home()),
            Response("", status=302, headers={"Location": "https://evil.example/steal"}),
        )
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks(COURSE)
        self.assertTrue(all(call[1] in (HOME_URL, LIST_URL) for call in session.calls))
        self.assertEqual(session.calls[1][1], LIST_URL)

    def test_login_expiry_is_passed_through(self, _sleep):
        session = Session(
            Response(home()),
            Response('<form action="https://passport2.chaoxing.com/fanyalogin"></form>'),
        )
        with self.assertRaises(AuthenticationExpired):
            CxApi(session=session).homeworks(COURSE)

    def test_all_known_statuses_are_normalized(self, _sleep):
        raw = [
            ("9001", "退回", "退回重做"),
            ("9002", "已保存", "暂存"),
            ("9003", "未开始", "未开放"),
            ("9004", "已过期", "已截止"),
            ("9005", "待批阅", "待批阅"),
            ("9006", "已批阅", "已批阅"),
            ("9007", "未提交", "待完成"),
            ("9008", "未知状态文案", "状态未知"),
        ]
        session = Session(
            Response(home()),
            Response(page(*[item(i, "作业" + i, s) for i, s, _ in raw])),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["status"] for row in rows], [expected for _, _, expected in raw])

    def test_work_ids_are_numeric_and_accept_work_prefix(self, _sleep):
        session = Session(
            Response(home()),
            Response(page(
                item("work-9001", "一", "未交"),
                item("abc", "二", "未交"),
                item("9002x", "三", "未交"),
                item("9003", "四", "未交"),
            )),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001", "9003"])

    def test_deep_nested_nodes_without_ids_are_skipped(self, _sleep):
        nested = "<div>" * 18 + "没有编号" + "</div>" * 18
        raw = ('<li><p class="overHidden2 fl">无编号作业</p>%s</li>' % nested)
        session = Session(
            Response(home()),
            Response(page(raw, item("9001", "一", "未交"))),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001"])

    def test_status_is_not_inferred_from_title(self, _sleep):
        raw = ('<li data="https://mooc1.chaoxing.com/mooc-ans/mooc2/work/dowork?'
               'courseId=101&amp;classId=202&amp;workId=9001">'
               '<p class="overHidden2 fl">已提交作业说明</p></li>')
        session = Session(Response(home()), Response(page(raw)))
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual(rows[0]["status"], "状态未知")

    def test_pagination_signals_from_input_js_and_links(self, _sleep):
        cases = [
            '<input name="pageCount" value="2">',
            '<script>var pageCount = 2;</script>',
            '<script>const pager = {pageNum: 2};</script>',
            '<a href="?pageNum=1">1</a><a href="javascript:goPage(2);">2</a>',
            '<a href="?pageNum=1">1</a><a href="?pageNum=2">2</a>',
        ]
        for pager in cases:
            with self.subTest(pager=pager):
                session = Session(
                    Response(home()),
                    Response(page(item("9001", "一", "未交"), pager=pager)),
                    Response(page(item("9002", "二", "未交"), pager=pager)),
                )
                rows = CxApi(session=session).homeworks(COURSE)
                self.assertEqual([row["id"] for row in rows], ["9001", "9002"])
                self.assertEqual([call[2]["params"]["pageNum"] for call in session.calls[1:]], [1, 2])

    def test_pager_can_reveal_another_page_after_the_first(self, _sleep):
        session = Session(
            Response(home()),
            Response(page(item("10", "一", "未交"), pager='<a href="?pageNum=2">下一页</a>')),
            Response(page(item("11", "二", "未交"), pager='<a href="?pageNum=3">下一页</a>')),
            Response(page(item("12", "三", "未交"))),
        )
        self.assertEqual([row["id"] for row in CxApi(session=session).homeworks(COURSE)], ["10", "11", "12"])

    def test_pagination_alone_cannot_confirm_an_empty_list(self, _sleep):
        session = Session(Response(home()), Response('<div>读取失败</div><input id="totalPage" value="1">'))
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks(COURSE)

    def test_total_page_field_takes_priority_over_page_links(self, _sleep):
        pager = ('<input id="totalPage" value="1">'
                 '<a href="?pageNum=1">1</a><a href="?pageNum=5">5</a>')
        session = Session(
            Response(home()),
            Response(page(item("9001", "一", "未交"), pager=pager)),
        )
        rows = CxApi(session=session).homeworks(COURSE)
        self.assertEqual([row["id"] for row in rows], ["9001"])
        self.assertEqual(len(session.calls), 2)

    def test_official_homework_list_direct_link_is_used(self, _sleep):
        links = [
            "/mooc-ans/mooc2/work/list?courseId=101&classId=202&cpi=303&ut=s&enc=link-enc&openc=op",
            "https://mooc1.chaoxing.com/mooc-ans/mooc2/work/list?courseId=101&classId=202&cpi=303&ut=s&enc=link-enc&openc=op",
        ]
        for link in links:
            with self.subTest(link=link):
                homepage = ('<html><body><iframe src="%s"></iframe></body></html>'
                            % link.replace("&", "&amp;"))
                session = Session(
                    Response(homepage),
                    Response(page(item("9001", "一", "未交"))),
                )
                rows = CxApi(session=session).homeworks(COURSE)
                self.assertEqual([row["id"] for row in rows], ["9001"])
                self.assertEqual([call[1] for call in session.calls], [HOME_URL, LIST_URL])
                self.assertEqual(session.calls[1][2]["params"], {
                    "courseId": "101", "classId": "202", "cpi": "303", "ut": "s",
                    "enc": "link-enc", "openc": "op", "pageNum": 1,
                })

    def test_direct_link_with_mismatched_course_params_is_rejected(self, _sleep):
        for key, value in (("courseId", "999"), ("classId", "999"), ("cpi", "999")):
            with self.subTest(key=key):
                params = {"courseId": "101", "classId": "202", "cpi": "303",
                          "ut": "s", "enc": "link-enc"}
                params[key] = value
                query = "&".join("%s=%s" % pair for pair in params.items())
                link = "/mooc-ans/mooc2/work/list?%s" % query
                session = Session(Response(home("enc-input", '<a href="%s">作业</a>' % link)))
                with self.assertRaises(PlatformUnavailable):
                    CxApi(session=session).homeworks(COURSE)
                self.assertEqual({call[1] for call in session.calls}, {HOME_URL})

    def test_script_tokens_and_non_official_links_are_ignored(self, _sleep):
        homepage = (
            '<html><body><script>var workEnc = "script-enc";</script>'
            '<a href="https://evil.example/mooc-ans/mooc2/work/list?courseId=101">外链</a>'
            '<a href="http://mooc1.chaoxing.com/mooc-ans/mooc2/work/list?courseId=101">http</a>'
            '<a href="https://mooc1.chaoxing.com/mooc-ans/mooc2/work/dowork?courseId=101">作业</a>'
            '</body></html>'
        )
        session = Session(Response(homepage))
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks(COURSE)
        self.assertEqual({call[1] for call in session.calls}, {HOME_URL})

    def test_course_cpi_cannot_fall_back_to_user_id(self, _sleep):
        session = Session(Response(home()), Response(page(item("9001", "一", "未交"))))
        session.cookies.set("_uid", "303")
        with self.assertRaises(PlatformUnavailable):
            CxApi(session=session).homeworks({"courseId": "101", "clazzId": "202"})
        self.assertEqual(session.calls, [])


class CxHomeworkFormulaTest(unittest.TestCase):
    PARAMS = {"courseId": "101", "classId": "202", "cpi": "303", "workId": "9001", "answerId": "404"}

    @staticmethod
    def formula(data):
        return '<img class="ans-latex-moudle" src="https://formula-img.example/x.png" data="%s">' % data

    def preview(self, form):
        session = Session(*draft_read(form))
        result = CxApi(session=session).homework_preview(COURSE, "9001")
        self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 3)
        return result

    def test_inline_formula_in_stem_and_options_is_read_only(self):
        form = choice_draft()
        form = form.replace(
            "选出偶数",
            '求 %s 与 %s 的和' % (self.formula("x%2By"), self.formula("%22%5C%5Cfrac%7B1%7D%7B2%7D%22")),
        )
        form = form.replace('<div class="answer_p">4</div>',
                            '<div class="answer_p">%s</div>' % self.formula("a+b%2Bc"))
        form = form.replace("2 是奇数", "判断 %s" % self.formula("%E5%BC%8F%3D1"))

        result = self.preview(form)
        self.assertNotIn("version", result)
        first, second = result["questions"]
        self.assertIs(first.get("hasFormula"), True)
        self.assertIs(second.get("hasFormula"), True)
        self.assertNotIn("kind", first)
        self.assertNotIn("kind", second)
        self.assertIn("[公式：x+y]", first["title"])
        self.assertIn("[公式：\\frac{1}{2}]", first["title"])
        self.assertIn("C. [公式：a+b+c]", first["options"])
        self.assertIn("[公式：式=1]", second["title"])
        quoted = self.preview(choice_draft().replace(
            "选出偶数", '值 %s' % self.formula("&quot;x%2By&quot;")))
        self.assertIn("[公式：x+y]", quoted["questions"][0]["title"])
        self.assertIs(quoted["questions"][0].get("hasFormula"), True)
        text = str(result)
        self.assertNotIn("formula-img.example", text)
        self.assertNotIn("src=", text)
        self.assertNotIn("<img", text)

        draft = decode_homework_draft(form, self.PARAMS)
        self.assertIsNone(draft.form)
        with self.assertRaisesRegex(ValueError, "只能在学习通处理"):
            draft.payload(["AC", "对"], submit=False)

    def test_inline_formula_in_compound_and_matching_fields(self):
        form = compound_draft()
        form = form.replace("材料第一段", "材料第一段 %s" % self.formula("m%3D1"))
        form = form.replace("第一问", "第一问 %s" % self.formula("%5Calpha"))
        form = form.replace('<div class="answer_p">甲</div>',
                            '<div class="answer_p">甲 %s</div>' % self.formula("x"))
        form = form.replace('<div class="p_wid805">选项乙</div>',
                            '<div class="p_wid805">%s</div>' % self.formula("opt"))
        form = form.replace("子题乙", "子题乙 %s" % self.formula("t%2B1"))
        result = self.preview(form)
        self.assertNotIn("version", result)
        normal, reading, shared, _ = result["questions"]
        self.assertNotIn("hasFormula", normal)
        self.assertEqual(normal["kind"], "single")
        self.assertIs(reading.get("hasFormula"), True)
        self.assertIs(shared.get("hasFormula"), True)
        self.assertNotIn("kind", reading)
        self.assertNotIn("kind", shared)
        self.assertIn("[公式：m=1]", reading["material"])
        self.assertIn("[公式：\\alpha]", reading["parts"][0]["title"])
        self.assertEqual(reading["parts"][0]["options"][0], "A. 甲 [公式：x]")
        self.assertEqual(shared["options"][1], "B. [公式：opt]")
        self.assertIn("[公式：t+1]", shared["parts"][1]["title"])

        matching = matching_draft().replace(
            '<div class="wid350">杭州</div>',
            '<div class="wid350">杭州 %s</div>' % self.formula("%E2%88%9A2"))
        mresult = self.preview(matching)
        self.assertNotIn("version", mresult)
        row = mresult["questions"][1]
        self.assertIs(row.get("hasFormula"), True)
        self.assertEqual(row["groups"][0][0], "1. 杭州 [公式：√2]")
        self.assertNotIn("kind", row)

    def test_formula_appearing_after_preview_blocks_save_and_submit(self):
        plain = choice_draft()
        changed = plain.replace("2 是奇数", self.formula("x%2By"))
        for operation in ("save", "submit"):
            with self.subTest(operation=operation):
                session = Session(*draft_read(plain), *draft_read(changed))
                api = CxApi(session=session)
                version = api.homework_preview(COURSE, "9001")["version"]
                with self.assertRaises(ValueError):
                    if operation == "save":
                        api.homework_save(COURSE, "9001", version, ["A", "对"])
                    else:
                        api.homework_submit(COURSE, "9001", version, confirmed=True)
                self.assertEqual([method for method, _, _ in session.calls], ["GET"] * 6)

    def test_unsafe_malformed_mixed_or_oversized_formulas_fall_back_cleanly(self):
        bad_values = [
            "%ZZ", "x%", "%E4%B8", "50%", "x%0Cy",
            "%22%5Cud800%22", "data%3Aimage%2Fsvg%2Bxml%3Bbase64%2Cfoo",
            "%22unclosed", "https%3A%2F%2Fevil.example%2Fx",
            "%3Cimg%20src%3D%27https%3A%2F%2Fevil.example%2Fa%27%3E",
            "a" * 1100, "a" * 5000,
        ]
        snippets = [self.formula(data) for data in bad_values]
        snippets.extend([
            self.formula("") + self.formula("x+y"),
            '<img class="ans-latex-moudle">' + self.formula("x+y"),
            self.formula("x+y") + '<img src="https://real-img.example/a.png">',
            self.formula("x+y") + '<video src="https://real-img.example/v.mp4"></video>',
            self.formula("x+y").replace("ans-latex-moudle", "other-class"),
        ])
        for snippet in snippets:
            with self.subTest(snippet=snippet[:60]):
                form = choice_draft().replace("选出偶数", "选出 %s" % snippet)
                result = self.preview(form)
                self.assertNotIn("version", result)
                first = result["questions"][0]
                self.assertNotIn("hasFormula", first)
                self.assertNotIn("kind", first)
                self.assertEqual(first["answer"], "")
                self.assertEqual(first["options"], [])
                self.assertIn("学习通", first["note"])
                text = str(first)
                for leak in ("evil.example", "real-img.example", "<img", "<video", "src=", "%ZZ", "https://"):
                    self.assertNotIn(leak, text)

    def test_incomplete_compound_formula_preview_stays_conservative(self):
        form = compound_draft()
        form = form.replace("材料第一段", "材料第一段 %s" % self.formula("m"))
        form = form.replace('<div class="answer_p">乙</div>', "")
        result = self.preview(form)
        self.assertNotIn("version", result)
        reading = result["questions"][1]
        self.assertNotIn("hasFormula", reading)
        self.assertNotIn("parts", reading)
        self.assertNotIn("material", reading)
        self.assertNotIn("kind", reading)
        self.assertEqual(reading["answer"], "")
        self.assertIn("学习通", reading["note"])

    def test_formula_stem_can_continue_after_heading_without_hidden_text(self):
        hidden = self.formula("private").replace("<img ", "<img hidden ")
        form = choice_draft().replace("选出偶数</h3>", "求值" + hidden + "</h3><p>" + self.formula("x%3Cy") + "</p>")
        result = self.preview(form)
        self.assertNotIn("private", str(result))
        self.assertIn("[公式：x<y]", result["questions"][0]["title"])
        self.assertNotIn("version", result)
        hidden_number = form.replace('<h3 class="mark_name">1.', '<h3 class="mark_name" aria-hidden="true">1.')
        first = self.preview(hidden_number)["questions"][0]
        self.assertIn("[公式：x<y]", first["title"])
        self.assertNotIn("求值", first["title"])

    def test_formula_choice_with_conflicting_label_never_shows_a_saved_letter(self):
        form = choice_draft().replace("选出偶数", self.formula("x"))
        form = form.replace('data="C">C</span>', 'data="C">B</span>')
        result = self.preview(form)
        self.assertEqual(result["questions"][0]["answer"], "")
        self.assertNotIn("version", result)


if __name__ == "__main__":
    unittest.main()
