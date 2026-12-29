// Starting jobs and following them: the live event stream and repaints.
import { $, MOCK, TOKEN, esc } from "./base.js";
import { WAIT_WORD, api, conn, courseOf, go, key, learns, platformOf, runOf, session, state, toast } from "./api.js";
import { homeOf, renderSidebar, rescannable } from "./sidebar.js";
import { STATE_WORD, setQuiet } from "./motion.js";
import { TOUCH, findUnit, loadUnits, unitsOf } from "./units.js";
import { drag, loadSiteJobs } from "./board.js";
import { VIEWS } from "./views.js";
import { closeModal } from "./account.js";
import { queueIssueModal } from "./issues.js";
import { courseTab, renderCourse, rereadPapers, stalePapers } from "./course.js";
import { isAnswer, renderPlayer } from "./player.js";
import { loadCourses, refreshState } from "./login.js";
import { parseHash } from "./router.js";
import { adminCache, reportCount } from "./admin.js";

/* ---------------------------------------------------------------- jobs */

async function startJob(body, url = "/api/jobs") {
  try {
    const started = await api(url, { method: "POST", body });
    if (started.id) state.focus = started.id;
    // Show it now; the stream's copy may come later (or already came, or the job already ended).
    const job = started.job;
    if (job && !state.jobs.some((j) => j.id === job.id) && !state.history.some((j) => j.id === job.id)) handleEvent({ ...job, type: "job" });
    // The papers stay listed, showing the job's progress on each; they are read again when it ends.
    if (body.type === "answer") state.selected[key(body.platform, body.course)] = new Set();
    return true;
  } catch (error) { toast(error.message); return false; }
}
// 智慧树 asks for a picture code and the honesty pledge each time an exam is entered, and will not open the paper
// without them; for an exam not yet started, entering is what starts it. The code is read with this account's own
// login and typed by the person; the platform's page also waits 8 s before it takes one. The server first makes the
// platform's own checks: when the exam requires a phone location scan first, this dialog shows the platform's QR
// code and polls until it passes, then moves on to the picture code; when only the platform's page may go on (face
// check…), it says why. Resolves true once the platform accepted the code, false if the person gave up.
function examCode(p, c, paper) {
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    dialog.className = "modal exam_code checking";
    dialog.setAttribute("aria-labelledby", "exam-code-title");
    const captchaSub = (remain) => paper.start
      ? `<b>验证通过后立即开考</b>并开始计时${remain != null ? `（剩 ${remain} 次）` : ""}。`
      : "输入验证码后打开试卷。";
    const locSub = () => `请用知到 App 扫码开启定位，通过后自动继续。${
      TOUCH ? "（长按保存后从相册扫码）" : ""}`;
    dialog.innerHTML = `<form><h3 id="exam-code-title" tabindex="-1" autofocus>${paper.start ? "开考验证" : "进入考试验证"}</h3>
        <p class="modal_paper">${esc(paper.name)}</p>
        <p class="sub"></p>
        <div class="exam_checking">正在检查进入条件…</div>
        <p class="exam_warn" hidden></p>
        <div class="exam_loc">
          <div class="qr"><img alt="开启定位二维码"></div>
          <div class="exam_loc_foot"><span class="exam_loc_wait">等待扫码确认…</span><button type="button" class="link" data-new-qr>刷新二维码</button></div>
        </div>
        <div class="auth_field"><div class="field_head"><label for="exam-code-input">验证码</label><button type="button" class="link" data-new-code>看不清，换一张</button></div>
          <span class="code_row"><input id="exam-code-input" name="code" placeholder="输入右侧字符" autocomplete="off" autocapitalize="off" spellcheck="false" maxlength="8">
          <img alt="验证码图片" title="点击换一张" width="112" height="40"></span></div>
        <div class="pledge"><label><input type="checkbox" name="pledge"> 我已阅读并同意</label><a class="link" href="https://www.zhihuishu.com/columnsapp/student/protocal/examPromise.html" target="_blank" rel="noopener noreferrer">《在线考试诚信承诺书》</a></div>
        <p class="form_msg" role="alert"></p>
        <div class="modal_btns"><span class="grow"></span><button type="button" class="btn" data-cancel>取消</button>
          <button class="btn primary" disabled>确定</button></div></form>`;
    document.body.appendChild(dialog);
    const form = $("form", dialog), sub = $(".sub", dialog), img = $(".code_row img", dialog);
    const locImg = $(".exam_loc img", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog);
    const { code, pledge } = form.elements;
    let passed = false, ready = 0, busy = false, closed = false, checkingLoc = false;
    let locPoll = 0, locRefresh = 0, qrAt = 0;
    const stopLoc = () => {
      if (locPoll) { clearInterval(locPoll); locPoll = 0; }
      if (locRefresh) { clearInterval(locRefresh); locRefresh = 0; }
    };
    const onReturn = () => {
      if (document.visibilityState === "visible" && dialog.classList.contains("locating")) checkLocation(true);
    };
    document.addEventListener("visibilitychange", onReturn);
    window.addEventListener("focus", onReturn);
    const tick = setInterval(() => paint(), 500);
    const paint = () => {
      if (dialog.classList.contains("locating")) {
        ok.textContent = busy ? "检查中…" : "我已开启定位";
        ok.disabled = busy;
        return;
      }
      const left = Math.ceil((ready - Date.now()) / 1000);
      ok.textContent = left > 0 ? `确定 (${left})` : "确定";
      ok.disabled = busy || !ready || left > 0;
    };
    const showWarning = (text) => {
      if (!text) return;
      const warn = $(".exam_warn", dialog);
      warn.textContent = text;
      warn.hidden = false;
    };
    const showLocation = (qr) => {
      dialog.classList.remove("checking", "blocked");
      dialog.classList.add("locating");
      code.required = false;
      sub.innerHTML = locSub();
      locImg.src = qr;
      qrAt = Date.now();
      ready = 0;
      paint();
      stopLoc();
      locPoll = setInterval(() => { if (document.visibilityState === "visible") checkLocation(true); }, 4000);
      locRefresh = setInterval(() => {
        if (document.visibilityState === "visible" && !checkingLoc && Date.now() - qrAt >= 85000) refreshLocationQr(true);
      }, 15000);
    };
    const showCode = (image, remain) => {
      stopLoc();
      dialog.classList.remove("checking", "locating", "blocked");
      code.required = true;
      sub.innerHTML = captchaSub(remain);
      img.src = image;
      code.value = "";
      ready = Date.now() + 8000;
      paint();
      code.focus();
    };
    const refreshLocationQr = async (quiet = false) => {
      if (closed || !dialog.classList.contains("locating")) return;
      try {
        const got = await api(`/api/platforms/${p.id}/exam-location`, { method: "POST", body: { course: c.id, task: paper.id } });
        if (closed || !dialog.classList.contains("locating")) return;
        locImg.src = got.qr;
        qrAt = Date.now();
        if (!quiet) msg.textContent = "";
      } catch (error) {
        if (!closed && !quiet) msg.textContent = error.message;
      }
    };
    const checkLocation = async (auto) => {
      if (closed || checkingLoc || !dialog.classList.contains("locating")) return;
      checkingLoc = true;
      if (!auto) { busy = true; msg.textContent = ""; paint(); }
      try {
        const got = await api(`/api/platforms/${p.id}/exam-location?course=${encodeURIComponent(c.id)}&task=${encodeURIComponent(paper.id)}`);
        if (closed || !dialog.classList.contains("locating")) return;
        if (got.passed) {
          stopLoc();
          msg.textContent = "";
          busy = false;
          checkingLoc = false;
          await fetchCode();
          return;
        }
        if (!auto) msg.textContent = "您还未开启定位";
      } catch (error) {
        if (!closed && !auto) msg.textContent = error.message;
      } finally {
        checkingLoc = false;
        if (!auto) { busy = false; paint(); }
      }
    };
    const fetchCode = async () => {
      ready = 0; paint();
      try {
        const got = await api(`/api/platforms/${p.id}/exam-captcha?course=${encodeURIComponent(c.id)}&task=${encodeURIComponent(paper.id)}`);
        if (closed) return;
        showWarning(got.warning);
        if (got.step === "location") { showLocation(got.qr); return; }
        showCode(got.image, got.remain);
      } catch (error) {
        if (closed) return;
        stopLoc();
        dialog.classList.remove("checking", "locating");
        msg.textContent = error.message;
        // The platform's own checks say only its page may go on (face check, old system…): nothing to type here.
        if (error.status === 409 && !img.src) {
          dialog.classList.add("blocked");
          $("[data-cancel]", dialog).textContent = "知道了";
        } else if (!img.src) {
          sub.textContent = "";
        }
      }
    };
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeModal(dialog); });
    dialog.addEventListener("close", () => {
      closed = true;
      clearInterval(tick);
      stopLoc();
      document.removeEventListener("visibilitychange", onReturn);
      window.removeEventListener("focus", onReturn);
      dialog.remove();
      resolve(passed);
    });
    $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
    $("[data-new-qr]", dialog).onclick = () => refreshLocationQr(false);
    $("[data-new-code]", dialog).onclick = () => { msg.textContent = ""; fetchCode(); };
    img.onclick = () => { msg.textContent = ""; fetchCode(); };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (dialog.classList.contains("locating")) { await checkLocation(false); return; }
      if (!code.value.trim()) { msg.textContent = "请输入验证码"; code.focus(); return; }
      if (!pledge.checked) { msg.textContent = "请先阅读并同意《在线考试诚信承诺书》"; return; }
      busy = true; paint();
      try {
        const result = await api(`/api/platforms/${p.id}/exam-captcha`, { method: "POST", body: { course: c.id, task: paper.id, code: code.value.trim() } });
        if (closed) return;
        if (result.ok) { passed = true; closeModal(dialog); return; }
        msg.textContent = result.message;
        showCode(result.image, result.remain);
      } catch (error) { if (!closed) { msg.textContent = error.message; if (/过期/.test(error.message)) fetchCode(); } }
      finally { busy = false; paint(); }
    };
    dialog.showModal();
    fetchCode();
  });
}
async function stopJob(id) {
  if (!id) return;
  try { await api("/api/jobs/stop", { method: "POST", body: { id } }); toast("正在停止…"); } catch (error) { toast(error.message); }
}

