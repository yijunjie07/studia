"""Stale 学习通 paper reads must not write into a new platform session (real course.js / units.js / login.js)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "web/static/app"

STUBS = {
    "base.js": (
        'export const $ = () => ({ classList: { remove() {} } }); export const BUILD = "";\n'
        'export const esc = (x) => String(x ?? ""); export const sleep = async () => {};\n'
        'export const ICON = { play: "", repeat: "" }; export const inkOf = () => "#000";\n'
        'export const store = { get: (k, v) => v, set: () => {} };\n'
    ),
    "api.js": (
        'export const session = globalThis.__session;\n'
        'export const state = globalThis.__state;\n'
        'export const key = (pid, cid) => `${pid}:${cid}`;\n'
        'export const selectedOf = (k) => (state.selected[k] = state.selected[k] || new Set());\n'
        'export const toast = (msg) => { globalThis.__toasts.push(msg); };\n'
        'export const api = (url, opts) => globalThis.__api(url, opts);\n'
        'export const ago = () => ""; export const blocker = () => ""; export const runOf = () => [];\n'
        'export const freshRun = () => ({}); export const go = () => {}; export const learns = () => false;\n'
        'export const platformOf = () => null;\n'
    ),
    "motion.js": (
        'export const LABEL = { study: "自动学习", review: "每日复习" };\n'
        'export const page = { style: { setProperty() {} }, querySelectorAll: () => [], querySelector: () => null };\n'
        'export const setPage = () => {}; export const setQuiet = () => {};\n'
    ),
    "player.js": (
        'export const PAPER_TONE = {}; export const answerRows = () => []; export const cellsHtml = () => "";\n'
        'export const isAnswer = () => false; export const paperWord = () => ""; export const questionStates = () => [];\n'
    ),
    "jobs.js": (
        'export const examCode = () => {}; export const repaint = () => { globalThis.__repaints += 1; };\n'
        'export const startJob = () => {}; export const finishUnits = () => {};\n'
    ),
    "issues.js": 'export const queueIssueModal = () => {};\n',
    "adapt.js": (
        'export const adaptVisible = () => false; export const loadMyReports = async () => {};\n'
        'export const noticeFixed = () => {};\n'
    ),
}

SETUP = r"""
globalThis.matchMedia = () => ({ matches: false });
globalThis.document = { addEventListener() {} };
globalThis.__session = { mode: "hosted", user: { id: "u1" } };
globalThis.__state = {
  papers: {}, paperErrors: {}, paperNotices: {}, units: {}, selected: {}, earned: {},
  history: [], jobs: [], courses: {}, platforms: [],
};
globalThis.__toasts = [];
globalThis.__repaints = 0;
globalThis.__calls = [];
globalThis.__api = (url) => new Promise((resolve, reject) => {
  globalThis.__calls.push({ url, resolve, reject });
});
"""

HARNESS = r"""
import "./setup.mjs";
import * as courseMod from "./course.js";
import * as unitsMod from "./units.js";
import * as loginMod from "./login.js";
import { state, session } from "./api.js";

const { loadPapers } = courseMod;
const calls = globalThis.__calls;
const forgetPlatform = (pid) => loginMod.forgetPlatform?.(pid);
const paper = (id, extra = {}) => Object.assign({
  id, name: id, category: "作业", available: true, done: false, status: "未作答",
}, extra);
const flush = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
const ids = () => Object.keys(state.papers).map((k) => state.papers[k].map((x) => x.id));
const out = { error: null };
const scenario = process.argv[2];
const p = { id: "cx", name: "学习通", features: { answer: true } };
const c = { id: "c1", name: "课", features: { answer: true } };
const k = "cx:c1";

