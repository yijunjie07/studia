"""管理后台时间线：每一件事都是线上一个带标签的节点。

Runs the real web/static/app/admin.js under node against a tiny fake DOM, so no browser and no network.
"""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "web" / "static" / "app"

STUBS = {
    "base.js": (
        'export const $ = (selector, root) => (root || document).querySelector(selector);\n'
        'export const ICON = new Proxy({}, { get: () => "" });\n'
        'export const esc = (value) => String(value ?? "").replace(/[&<>"\'`]/g, (c) => ({ "&": "&amp;", "<": "&lt;",'
        ' ">": "&gt;", \'"\': "&quot;", "\'": "&#39;", "`": "&#96;" }[c]));\n'
        'export const store = { get: () => undefined, set: () => {} };\n'
    ),
    "api.js": (
        'export const ago = (t) => String(t);\n'
        'export const api = async () => ({});\n'
        'export const go = () => {};\n'
        'export const session = {};\n'
        'export const state = { adminLists: {}, view: "", adminTab: "timeline", timelineRange: 7 };\n'
        'export const toast = () => {};\n'
    ),
    "sidebar.js": 'export const INITIAL = {};\n',
    "motion.js": (
        'export const EASE_IO = "ease";\n'
        'export const LABEL = { study: "自动学习", review: "每日复习", answer: "AI 答题", qa: "问答区答题", ask: "问答区提问" };\n'
        'export const STATE_WORD = { done: "完成", error: "失败", waiting: "等你操作", stopped: "已停止", running: "进行中",'
        ' queued: "排队中", paused: "已暂停" };\n'
        "export const applySpeed = () => {};\n"
        "export const demoSpeed = () => {};\n"
        'export const filled = () => [];\n'
        "export const moves = () => null;\n"
        'export const page = { querySelector: () => null, querySelectorAll: () => [] };\n'
        "export const scanned = () => [];\n"
        "export const setPage = () => {};\n"
        "export const setQuiet = () => {};\n"
    ),
    "units.js": 'export const TOUCH = false;\n',
    "views.js": 'export const VIEWS = { admin: async () => {} };\n',
    "account.js": 'export const ISSUE_PILL = {};\nexport const SHARE_LABEL = {};\n',
    "issues.js": (
        "export const formatIssueMarkdown = () => \"\";\n"
        "export const issueEvidenceHtml = () => \"\";\n"
        'export const issueEvidenceLine = () => "";\n'
        "export const snapshotJson = () => \"\";\n"
    ),
    "adapt.js": (
        'export const ADAPT_STATUS = { open: ["wait", "待处理"], fixing: ["blue", "处理中"], resolved: ["blue", "已修好"],'
        ' ignored: ["", "不支持"] };\n'
        "export const shortTime = (t) => {\n"
        '  const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");\n'
        '  return `${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`;\n'
        "};\n"
    ),
    "jobs.js": "export const startJob = async () => false;\n",
    "settings.js": (
        "export const HEALTH = {};\n"
        "export const openDefaultModelModal = () => {};\n"
        "export const openLinuxdoModal = () => {};\n"
        "export const openSmtpModal = () => {};\n"
        "export const openUserLimitModal = () => {};\n"
        "export const openUserPasswordModal = () => {};\n"
    ),
}

DOM = r"""
// The few browser globals admin.js touches while it loads.
const el = () => ({ className: "", dataset: {}, style: {}, classList: { add() {}, remove() {} }, setAttribute() {}, appendChild(c) { return c; } });
globalThis.document = { createElement: el, body: { appendChild: (node) => node }, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
globalThis.addEventListener = () => {};
globalThis.innerWidth = 1280;
"""

