// Signing in to the platforms, and reading their courses.
import { $, BUILD, esc, sleep } from "./base.js";
import { api, freshRun, go, key, learns, platformOf, session, state, toast } from "./api.js";
import { PHONE, QA_SOON, homeOf, renderSidebar, switchPlatform } from "./sidebar.js";
import { page } from "./motion.js";
import { TOUCH, loadUnits, markLive } from "./units.js";
import { queueIssueModal } from "./issues.js";
import { adaptVisible, loadMyReports, noticeFixed } from "./adapt.js";
import { earnedErrors, earnedRetry, loadPapers, stalePapers } from "./course.js";
import { finishUnits, repaint } from "./jobs.js";

/* ---------------------------------------------------------------- login */

async function qrLogin(pid) {
  state.loginToken.cancelled = true;
  // qr: this tab's own scan is under way, so the account event it sends leaves the finish to afterLogin.
  const token = (state.loginToken = { cancelled: false, qr: pid });
  const box = $(".qr", page), status = $("[data-status]", page);
  const say = (title, text, stopped = false) => { status.classList.toggle("stopped", stopped); status.innerHTML = `<b>${esc(title)}</b><p>${esc(text)}</p>`; };
  const setImage = (src) => { box.innerHTML = `<img alt="登录二维码" src="${src}">`; };
  let started, wait = 1500;
  try { started = await api(`/api/platforms/${pid}/login`, { method: "POST" }); setImage(started.qr); }
  catch (error) { token.cancelled = true; say("获取二维码失败", error.message, true); return; }
  while (!token.cancelled) {
    await sleep(wait);
    if (token.cancelled || !box.isConnected) return;
    let result;
    // This page's own code: another tab or device showing a code must not swap it out.
    try { result = await api(`/api/platforms/${pid}/login?id=${encodeURIComponent(started.id || "")}`); } catch (error) { say("网络异常", error.message, true); continue; }
    if (result.qr) setImage(result.qr);
    // Scanned: the tap on the phone is seconds away, so look more often and go in as soon as it lands.
    wait = result.status === "scanned" ? 500 : 1500;
    if (result.status === "scanned") say("已扫码", "请在手机上确认登录。");
    else if (result.status === "refreshed") say("二维码已刷新", "请扫新的二维码。");
    else if (result.status === "failed") { token.cancelled = true; say("登录未完成", result.message || "请点击刷新二维码重试。", true); return; }
    else if (result.status === "done") { token.cancelled = true; await afterLogin(pid); return; }
  }
}

async function browserLogin(pid, resume = false) {
  state.loginToken.cancelled = true;
  const token = (state.loginToken = { cancelled: false });
  const status = $("[data-status]", page), button = $("[data-start-login]", page);
  const say = (title, text) => { status.innerHTML = `<b>${esc(title)}</b><p>${esc(text)}</p>`; };
  if (!resume) {
    button.disabled = true;
    // Opened synchronously inside the click so popup blockers allow it. Phones (WeChat has no tabs at all) go in
    // this page instead; the callback page sends them back to #/login/<pid>, which resumes below.
    const tab = session.mode === "hosted" && !TOUCH ? window.open("", "_blank") : null;
    try {
      // No tab of its own (a phone, or a blocked popup): this page goes to the SSO and the callback must bring it back.
      const started = await api(`/api/platforms/${pid}/login`, { method: "POST", body: { here: !tab } });
      if (started.open && tab) tab.location = started.open; else if (started.open) { location.href = started.open; return; } else tab?.close();
      say("等待职教云登录", started.message);
    } catch (error) { tab?.close(); say("无法开始登录", error.message); button.disabled = false; return; }
  }
  while (!token.cancelled) {
    if (!resume) await sleep(1500);
    if (token.cancelled || !status.isConnected) return;
    let result;
    try { result = await api(`/api/platforms/${pid}/login`); }
    catch (error) { if (resume) return; say("网络异常", error.message); continue; }  // resuming: no login was started
    if (resume && result.status === "waiting") { say("等待职教云登录", "登录完成后自动回到这里"); button.textContent = "重新打开登录页"; }
    resume = false;
    if (result.status === "failed") { say("登录未完成", result.message); button.disabled = false; button.textContent = "重新打开登录页"; return; }
    if (result.status === "done") { token.cancelled = true; await afterLogin(pid); return; }
  }
}

