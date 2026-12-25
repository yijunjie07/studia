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
// The few browser globals admin.js touches while it loads. Listeners and frames are kept, so a test can fire a
// resize or a scroll and flush the frame it was merged into.
const el = () => ({ className: "", dataset: {}, style: {}, classList: { add() {}, remove() {} }, setAttribute() {}, appendChild(c) { return c; } });
const listeners = [];
globalThis.__listeners = listeners;
globalThis.__frames = [];
globalThis.__flush = () => __frames.splice(0).forEach((fn) => fn());
globalThis.__query = null;
globalThis.requestAnimationFrame = (fn) => { __frames.push(fn); return __frames.length; };
globalThis.document = { createElement: el, body: { appendChild: (node) => node },
  addEventListener: (type, fn) => listeners.push([type, fn]),
  querySelector: (s) => (globalThis.__query ? globalThis.__query(s) : null), querySelectorAll: () => [] };
globalThis.addEventListener = (type, fn) => listeners.push([type, fn]);
globalThis.innerWidth = 1280;
"""

HARNESS = r"""
import "./dom.mjs";
import * as admin from "./admin.js";
const { timelineHtml, actionWord, timelineFacets, timelineText, timelineBands, lightTimeline, layoutBands } = admin;
// 合并「停止 + 已停止」还没实现时照旧用原事件（这样只有新测试是红的）。
const mergeStops = admin.mergeStops || ((events) => events);