const STATUS = { success: "完成", partial: "部分完成", skipped: "跳过", error: "出错", submitted: "已交卷", saved: "已保存答案", preview: "已生成答案", paused: "已暂停", ai_error: "AI 出错", submission_unknown: "交卷结果未知", waiting: "等你操作" };
function pushLine(run, text, level = "", done = false) {
  run.lines.unshift({ text, level, done, time: new Date().toTimeString().slice(0, 5), at: Date.now() });
  run.lines.length = Math.min(run.lines.length, 200);
}

// The unit a learning job was on is no longer being learned: it ended, or an administrator paused it or gave its slot away.
function idleUnits(job) {
  if (!learns(job)) return;  // an answering job ending must not unmark the unit a study job is on
  for (const ch of unitsOf(key(job.platform, job.course)) || []) for (const u of ch.units) if (u.state === "running") u.state = job.state === "waiting" ? "waiting" : "queued";
}

function finishUnits(job) {
  idleUnits(job);
  // The platform is the source of truth once the job is over; a waiting job keeps its marks until the user acts.
  if (job.state !== "waiting" && learns(job)) loadUnits(job.platform, job.course, true);
}

let resyncTimer = 0;
function resync() {
  if (!resyncTimer) resyncTimer = setTimeout(() => { resyncTimer = 0; refreshState(true).then(repaint); }, 1000);
}