// Papers, units and picks read under the old login (or while it had expired) are dropped.
function forgetPlatform(pid) {
  for (const cache of [state.papers, state.paperErrors, state.units, state.selected]) {
    for (const k of Object.keys(cache)) if (k.startsWith(`${pid}:`)) delete cache[k];
  }
  for (const k of earnedErrors) if (k.startsWith(`${pid}:`)) earnedErrors.delete(k);
  for (const k of earnedRetry) if (k.startsWith(`${pid}:`)) earnedRetry.delete(k);
}

async function afterLogin(pid) {
  const back = state.returnTo;  // read first: a repaint may route away while this waits
  state.returnTo = "";
  toast("登录成功");
  const current = platformOf(pid);
  const linked = current?.login === "browser"
    ? state.platforms.filter((x) => x.login === "browser").map((x) => x.id)
    : [pid];
  linked.forEach(forgetPlatform);
  await refreshState();
  // Go in now: the platform takes a second or more for the course list, and the page fills in when it lands.
  const courses = state.courses[pid] ? null : loadCourses(pid);
  for (const id of linked) {
    if (id !== pid && platformOf(id)?.logged_in && !state.courses[id]) loadCourses(id);
  }
  if (back) { go(back); return; }
  switchPlatform(pid);
  // The desktop opens the first course once the list is in (as boot does), unless the user went elsewhere.
  if (courses && !PHONE.matches) {
    await courses;
    if (state.current === pid && location.hash === "#/home") go(homeOf(platformOf(pid)));
  }
}

// One read per platform at a time: a login seen by this tab and by the server's account event asks twice.
const coursesLoading = {};
function loadCourses(pid) {
  return (coursesLoading[pid] ||= readCourses(pid).finally(() => delete coursesLoading[pid]));
}
// The course lists as last read in this tab (per account), so a reload — a phone bringing the tab back — shows them at
// once instead of 正在读取课程…; the fresh read replaces them a moment later.
const courseShelf = () => `studia-courses:${session.user?.id || "local"}`;
function unshelveCourses() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(courseShelf()) || "{}");
    for (const p of state.platforms) if (p.logged_in && Array.isArray(saved[p.id]) && !state.courses[p.id]) state.courses[p.id] = saved[p.id];
  } catch { /* storage blocked: read as before */ }
}
async function readCourses(pid) {
  try {
    state.courses[pid] = (await api(`/api/platforms/${pid}/courses`)).courses;
    try { sessionStorage.setItem(courseShelf(), JSON.stringify(state.courses)); } catch { /* full or blocked */ }
  }
  catch (error) { toast(error.message); state.courses[pid] = state.courses[pid] || []; }
  repaint();
  const p = platformOf(pid);
  // Warm every course's papers and units so a later click finds them ready.
  for (const c of state.courses[pid] || []) {
    if (p?.features.answer) inBackground(() => (state.papers[key(pid, c.id)] ? null : loadPapers(p, c)));
    inBackground(() => loadUnits(pid, c.id));
  }
}

// The platform answers these reads in seconds to tens of seconds. Run at most two at a time,
// so a click never waits behind them for one of the browser's few connections to this server.
const background = { running: 0, waiting: [] };
function inBackground(task) {
  background.waiting.push(task);
  pumpBackground();
}
function pumpBackground() {
  while (background.running < 2 && background.waiting.length) {
    const task = background.waiting.shift();
    background.running += 1;
    Promise.resolve().then(task).catch(() => {}).finally(() => { background.running -= 1; pumpBackground(); });
  }
}

