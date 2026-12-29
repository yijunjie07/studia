"""超星学习通（cx）接入 M0：前端各处都要认识这个新平台。

Runs the real web/static/app/{base,sidebar,admin}.js under node against a tiny fake DOM, so no browser and no
network; the stylesheet and the two source files that cannot be loaded alone are read as text.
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
    "api.js": (
        'export const ago = (t) => String(t);\n'
        "export const api = async () => ({});\n"
        "export const go = () => {};\n"
        "export const key = (...parts) => parts.join(\":\");\n"
        "export const platformOf = (pid) => state.platforms.find((p) => p.id === pid);\n"
        "export const session = {};\n"
        'export const state = { platforms: [], courses: {}, jobs: [], history: [], view: "", adminLists: {}, adminTab: "timeline", timelineRange: 7 };\n'
        "export const toast = () => {};\n"
    ),
    "motion.js": (
        'export const EASE_IO = "ease";\n'
        'export const LABEL = { study: "自动学习", review: "每日复习", answer: "AI 答题", qa: "问答区答题", ask: "问答区提问" };\n'
        'export const STATE_WORD = { done: "完成", error: "失败", waiting: "等你操作", stopped: "已停止", running: "进行中",'
        ' queued: "排队中", paused: "已暂停" };\n'
        "export const applySpeed = () => {};\n"
        "export const demoSpeed = () => {};\n"
        "export const filled = () => [];\n"
        "export const moves = () => null;\n"
        "export const patch = () => {};\n"
        'export const page = { querySelector: () => null, querySelectorAll: () => [] };\n'
        "export const scanned = () => [];\n"
        "export const setPage = () => {};\n"
        "export const setQuiet = () => {};\n"
    ),
    "board.js": "export const siteCount = () => 0;\n",
    "adapt.js": (
        'export const ADAPT_STATUS = { open: ["wait", "待处理"], fixing: ["blue", "处理中"], resolved: ["blue", "已修好"],'
        ' ignored: ["", "不支持"] };\n'
        "export const adaptVisible = () => false;\n"
        "export const unseenFixed = () => [];\n"
        "export const shortTime = (t) => String(t);\n"
    ),
    "units.js": "export const TOUCH = false;\n",
    "views.js": "export const VIEWS = { admin: async () => {} };\n",
    "account.js": "export const ISSUE_PILL = {};\nexport const SHARE_LABEL = {};\n",
    "issues.js": (
        "export const formatIssueMarkdown = () => \"\";\n"
        "export const issueEvidenceHtml = () => \"\";\n"
        'export const issueEvidenceLine = () => "";\n'
        "export const snapshotJson = () => \"\";\n"
    ),
    "jobs.js": "export const startJob = async () => false;\nexport const repaint = () => {};\n",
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
// The few browser globals base.js, sidebar.js and admin.js touch while they load.
const el = () => ({ className: "", dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
  setAttribute() {}, appendChild(c) { return c; }, querySelector: () => null, querySelectorAll: () => [] });
const listeners = [];
globalThis.__listeners = listeners;
globalThis.requestAnimationFrame = (fn) => fn;
globalThis.document = { createElement: el, body: { appendChild: (node) => node, classList: { contains: () => false } },
  addEventListener: (type, fn) => listeners.push([type, fn]),
  querySelector: () => null, querySelectorAll: () => [] };
globalThis.addEventListener = (type, fn) => listeners.push([type, fn]);
globalThis.innerWidth = 1280;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.location = { search: "", hash: "", pathname: "/" };
globalThis.history = { replaceState() {} };
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
"""

HARNESS = r"""
import "./dom.mjs";
import { COLOR, SCAN_APP } from "./base.js";
import { INITIAL, accountGroups, currentPlatform } from "./sidebar.js";
import { actionWord, timelineFacets } from "./admin.js";
import { state } from "./api.js";

const out = { error: null };
try {
  out.initial = INITIAL;
  out.color = COLOR;
  out.scanApp = SCAN_APP;
  const platforms = [
    { id: "mooc", name: "智慧职教", short: "智慧职教", login: "browser", logged_in: true },
    { id: "zhs", name: "智慧树", short: "智慧树", login: "qr", logged_in: true },
    { id: "cx", name: "学习通", short: "学习通", login: "qr", logged_in: false },
  ];
  state.platforms = platforms.map((p) => ({ ...p, logged_in: false, lapsed: p.id === "mooc" }));
  out.lapsedFirst = currentPlatform().id;
  state.platforms = platforms;
  out.groups = accountGroups(platforms).map((g) => ({ id: g.id, icon: g.icon, initial: g.initial, name: g.name, login: g.login,
    needs_login: g.needs_login, loginId: g.loginId }));
  const action = (kind, platform) => actionWord({ type: "action", kind, platform, by: "", job_title: "", job_kind: "study" });
  out.words = {
    login: action("platform_login", "cx"),
    logout: action("platform_logout", "cx"),
    zhsLogin: action("platform_login", "zhs"),
  };
  out.facets = Object.fromEntries(timelineFacets([]).map(([key, label, options]) => [key, {
    label, options: options.map(([value, name]) => [value, name]),
  }]));
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


# The platform switcher (one row, a list below it) drawn by sidebar.js for a known state.
SWITCHER_HARNESS = r"""
import "./dom.mjs";
import { platSwitcher } from "./sidebar.js";
import { state } from "./api.js";