function handleEvent(event) {
  if (event.type === "job") {
    const at = state.jobs.findIndex((j) => j.id === event.id);
    if (event.state === "running" || WAIT_WORD[event.state]) {
      if (at >= 0) {
        if (state.jobs[at].state === "running" && event.state !== "running") { idleUnits(event); runOf(event.id).unit = null; }
        state.jobs[at] = event;
      }
      else {
        state.jobs.push(event);
        runOf(event.id);
        state.lastDone = null;
        if (learns(event)) loadUnits(event.platform, event.course);
      }
    } else {
      if (at >= 0) state.jobs.splice(at, 1);
      const run = state.runs[event.id];
      delete state.runs[event.id];
      if (state.focus === event.id) state.focus = null;
      state.history = [event, ...state.history.filter((j) => j.id !== event.id)].slice(0, 20);
      state.lastDone = Object.assign({}, event, { shownAt: Date.now(), run });
      toast(`${event.title} · ${event.summary || STATE_WORD[event.state] || "结束"}`);
      finishUnits(event);
      if (event.replay_of) delete adminCache.reports;  // a 回放 touched no course of this person's; its report says how it went
      else {
        stalePapers(event.platform, event.course);
        delete state.earned[key(event.platform, event.course)];
        delete state.qaPosts[key(event.platform, event.course)];
        delete state.qaRoom[key(event.platform, event.course)];
        loadCourses(event.platform);
      }
      if (state.issueReport && event.issue_check?.items?.length
          && (session.mode !== "hosted" || event.issue_check.filed)) {
        queueIssueModal(event.issue_check);
      }
      setTimeout(repaint, 61000);
    }
  } else if (event.type === "site_jobs") {
    state.siteJobs = Number(event.count) || 0;
    if (location.hash === "#/jobs/all") loadSiteJobs();
  } else if (event.type === "open_reports") {
    reportCount(Number(event.count) || 0);
  } else if (event.type === "account") {
    refreshState().then(repaint);
  } else if (event.type === "missed") {
    resync();  // the server dropped events this tab didn't read in time: reread jobs, progress and the grids
  } else if (event.type === "progress" || event.type === "log") {
    const job = state.jobs.find((j) => j.id === event.job);
    // Progress of a job this page never heard start: its event was lost, so reread the jobs.
    if (!job) { if (!state.history.some((j) => j.id === event.job)) resync(); return; }
    const run = runOf(job.id);
    if (event.type === "log") pushLine(run, event.text, event.level);
    else if (event.kind === "begin") run.overall = { name: event.name, total: event.total || 0, done: 0, unit: event.unit, papers: event.papers || [], results: [] };
    else if (event.kind === "add_total" && run.overall) run.overall.total += event.total || 0;
    else if (event.kind === "detail") run.detail = event.name;
    else if (event.kind === "unit") {
      const u = findUnit(key(job.platform, job.course), event.key);
      if (u) u.state = event.status;
      if (u && event.status === "done") state.stamped = { id: u.id, at: Date.now() };
      if (event.status === "running") run.unit = { name: event.name, key: event.key };
      else if (run.unit?.key === event.key) run.unit = null;  // mirrors _track: the bar then shows run.detail
    } else if (event.kind === "result") {
      if (run.overall) {
        (run.overall.results ||= []).push({ name: event.name, status: event.status, done: run.sub?.done || 0, total: run.sub?.total || 0 });
        run.overall.done += 1;
        run.sub = null;
      }
      pushLine(run, `${event.name} · ${STATUS[event.status] || event.status || ""}`, event.status === "error" || event.status === "ai_error" ? "error" : event.status === "waiting" ? "warn" : "", true);
      if (isAnswer(job) && ["submitted", "submission_unknown"].includes(event.status)) rereadPapers(job.platform, job.course);
    } else if (event.kind === "resources" || event.kind === "questions") {
      run.sub = { name: event.name, done: event.completed || 0, total: event.total || 0, unit: event.unit === "项资源" ? "项" : event.unit };
    }
  }
  repaint();
}

