"""The hosted-mode issue dialog is a notice (the server already reported), not a report form.

Runs the real web/static/app/issues.js under node against a tiny fake DOM, so no browser and no network.
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from web.accounts import Accounts
from core.issue_check import build_issue_check, make_finding

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "web" / "static" / "app"

STUBS = {
    "base.js": (
        'export const $ = (selector, root) => root.querySelector(selector);\n'
        'export const esc = (value) => String(value ?? "").replace(/[&<>"\'`]/g, (c) => ({ "&": "&amp;", "<": "&lt;",'
        ' ">": "&gt;", \'"\': "&quot;", "\'": "&#39;", "`": "&#96;" }[c]));\n'
    ),
    "api.js": (
        "export const session = { mode: \"hosted\" };\n"
        "export const state = { history: [], pendingIssues: [], shownIssueJobs: new Set(), issueReport: true };\n"
        "export const toast = (message) => { (globalThis.__test.toasts ||= []).push(message); };\n"
        "export const api = async (path, opts = {}) => {\n"
        "  const t = globalThis.__test;\n"
        "  t.calls.push({ path, method: opts.method || \"GET\", body: opts.body });\n"
        "  if (t.apiError) throw new Error(t.apiError);\n"
        "  return t.apiResult || { ok: true };\n"
        "};\n"
    ),
    "sidebar.js": 'export const INITIAL = { mooc: "M", zhs: "Z", zyk: "Y" };\n',
    "admin.js": "export const adminCache = {};\n",
    "account.js": (
        'export const ISSUE_PILL = { failed: "red", unverified: "wait", unknown: "wait", skipped: "" };\n'
        'export const SHARE_LABEL = { progress: "学习", habit: "习惯", interactive: "互动", knowledge: "掌握度",'
        ' test: "测试", meet: "见面课", final: "期末" };\n'
        "export const closeModal = (dialog) => { (globalThis.__test.closed ||= []).push(dialog); };\n"
    ),
    "jobs.js": "export const repaint = () => { globalThis.__test.repaints = (globalThis.__test.repaints || 0) + 1; };\n",
}

HARNESS = r"""
import { openIssueModal } from "./issues.js";
import { session, state } from "./api.js";

const scenario = JSON.parse(process.argv[2] || "{}");
const T = (globalThis.__test = {
  calls: [], toasts: [], closed: [], repaints: 0,
  apiError: scenario.api_error || null, apiResult: scenario.api_result || { ok: true },
});

const MARKERS = {
  form: /<form\b/,
  ".form_msg": /class="form_msg"/,
  ".issue_preview": /class="issue_preview"/,
  "[data-issue-copy]": /data-issue-copy/,
  "[data-issue-local-off]": /data-issue-local-off/,
  "[data-issue-close]": /data-issue-close/,
  "[data-issue-submit]": /data-issue-submit/,
};