HARNESS = r"""
import "./dom.mjs";
import { timelineHtml, actionWord, timelineFacets, timelineText } from "./admin.js";

const scenario = JSON.parse(process.argv[2] || "{}");
const out = { error: null };
try {
  out.html = timelineHtml(scenario.events || [], () => scenario.report || "");
  out.words = Object.fromEntries((scenario.events || []).map((e, i) => [i, e.type === "action" ? actionWord(e) : null]));
  out.texts = (scenario.events || []).map((e) => timelineText(e));
  out.nodes = out.html.split('<button type="button" class="tl_ms').slice(1).map((b) => ({
    cls: b.slice(0, b.indexOf('"')),
    tip: (b.match(/data-tl-tip="([^"]*)"/) || [, ""])[1],
    link: /data-timeline-report/.test(b),
    label: (b.match(/<span class="tl_label">([\s\S]*?)<\/span><i class="tl_stem"/) || [, ""])[1],
    dots: (b.match(/class="tl_fsm[^"]*"[\s\S]*?<\/span>/) || [""])[0],
  }));
  const facets = timelineFacets(scenario.events || []);
  out.facets = Object.fromEntries(facets.map(([key, label, options]) => [key, {
    label,
    options: options.map(([value, name, test]) => ({ value, name, hit: (scenario.events || []).filter((e) => test(e)).map((e) => e.id) })),
  }]));
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


def _action(event, kind="pause", by="", platform="", course="", note="", job_title="自动学习", job_kind="study", username="alice"):
    return {"type": "action", "id": f"a-{kind}-{by}-{platform}-{note}-{username}", "at": event.get("at", 1765340000.0),
            "username": username, "by": by, "kind": kind, "platform": platform,
            "course_id": event.get("course_id", "c1"), "course_name": course, "job_id": "j1",
            "job_kind": job_kind, "job_title": job_title, "note": note}


def _done_run(at=1765340000.0, **extra):
    run = {"type": "run", "id": "r1", "at": at, "username": "alice", "platform": "mooc", "course_id": "c1",
           "course_name": "大学英语", "job_kind": "study", "job_title": "自动学习", "state": "done", "problems": 0}
    run.update(extra)
    return run


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TimelineCase(unittest.TestCase):
    """Runs the real admin.js timeline under node."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        shutil.copyfile(APP / "admin.js", root / "admin.js")
        (root / "dom.mjs").write_text(DOM, encoding="utf-8")
        (root / "harness.mjs").write_text(HARNESS, encoding="utf-8")
        cls._root = root

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def _run(self, events, report=""):
        out = subprocess.run(["node", str(self._root / "harness.mjs"), json.dumps({"events": events, "report": report})],
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout)
        self.assertIsNone(res["error"], res["error"])
        return res