const out = { error: null };
try {
  state.platforms = [
    { id: "mooc", name: "智慧职教", short: "智慧职教", login: "browser", logged_in: true },
    { id: "zhs", name: "智慧树", short: "智慧树", login: "qr", logged_in: false },
    { id: "cx", name: "学习通", short: "学习通", login: "qr", logged_in: true },
  ];
  state.courses = { mooc: [1, 2, 3], cx: [1, 2] };
  state.current = "cx";
  out.closed = platSwitcher("side");
  state.platOpen = true;
  out.open = platSwitcher("side");
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


def _luminance(hex_color):
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a, b):
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxRegistrationTest(unittest.TestCase):
    """Runs the real base.js, sidebar.js and admin.js under node."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        for name in ("base.js", "sidebar.js", "admin.js"):
            shutil.copyfile(APP / name, root / name)
        (root / "dom.mjs").write_text(DOM, encoding="utf-8")
        (root / "harness.mjs").write_text(HARNESS, encoding="utf-8")
        cls._root = root
        out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert out.returncode == 0, out.stderr
        cls.res = json.loads(out.stdout)
        assert cls.res["error"] is None, cls.res["error"]

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def test_platform_icon_letter_and_colour(self):
        self.assertEqual(self.res["initial"].get("cx"), "学")
        self.assertEqual(self.res["color"].get("cx"), "var(--cx)")

    def test_sidebar_lists_cx_as_its_own_qr_account(self):
        groups = {g["id"]: g for g in self.res["groups"]}
        self.assertIn("cx", groups)
        self.assertEqual(groups["cx"]["initial"], "学")
        self.assertEqual(groups["cx"]["name"], "学习通")
        self.assertEqual(groups["cx"]["login"], "qr")
        self.assertTrue(groups["cx"]["needs_login"])
        self.assertEqual(groups["cx"]["loginId"], "cx")
        # 排在最后。
        self.assertEqual([g["id"] for g in self.res["groups"]][-1], "cx")

    def test_nobody_signed_in_opens_on_the_login_that_expired(self):
        self.assertEqual(self.res["lapsedFirst"], "mooc")

    def test_timeline_words_name_cx(self):
        self.assertEqual(self.res["words"]["login"], "登录学习通")
        self.assertEqual(self.res["words"]["logout"], "退出学习通")
        self.assertEqual(self.res["words"]["zhsLogin"], "登录智慧树")

    def test_platform_filter_offers_cx_last(self):
        options = self.res["facets"]["platform"]["options"]
        self.assertEqual(options[-1], ["cx", "学习通"])
        self.assertEqual([value for value, _ in options], ["mooc", "zhs", "cx"])

    def test_scan_login_names_the_platform_app(self):
        self.assertEqual(self.res["scanApp"].get("cx"), {"scan": "学习通 App", "album": "学习通 App"})
        self.assertEqual(self.res["scanApp"].get("zhs"), {"scan": "智慧树 App", "album": "知到 App"})


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxSwitcherTest(unittest.TestCase):
    """The platform switch is one row that opens a list, not a row of four segments."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        for name in ("base.js", "sidebar.js"):
            shutil.copyfile(APP / name, root / name)
        (root / "dom.mjs").write_text(DOM, encoding="utf-8")
        (root / "switcher.mjs").write_text(SWITCHER_HARNESS, encoding="utf-8")
        out = subprocess.run(["node", str(root / "switcher.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert out.returncode == 0, out.stderr
        cls.res = json.loads(out.stdout)
        assert cls.res["error"] is None, cls.res["error"]

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def test_closed_row_is_one_platform(self):
        closed = self.res["closed"]
        self.assertIn('aria-haspopup="listbox"', closed)
        self.assertIn('aria-expanded="false"', closed)
        self.assertIn("data-plat-switch", closed)
        self.assertIn("学习通", closed)  # 当前平台
        # 收起的那一行不写登录状态：只有图标右下角的小圆点（已登录实心）。
        self.assertIn('class="plat_dot on"', closed)
        self.assertNotIn(">已登录<", closed)
        self.assertNotIn(">未登录<", closed)
        # 读屏仍然说清楚。
        self.assertIn('aria-label="学习通，已登录"', closed)
        self.assertNotIn('role="listbox"', closed)
        self.assertNotIn("plat_seg", closed)

    def test_open_list_has_one_row_per_platform(self):
        opened = self.res["open"]
        self.assertIn('role="listbox"', opened)
        self.assertEqual(opened.count('role="option"'), 3)
        self.assertEqual(opened.count('data-plat-pick="'), 3)
        # 只有当前平台那一行被选中；它靠底色高亮，不打 ✓、不写「当前」。
        self.assertEqual(opened.count('aria-selected="true"'), 1)
        selected = opened.split('aria-selected="true"')[1].split("</button>")[0]
        self.assertNotIn("<svg", selected)
        self.assertNotIn("plat_tick", opened)
        self.assertNotIn("当前", opened)
        # 右边一列数字：只有已登录的平台有课程数，没登录的那行不写任何字。
        self.assertIn('class="plat_n">3<', opened)
        self.assertIn('class="plat_n">2<', opened)
        self.assertNotIn(">资源库<", opened)  # 并进智慧职教了
        self.assertEqual(opened.count('class="plat_n"></span>'), 1)
        self.assertNotIn(">未登录<", opened)
        self.assertNotIn(">已登录<", opened)
        # 没登录的那行整体变淡。
        self.assertEqual(opened.count('class="menu_row plat_row off"'), 1)
        # 读屏说清楚每行是什么。
        self.assertIn('aria-label="智慧树，未登录"', opened)
        self.assertIn('aria-label="学习通，已登录，2 门课"', opened)

    def test_switcher_replaces_the_segments(self):
        css = (ROOT / "web" / "static" / "studia.css").read_text(encoding="utf-8")
        self.assertNotIn("plat_seg", css)
        self.assertIn(".plat_switch", css)
        self.assertIn(".plat_pop", css)
        source = (APP / "sidebar.js").read_text(encoding="utf-8")
        self.assertNotIn("plat_seg", source)
        self.assertNotIn('data-switch="', source)

    def test_clicks_and_keys_reach_the_switcher(self):
        source = (APP / "input.js").read_text(encoding="utf-8")
        self.assertIn("[data-plat-switch]", source)
        self.assertIn("[data-plat-pick]", source)
        self.assertIn("platKey", source)  # 上下键 / Esc
        self.assertNotIn("[data-switch]", source)


class CxSourceTest(unittest.TestCase):
    """The files that cannot be loaded on their own are read as text."""

    def test_admin_maps_cx_everywhere(self):
        source = (APP / "admin.js").read_text(encoding="utf-8")
        self.assertIn('cx: "学习通"', source)  # ACTION_PLATFORM and the reports' PLAT_NAME
        self.assertEqual(source.count('["cx", "学习通"]'), 1)  # 时间线 and 适配上报 share one「平台」筛选

    def test_login_page_has_no_hard_coded_app_name(self):
        source = (APP / "views.js").read_text(encoding="utf-8")
        self.assertNotIn("知到 App", source)
        self.assertNotIn("智慧树 App", source)
        self.assertIn("SCAN_APP", source)

    def test_platform_shortcut_reaches_the_fourth_platform(self):
        source = (APP / "input.js").read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r"mod && .+ && state\.platforms\[event\.key - 1\]", source),
                             "⌘ 数字切换平台的快捷键没找到")
        # 只认前三个平台的话，第四个平台（学习通）就没有快捷键。
        self.assertNotIn('["1", "2", "3"]', source)

    def test_css_defines_cx_for_both_themes(self):
        css = (ROOT / "web" / "static" / "studia.css").read_text(encoding="utf-8")
        light = re.search(r":root \{(.*?)\n\}", css, re.S)
        night = re.search(r':root\[data-theme="night"\] \{(.*?)\n\}', css, re.S)
        self.assertIsNotNone(light)
        self.assertIsNotNone(night)
        for name, block in (("light", light.group(1)), ("night", night.group(1))):
            found = re.search(r"--cx:\s*(#[0-9a-fA-F]{6})", block)
            self.assertIsNotNone(found, f"--cx 没有在 {name} 里定义")
            # 平台图标是白字：对比度要够。
            self.assertGreaterEqual(_contrast(found.group(1), "#ffffff"), 4.5, f"{name} --cx 白字对比度不够")
        self.assertIn(".plat.cx { background: var(--cx); }", css)
        self.assertIn(".dot.cx { background: var(--cx); }", css)

    def test_cx_colour_is_told_apart_from_the_other_platforms(self):
        css = (ROOT / "web" / "static" / "studia.css").read_text(encoding="utf-8")
        block = re.search(r":root \{(.*?)\n\}", css, re.S).group(1)
        cx = re.search(r"--cx:\s*(#[0-9a-fA-F]{6})", block).group(1)
        for other in ("--mooc", "--zhs", "--zyk"):
            value = re.search(other + r":\s*(#[0-9a-fA-F]{6})", block).group(1)
            # 同一色相的深浅才会这么近；不同色相的对比度都远低于 1.5。
            self.assertGreaterEqual(_contrast(cx, value), 1.25, f"--cx 和 {other} 太像")


COURSE_STUBS = {
    "base.js": 'export const $ = () => null; export const ICON = {play:"play",repeat:"repeat"}; '
               'export const esc = (x) => String(x ?? "").replace(/[&<>"\']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\'":"&#39;"}[c] || "&quot;")); '
               'export const inkOf = () => "#000"; '
               'export const store = {get:(k,v)=>v,set:()=>{}};',
    "api.js": 'export const ago=()=>""; export const api=async()=>({}); export const blocker=()=>""; '
              'export const key=(...x)=>x.join(":"); export const runOf=()=>[]; export const selectedOf=()=>new Set(); '
              'export const session={mode:"local"}; export const state={papers:{},history:[],jobs:[],earned:{},paperErrors:{},paperNotices:{}}; export const toast=()=>{};',
    "sidebar.js": 'export const hoursLeft=()=>""; export const qaClock=()=>""; export const qaLeft=()=>0; '
                  'export const qaSoon=()=>false; export const rescanLink=()=>"";',
    "motion.js": 'export const LABEL={study:"自动学习",review:"每日复习"}; export const page={style:{setProperty(){}},querySelectorAll:()=>[]}; '
                 'export const setPage=(html)=>{globalThis.rendered=html}; export const setQuiet=()=>{};',
    "units.js": 'export const forgetUnits=()=>{}, refreshingUnits=()=>false, hasUnfinishedVideos=()=>false, unitsSyncState=()=>({}); export const gridHtml=()=>"学习单元"; export const loadUnits=()=>{}; export const unitsOf=()=>[];',
    "player.js": 'export const PAPER_TONE={}; export const answerRows=()=>[]; export const cellsHtml=()=>""; '
                 'export const isAnswer=()=>false; export const paperWord=()=>""; export const questionStates=()=>[];',
    "jobs.js": 'export const examCode=()=>{}; export const repaint=()=>{}; export const startJob=()=>{};',
}

COURSE_HARNESS = r'''
import { renderCourse } from "./course.js";
const course = {id:"101:202",name:"课程",features:{answer:false,review:false,qa:false}};
renderCourse({id:"cx",name:"学习通",short:"学习通",features:{study:false,answer:false}}, course, "study", true);
const readOnly = globalThis.rendered;
renderCourse({id:"mooc",name:"智慧职教",short:"智慧职教",features:{study:true,answer:true}},
  {...course,features:{answer:true}}, "study", true);
process.stdout.write(JSON.stringify({readOnly, supported:globalThis.rendered}));
'''


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxCourseActionsTest(unittest.TestCase):
    def test_read_only_platform_hides_study_and_answer_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
            for name, source in COURSE_STUBS.items():
                (root / name).write_text(source, encoding="utf-8")
            shutil.copyfile(APP / "course.js", root / "course.js")
            (root / "harness.mjs").write_text(COURSE_HARNESS, encoding="utf-8")
            out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True,
                                 encoding="utf-8", timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            result = json.loads(out.stdout)
        self.assertNotIn("自动学习", result["readOnly"])
        self.assertNotIn("学完课件和视频", result["readOnly"])
        self.assertNotIn('>答题<', result["readOnly"])
        self.assertIn("学习单元", result["readOnly"])
        self.assertIn("自动学习", result["supported"])
        self.assertIn(">答题<", result["supported"])


# --- 平台切换菜单打开时的键盘归属（真实 input.js + sidebar.js） --------------------------------

KEY_DOM = r"""
// input.js and sidebar.js touch a handful of browser globals while they load and while a key is handled.
const calls = [];
globalThis.calls = calls;
const listeners = [];
globalThis.__listeners = listeners;
globalThis.requestAnimationFrame = (fn) => fn;
const mk = () => ({
  className: "", dataset: {}, style: { setProperty() {} }, innerHTML: "", value: "", hidden: false,
  offsetTop: 0, offsetHeight: 0, offsetWidth: 0,
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  addEventListener() {}, appendChild(c) { return c; }, focus() {}, setAttribute() {}, getAttribute: () => null,
  getAnimations: () => [], querySelector: () => mk(), querySelectorAll: () => [],
});
globalThis.document = { createElement: mk, documentElement: { dataset: {} },
  body: { appendChild: (node) => node, classList: { contains: () => false } },
  addEventListener: (type, fn) => listeners.push([type, fn]),
  querySelector: () => mk(), querySelectorAll: () => [] };
globalThis.addEventListener = (type, fn) => listeners.push([type, fn]);
globalThis.window = globalThis;
globalThis.innerWidth = 1280;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.location = { search: "", hash: "", pathname: "/" };
globalThis.history = { replaceState() {} };
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
"""

KEY_STUBS = {
    "api.js": (
        "export const api = async () => ({});\n"
        "export const courseOf = () => null;\n"
        "export const focusedJob = () => state.jobs[0];\n"
        "export const go = () => {};\n"
        'export const key = (...parts) => parts.join(":");\n'
        "export const platformOf = (pid) => state.platforms.find((p) => p.id === pid);\n"
        "export const session = {};\n"
        "export const state = { platforms: [], courses: {}, jobs: [], history: [], view: \"#/home\","
        " platOpen: false, meOpen: false, current: \"cx\" };\n"
        'export const toggleTheme = () => { globalThis.calls.push("theme"); };\n'
    ),
    "motion.js": (
        'export const EASE_IO = "ease";\n'
        "export const moves = () => null;\n"
        "export const patch = () => {};\n"
        "export const scanned = () => [];\n"
        "export const page = { querySelector: (selector) => ({ click: () => globalThis.calls.push(`click:${selector}`) }),"
        " querySelectorAll: () => [] };\n"
    ),
    "units.js": "export const loadUnits = () => {}, toggleUnitsSync = () => {}, stopUnitsSync = () => {};\n",
    "board.js": (
        "export const siteCount = () => 0;\n"
        "export const jobMenu = { hidden: true, dataset: {} };\n"
        "export const closeJobMenu = () => { jobMenu.hidden = true; };\n"
        "export const openJobMenu = () => { jobMenu.hidden = false; };\n"
        "export const jobAct = () => {};\n"
    ),
    "adapt.js": "export const adaptVisible = () => false;\nexport const unseenFixed = () => [];\n",
    "course.js": "export const STAMP = {};\nexport const loadEarned = () => {};\nexport const loadPapers = () => {};\n",
    "player.js": (
        "export const sheet = { classList: { contains: () => false } };\n"
        'export const closeSheet = () => { globalThis.calls.push("closeSheet"); };\n'
        'export const openSheet = () => { globalThis.calls.push("openSheet"); };\n'
        "export const renderFocus = () => {};\nexport const renderPlayer = () => {};\n"
    ),
    "jobs.js": (
        "export const repaint = () => {};\n"
        'export const stopJob = () => { globalThis.calls.push("stopJob"); };\n'
    ),
    "router.js": "export const signOut = () => {};\n",
}

KEY_HARNESS = r"""
import "./dom.mjs";
import { state } from "./api.js";
import "./input.js";

const out = { error: null };
try {
  state.platforms = [
    { id: "mooc", name: "智慧职教", short: "智慧职教", login: "browser", logged_in: true },
    { id: "zhs", name: "智慧树", short: "智慧树", login: "qr", logged_in: true },
    { id: "cx", name: "学习通", short: "学习通", login: "qr", logged_in: true },
  ];
  state.jobs = [{ id: "j1", platform: "cx", course: "1", state: "running" }];
  const keydown = globalThis.__listeners.find(([type]) => type === "keydown")[1];
  const press = (key, extra = {}) => keydown({ key, metaKey: false, ctrlKey: false, altKey: false, shiftKey: false,
    target: { closest: () => null }, preventDefault() { this.prevented = true; }, ...extra });
  const run = (open, events) => {
    state.platOpen = open;
    globalThis.calls.length = 0;
    events.forEach(([key, extra]) => press(key, extra));
    return { calls: [...globalThis.calls], open: state.platOpen };
  };
  out.closed = run(false, [["s"], ["f"], ["S", { shiftKey: true }]]);
  out.open = run(true, [["s"], ["f"], ["S", { shiftKey: true }], ["Enter"]]);
  out.openArrows = run(true, [["ArrowDown"], ["ArrowUp"]]);
  out.openEscape = run(true, [["Escape"]]);
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxMenuKeysTest(unittest.TestCase):
    """While the platform list is open the keyboard belongs to the list, not to the page."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in KEY_STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        for name in ("base.js", "sidebar.js", "input.js"):
            shutil.copyfile(APP / name, root / name)
        (root / "dom.mjs").write_text(KEY_DOM, encoding="utf-8")
        (root / "harness.mjs").write_text(KEY_HARNESS, encoding="utf-8")
        out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert out.returncode == 0, out.stderr
        cls.res = json.loads(out.stdout)
        assert cls.res["error"] is None, cls.res["error"]

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def test_single_keys_still_work_with_the_list_closed(self):
        calls = self.res["closed"]["calls"]
        self.assertTrue(any(c.startswith("click:") for c in calls), calls)  # s 启动学习
        self.assertIn("openSheet", calls)  # f 打开任务面板
        self.assertIn("stopJob", calls)  # ⇧S 停止任务

    def test_single_keys_do_not_leak_while_the_list_is_open(self):
        opened = self.res["open"]
        self.assertEqual(opened["calls"], [], "平台菜单打开时页面级快捷键被触发了")
        self.assertTrue(opened["open"], "无关按键不该关掉平台菜单")

    def test_arrows_stay_in_the_list(self):
        arrows = self.res["openArrows"]
        self.assertEqual(arrows["calls"], [])
        self.assertTrue(arrows["open"])

    def test_escape_closes_the_list_and_nothing_else(self):
        escaped = self.res["openEscape"]
        self.assertFalse(escaped["open"])
        self.assertNotIn("closeSheet", escaped["calls"])


# --- 学习通任务点类型的中文叫法（真实 units.js） ----------------------------------------------

UNITS_DOM = r"""
const listeners = [];
globalThis.__listeners = listeners;
const tip = { innerHTML: "", style: {}, classList: { add() {}, remove() {} } };
globalThis.document = { addEventListener: (type, fn) => listeners.push([type, fn]), querySelector: () => tip,
  querySelectorAll: () => [] };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.innerWidth = 1280;
"""

UNITS_STUBS = {
    "base.js": 'export const $ = (selector, root = document) => root.querySelector(selector);\n'
               'export const esc = (value) => String(value ?? "");\n',
    "api.js": 'export const session = {}, toast = () => {};\nexport const api = async () => ({});\nexport const key = (...parts) => parts.join(":");\n'
              "export const runOf = () => ({});\nexport const state = { units: {}, jobs: [] };\n",
    "jobs.js": "export const repaint = () => {};\n",
}

UNITS_HARNESS = r"""
import "./dom.mjs";
import { state } from "./api.js";
import "./units.js";

const out = { error: null };
try {
  const kinds = ["video", "audio", "document", "read", "book", "work", "live", "unknown", "skipped",
    "mp4", "MP4", "DOCX", "xlsx", "ppt", "wav", "jpg", "link", "URL", "swf", "FLASH", "m3u8",
    "资源", "知识点讲解", "网页", "studytask"];
  state.units["cx:1"] = { chapters: [{ name: "第一章",
    units: kinds.map((kind, i) => ({ id: `u${i}`, name: `任务${i}`, kind, state: "queued" })) }] };
  const tip = document.querySelector(".tip");
  const mouseover = globalThis.__listeners.find(([type]) => type === "mouseover")[1];
  out.kinds = kinds;
  out.tips = kinds.map((kind, i) => {
    const cell = { dataset: { u: `0:${i}` }, getBoundingClientRect: () => ({ left: 0, bottom: 0 }) };
    cell.closest = (selector) => (selector === ".cell[data-u]" ? cell : selector === "[data-k]" ? { dataset: { k: "cx:1" } } : null);
    mouseover({ target: cell });
    return tip.innerHTML;
  });
} catch (e) { out.error = String((e && e.stack) || e); }
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxUnitKindWordsTest(unittest.TestCase):
    """The tip over a cell names the task point's type in Chinese, never in the platform's own English."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in UNITS_STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        shutil.copyfile(APP / "units.js", root / "units.js")
        (root / "dom.mjs").write_text(UNITS_DOM, encoding="utf-8")
        (root / "harness.mjs").write_text(UNITS_HARNESS, encoding="utf-8")
        out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert out.returncode == 0, out.stderr
        cls.res = json.loads(out.stdout)
        assert cls.res["error"] is None, cls.res["error"]

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def test_cx_kinds_are_named_in_chinese(self):
        tips = dict(zip(self.res["kinds"], self.res["tips"]))
        for kind, word in (("video", "视频"), ("audio", "音频"), ("document", "文档"), ("read", "阅读"),
                           ("book", "图书"), ("work", "章节测验"), ("live", "直播")):
            self.assertIn(word, tips[kind], f"{kind} 没有显示「{word}」：{tips[kind]}")
            self.assertNotIn(kind, tips[kind], f"{kind} 的英文类型名漏到了提示里：{tips[kind]}")

    def test_unknown_kinds_read_as_other(self):
        tips = dict(zip(self.res["kinds"], self.res["tips"]))
        for kind in ("unknown", "skipped", "studytask"):
            self.assertIn("其他", tips[kind], tips[kind])
            self.assertNotIn(kind, tips[kind], f"{kind} 的英文类型名漏到了提示里：{tips[kind]}")

    def test_common_file_types_are_named_in_chinese(self):
        tips = dict(zip(self.res["kinds"], self.res["tips"]))
        for kind, word in (("mp4", "视频"), ("MP4", "视频"), ("m3u8", "视频"), ("wav", "音频"),
                           ("DOCX", "文档"), ("xlsx", "文档"), ("ppt", "文档"), ("jpg", "图片"),
                           ("link", "链接"), ("URL", "链接"), ("swf", "动画"), ("FLASH", "动画")):
            self.assertIn(word, tips[kind], f"{kind} 没有显示「{word}」：{tips[kind]}")
            self.assertNotIn(kind, tips[kind], f"{kind} 的英文类型名漏到了提示里：{tips[kind]}")

    def test_chinese_kinds_are_kept(self):
        tips = dict(zip(self.res["kinds"], self.res["tips"]))
        self.assertIn("资源", tips["资源"])
        self.assertIn("知识点讲解", tips["知识点讲解"])
        self.assertIn("链接", tips["网页"])  # 「网页」是链接类


READONLY_HARNESS = r"""
import { renderCourse } from "./course.js";
import { state } from "./api.js";

const platform = {id:"cx", name:"学习通", short:"学习通", features:{study:true, answer:true, review:false, qa:false}};
const course = {id:"101:202", name:"课程", kind:"cx", features:{study:true, answer:true, review:false, qa:false}};
const k = "cx:101:202";
const quiz = {id:"work-9", name:"第一章测验", category:"章节测验", status:"未作答", available:true, done:false};
const homework = {id:"homework-101", name:"实践作业", category:"独立作业", status:"待完成",
  deadline:"截止时间：2026-01-02 23:59", available:false, done:false, reason:"请在学习通处理"};
state.papers[k] = [homework];
renderCourse(platform, course, "answer", true);
const homeworkOnly = globalThis.rendered;
state.papers[k] = [quiz, homework];
renderCourse(platform, course, "answer", true);
const mixed = globalThis.rendered;

const classQuiz1 = {id:"class-quiz-123", name:"随堂测<一>", category:"随堂测验", status:"已保存",
  deadline:"2026-03-01 10:00", available:false, done:false, score:null};
const classQuiz2 = {id:"class-quiz-124", name:"<b>随堂测二</b>", category:"随堂测验", status:"进行中<script>",
  deadline:"截止 <12:00>", available:false, done:false, score:null};
state.papers[k] = [classQuiz1, classQuiz2];
renderCourse(platform, course, "answer", true);
const classQuizOnly = globalThis.rendered;
state.papers[k] = [homework, {...homework, id:"homework-draft", name:"草稿作业", status:"暂存", preview:true}, classQuiz1];
renderCourse(platform, course, "answer", true);
const bothReadonly = globalThis.rendered;
const quiz2 = {...quiz, id:"work-10", name:"第二章测验"};
state.papers[k] = [quiz, quiz2, classQuiz1];
renderCourse(platform, course, "answer", true);
const classQuizMixed = globalThis.rendered;

state.papers[k] = [];
state.paperNotices = {[k]: ["独立作业暂时没读到：接口超时"]};
renderCourse(platform, course, "answer", true);
const failed = globalThis.rendered;

state.papers[k] = [];
state.paperNotices = {};
const zhs = {id:"zhs", name:"智慧树", short:"智慧树", features:{study:true, answer:true, review:true, qa:true}};
state.papers["mooc:c1"] = [{...quiz, category:"随堂测验", id:"3-1"}];
renderCourse({...platform, id:"mooc", name:"智慧职教", short:"智慧职教"}, {...course, id:"c1", kind:"mooc"}, "answer", true);
const otherQuiz = globalThis.rendered;
const hike = {id:"hike-1", name:"翻转课堂", kind:"hike", type:"翻转课",
  features:{study:false, answer:false, review:false, qa:false}};
renderCourse(zhs, hike, "study", true);
const hikeStudy = globalThis.rendered;
renderCourse(zhs, hike, "answer", true);
const hikeAnswer = globalThis.rendered;
process.stdout.write(JSON.stringify({homeworkOnly, mixed, classQuizOnly, bothReadonly, classQuizMixed,
  otherQuiz, failed, hikeStudy, hikeAnswer}));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ReadonlyCourseUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        root = Path(cls._dir.name)
        (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in COURSE_STUBS.items():
            (root / name).write_text(source, encoding="utf-8")
        shutil.copyfile(APP / "course.js", root / "course.js")
        (root / "harness.mjs").write_text(READONLY_HARNESS, encoding="utf-8")
        out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert out.returncode == 0, out.stderr
        cls.res = json.loads(out.stdout)

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def test_homework_shows_status_deadline_hint_and_no_action_bar(self):
        html = self.res["homeworkOnly"]
        self.assertNotIn("学习通<span>/</span>学习通", html)
        self.assertIn("独立作业", html)
        self.assertIn("实践作业", html)
        self.assertIn("待完成", html)
        self.assertIn("2026-01-02 23:59", html)
        self.assertNotIn("截止 截止时间", html)
        self.assertNotIn("份可选", html)
        self.assertNotIn('data-paper="homework-101"', html)
        self.assertIn("学习通", html)
        self.assertIn("data-papers-fresh", html)
        self.assertNotIn("data-save", html)
        self.assertNotIn("data-submit", html)
        mixed = self.res["mixed"]
        self.assertIn("章节测验", mixed)
        self.assertIn("独立作业", mixed)
        self.assertIn("data-papers-fresh", mixed)
        self.assertIn("data-save", mixed)

    def test_class_quiz_is_readonly_group_with_one_refresh_and_no_dock(self):
        html = self.res["classQuizOnly"]
        self.assertIn("随堂测验", html)
        self.assertIn("class-quiz-123", html)
        self.assertIn("已保存", html)
        self.assertIn("2026-03-01 10:00", html)
        self.assertIn("进行中&lt;script&gt;", html)
        self.assertIn("随堂测&lt;一&gt;", html)
        self.assertIn("&lt;b&gt;随堂测二&lt;/b&gt;", html)
        self.assertNotIn("<b>随堂测二</b>", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn('data-paper="class-quiz-', html)
        self.assertNotIn("data-pick-all", html)
        self.assertNotIn("data-hw-preview", html)
        self.assertNotIn("份可选", html)
        self.assertNotIn("data-save", html)
        self.assertNotIn("data-submit", html)
        self.assertEqual(html.count("data-papers-fresh"), 1)
        self.assertEqual(html.count("刷新列表"), 1)

    def test_homework_and_class_quiz_keep_preview_and_have_no_dock(self):
        html = self.res["bothReadonly"]
        self.assertIn("独立作业", html)
        self.assertIn("随堂测验", html)
        self.assertEqual(html.count("请在学习通处理"), 1)
        self.assertIn("仅查看", html)
        self.assertIn('data-hw-preview="homework-draft"', html)
        self.assertEqual(html.count("data-hw-preview="), 1)
        self.assertNotIn("data-pick-all", html)
        self.assertNotIn("data-save", html)
        self.assertNotIn("data-submit", html)
        self.assertEqual(html.count("data-papers-fresh"), 1)

    def test_class_quiz_with_chapter_quizzes_keeps_selection(self):
        html = self.res["classQuizMixed"]
        self.assertIn('data-paper="work-9"', html)
        self.assertIn('data-paper="work-10"', html)
        self.assertNotIn('data-paper="class-quiz-123"', html)
        self.assertIn('data-pick-all="章节测验"', html)
        self.assertNotIn('data-pick-all="随堂测验"', html)
        self.assertIn("2 / 2 份可选", html)
        self.assertIn("data-save", html)
        self.assertIn("data-submit", html)
        self.assertEqual(html.count("data-papers-fresh"), 1)

    def test_other_platforms_do_not_inherit_the_cx_quiz_restriction(self):
        html = self.res["otherQuiz"]
        self.assertIn('data-paper="3-1"', html)
        self.assertNotIn("请在学习通处理", html)

    def test_partial_failure_is_visible_with_refresh_not_empty_list(self):
        html = self.res["failed"]
        self.assertIn("独立作业暂时没读到：接口超时", html)
        self.assertIn("data-papers-fresh", html)
        self.assertNotIn("这门课没有作业、测验或考试", html)

    def test_hike_course_hides_actions_and_redirects_answer_to_study(self):
        study = self.res["hikeStudy"]
        self.assertIn("请在智慧树学习", study)
        self.assertIn("学习单元", study)
        self.assertNotIn("自动学习", study)
        self.assertNotIn("每日复习", study)
        self.assertNotIn(">答题<", study)
        self.assertNotIn("可作答", study)
        self.assertNotIn("问答区", study)
        answer = self.res["hikeAnswer"]
        self.assertIn("请在智慧树学习", answer)
        self.assertIn("学习单元", answer)
        self.assertNotIn("答题还在接入中", answer)
        self.assertNotIn("正在读取试卷", answer)
        self.assertNotIn(">答题<", answer)


SIDEBAR_STUBS = {
    "base.js": 'export const $ = () => null; export const ICON = {}; export const esc = (x) => String(x ?? ""); '
               'export const inkOf = () => "#000"; export const ring = () => ""; export const store = {get:(k,v)=>v,set:()=>{}};',
    "api.js": 'export const go=()=>{}; export const platformOf=()=>null; export const session={}; '
              'export const state={platforms:[],courses:{},current:""};',
    "motion.js": 'export const EASE_IO="ease"; export const moves=()=>null; export const patch=()=>{}; export const scanned=()=>[];',
    "board.js": 'export const siteCount=()=>0;',
    "adapt.js": 'export const adaptVisible=()=>false; export const unseenFixed=()=>[];',
}

SIDEBAR_DOM = r"""
globalThis.matchMedia = () => ({matches:false, addEventListener(){}});
globalThis.document = {querySelector:()=>null, querySelectorAll:()=>[]};
"""

SIDEBAR_HARNESS = r"""
import "./dom.mjs";
import { learnt } from "./sidebar.js";
process.stdout.write(JSON.stringify({
  hikeBare: learnt({kind:"hike", bare:true, progress:0}),
  hikeZero: learnt({kind:"hike", progress:0}),
  sharedZero: learnt({kind:"shared", progress:0}),
}));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class SidebarHikeTest(unittest.TestCase):
    def test_hike_course_is_not_called_unlearnt_or_bare(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
            for name, source in SIDEBAR_STUBS.items():
                (root / name).write_text(source, encoding="utf-8")
            shutil.copyfile(APP / "sidebar.js", root / "sidebar.js")
            (root / "dom.mjs").write_text(SIDEBAR_DOM, encoding="utf-8")
            (root / "harness.mjs").write_text(SIDEBAR_HARNESS, encoding="utf-8")
            out = subprocess.run(["node", str(root / "harness.mjs")], capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            result = json.loads(out.stdout)
        self.assertNotIn("没有课件", result["hikeBare"])
        self.assertNotIn("还没学过", result["hikeZero"])
        self.assertIn("请在智慧树学习", result["hikeZero"])
        self.assertEqual(result["sharedZero"], "还没学过")


if __name__ == "__main__":
    unittest.main()