// catchUp: events may have been missed, so also reread the grids the live jobs are filling.
async function refreshState(catchUp = false) {
  try {
    const data = await api("/api/state");
    // The server was updated while this page stayed open, or the browser restored the page from its cache:
    // load the new one. Once per build, so a proxy still serving the old page can't loop; never mid-typing.
    if (BUILD && data.build && data.build !== BUILD && !document.activeElement?.matches("input, textarea, select")
        && sessionStorage.getItem("studia-build") !== data.build) {
      sessionStorage.setItem("studia-build", data.build);
      location.reload();
      return;
    }
    // Before the first read nothing was signed in, and boot loads the courses itself.
    const before = state.platforms.length ? new Set(state.platforms.filter((p) => p.logged_in).map((p) => p.id)) : null;
    state.platforms = data.platforms;
    state.history = data.history || [];
    state.lastRun = data.last || {};
    state.jobLimit = data.job_limit || state.jobLimit;
    state.zhsParallel = Boolean(data.zhs_parallel);
    if (typeof data.issue_report === "boolean") state.issueReport = data.issue_report;
    const live = data.jobs || [];
    for (const job of live) {
      // The server's tally is the truth for a page opened mid-run or one that missed events while away.
      state.runs[job.id] = Object.assign(freshRun(), job.progress || {}, { lines: job.lines || [] });
      if (learns(job) && (catchUp || !state.jobs.some((j) => j.id === job.id))) loadUnits(job.platform, job.course, catchUp);
    }
    // Jobs that ended while we were away: drop them and refresh what they changed.
    for (const gone of state.jobs.filter((j) => !live.some((x) => x.id === j.id))) {
      delete state.runs[gone.id];
      const ended = state.history.find((h) => h.id === gone.id);
      if (ended) {
        finishUnits(ended);
        if (state.issueReport && ended.issue_check?.items?.length
            && (session.mode !== "hosted" || ended.issue_check.filed)) {
          queueIssueModal(ended.issue_check);
        }
      }
      stalePapers(gone.platform, gone.course);
    }
    state.jobs = live;
    state.siteJobs = typeof data.site_jobs === "number" ? data.site_jobs : 0;
    state.openReports = typeof data.open_reports === "number" ? data.open_reports : 0;
    if (adaptVisible() && state.myReports === null && !state.myReportsLoading) {
      state.myReportsLoading = true;
      loadMyReports().then(() => { state.myReportsLoading = false; renderSidebar(); setTimeout(noticeFixed, 1500); });
    }
    for (const job of live) markLive(key(job.platform, job.course));
    for (const p of state.platforms) if (!p.logged_in) { delete state.courses[p.id]; forgetPlatform(p.id); }
    // Signed in from another tab or device: this tab has no course list for it yet. Not awaited: readCourses
    // repaints when it lands, and a scan's page goes in without waiting on it.
    if (before) for (const p of state.platforms) if (p.logged_in && !before.has(p.id)) loadCourses(p.id);
    watchTicket();
  } catch (error) { toast(error.message); }
  renderSidebar();
}
// Repaint as the Q&A ticket enters its last stretch, and read the state again once it runs out.
let ticketTimer = 0;
function watchTicket() {
  clearTimeout(ticketTimer);
  const ends = Math.min(...state.platforms.map((p) => p.rescan_at || Infinity)), now = Date.now() / 1000;
  if (ends === Infinity) return;
  const soon = ends - QA_SOON > now;
  // Past the end by this clock but not yet by the server's: ask again in a while, not in a loop.
  ticketTimer = setTimeout(() => (soon ? (repaint(), watchTicket()) : refreshState().then(repaint)),
    (soon ? ends - QA_SOON - now : Math.max(ends - now, 30)) * 1000 + 1000);
}

export { browserLogin, loadCourses, qrLogin, refreshState, unshelveCourses };
