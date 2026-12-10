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
import { INITIAL, accountGroups } from "./sidebar.js";
import { actionWord, timelineFacets } from "./admin.js";
import { state } from "./api.js";

const out = { error: null };
try {
  out.initial = INITIAL;
  out.color = COLOR;
  out.scanApp = SCAN_APP;
  const platforms = [
    { id: "mooc", name: "MOOC", short: "MOOC", login: "browser", logged_in: true },
    { id: "zhs", name: "智慧树", short: "智慧树", login: "qr", logged_in: true },
    { id: "zyk", name: "资源库", short: "资源库", login: "browser", logged_in: true },
    { id: "cx", name: "学习通", short: "学习通", login: "qr", logged_in: false },
  ];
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
    { id: "mooc", name: "MOOC", short: "MOOC", login: "browser", logged_in: true },
    { id: "zhs", name: "智慧树", short: "智慧树", login: "qr", logged_in: false },
    { id: "zyk", name: "资源库", short: "资源库", login: "browser", logged_in: true },
    { id: "cx", name: "学习通", short: "学习通", login: "qr", logged_in: true },
  ];
  state.courses = { mooc: [1, 2, 3], zyk: [1], cx: [1, 2] };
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
        # 排在资源库后面。
        self.assertEqual([g["id"] for g in self.res["groups"]][-1], "cx")

    def test_timeline_words_name_cx(self):
        self.assertEqual(self.res["words"]["login"], "登录学习通")
        self.assertEqual(self.res["words"]["logout"], "退出学习通")
        self.assertEqual(self.res["words"]["zhsLogin"], "登录智慧树")

    def test_platform_filter_offers_cx_last(self):
        options = self.res["facets"]["platform"]["options"]
        self.assertEqual(options[-1], ["cx", "学习通"])
        self.assertEqual([value for value, _ in options], ["mooc", "zhs", "zyk", "cx"])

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
        self.assertEqual(opened.count('role="option"'), 4)
        self.assertEqual(opened.count('data-plat-pick="'), 4)
        # 只有当前平台那一行被选中；它靠底色高亮，不打 ✓、不写「当前」。
        self.assertEqual(opened.count('aria-selected="true"'), 1)
        selected = opened.split('aria-selected="true"')[1].split("</button>")[0]
        self.assertNotIn("<svg", selected)
        self.assertNotIn("plat_tick", opened)
        self.assertNotIn("当前", opened)
        # 右边一列数字：只有已登录的平台有课程数，没登录的那行不写任何字。
        self.assertIn('class="plat_n">3<', opened)
        self.assertIn('class="plat_n">2<', opened)
        self.assertIn('class="plat_n">1<', opened)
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
        self.assertEqual(source.count('["cx", "学习通"]'), 2)  # 时间线 and 适配上报 的「平台」筛选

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
               'export const esc = (x) => String(x ?? ""); export const inkOf = () => "#000"; '
               'export const store = {get:(k,v)=>v,set:()=>{}};',
    "api.js": 'export const ago=()=>""; export const api=async()=>({}); export const blocker=()=>""; '
              'export const key=(...x)=>x.join(":"); export const runOf=()=>[]; export const selectedOf=()=>new Set(); '
              'export const session={mode:"local"}; export const state={papers:{},history:[],jobs:[],earned:{},paperErrors:{}}; export const toast=()=>{};',
    "sidebar.js": 'export const hoursLeft=()=>""; export const qaClock=()=>""; export const qaLeft=()=>0; '
                  'export const qaSoon=()=>false; export const rescanLink=()=>"";',
    "motion.js": 'export const LABEL={study:"自动学习",review:"每日复习"}; export const page={style:{setProperty(){}},querySelectorAll:()=>[]}; '
                 'export const setPage=(html)=>{globalThis.rendered=html}; export const setQuiet=()=>{};',
    "units.js": 'export const gridHtml=()=>"学习单元"; export const loadUnits=()=>{}; export const unitsOf=()=>[];',
    "player.js": 'export const PAPER_TONE={}; export const answerRows=()=>[]; export const cellsHtml=()=>""; '
                 'export const isAnswer=()=>false; export const paperWord=()=>""; export const questionStates=()=>[];',
    "jobs.js": 'export const examCode=()=>{}; export const repaint=()=>{}; export const startJob=()=>{};',
}

COURSE_HARNESS = r'''
import { renderCourse } from "./course.js";
const course = {id:"101:202",name:"课程",features:{answer:false,review:false,qa:false}};
renderCourse({id:"cx",name:"学习通",short:"学习通",features:{study:false,answer:false}}, course, "study", true);
const readOnly = globalThis.rendered;
renderCourse({id:"mooc",name:"MOOC",short:"MOOC",features:{study:true,answer:true}},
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


if __name__ == "__main__":
    unittest.main()