let paintQueued = false, lastPaint = 0;
function repaint() {
  if (paintQueued || drag) return;  // a drag repaints once it drops
  paintQueued = true;
  setTimeout(() => requestAnimationFrame(() => {
    paintQueued = false;
    lastPaint = performance.now();
    renderSidebar();
    renderPlayer();
    const [, name, a, b, c] = parseHash(location.hash);
    setQuiet(true);
    try {
      if (name === "jobs") VIEWS.jobs(a);
      else if (name === "home") VIEWS.home();
      else if (name === "me") VIEWS.me();
      else if (name === "profile") VIEWS.profile();
      // Signed in elsewhere; a fresh scan is done once the ticket is back.
      else if (name === "login" && platformOf(a)?.logged_in && !(b === "again" && rescannable(platformOf(a)))
               && (state.loginToken.cancelled || state.loginToken.qr !== a)) go(homeOf(platformOf(a)));
      else if (name === "course") {
        const p = platformOf(a), course = courseOf(a, decodeURIComponent(b || ""));
        if (p && course) renderCourse(p, course, courseTab(course, c));
        else if (p) VIEWS.course(a, decodeURIComponent(b || ""), c);
      }
    } finally { setQuiet(false); }
  }), Math.max(0, lastPaint + 250 - performance.now()));
}