const scenario = JSON.parse(process.argv[2] || "{}");
const out = { error: null };
// 搜索和筛选看的是合并后的事件（停止 动作并进 stopped 的 run）。
const merged = mergeStops(scenario.events || []);
try {
  const opts = { active: scenario.active || [], all: scenario.all, now: scenario.now, since: scenario.since };
  out.html = timelineHtml(scenario.events || [], () => scenario.report || "", undefined, opts);
  out.bands = timelineBands(scenario.events || [], opts);
  out.bandHtml = [...out.html.matchAll(/<div class="tl_band ([^"]*)"([^>]*)>([\s\S]*?)<\/div>/g)].map((m) => ({
    cls: m[1].trim(),
    attrs: m[2],
    inner: m[3],
    text: (m[3].match(/<small>([\s\S]*?)<\/small>/) || [, ""])[1],
    gaps: [...m[3].matchAll(/class="tl_gap" data-from="([^"]*)" data-to="([^"]*)"/g)].map((g) => [g[1], g[2]]),
  }));
  out.nodeJobs = [...out.html.matchAll(/data-tl-i="(\d+)"(?: data-tl-job="([^"]*)")?/g)].map((m) => [m[1], m[2] || ""]);
  // 悬停高亮：同一个任务的所有节点和括号一起亮，其他变淡。
  const mk = (job) => { const on = new Set(); return { dataset: { tlJob: job }, classList: { toggle: (n, v) => (v ? on.add(n) : on.delete(n)) }, lit: () => on.has("tl_on") }; };
  const els = [mk("j1"), mk("j1"), mk("j2")], root = new Set();
  lightTimeline("j1", { classList: { toggle: (n, v) => (v ? root.add(n) : root.delete(n)) }, querySelectorAll: () => els });
  out.light = { lit: els.map((e) => e.lit()), dimmed: root.has("has_job") };
  lightTimeline("", { classList: { toggle: (n, v) => (v ? root.add(n) : root.delete(n)) }, querySelectorAll: () => els });
  out.lightOff = { lit: els.map((e) => e.lit()), dimmed: root.has("has_job") };
  out.words = Object.fromEntries((scenario.events || []).map((e, i) => [i, e.type === "action" ? actionWord(e) : null]));
  out.texts = merged.map((e) => timelineText(e));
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
    options: options.map(([value, name, test]) => ({ value, name, hit: merged.filter((e) => test(e)).map((e) => e.id) })),
  }]));
  if (scenario.layout || scenario.words) {
    /* 括号排版: a small fake line to lay out (nodes, 现在, brackets with their gaps and words). Every layout read and
       every style write is logged in order, so a test can tell them apart. */
    const log = [];
    const cls = () => { const on = new Set(); return { on, add: (c) => on.add(c), remove: (c) => on.delete(c), toggle: (c, v) => (v ? on.add(c) : on.delete(c)) }; };
    const styleOf = (name) => { const s = {}; for (const k of ["left", "width", "transform"]) Object.defineProperty(s, k, {
      get: () => s[`_${k}`] || "", set: (v) => { log.push(`write:${name}.${k}`); s[`_${k}`] = v; } }); return s; };
    const rectOf = (name, left, width) => { log.push(`read:${name}`); return { left, right: left + width, width, top: 0, bottom: 10, height: 10 }; };
    const spec = scenario.layout || scenario.words, trackLeft = spec.trackLeft || 0, trackWidth = spec.trackWidth || 4000;
    const nodes = (spec.nodes || []).map((n) => ({ dataset: { tlI: String(n.i) },
      querySelector: (sel) => (sel === ".tl_dot" ? { getBoundingClientRect: () => rectOf(`node:${n.i}`, n.x - 6, 12) } : null) }));
    const bands = (spec.bands || []).map((b) => {
      const band = { id: b.id, dataset: { from: String(b.from), to: String(b.to) }, hidden: false, style: styleOf(`band:${b.id}`), classList: cls(),
        querySelector: (sel) => (sel === "small" ? band.word : null),
        querySelectorAll: (sel) => (sel === ".tl_gap" ? band.gaps : []),
        getBoundingClientRect: () => rectOf(`band:${b.id}`, trackLeft + (parseFloat(band.style.left) || 0), parseFloat(band.style.width) || 0) };
      band.word = { style: styleOf(`word:${b.id}`), getBoundingClientRect: () => rectOf(`word:${b.id}`, trackLeft, b.textWidth || 0) };
      band.gaps = (b.gaps || []).map(([g1, g2], k) => ({ dataset: { from: String(g1), to: String(g2) }, hidden: false, style: styleOf(`gap:${b.id}:${k}`) }));
      return band;
    });
    const track = { scrollWidth: trackWidth, style: styleOf("track"), getBoundingClientRect: () => rectOf("track", trackLeft, trackWidth),
      querySelector: (sel) => (sel === ".tl_now i" ? { querySelector: () => null, getBoundingClientRect: () => rectOf("now", spec.nowX - 4, 9) } : null),
      querySelectorAll: (sel) => (sel === "[data-tl-i]" ? nodes : sel === ".tl_band" ? bands : []) };
    const jobEls = (spec.lit ? ["j1", "j2"] : []).map((job) => ({ dataset: { tlJob: job }, classList: cls() }));
    const root = { classList: cls(), querySelectorAll: (sel) => (sel === "[data-tl-job]" ? jobEls : []) };
    const scroller = { view: { left: spec.viewLeft || 0, width: spec.viewWidth || 400 },
      getBoundingClientRect: () => rectOf("view", scroller.view.left, scroller.view.width),
      querySelector: (sel) => (sel === ".tl_track" ? track : null),
      closest: (sel) => (sel === ".tl" ? root : sel === ".tl_scroll" ? scroller : null) };
    globalThis.__query = (s) => (s === ".tl_scroll" ? scroller : null);
    const snap = () => ({ bands: bands.map((b) => ({ id: b.id, hidden: b.hidden, left: b.style.left, width: b.style.width,
        word: b.word.style.left, gaps: b.gaps.map((g) => ({ hidden: g.hidden, left: g.style.left, width: g.style.width })) })),
      root: [...root.classList.on], els: jobEls.map((e) => [...e.classList.on]) });
    const fire = (type, event = {}) => __listeners.filter(([t]) => t === type).forEach(([, fn]) => fn(event));
    if (spec.lit) { lightTimeline(spec.lit, root); out.litBefore = snap(); }
    layoutBands(scroller);
    out.layout = snap();
    out.log = [...log];
    if (spec.scrollTo != null) {
      log.length = 0;
      scroller.view.left = spec.scrollTo;
      fire("scroll", { target: scroller });
      out.frames = __frames.length;
      out.scrollBefore = [...log];
      __flush();
      out.scrolled = snap();
      out.scrollLog = [...log];
    }
    if (spec.resizes) {
      log.length = 0;
      for (let i = 0; i < spec.resizes; i++) fire("resize");
      out.resizeFrames = __frames.length;
      out.resizeLog = [...log];
      __flush();
      out.resized = snap();
    }
  }
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