class TimelineNodeTest(TimelineCase):
    """每件事一个带标签的节点：正常完成的运行不再是一串小灰点。"""

    def test_plain_done_run_is_a_labelled_node(self):
        res = self._run([_done_run(at=1765340000.0)])
        html = res["html"]
        self.assertNotIn("tl_dots", html)  # 小灰点挤成一串的做法没有了
        self.assertEqual(html.count('class="tl_ms'), 1)
        self.assertIn("完成", html)
        self.assertIn("alice · 大学英语", html)  # 第二行：成员 · 课程名
        self.assertIn("12-10", html)  # 第一行：时间
        self.assertNotIn("data-timeline-report", html)  # 素色节点点了不跳

    def test_every_action_kind_has_its_word(self):
        kinds = [
            ("start", {}, "开始自动学习"),
            ("pause", {}, "暂停"),
            ("pause", {"by": "定时"}, "定时暂停"),
            ("pause", {"by": "管理员"}, "管理员暂停"),
            ("pause", {"by": "root"}, "管理员暂停"),
            ("continue", {}, "继续"),
            ("timer", {"note": "23:00"}, "定时 23:00 暂停"),
            ("timer_off", {}, "取消定时暂停"),
            ("move", {}, "调整顺序"),
            ("stop", {}, "停止"),
            ("stop", {"by": "系统"}, "系统停止"),
            ("restart_resume", {}, "服务重启后接着跑"),
            ("restart_resume", {"by": "系统"}, "服务重启后接着跑"),  # 词本身已经说了是服务做的
            ("platform_login", {"platform": "mooc"}, "登录职教云"),
            ("platform_login", {"platform": "zhs"}, "登录智慧树"),
            ("platform_login", {"platform": "zyk"}, "登录资源库"),
            ("platform_logout", {"platform": "zhs"}, "退出智慧树"),
            ("signin", {}, "登录 Studia"),
        ]
        events = [dict(_action({}, kind=kind, **kw), id=f"a{i}") for i, (kind, kw, _) in enumerate(kinds)]
        res = self._run(events)
        for i, (kind, kw, word) in enumerate(kinds):
            with self.subTest(kind=kind, by=kw.get("by")):
                self.assertEqual(res["words"][str(i)], word)
                self.assertIn(f">{word}<", res["html"])

    def test_action_label_names_the_member_and_the_course(self):
        res = self._run([_action({}, kind="start", course="大学英语"), dict(_action({}, kind="signin"), id="a2", username="bob")])
        html = res["html"]
        self.assertIn("alice · 大学英语", html)
        self.assertIn(">bob<", html)  # 没有课程：只显示成员

    def test_start_word_puts_a_space_before_a_latin_job_title(self):
        """中英文之间留一个空格：「开始 AI 答题」，不是「开始AI 答题」。"""
        res = self._run([_action({}, kind="start", job_title="AI 答题", job_kind="answer"),
                         dict(_action({}, kind="start", job_title="自动学习"), id="a2")])
        self.assertEqual(res["words"]["0"], "开始 AI 答题")
        self.assertEqual(res["words"]["1"], "开始自动学习")

    def test_unknown_action_kind_says_caozuo(self):
        """不认识的 kind 不把英文原文甩给用户。"""
        res = self._run([_action({}, kind="teleport"), dict(_action({}, kind="teleport", by="管理员"), id="a2")])
        self.assertEqual(res["words"]["0"], "操作")
        self.assertEqual(res["words"]["1"], "管理员操作")
        self.assertNotIn("teleport", res["html"])

    def test_tip_says_the_result_word_once(self):
        """带 note 的上报事件：结果词只出现一次（「词：note」），不重复。"""
        event = {"type": "report", "id": "p1", "at": 1765340000.0, "event": "replay_passed", "status": "resolved",
                 "report_id": "rp9", "platform": "mooc", "course_id": "c1", "course_name": "大学英语", "note": "试卷A"}
        tip = self._run([event])["nodes"][0]["tip"]
        self.assertIn("回放通过：试卷A", tip)
        self.assertEqual(tip.count("回放通过"), 1)

    def test_problem_and_failed_nodes_still_open_the_report(self):
        warn = _done_run(id="r2", problems=2, report_id="rp1")
        err = _done_run(id="r3", state="error", report_id="rp2")
        res = self._run([warn, err])
        html = res["html"]
        self.assertIn('data-timeline-report="rp1"', html)
        self.assertIn('data-timeline-report="rp2"', html)
        self.assertIn("tl_ms up warn", html)
        self.assertIn("tl_ms down err", html)

    def test_report_nodes_all_open_their_report(self):
        """上报节点（包括状态变化）都跳到那条适配上报；没出问题的 run 和 action 不跳。"""
        status = {"type": "report", "id": "p1", "at": 1765340000.0, "event": "fixed", "status": "resolved",
                  "report_id": "rp9", "platform": "mooc", "course_id": "c1", "course_name": "大学英语"}
        res = self._run([status, _done_run(id="r1"), _action({}, kind="pause", course="大学英语")], report="rp9")
        self.assertEqual([n["link"] for n in res["nodes"]], [True, False, False])
        self.assertIn('data-timeline-report="rp9"', res["html"])

    def test_facets_offer_actions_and_their_members(self):
        events = [_done_run(), _action({}, kind="pause", username="bob"), _action({}, kind="signin", username="carol")]
        facets = self._run(events)["facets"]
        result = {o["name"]: o["hit"] for o in facets["result"]["options"]}
        self.assertIn("操作", result)
        self.assertEqual(result["操作"], [events[1]["id"], events[2]["id"]])
        self.assertNotIn(events[1]["id"], result["正常"])  # 操作不算「正常」
        self.assertIn(events[0]["id"], result["正常"])
        who = {o["name"]: o["hit"] for o in facets["who"]["options"]}
        self.assertEqual(set(who), {"alice", "bob", "carol"})

    def test_search_finds_an_action_by_member_course_or_word(self):
        e = _action({}, kind="timer", note="23:00", course="大学英语", username="bob")
        texts = self._run([e])["texts"][0]
        for word in ("bob", "大学英语", "定时 23:00 暂停"):
            with self.subTest(word=word):
                self.assertIn(word.lower(), texts)