class FakeEl {
  constructor(tag = "div") {
    this.tag = tag;
    this.className = "";
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.children = [];
    this.textContent = "";
    this.disabled = false;
    this.open = false;
    this._html = "";
    this._found = {};
  }
  set innerHTML(value) { this._html = String(value); this._found = {}; }
  get innerHTML() { return this._html; }
  setAttribute(name, value) { this.attrs[name] = value; }
  getAttribute(name) { return this.attrs[name]; }
  appendChild(child) { this.children.push(child); return child; }
  remove() { T.removed = (T.removed || 0) + 1; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  showModal() { this.open = true; }
  close() { this.open = false; (this.listeners.close || []).forEach((fn) => fn()); }
  scrollIntoView() {}
  querySelector(selector) {
    const marker = MARKERS[selector];
    if (!marker || !marker.test(this._html)) return null;
    if (!this._found[selector]) {
      const el = new FakeEl();
      if (selector === "form") el.elements = /name="note"/.test(this._html) ? { note: { value: "" } } : {};
      if (selector === "[data-issue-submit]") el.textContent = (this._html.match(/data-issue-submit[^>]*>([^<]*)</) || [, ""])[1];
      this._found[selector] = el;
    }
    return this._found[selector];
  }
}

globalThis.document = {
  createElement: (tag) => new FakeEl(tag),
  body: { appendChild: (el) => { T.dialog = el; return el; } },
  querySelector: () => null,
  querySelectorAll: () => [],
};
try {
  Object.defineProperty(globalThis, "navigator", { value: { clipboard: { writeText: async (text) => { T.copied = text; } } }, configurable: true, writable: true });
} catch { /* a real navigator is fine: copy is not exercised */ }
globalThis.location = { hash: "", origin: "http://localhost" };

session.mode = scenario.mode || "hosted";
state.history = [];
state.pendingIssues = [];
state.shownIssueJobs = new Set();
state.issueReport = true;

const out = { error: null, submit_error: null };
try { openIssueModal(scenario.check); } catch (e) { out.error = String((e && e.stack) || e); }

const dialog = T.dialog;
out.html = dialog ? dialog._html : "";
out.calls = T.calls;
out.toasts = T.toasts;
out.closed = T.closed.length;
if (dialog) {
  const form = dialog.querySelector("form");
  const msg = dialog.querySelector(".form_msg");
  const submit = dialog.querySelector("[data-issue-submit]");
  out.has_form = Boolean(form);
  out.has_msg = Boolean(msg);
  if (form && form.elements.note && scenario.note != null) form.elements.note.value = scenario.note;
  if (scenario.submit && form) {
    try { await form.onsubmit({ preventDefault() {} }); } catch (e) { out.submit_error = String((e && e.stack) || e); }
  }
  out.msg = msg ? msg.textContent : null;
  out.submit_disabled = submit ? Boolean(submit.disabled) : null;
  out.submit_text = submit ? submit.textContent : null;
  out.closed = T.closed.length;
  out.repaints = T.repaints;
}
process.stdout.write(JSON.stringify(out));
"""


def _check(items=8):
    return {
        "job_id": "j1",
        "platform": "mooc",
        "platform_name": "MOOC",
        "course_name": "大学英语",
        "course_id": "c1",
        "course_kind": "mooc",
        "job_title": "自动学习",
        "job_state": "done",
        "filed": True,
        "headline": "2 种内容未能自动完成",
        "progress": 40,
        "items": [{"code": "unknown_type", "bucket": "unknown", "label": "未适配资源类型", "name": f"单元{i}",
                   "kind": "h5_lab", "detail": "不支持"} for i in range(items)],
        "logs": [],
    }


@unittest.skipUnless(shutil.which("node"), "node not installed")
class HostedIssueModalTest(unittest.TestCase):
    """托管模式：弹窗只告诉成员「已自动上报」，唯一的动作是「好的」。"""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        shutil.copyfile(APP / "issues.js", root / "issues.js")
        (root / "harness.mjs").write_text(HARNESS, encoding="utf-8")
        cls._root = root

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def _run(self, **scenario):
        out = subprocess.run(["node", str(self._root / "harness.mjs"), json.dumps(scenario)],
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_hosted_modal_is_an_automatic_report_notice(self):
        res = self._run(check=_check(), mode="hosted")
        self.assertIsNone(res["error"])
        html = res["html"]
        self.assertIn("已自动上报", html)
        self.assertNotIn("发现适配问题", html)
        self.assertIn("2 种内容未能自动完成", html)  # the headline stays as the subtitle
        self.assertIn("大学英语", html)
        self.assertEqual(html.count('class="issue_item"'), 6)  # at most six items, the rest are counted
        self.assertIn("其余 2 项已一并上报", html)
        self.assertNotIn("上报时一并附带", html)
        self.assertIn('name="note"', html)  # 补充说明 stays, optional
        self.assertIn("脱敏诊断内容", html)
        # Buttons: 复制 on the left, one primary 好的 on the right.
        self.assertIn(">复制<", html)
        self.assertIn(">好的<", html)
        self.assertNotIn("暂不上报", html)
        self.assertNotIn("再次上报", html)
        self.assertNotIn("上报中", html)
        self.assertNotIn("data-issue-close", html)
        self.assertNotIn("data-issue-local-off", html)
        # The primary button submits the form, so Enter and a click do the same thing.
        primary = html.split("data-issue-submit")[0].rsplit("<button", 1)[-1] + "data-issue-submit"
        self.assertNotIn('type="button"', primary)

    def test_hosted_unfiled_modal_is_a_plain_problem_notice(self):
        check = _check()
        check.pop("filed")
        res = self._run(check=check, mode="hosted", note="不应发送", submit=True)
        self.assertIsNone(res["error"])
        html = res["html"]
        self.assertIn("发现适配问题", html)
        self.assertNotIn("已自动上报", html)
        self.assertNotIn('name="note"', html)
        self.assertIn("其余 2 项见脱敏诊断内容", html)
        self.assertNotIn("已一并上报", html)
        self.assertNotIn("data-issue-submit", html)
        primary = html.split(">好的<")[0].rsplit("<button", 1)[-1]
        self.assertIn('type="button"', primary)
        self.assertEqual(res["calls"], [])
        self.assertEqual(res["closed"], 1)

    def test_hosted_empty_note_just_closes(self):
        res = self._run(check=_check(), mode="hosted", note="   ", submit=True)
        self.assertIsNone(res["submit_error"])
        self.assertEqual(res["calls"], [])
        self.assertEqual(res["closed"], 1)
        self.assertEqual(res["toasts"], [])

    def test_hosted_note_posts_a_supplementary_note_then_closes(self):
        res = self._run(check=_check(), mode="hosted", note="  第三章卡住  ", submit=True)
        self.assertIsNone(res["submit_error"])
        self.assertEqual(res["calls"], [{"path": "/api/reports", "method": "POST",
                                         "body": {"job_id": "j1", "note": "第三章卡住"}}])
        self.assertEqual(res["toasts"], ["已补充说明"])
        self.assertEqual(res["closed"], 1)
        self.assertEqual(res["msg"], "")

    def test_hosted_failure_shows_the_error_and_keeps_the_dialog(self):
        res = self._run(check=_check(), mode="hosted", note="第三章卡住", submit=True,
                        api_error="这次的问题还没有上报")
        self.assertIsNone(res["submit_error"])
        self.assertEqual(res["msg"], "这次的问题还没有上报")
        self.assertIs(res["submit_disabled"], False)
        self.assertEqual(res["submit_text"], "好的")
        self.assertEqual(res["closed"], 0)
        self.assertEqual(res["toasts"], [])

    def test_local_modal_is_unchanged(self):
        res = self._run(check=_check(), mode="local", submit=True)
        self.assertIsNone(res["error"])
        html = res["html"]
        self.assertIn("发现适配问题", html)
        self.assertNotIn("已自动上报", html)
        self.assertNotIn('name="note"', html)
        self.assertIn("不再提示", html)
        self.assertIn(">关闭<", html)
        self.assertIn("复制诊断", html)
        self.assertIn("其余 2 项见脱敏诊断内容", html)
        self.assertNotIn("上报时一并附带", html)
        self.assertNotIn("data-issue-submit", html)
        self.assertEqual(res["calls"], [])  # submitting the form does nothing locally


class IssueModalSourceTest(unittest.TestCase):
    def test_issues_js_keeps_no_reported_state(self):
        source = (APP / "issues.js").read_text(encoding="utf-8")
        self.assertNotIn("check.reported", source)
        self.assertNotIn("already_reported", source)
        self.assertNotIn("上报中", source)


ADAPT_STUBS = {
    "base.js": STUBS["base.js"],
    "api.js": (
        "export const session = { mode: \"hosted\" };\n"
        "export const state = { issueReport: true, myReports: [], history: [] };\n"
        "export const platformOf = () => ({ rescan: false });\n"
        "export const api = async () => ({});\n"
        "export const toast = () => {};\n"
    ),
    "sidebar.js": "export const renderSidebar = () => {};\nexport const rescanLink = () => \"\";\n",
    "motion.js": 'export const TYPE_OF = { "自动学习": "study", "AI 答题": "answer" };\nexport const setPage = () => {};\n',
    "account.js": "export const closeModal = () => {};\n",
}

ADAPT_HARNESS = r"""
import { fixButtons } from "./adapt.js";
import { session, state } from "./api.js";

const scenario = JSON.parse(process.argv[2] || "{}");
session.mode = scenario.mode || "hosted";
state.issueReport = true;
state.myReports = scenario.reports || [];
state.history = [];
const job = {
  title: "自动学习", state: "done", platform: "mooc", course: "c1", summary: "",
  issue_check: { fingerprint: "fp", platform: "mooc", course_id: "c1", items: [{ code: "unknown_type", label: "未适配资源类型", name: "单元1" }] },
};
Object.assign(job.issue_check, scenario.check || {});
process.stdout.write(fixButtons(job, 0));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class AdaptIssueButtonTest(unittest.TestCase):
    """成员的任务列表里，托管模式的按钮不再暗示「手动上报」。"""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in ADAPT_STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        shutil.copyfile(APP / "adapt.js", root / "adapt.js")
        (root / "harness.mjs").write_text(ADAPT_HARNESS, encoding="utf-8")
        cls._root = root

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def _run(self, **scenario):
        out = subprocess.run(["node", str(self._root / "harness.mjs"), json.dumps(scenario)],
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_hosted_button_says_it_is_already_reported(self):
        check, reports = self._member_report()
        html = self._run(mode="hosted", reports=reports, check=check)
        self.assertIn("已修好", html)
        self.assertNotIn("上报问题", html)

    def test_long_course_id_matches_the_truncated_backend_course_key(self):
        check, reports = self._member_report("c" * 200)
        self.assertEqual(len(reports[0]["course_id"]), 128)
        html = self._run(mode="hosted", reports=reports, check=check)
        self.assertIn("已修好", html)

    def test_unfiled_hosted_button_only_opens_the_problem(self):
        self.assertIn("查看问题", self._run(mode="hosted", check={"filed": False}))
        self.assertIn("已上报", self._run(mode="hosted", check={"filed": True}))

    def _member_report(self, course_id="c1"):
        with tempfile.TemporaryDirectory() as directory:
            accounts = Accounts(directory)
            check = build_issue_check({
                "id": "j1", "kind": "study", "title": "自动学习", "platform": "mooc",
                "course": course_id, "course_name": "大学英语", "state": "done", "summary": "完成", "lines": [],
            }, findings=[make_finding("unknown_type", name="单元1")])
            row_id = accounts.submit_issue_report(check, uid="u1", username="alice")["id"]
            accounts.set_issue_report_status(row_id, "resolved")
            reports = accounts.member_issue_reports("u1")
        self.assertNotEqual(check["fingerprint"], reports[0]["fingerprint"])
        self.assertEqual(reports[0]["course_id"], course_id[:128])
        return check, reports

    def test_local_button_is_unchanged(self):
        self.assertIn("上报问题", self._run(mode="local"))


class IssueQueueSourceTest(unittest.TestCase):
    def test_hosted_completion_popups_require_server_filed(self):
        for name, marker in (("jobs.js", "event.issue_check.filed"), ("login.js", "ended.issue_check.filed")):
            with self.subTest(name=name):
                source = (APP / name).read_text(encoding="utf-8")
                self.assertIn(marker, source)
                self.assertIn('session.mode === "hosted"', source)


class AdminReportsSourceTest(unittest.TestCase):
    def test_admin_reports_list_has_no_source_facet_or_tag(self):
        source = (APP / "admin.js").read_text(encoding="utf-8")
        self.assertNotIn("成员上报", source)
        self.assertNotIn('["source", "来源"', source)


if __name__ == "__main__":
    unittest.main()