function connectEvents() {
  if (MOCK) { import("../mock.js").then((m) => m.subscribe(handleEvent)); return; }
  // parked: the server ended this stream because the person opened too many; it reconnects when looked at again.
  let source = null, heard = 0, opened = false, tries = 0, again = 0, parked = false;
  const open = () => {
    clearTimeout(again);
    parked = false;
    heard = Date.now();  // a stream that never opens is retried too
    source?.close();
    source = new EventSource(session.mode === "hosted" ? "/api/events" : `/api/events?t=${encodeURIComponent(TOKEN)}`);
    source.onmessage = (message) => {
      heard = Date.now();
      const event = JSON.parse(message.data);
      if (event.type === "evicted") { parked = true; source.close(); return; }
      if (event.type !== "ping") handleEvent(event);
    };
    // Events sent while the stream was down (or the tab was frozen) are lost; catch up from the server.
    source.onopen = () => { heard = Date.now(); tries = 0; conn.back(); if (opened) refreshState(true).then(repaint); opened = true; };
    // A dropped stream is retried by the browser itself, but an error page (a proxy's 502 while the server restarts,
    // a 401) closes it for good: then try again soon, backing off, rather than wait for the 40-second watchdog.
    // The state read on the way tells a signed-out page to show the sign-in form.
    source.onerror = () => {
      conn.lost();
      if (source.readyState !== EventSource.CLOSED || document.body.classList.contains("signed-out")) return;
      again = setTimeout(() => refreshState().finally(() => { if (!document.body.classList.contains("signed-out")) open(); }),
        Math.min(15000, 1000 * 2 ** tries++));
    };
  };
  open();
  // The server pings every 15 s. A stream silent for 40 s is dead even if the browser hasn't noticed.
  const away = () => parked || document.body.classList.contains("signed-out");
  setInterval(() => { if (Date.now() - heard > 40000 && !away()) { conn.lost(); open(); } }, 10000);
  // Off the network: say so at once (the stream may take a while to notice). Back on: reconnect now, not on the
  // browser's next retry.
  addEventListener("offline", () => conn.lost(true));
  addEventListener("online", () => { if (!away()) open(); });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    if (parked) open();  // its onopen catches up
    else refreshState().then(repaint);
  });
}

export { STATUS, connectEvents, examCode, finishUnits, repaint, startJob, stopJob };
