// Talking to the server: the session, the page's shared state, api(), toasts, the connection notice and
// risky buttons that take two presses.
import { $, MOCK, TOKEN, esc, store } from "./base.js";
import { renderSidebar } from "./sidebar.js";
import { EASE_IO, STILL, filled, moves } from "./motion.js";
import { isPaused } from "./board.js";
import { LIVE_WORD } from "./player.js";
import { refreshState } from "./login.js";
import { loadMe, route, showAuth } from "./router.js";

/* ------------------------------------------------------------------ api */

// local: one person, token from the URL the server printed; hosted: cookie session + CSRF header.
// register: who may sign up ({open, invite, email}), from /api/mode; null before it answers or on a local server.
const session = { mode: "local", user: null, csrf: "", mail: false, emailPrompt: false, register: null, oauth: null };
let mockModule = null;
async function api(path, { method = "GET", body, signal } = {}) {
  if (MOCK) {
    mockModule = mockModule || (await import("../mock.js"));
    return mockModule.request(path, method, body);
  }
  const headers = body ? { "Content-Type": "application/json" } : {};
  if (session.mode === "hosted") { if (method !== "GET") headers["X-Studia-CSRF"] = session.csrf; }
  else headers["X-Studia-Token"] = TOKEN;
  let response;
  // fetch() rejects with the browser's own English ("Failed to fetch", Safari's "Load failed"): say it in Chinese.
  try { response = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined, credentials: "same-origin", signal }); }
  catch (error) {
    if (signal?.aborted || error?.name === "AbortError") throw error;
    conn.lost(); throw new Error(navigator.onLine === false ? "网络已断开，连上后再试" : "连不上 Studia，请检查网络后再试");
  }
  const data = await response.json().catch(() => ({}));
  if (response.status === 401 && !path.startsWith("/api/auth/") && path !== "/api/mode") {
    if (session.mode === "hosted") loadMe().then((ok) => { if (!ok) showAuth(); else refreshState(); });
    else if (path !== "/api/state") refreshState();
  }
  // A proxy's own error page (no JSON) while the server restarts or is down.
  if (!response.ok) throw Object.assign(new Error(data.error || ([502, 503, 504].includes(response.status)
    ? `Studia 暂时连不上，可能正在重启，稍后再试（${response.status}）` : `请求失败（${response.status}）`)), { status: response.status });
  return data;
}