def _action(event, kind="pause", by="", platform="", course="", note="", job_title="自动学习", job_kind="study", username="alice", job_id="j1"):
    return {"type": "action", "id": f"a-{kind}-{by}-{platform}-{note}-{username}", "at": event.get("at", 1765340000.0),
            "username": username, "by": by, "kind": kind, "platform": platform,
            "course_id": event.get("course_id", "c1"), "course_name": course, "job_id": job_id,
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

    def _run(self, events, report="", **opts):
        out = subprocess.run(["node", str(self._root / "harness.mjs"), json.dumps({"events": events, "report": report, **opts})],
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
            ("restart_resume", {"by": "系统", "note": "paused"}, "服务重启后带回（暂停中）"),
            ("restart_resume", {"note": "paused"}, "服务重启后带回（暂停中）"),
            ("platform_login", {"platform": "mooc"}, "登录智慧职教"),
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
        for state, word in (("done", "完成"), ("error", "失败"), ("stopped", "已停止"), ("waiting", "等成员处理")):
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


class TimelineBandTest(TimelineCase):
    """任务带：横线下面每个任务一条细括号，从开始节点连到结束节点，中间写用时。"""

    T0 = 1765340000.0  # 10:00 前后，秒

    def _job(self, job_id="j1", start=0, pause=None, resume=None, end=50 * 60, state="done", **extra):
        """开始 → (暂停 → 继续) → 结束，偏移以秒计。"""
        events = [dict(_action({"at": self.T0 + start}, kind="start", course="大学英语", job_id=job_id), id=f"{job_id}-s")]
        if pause is not None:
            events.append(dict(_action({"at": self.T0 + pause}, kind="pause", course="大学英语", job_id=job_id), id=f"{job_id}-p"))
        if resume is not None:
            events.append(dict(_action({"at": self.T0 + resume}, kind="continue", course="大学英语", job_id=job_id), id=f"{job_id}-c"))
        if end is not None:
            events.append(_done_run(at=self.T0 + end, id=f"{job_id}-r", job_id=job_id, state=state, **extra))
        return events

    def _band(self, res, job_id="j1"):
        return next(b for b in res["bands"] if b["id"] == job_id)

    def test_finished_task_with_a_pause_says_how_long_it_took(self):
        res = self._run(self._job(pause=20 * 60, resume=30 * 60))
        self.assertEqual(self._band(res)["text"], "50 分钟（暂停 10 分钟）")
        self.assertEqual(res["bandHtml"][0]["text"], "50 分钟（暂停 10 分钟）")
        self.assertEqual(res["bandHtml"][0]["gaps"], [["1", "2"]])  # 暂停那段画成虚线
        tip = self._band(res)["tip"]
        self.assertTrue(tip.startswith("alice · 大学英语 · "), tip)
        self.assertIn("–", tip)
        self.assertTrue(tip.endswith("50 分钟（暂停 10 分钟）"), tip)

    def test_finished_task_without_a_pause_says_just_the_time(self):
        res = self._run(self._job())
        self.assertEqual(self._band(res)["text"], "50 分钟")
        self.assertEqual(res["bandHtml"][0]["gaps"], [])

    def test_a_pause_that_never_resumed_counts_up_to_the_end(self):
        res = self._run(self._job(pause=20 * 60, resume=None, end=50 * 60))
        self.assertEqual(self._band(res)["text"], "50 分钟（暂停 30 分钟）")

    def test_time_words(self):
        for seconds, word in ((30, "不到 1 分钟"), (59, "不到 1 分钟"), (60, "1 分钟"), (50 * 60, "50 分钟"),
                              (60 * 60, "1 小时"), (2 * 3600, "2 小时"), (2 * 3600 + 5 * 60, "2 小时 5 分钟")):
            with self.subTest(seconds=seconds):
                res = self._run(self._job(start=0, end=seconds))
                self.assertEqual(self._band(res)["text"], word)

    def test_running_task_reaches_now(self):
        res = self._run(self._job(end=None), active=[{"job_id": "j1", "state": "running", "username": "alice"}], now=self.T0 + 35 * 60)
        self.assertEqual(self._band(res)["text"], "正在跑 · 35 分钟")
        self.assertEqual(self._band(res)["to"], "now")
        self.assertIn('data-to="now"', res["bandHtml"][0]["attrs"])

    def test_paused_and_queued_tasks(self):
        paused = self._run(self._job(end=None), active=[{"job_id": "j1", "state": "paused", "username": "alice"}], now=self.T0 + 35 * 60)
        self.assertEqual(self._band(paused)["text"], "已暂停 · 35 分钟")
        queued = self._run(self._job(end=None), active=[{"job_id": "j1", "state": "queued", "username": "alice"}], now=self.T0 + 35 * 60)
        self.assertEqual(self._band(queued)["text"], "排队中")

    def test_active_task_without_a_start_node_starts_at_the_left_edge(self):
        res = self._run([], active=[{"job_id": "j1", "state": "running", "username": "alice"}], now=self.T0 + 600)
        band = self._band(res)
        self.assertEqual(band["from"], "edge")
        self.assertEqual(band["to"], "now")
        self.assertEqual(band["text"], "正在跑")  # 开始时间不知道，就不写用时
        self.assertNotIn('<i class="tl_cap l">', res["bandHtml"][0]["inner"])

    def test_active_task_hidden_by_the_filters_draws_nothing(self):
        """开始节点在已加载的事件里、只是被搜索筛掉了：不画。"""
        res = self._run([], all=self._job(), active=[{"job_id": "j1", "state": "running", "username": "alice"}], now=self.T0 + 600)
        self.assertEqual(res["bands"], [])

    def test_task_that_started_before_the_range_starts_at_the_left_edge(self):
        """开始节点不在范围里、但 run 自己说了它什么时候开始：从左边缘画，用时按 ended − started 写。"""
        run = _done_run(at=self.T0 + 50 * 60, id="r1", job_id="j1", started=self.T0 - 3600, ended=self.T0 + 50 * 60)
        res = self._run([run], since=self.T0)
        band = self._band(res)
        self.assertEqual(band["from"], "edge")
        self.assertEqual(band["text"], "1 小时 50 分钟")
        self.assertNotIn('<i class="tl_cap l">', res["bandHtml"][0]["inner"])

    def test_task_that_started_before_the_range_counts_only_the_pauses_in_view(self):
        """左边缘起画的括号：暂停时长只算范围里看得见的 pause / continue。"""
        events = [dict(_action({"at": self.T0 + 10 * 60}, kind="pause", course="大学英语", job_id="j1"), id="j1-p"),
                  dict(_action({"at": self.T0 + 20 * 60}, kind="continue", course="大学英语", job_id="j1"), id="j1-c"),
                  _done_run(at=self.T0 + 50 * 60, id="j1-r", job_id="j1", started=self.T0 - 3600, ended=self.T0 + 50 * 60)]
        res = self._run(events, since=self.T0)
        self.assertEqual(self._band(res)["text"], "1 小时 50 分钟（暂停 10 分钟）")
        self.assertEqual(res["bandHtml"][0]["gaps"], [["0", "1"]])

    def test_no_start_node_but_started_inside_the_range_draws_nothing(self):
        """run 说它在范围里才开始（只是没有开始事件）：不画括号，免得让人以为它跑了整个范围；节点照旧。"""
        run = _done_run(at=self.T0 + 50 * 60, id="r1", job_id="j1", started=self.T0 + 600, ended=self.T0 + 50 * 60)
        res = self._run([run], since=self.T0 - 3600)
        self.assertEqual(res["bands"], [])
        self.assertNotIn('<div class="tl_band ', res["html"])
        self.assertEqual(res["html"].count('class="tl_ms'), 1)

    def test_no_start_node_and_no_started_draws_nothing(self):
        """run 没说它什么时候开始：不画括号。"""
        res = self._run([_done_run(at=self.T0, id="r1", job_id="j1")], since=self.T0 - 3600)
        self.assertEqual(res["bands"], [])
        self.assertNotIn('<div class="tl_band ', res["html"])

    def test_no_start_node_and_unknown_range_draws_nothing(self):
        """范围起点不知道（没传 since）：不猜，不画。"""
        run = _done_run(at=self.T0 + 50 * 60, id="r1", job_id="j1", started=self.T0 - 3600, ended=self.T0 + 50 * 60)
        res = self._run([run])
        self.assertEqual(res["bands"], [])

    def test_active_task_without_a_start_node_still_starts_at_the_left_edge(self):
        """还在跑的任务没有开始节点：照旧从左边缘画到「现在」，不写用时（不知道它从哪开始）。"""
        res = self._run([], active=[{"job_id": "j1", "state": "running", "username": "alice"}], now=self.T0 + 600, since=self.T0)
        band = self._band(res)
        self.assertEqual(band["from"], "edge")
        self.assertEqual(band["to"], "now")
        self.assertEqual(band["text"], "正在跑")
        self.assertNotIn('<i class="tl_cap l">', res["bandHtml"][0]["inner"])

    def test_no_start_node_and_not_active_draws_nothing(self):
        """结束节点在，但开始节点被筛掉了（不在 all 里却有 start）——不画，免得说错它跑了多久。"""
        res = self._run([_done_run(at=self.T0, id="r1", job_id="j1")],
                        all=self._job() + [_done_run(at=self.T0, id="r1", job_id="j1")])
        self.assertEqual(res["bands"], [])
        self.assertNotIn('<div class="tl_band ', res["html"])

    def test_overlapping_tasks_sit_on_different_rows(self):
        events = self._job("j1", start=0, end=50 * 60) + self._job("j2", start=10 * 60, end=40 * 60) + self._job("j3", start=60 * 60, end=80 * 60)
        res = self._run(events)
        rows = {b["id"]: b["row"] for b in res["bands"]}
        self.assertNotEqual(rows["j1"], rows["j2"])  # 重叠：分行
        self.assertEqual(rows["j3"], rows["j1"])  # 不重叠：回到第一行
        self.assertEqual(len({b["row"] for b in res["bands"]}), 2)

    def test_more_than_six_rows_drops_the_extra_brackets(self):
        events = []
        for i in range(8):
            events += self._job(f"j{i}", start=i * 60, end=3600)  # 八个任务全都重叠
        res = self._run(events)
        self.assertEqual(len(res["bands"]), 6)
        self.assertEqual({b["row"] for b in res["bands"]}, set(range(6)))
        self.assertEqual(res["html"].count('<div class="tl_band '), 6)
        self.assertEqual(res["html"].count('class="tl_ms'), 16)  # 节点都还在

    def test_bracket_takes_the_colour_of_its_end_node(self):
        self.assertIn("err", self._band(self._run(self._job(state="error")))["tone"])
        self.assertIn("warn", self._band(self._run(self._job(problems=2)))["tone"])
        self.assertIn("ok", self._band(self._run(self._job()))["tone"])

    def test_replay_end_nodes_close_a_bracket(self):
        end = {"type": "report", "id": "p1", "at": self.T0 + 50 * 60, "event": "replay_ok", "report_id": "rp9", "job_id": "j1",
               "platform": "mooc", "course_id": "c1", "course_name": "大学英语"}
        res = self._run(self._job(end=None) + [end])
        self.assertEqual(self._band(res)["text"], "50 分钟")
        self.assertIn("pass", self._band(res)["tone"])

    def test_hover_lights_every_node_and_bracket_of_one_task(self):
        res = self._run(self._job() + self._job("j2", start=60 * 60, end=80 * 60))
        jobs = dict(res["nodeJobs"])
        self.assertEqual([jobs[i] for i in ("0", "3")], ["j1", "j2"])  # 节点带着任务 id
        self.assertEqual(res["light"]["lit"], [True, True, False])
        self.assertTrue(res["light"]["dimmed"])
        self.assertEqual(res["lightOff"]["lit"], [False, False, False])
        self.assertFalse(res["lightOff"]["dimmed"])

    def test_stopped_replay_without_an_end_ends_at_its_stop(self):
        """回放被停掉：没有 run、也没有 replay_ok/replay_failed，最后一个动作是 停止 —— 括号画到它。"""
        events = [dict(_action({"at": self.T0}, kind="start", course="大学英语", job_id="j1"), id="j1-s"),
                  dict(_action({"at": self.T0 + 20 * 60}, kind="stop", course="大学英语", job_id="j1"), id="j1-x")]
        res = self._run(events)
        band = self._band(res)
        self.assertEqual(band["to"], 1)  # 画到 停止 那个节点
        self.assertEqual(band["text"], "20 分钟")  # 用时照写
        self.assertEqual(band["tone"], "ok")  # 颜色中性
        self.assertIn('data-to="1"', res["bandHtml"][0]["attrs"])

    def test_a_task_whose_last_action_is_not_stop_draws_nothing(self):
        """没有结束事件、也不在 active 里，最后一个动作又不是 停止：什么都不画，不猜。"""
        events = [dict(_action({"at": self.T0}, kind="start", course="大学英语", job_id="j1"), id="j1-s"),
                  dict(_action({"at": self.T0 + 20 * 60}, kind="pause", course="大学英语", job_id="j1"), id="j1-p")]
        res = self._run(events)
        self.assertEqual(res["bands"], [])
        self.assertNotIn('<div class="tl_band ', res["html"])

    def test_a_stop_after_the_end_does_not_move_the_bracket(self):
        """已经跑完（有 run）的任务后面又记了 停止：括号还是画到 run。"""
        events = self._job() + [dict(_action({"at": self.T0 + 60 * 60}, kind="stop", course="大学英语", job_id="j1"), id="j1-x")]
        band = self._band(self._run(events))
        self.assertEqual(band["to"], 1)
        self.assertEqual(band["text"], "50 分钟")

    def test_restart_resume_is_where_a_bracket_starts(self):
        """服务重启带回来的任务从 restart_resume 画起，用时从它算。"""
        events = [dict(_action({"at": self.T0}, kind="restart_resume", by="系统", course="大学英语", job_id="j1"), id="j1-s"),
                  _done_run(at=self.T0 + 30 * 60, id="j1-r", job_id="j1")]
        band = self._band(self._run(events))
        self.assertEqual(band["from"], 0)
        self.assertEqual(band["text"], "30 分钟")


class TimelineLayoutTest(TimelineCase):
    """括号排版：先读完再统一写、resize 合并、重画后高亮清掉、括号上的字跟着可视区域走。"""

    # 节点 0..5 在 x = 100, 200 … 600；现在 在 700。
    NODES = [{"i": i, "x": 100 + i * 100} for i in range(6)]

    def _layout(self, **spec):
        spec.setdefault("nodes", self.NODES)
        spec.setdefault("nowX", 700)
        spec.setdefault("bands", [{"id": "b1", "from": "0", "to": "3", "gaps": [["1", "2"]], "textWidth": 80}])
        return self._run([], layout=spec)

    def test_every_x_is_read_before_any_style_is_written(self):
        res = self._layout(bands=[{"id": f"b{i}", "from": str(i), "to": str(i + 2), "gaps": [[str(i), str(i + 1)]], "textWidth": 60}
                                for i in range(4)])
        log = res["log"]
        first_write = next(i for i, op in enumerate(log) if op.startswith("write:"))
        reads = [i for i, op in enumerate(log) if op.startswith("read:node:") or op in ("read:track", "read:now")]
        self.assertTrue(reads, log)
        self.assertLess(max(reads), first_write, log)  # 读全部在前，写全部在后
        self.assertEqual(len([op for op in log if op.startswith("read:node:")]), 6)  # 每个节点只读一次

    def test_brackets_and_gaps_sit_where_their_nodes_are(self):
        res = self._layout()
        band = res["layout"]["bands"][0]
        self.assertFalse(band["hidden"])
        self.assertEqual(band["left"], "100px")
        self.assertEqual(band["width"], "300px")
        self.assertEqual(band["gaps"], [{"hidden": False, "left": "100px", "width": "100px"}])

    def test_a_bracket_with_a_missing_node_is_hidden(self):
        res = self._layout(bands=[{"id": "b1", "from": "0", "to": "9", "textWidth": 60}])
        self.assertTrue(res["layout"]["bands"][0]["hidden"])

    def test_resize_is_merged_into_one_frame(self):
        res = self._layout(resizes=3)
        self.assertEqual(res["resizeLog"], [])  # 还没到下一帧：什么都没做
        self.assertEqual(res["resizeFrames"], 1)  # 三次 resize 只排了一帧
        self.assertEqual(res["resized"]["bands"][0]["left"], "100px")

    def test_redrawing_the_line_clears_what_was_lit(self):
        res = self._layout(lit="j1")
        self.assertEqual(res["litBefore"]["root"], ["has_job"])
        self.assertEqual(res["litBefore"]["els"], [["tl_on"], []])
        self.assertEqual(res["layout"]["root"], [])  # 重画之后不再有淡化的
        self.assertEqual(res["layout"]["els"], [[], []])

    def test_word_sits_in_the_middle_of_the_part_on_screen(self):
        res = self._layout(viewLeft=0, viewWidth=400, scrollTo=300)
        # 括号 100–400，视口 0–400：露出 100–400，字宽 80 → 居中在 250（括号内 110）。
        self.assertEqual(res["layout"]["bands"][0]["word"], "110px")
        # 滚到 300–700：露出 300–400，字跟着走到 350（括号内 210）。
        self.assertEqual(res["scrolled"]["bands"][0]["word"], "210px")

    def test_word_too_wide_for_the_visible_part_hugs_its_left_end(self):
        res = self._layout(bands=[{"id": "b1", "from": "0", "to": "5", "textWidth": 200}], viewLeft=450, viewWidth=400)
        # 括号 100–600，露出 450–600 只有 150，放不下 200 宽的字 → 贴着露出部分的左端 450（括号内 350）。
        self.assertEqual(res["layout"]["bands"][0]["word"], "350px")

    def test_scrolling_moves_the_word_in_the_next_frame(self):
        res = self._layout(viewLeft=0, viewWidth=400, scrollTo=300)
        self.assertEqual(res["scrollBefore"], [])  # 滚动当帧不排版
        self.assertEqual(res["frames"], 1)
        self.assertIn("write:word:b1.left", res["scrollLog"])


class TimelineStopMergeTest(TimelineCase):
    """「停止」和「已停止」是同一件事：同一个任务里有人点了停止、任务随即以 stopped 结束，只画一个节点。"""

    T0 = 1765340000.0

    def _stopped(self, by="", stop_at=20 * 60, run_at=20 * 60 + 3, state="stopped"):
        """开始 → 停止 → 以 stopped 结束的 run（同 job_id，时刻几乎一样）。"""
        return [
            dict(_action({"at": self.T0}, kind="start", course="大学英语", job_id="j1"), id="j1-s"),
            dict(_action({"at": self.T0 + stop_at}, kind="stop", by=by, course="大学英语", job_id="j1"), id="j1-x"),
            _done_run(at=self.T0 + run_at, id="j1-r", job_id="j1", state=state, started=self.T0, ended=self.T0 + run_at),
        ]

    def test_stop_and_stopped_run_are_one_node(self):
        res = self._run(self._stopped())
        self.assertEqual(res["html"].count('class="tl_ms'), 2)  # 开始 + 合并后的结束
        self.assertNotIn("<em>停止</em>", res["html"])  # 单独的 停止 动作节点没有了
        self.assertIn("<em>已停止</em>", res["nodes"][1]["label"])

    def test_merged_word_says_who_stopped(self):
        for by, word in (("", "已停止"), ("管理员", "管理员停止"), ("root", "管理员停止"),
                         ("系统", "系统停止"), ("定时", "定时停止")):
            with self.subTest(by=by):
                res = self._run(self._stopped(by=by))
                self.assertIn(f"<em>{word}</em>", res["nodes"][1]["label"])

    def test_tip_says_when_and_who_stopped(self):
        tip = self._run(self._stopped(by="管理员"))["nodes"][1]["tip"]
        self.assertIn("停止于", tip)
        self.assertIn("管理员", tip)
        own = self._run(self._stopped())["nodes"][1]["tip"]
        self.assertIn("停止于", own)
        self.assertIn("本人", own)

    def test_bracket_still_ends_at_the_run(self):
        res = self._run(self._stopped())
        self.assertEqual(res["nodeJobs"], [["0", "j1"], ["1", "j1"]])
        band = res["bands"][0]
        self.assertEqual(band["from"], 0)
        self.assertEqual(band["to"], 1)  # 终点还是 run 那个节点
        self.assertEqual(band["text"], "20 分钟")

    def test_stop_without_a_run_stays_one_node(self):
        """被停的回放：没有 run，停止 照旧是它自己的节点，括号也画到它。"""
        events = [dict(_action({"at": self.T0}, kind="start", course="大学英语", job_id="j1"), id="j1-s"),
                  dict(_action({"at": self.T0 + 20 * 60}, kind="stop", course="大学英语", job_id="j1"), id="j1-x")]
        res = self._run(events)
        self.assertEqual(res["html"].count('class="tl_ms'), 2)
        self.assertIn("<em>停止</em>", res["nodes"][1]["label"])
        self.assertEqual(res["bands"][0]["to"], 1)

    def test_stop_of_a_job_that_ended_another_way_stays(self):
        """run 不是 stopped（跑完了）：停止 照旧是它自己的节点。"""
        res = self._run(self._stopped(state="done"))
        self.assertEqual(res["html"].count('class="tl_ms'), 3)
        self.assertIn("<em>停止</em>", res["nodes"][1]["label"])
        self.assertIn("<em>完成</em>", res["nodes"][2]["label"])

    def test_merged_node_is_a_result_not_an_action(self):
        res = self._run(self._stopped(by="管理员"))
        result = {o["name"]: o["hit"] for o in res["facets"]["result"]["options"]}
        self.assertNotIn("j1-x", result.get("操作", []))  # 被去掉的 停止 动作不再算操作
        self.assertIn("j1-r", result["正常"])  # 合并后的节点算 run（结果）
        self.assertIn("管理员停止", " ".join(res["texts"]))  # 搜索能搜到合并后的词


class TimelineWaitingWordTest(TimelineCase):
    """卡住的任务写卡住的原因，不写「等你操作」（那是写给成员自己的词，管理员看的线上「你」指错了人）。"""

    def _node(self, **extra):
        res = self._run([_done_run(state="waiting", **extra)])
        self.assertEqual(len(res["nodes"]), 1, res["html"])
        return res["nodes"][0]

    def test_word_is_the_reason_before_the_first_comma(self):
        for summary, word in (
            ("智慧树要求验证码，请到网页完成验证后重试", "智慧树要求验证码"),
            ("学习时长已达平台上限", "学习时长已达平台上限"),
            ("需要人脸验证；请到网页完成人脸后重试", "需要人脸验证"),
            ("平台要求验证", "平台要求验证"),
        ):
            with self.subTest(summary=summary):
                self.assertIn(f"<em>{word}</em>", self._node(summary=summary)["label"])

    def test_a_long_reason_is_cut_after_twelve_characters(self):
        node = self._node(summary="智慧树要求先完成人脸识别和定位扫码，再回来重试")
        self.assertIn("<em>智慧树要求先完成人脸识别…</em>", node["label"])

    def test_word_never_says_you(self):
        res = self._run([_done_run(state="waiting", summary="智慧树要求验证码，请到网页完成验证后重试")])
        self.assertNotIn("等你操作", res["html"])

    def test_empty_summary_says_the_member_has_to_act(self):
        self.assertIn("<em>等成员处理</em>", self._node(summary="")["label"])
        self.assertIn("<em>等成员处理</em>", self._node()["label"])  # 根本没有 summary
        self.assertIn("<em>等成员处理</em>", self._node(summary="，请重试")["label"])  # 第一段是空的

    def test_tip_carries_the_whole_sentence(self):
        summary = "智慧树要求验证码，请到网页完成验证后重试"
        self.assertIn(summary, self._node(summary=summary)["tip"])

    def test_waiting_node_keeps_its_colour(self):
        node = self._node(summary="智慧树要求验证码，请到网页完成验证后重试")
        self.assertIn("ok", node["cls"])
        self.assertNotIn("err", node["cls"])
        self.assertNotIn("warn", node["cls"])


class TimelineSourceTest(unittest.TestCase):
    def test_admin_js_still_parses(self):
        source = (APP / "admin.js").read_text(encoding="utf-8")
        self.assertNotIn("tl_dots", source)


if __name__ == "__main__":
    unittest.main()