class TimelineStateMachineTest(TimelineCase):
    """标签第三行只写真实发生的事；出了问题的运行在后面带一个适配进度小状态机。"""

    def _label(self, events):
        """The member's own run (or the only node): a report event of the same batch may sit beside it."""
        res = self._run(events)
        nodes = [n for n in res["nodes"] if n["tip"].startswith("alice")] or res["nodes"]
        self.assertEqual(len(nodes), 1, res["html"])
        return nodes[0]

    def test_run_word_is_the_state_not_the_problem_count(self):
        node = self._label([_done_run(problems=3, report_id="rp1", report_status="open")])
        self.assertIn("<em>完成</em>", node["label"])
        self.assertNotIn("3 个问题", node["label"])  # 问题数只进悬停提示
        self.assertIn("3 个问题", node["tip"])
        self.assertIn("warn", node["cls"])

    def test_run_words_follow_the_state(self):
        for state, word in (("done", "完成"), ("error", "失败"), ("stopped", "已停止"), ("waiting", "等你操作")):
            with self.subTest(state=state):
                node = self._label([_done_run(state=state)])
                self.assertIn(f"<em>{word}</em>", node["label"])

    def test_failed_run_is_seal_and_plain_run_is_neutral(self):
        self.assertIn("err", self._label([_done_run(state="error")])["cls"])
        self.assertIn("ok", self._label([_done_run()])["cls"])

    def test_state_machine_shows_the_reached_steps(self):
        for status, reached, word in (("open", 1, "待处理"), ("fixing", 2, "处理中"), ("resolved", 3, "已修好")):
            with self.subTest(status=status):
                node = self._label([_done_run(problems=1, report_id="rp1", report_status=status)])
                steps = re.findall(r'<i class="([^"]*)"', node["dots"])
                self.assertEqual(len(steps), 3)
                self.assertEqual(sum("on" in c.split() for c in steps), reached)
                self.assertIn(word, node["dots"])
                self.assertTrue(node["link"])  # 带状态机的节点点了跳到适配上报

    def test_ignored_report_is_one_small_capsule(self):
        node = self._label([_done_run(problems=1, report_id="rp1", report_status="ignored")])
        self.assertNotIn("<i", node["dots"])
        self.assertIn("不支持", node["dots"])

    def test_status_falls_back_to_the_newest_report_event(self):
        found = {"type": "report", "id": "p0", "at": 1765340000.0, "event": "found", "status": "open", "report_id": "rp1",
                 "platform": "mooc", "course_id": "c1", "course_name": "大学英语"}
        run = _done_run(at=1765340001.0, problems=1, report_id="rp1")
        self.assertIn("待处理", self._label([run, found])["dots"])
        moved = dict(found, id="p1", at=1765340500.0, event="status", status="fixing")
        self.assertIn("处理中", self._label([run, found, moved])["dots"])
        steps = re.findall(r'<i class="([^"]*)"', self._label([run, found, moved])["dots"])
        self.assertEqual(sum("on" in c.split() for c in steps), 2)

    def test_deleted_report_draws_no_machine(self):
        node = self._label([_done_run(problems=1, report_id="rp1", report_status="")])
        self.assertEqual(node["dots"], "")

    def test_run_without_a_report_has_no_machine(self):
        self.assertEqual(self._label([_done_run(problems=1)])["dots"], "")
        self.assertFalse(self._label([_done_run(problems=1)])["link"])

    def test_action_has_no_machine(self):
        self.assertEqual(self._label([_action({}, kind="pause", course="大学英语")])["dots"], "")


class TimelineSourceTest(unittest.TestCase):
    def test_admin_js_still_parses(self):
        source = (APP / "admin.js").read_text(encoding="utf-8")
        self.assertNotIn("tl_dots", source)


if __name__ == "__main__":
    unittest.main()