const state = {
  platforms: [], courses: {}, papers: {}, paperErrors: {}, paperNotices: {}, units: {}, selected: {}, earned: {}, qaDraft: {}, qaPosts: {}, qaRoom: {}, qaPeers: null, qaOpen: new Set(),
  jobs: [], siteJobs: 0, openReports: 0, runs: {}, focus: null, jobLimit: 4, zhsParallel: false, issueReport: true, history: [], view: "", loginToken: { cancelled: true }, returnTo: "", lastDone: null,
  current: store.get("studia-platform", ""), meOpen: false, adminTab: "people", logFilter: "all", accountEdit: null, passwordSent: null, adminEdit: null, pausedOpen: new Set(),
  adminLists: {}, adminOpen: null, reportOpen: null, timelineRange: 7, myReports: null, myReportsSeen: 0, adaptOn: true, shownIssueJobs: new Set(), pendingIssues: [],
};
function freshRun() { return { detail: "", overall: null, sub: null, lines: [], unit: null }; }
const runOf = (id) => (state.runs[id] = state.runs[id] || freshRun());
// Mirrors the server's rules (web/server.py _check_conflicts) so buttons say why before you click.
const GROUP = { study: "learn", review: "learn", answer: "answer", qa: "qa", ask: "ask" };
const jobType = (j) => j.kind || { 自动学习: "study", 每日复习: "review", "AI 答题": "answer", 问答区答题: "qa", 问答区提问: "ask" }[j.title];
// Only learning jobs fill a course's unit grid.
const learns = (j) => GROUP[jobType(j)] === "learn";
// A job in the list that is not running: waiting for a slot, or paused by an administrator.
const WAIT_WORD = { queued: "排队中", paused: "已暂停" };
function blocker(pid, cid, type) {
  for (const o of state.jobs) {
    if (GROUP[jobType(o)] !== GROUP[type] || o.platform !== pid) continue;
    if (o.course === cid) return o.state === "running" ? `${LIVE_WORD[o.title] || "进行中"}…` : `${WAIT_WORD[o.state]}（${o.title}）`;
    if (pid === "zhs" && GROUP[type] === "learn" && !state.zhsParallel) return `等「${o.course_name}」的${o.title}结束`;
  }
  return "";
}
// The job the player and focus view follow: the one picked, else one on the open course, else the newest.
function focusedJob() {
  const [, pid, cid] = state.view.match(/^#\/course\/([^/]+)\/([^/]+)/) || [];
  return state.jobs.find((j) => j.id === state.focus)
    || state.jobs.find((j) => j.platform === pid && j.course === decodeURIComponent(cid || ""))
    || [...state.jobs].reverse().find((j) => j.state === "running") || state.jobs.find((j) => !isPaused(j)) || state.jobs[0] || null;
}
const platformOf = (pid) => state.platforms.find((p) => p.id === pid);
const key = (pid, cid) => `${pid}:${cid}`;
const selectedOf = (k) => (state.selected[k] = state.selected[k] || new Set());
const courseOf = (pid, cid) => (state.courses[pid] || []).find((c) => c.id === cid);
const go = (hash) => { if (location.hash !== hash) location.hash = hash; else route(); };

let toastTimer = 0;
function toast(text) {
  const el = $(".toast");
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}
// Says so when the live connection is down (the server restarting, a phone off the network), so progress that has
// stopped moving isn't mistaken for a stuck task. Blips under a few seconds stay silent; coming back is said once.
const conn = (() => {
  const el = document.createElement("div");
  Object.assign(el, { className: "conn", hidden: true });
  el.setAttribute("role", "status");
  document.body.appendChild(el);
  let lostAt = 0, wait = 0, fade = 0;
  const say = (text, back) => {
    clearTimeout(fade);
    el.getAnimations?.().forEach((a) => a.cancel());  // a fade-out still running would hide it again
    const fresh = el.hidden;
    el.innerHTML = `<span>${esc(text)}</span>${back ? "" : '<i aria-hidden="true"></i>'}`;
    el.classList.toggle("back", back);
    el.hidden = false;
    if (fresh) moves(el, filled(), { duration: 380 });
  };
  const hide = () => {
    const out = moves(el, filled().reverse(), { duration: 300, easing: EASE_IO });
    if (out) out.onfinish = () => { el.hidden = true; }; else el.hidden = true;
  };
  const down = () => (navigator.onLine === false ? "网络已断开 · 恢复后自动重连" : "连接中断 · 正在重连…");
  addEventListener("offline", () => { if (lostAt && !el.hidden) say(down(), false); });
  return {
    lost(now = false) {
      if (document.body.classList.contains("signed-out")) return;
      if (!lostAt) lostAt = Date.now();
      clearTimeout(wait);
      wait = setTimeout(() => { if (lostAt) say(down(), false); }, now ? 0 : 4000);
    },
    back() {
      if (!lostAt) return;
      lostAt = 0;
      clearTimeout(wait);
      if (el.hidden || el.classList.contains("back")) return;
      say("已重新连接", true);
      fade = setTimeout(hide, 1600);
    },
  };
})();
// Risky buttons (data-confirm="…") take two presses: the first turns them red with the
// confirm label for 3 seconds; only the second reaches the button's own handler.
const armTimers = new WeakMap();
function disarm(el) {
  clearTimeout(armTimers.get(el));
  el.classList.remove("armed");
  if (el.dataset.was != null) { el.innerHTML = el.dataset.was; delete el.dataset.was; }
}
function confirmClick(event) {
  const el = event.target.closest("[data-confirm]");
  if (!el || el.disabled) return;
  if (el.classList.contains("armed")) { disarm(el); return; }
  event.stopImmediatePropagation();
  event.preventDefault();
  document.querySelectorAll(".armed[data-confirm]").forEach(disarm);
  el.dataset.was = el.innerHTML;
  el.textContent = el.dataset.confirm;
  el.classList.add("armed");
  armTimers.set(el, setTimeout(() => disarm(el), 3000));
}

function ago(seconds) {
  const diff = Date.now() / 1000 - seconds;
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  const d = new Date(seconds * 1000), time = d.toTimeString().slice(0, 5);
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 86400000);
  return days === 0 ? `今天 ${time}` : days === 1 ? `昨天 ${time}` : `${d.getMonth() + 1}月${d.getDate()}日`;
}
const pad = (n) => String(n).padStart(2, "0");
function clock(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}
function duration(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} 秒`;
  if (sec < 3600) return `${Math.floor(sec / 60)} 分 ${pad(sec % 60)} 秒`;
  return `${Math.floor(sec / 3600)} 小时 ${pad(Math.floor((sec % 3600) / 60))} 分`;
}
const elapsed = (job) => (job.ended || Date.now() / 1000) - job.started;

function toggleTheme() {
  const night = document.documentElement.dataset.theme !== "night";
  const apply = () => {
    document.documentElement.dataset.theme = night ? "night" : "";
    renderSidebar();
  };
  // A view transition cross-fades the whole page at once, instead of each colour flipping on its own beat.
  if (document.startViewTransition && !STILL.matches) document.startViewTransition(apply); else apply();
  store.set("studia-theme", night ? "night" : "day");
  toast(night ? "夜读模式" : "日间模式");
}

export {
  WAIT_WORD, ago, api, blocker, clock, confirmClick, conn, courseOf, duration, elapsed, focusedJob, freshRun, go,
  jobType, key, learns, platformOf, runOf, selectedOf, session, state, toast, toggleTheme,
};