try {
  if (scenario === "late_old_after_new") {
    const a = loadPapers(p, c);  // u1 initial read
    session.user = { id: "u2" };
    forgetPlatform("cx");
    const b = loadPapers(p, c);  // u2 initial read
    calls[1].resolve({ tasks: [paper("new-p")], notices: ["new-notice"] });
    await b;
    calls[0].resolve({ tasks: [paper("old-p")], notices: ["old-notice"] });  // old session lands late
    await a;
    out.papers = state.papers[k]?.map((x) => x.id);
    out.selected = [...(state.selected[k] || [])].sort();
    out.notices = state.paperNotices[k];
    out.errors = state.paperErrors[k];
    // A follow-up read is not blocked by a leftover loading flag from the retired request.
    const next = loadPapers(p, c, true);
    out.nextStarted = calls.length === 3;
    calls[2].resolve({ tasks: [paper("next-p")] });
    await next;
    out.finalPapers = state.papers[k]?.map((x) => x.id);
  } else if (scenario === "old_error_while_new_loading") {
    const a = loadPapers(p, c, true, true);  // u1 fresh read; failure would toast
    session.user = { id: "u2" };  // account switches without an explicit forgetPlatform call first
    const b = loadPapers(p, c);  // u2 read starts; must notice owner change itself
    loadPapers(p, c, true, true);  // queue a fresh re-read after u2's current read
    out.callsBeforeOldFails = calls.length;
    calls[0].reject(new Error("old session timeout"));
    await a;
    out.errorWhileBLoading = state.paperErrors[k];
    out.toasts = [...globalThis.__toasts];
    out.callsAfterOldFails = calls.length;  // must not consume B's papersAgain queue
    calls[1].resolve({ tasks: [paper("new-p")] });
    await b;
    await flush();
    out.callsAfterB = calls.length;  // B's own papersAgain follow-up should now start
    out.followUpUrl = calls[2]?.url;
    if (calls[2]) { calls[2].resolve({ tasks: [paper("newer-p")] }); await flush(); }
    out.papers = state.papers[k]?.map((x) => x.id);
  } else if (scenario === "relogin_same_user") {
    state.paperErrors[k] = "旧错误";
    const a = loadPapers(p, c, true, true);
    forgetPlatform("cx");  // log out of cx and log into another cx account; hosted user unchanged
    const b = loadPapers(p, c);
    out.begun = calls.length === 2;
    calls[0].resolve({ tasks: [paper("old-account-p")] });
    await a;
    out.afterOld = state.papers[k]?.map((x) => x.id) || null;
    calls[1].resolve({ tasks: [paper("account2-p")] });
    await b;
    out.finalPapers = state.papers[k]?.map((x) => x.id);
    out.selected = [...(state.selected[k] || [])];
  } else if (scenario === "manual_refresh_units") {
    state.units[k] = { chapters: [{ name: "旧章", units: [] }] };
    const ok = loadPapers(p, c, true, true);
    calls[0].resolve({ tasks: [paper("p1")] });
    await ok;
    out.unitsAfterFreshSuccess = state.units[k] || null;

    state.units[k] = { chapters: [{ name: "旧章2", units: [] }] };
    const fail = loadPapers(p, c, true, true);
    calls[1].reject(new Error("刷新失败"));
    await fail;
    out.unitsAfterFreshFail = state.units[k]?.chapters?.[0]?.name || null;
    out.toasts = globalThis.__toasts;
    out.papers = state.papers[k]?.map((x) => x.id);
  } else if (scenario === "units_refresh_chain") {
    // input.js [data-units-fresh]: loadUnits(pid, cid, true).then(() => loadPapers(p, c, true))
    state.units[k] = { chapters: [{ name: "缓存章", units: [] }] };
    let chain;
    const uPromise = unitsMod.loadUnits("cx", "c1", true).then((updated) => {
      if (updated) chain = loadPapers(p, c, true);
    });
    out.unitCalls = calls.length;
    calls[0].resolve({ chapters: [{ name: "新章", units: [] }] });
    await uPromise;
    await flush();
    out.afterChainStart = { papersCalls: calls.filter((x) => x.url.includes("/tasks")).length };
    const paperCall = calls.find((x) => x.url.includes("/tasks"));
    paperCall.resolve({ tasks: [paper("quiz-1")] });
    await chain;
    out.unitCallsTotal = calls.filter((x) => x.url.includes("/units")).length;
    out.unitChapter = state.units[k]?.chapters?.[0]?.name || null;
    out.papers = state.papers[k]?.map((x) => x.id);
  }
} catch (e) {
  out.error = String((e && e.stack) || e);
}
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CxPapersOwnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        cls.root = Path(cls._dir.name)
        (cls.root / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
        for name, source in STUBS.items():
            (cls.root / name).write_text(source, encoding="utf-8")
        for name in ("course.js", "units.js", "login.js", "sidebar.js"):
            if name == "sidebar.js":
                (cls.root / name).write_text(
                    'export const PHONE = { matches: false }; export const QA_SOON = 60;\n'
                    'export const hoursLeft = () => ""; export const qaClock = () => ""; export const qaLeft = () => 0;\n'
                    'export const qaSoon = () => false; export const rescanLink = () => "";\n'
                    'export const homeOf = () => "#/"; export const renderSidebar = () => {}; export const switchPlatform = () => {};\n',
                    encoding="utf-8")
            else:
                shutil.copyfile(APP / name, cls.root / name)
        (cls.root / "setup.mjs").write_text(SETUP, encoding="utf-8")
        (cls.root / "harness.mjs").write_text(HARNESS, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def _run(self, scenario):
        out = subprocess.run(["node", str(self.root / "harness.mjs"), scenario],
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout)
        self.assertIsNone(res["error"])
        return res

    def test_old_read_resolving_after_new_does_not_overwrite_or_autoselect(self):
        res = self._run("late_old_after_new")
        self.assertEqual(res["papers"], ["new-p"])
        self.assertEqual(res["selected"], ["new-p"])
        self.assertEqual(res["notices"], ["new-notice"])
        self.assertIsNone(res.get("errors"))
        self.assertTrue(res["nextStarted"])
        self.assertEqual(res["finalPapers"], ["next-p"])

    def test_old_error_does_not_touch_errors_toast_or_new_finally(self):
        res = self._run("old_error_while_new_loading")
        self.assertEqual(res["callsBeforeOldFails"], 2)
        self.assertIsNone(res.get("errorWhileBLoading"))
        self.assertEqual(res["toasts"], [])
        self.assertEqual(res["callsAfterOldFails"], 2)  # did not consume B's queued papersAgain
        self.assertEqual(res["callsAfterB"], 3)         # B's own finally ran its queued fresh read
        self.assertIn("fresh=1", res["followUpUrl"])
        self.assertEqual(res["papers"], ["newer-p"])

    def test_relogin_same_hosted_user_retires_inflight_read(self):
        res = self._run("relogin_same_user")
        self.assertTrue(res["begun"])
        self.assertIsNone(res["afterOld"])
        self.assertEqual(res["finalPapers"], ["account2-p"])
        self.assertEqual(res["selected"], ["account2-p"])

    def test_fresh_paper_refresh_invalidates_cx_units_only_on_success(self):
        res = self._run("manual_refresh_units")
        self.assertIsNone(res["unitsAfterFreshSuccess"])
        self.assertEqual(res["unitsAfterFreshFail"], "旧章2")
        self.assertEqual(res["toasts"], ["刷新失败"])
        self.assertEqual(res["papers"], ["p1"])

    def test_units_refresh_button_chain_does_not_reread_or_drop_units(self):
        res = self._run("units_refresh_chain")
        self.assertEqual(res["unitCalls"], 1)
        self.assertEqual(res["afterChainStart"]["papersCalls"], 1)
        self.assertEqual(res["unitCallsTotal"], 1)
        self.assertEqual(res["unitChapter"], "新章")
        self.assertEqual(res["papers"], ["quiz-1"])


if __name__ == "__main__":
    unittest.main()
