// The player bar and the focus sheet that follow the current job.
import { $, ICON, esc, inkOf } from "./base.js";
import {
  WAIT_WORD, clock, duration, elapsed, focusedJob, freshRun, jobType, key, learns, platformOf, runOf, state,
} from "./api.js";
import { QA_RING_C, hoursLeft, qaClockParts, qaLeft } from "./sidebar.js";
import { STATE_WORD, patch } from "./motion.js";
import { gridHtml, tally, unitsOf } from "./units.js";
import { STATUS } from "./jobs.js";

/* ---------------------------------------------------------------- player & focus sheet */

const LOG_LEVEL = { error: ["err", "错误"], warn: ["warn", "提醒"] };
// Lines inside one course's view need not repeat the course name ("课程 · 开始播放：…").
const bare = (text, course) => course && text.startsWith(course) ? text.slice(course.length).replace(/^\s*[·：:]\s*/, "") || text : text;
function logHtml(lines, filter = "all", course = "", live = false) {
  const shown = lines.filter((l) => filter === "all" || (filter === "warn" ? l.level : l.level === "error")).slice(0, 120);
  return shown.map((l, i) => {
    const [cls, lv] = LOG_LEVEL[l.level] || (l.done ? ["ok", "完成"] : ["", ""]);
    const fresh = i === 0 && l.at && Date.now() - l.at < 700 ? " fresh" : "";
    return `<div class="line ${cls}${fresh}"><time>${esc(l.time)}</time><i class="lv" ${lv ? `title="${lv}"` : ""}></i><span class="msg">${esc(bare(l.text, course))}</span></div>`;
  }).join("") || `<div class="line none">${lines.length ? "没有符合条件的日志" : live ? "等待第一条进度…" : "没有日志"}</div>`;
}

function progressOf(run) {
  const all = run.overall?.total > 1 ? run.overall : null, sub = run.sub?.total ? run.sub : null;
  if (all) {
    const pct = Math.min(100, Math.round(((all.done + (sub ? sub.done / sub.total : 0)) / all.total) * 100));
    const unit = (all.unit || "").replace(/试卷|课程/, "");
    return { pct, label: `第 ${Math.min(all.done + 1, all.total)}/${all.total} ${unit}${sub ? ` · ${sub.done}/${sub.total} ${sub.unit || ""}` : ""}`.trim() };
  }
  const part = sub || (run.overall?.total ? run.overall : null);
  if (!part) return { pct: null, label: "" };
  return { pct: Math.min(100, Math.round((part.done / part.total) * 100)), label: `${part.done}/${part.total} ${part.unit || ""}`.trim() };
}

const cellsHtml = (states) => states.map((s) => `<i class="cell ${s}"></i>`).join("");
// The player's strip: fourteen cells around the one being worked on.
function miniCells(states, at) {
  if (!states.length) return "";
  const start = Math.max(0, Math.min(at - 8, states.length - 14));
  return `<span class="mini">${cellsHtml(states.slice(start, start + 14))}</span>`;
}
function recentCells(k) {
  const all = (unitsOf(k) || []).flatMap((ch) => ch.units);
  let at = all.findIndex((u) => u.state === "running");
  if (at < 0) at = all.findIndex((u) => u.state === "queued");
  if (at < 0) at = all.length - 1;
  return miniCells(all.map((u) => u.state), at);
}

/* AI 答题 drawn as an answer sheet: a row per paper, a cell per question. The papers and how each one ended
   come from the job's progress (web/server.py _track: overall.papers, overall.results), the paper being
   answered from its live question count. A job without the paper list names its papers as they come. */
const isAnswer = (j) => jobType(j) === "answer";
const PAPER_TONE = { submitted: "done", saved: "done", preview: "done", success: "done", running: "running",
  error: "error", ai_error: "error", submission_unknown: "error", waiting: "waiting" };
const paperWord = (s) => ({ running: "作答中", queued: "排队" })[s] || STATUS[s] || s || "";
// The step inside the paper: MOOC names it in the question count ("第 4 题 · AI 生成"), 智慧树 in the detail ("<paper> · 保存答案 3/10").
function answerStage(paper, run) {
  const sub = run.sub, detail = run.detail || "";
  if (sub?.name && sub.name !== paper) return sub.name === "已处理题目" ? "AI 作答中" : sub.name;
  if (detail.startsWith(`${paper} · `)) return detail.slice(paper.length + 3);
  return sub?.total ? (sub.done < sub.total ? "AI 作答中" : "整理答案") : "读取试卷";
}
function answerRows(run) {
  const all = run.overall || {}, papers = all.papers || [], results = all.results || [], at = all.done || 0;
  return Array.from({ length: Math.max(all.total || 0, papers.length, results.length) }, (_, i) => {
    const r = results[i], id = papers[i]?.id, name = papers[i]?.name || r?.name;
    if (r) return { id, name, state: r.status, done: r.done || 0, total: r.total || 0 };
    if (i > at) return { id, name: name || `第 ${i + 1} 份`, state: "queued", done: 0, total: 0 };
    // Without the list, the detail names the paper; until the next one's arrives it still names the last.
    const guess = (run.detail || "").replace(/^(准备试卷|正在交卷|复用上一轮答案)：/, "").split(" · ")[0];
    const paper = name || (guess !== results[i - 1]?.name && guess) || `第 ${i + 1} 份`;
    const sub = run.sub?.total ? run.sub : { done: 0, total: 0 };
    return { id, name: paper, state: "running", done: sub.done, total: sub.total, stage: answerStage(paper, run) };
  });
}
const questionStates = (r) => Array.from({ length: r.total }, (_, q) => (q < r.done ? "done" : r.state === "running" && q === r.done ? "running" : ""));
function answerSheetHtml(rows) {
  if (!rows.length) return "";
  const handed = rows.filter((r) => PAPER_TONE[r.state] === "done").length;
  return `<div class="section"><h2>答题卡</h2><span class="aside">${handed}/${rows.length} 份</span></div>
    <div class="grid answers"><div class="chapters">${rows.map((r) => `<div class="chapter ${r.state === "running" ? "current" : ""}">
      <span class="name" title="${esc(r.name)}">${esc(r.name)}</span><span class="cells">${cellsHtml(questionStates(r))}</span>
      <span class="tally">${r.total ? `${r.done}/${r.total}` : ""}</span><span class="state ${PAPER_TONE[r.state] || "stopped"}">${esc(paperWord(r.state))}</span></div>`).join("")}</div></div>`;
}
// What a job is on right now: the paper being answered, else the unit being learnt.
function nowText(job, run) {
  if (isAnswer(job)) return answerRows(run).find((r) => r.state === "running")?.name || "准备中…";
  return run.unit?.name || run.detail || "准备中…";
}
function answerMini(run) {
  const r = answerRows(run).find((x) => x.state === "running");
  return r ? miniCells(questionStates(r), r.done) : "";
}

const player = $(".player"), sheet = $(".sheet");
const LIVE_WORD = { 自动学习: "正在学习", 每日复习: "正在复习", "AI 答题": "正在答题", 问答区答题: "正在回答", 问答区提问: "正在提问",
  "回放 · AI 答题": "正在回放", "回放 · 自动学习": "正在回放" };
const recentlyDone = () => (!state.jobs.length && state.lastDone && Date.now() - state.lastDone.shownAt < 60000 ? state.lastDone : null);

function renderPlayer() {
  const job = focusedJob(), done = recentlyDone();
  if (!job && !done) { player.hidden = true; return; }
  if (player.hidden) { player.hidden = false; player.classList.remove("enter"); void player.offsetWidth; player.classList.add("enter"); }
  if (job) {
    const run = runOf(job.id), waiting = WAIT_WORD[job.state];
    const { pct, label } = progressOf(run);
    const others = state.jobs.length - 1;
    player.style.setProperty("--c", inkOf({ id: job.course }));
    player.classList.remove("ended");
    patch(player, `
      <div class="np"><span class="art">${{ answer: ICON.pen, review: ICON.repeat, qa: ICON.chat, ask: ICON.chat }[jobType(job)] || ICON.play}</span>
        <span class="what"><small><span class="live">${waiting || LIVE_WORD[job.title] || "进行中"}</span>${esc(job.course_name)}</small>
        <b>${esc(waiting || nowText(job, run))}</b></span></div>
      <div class="scrub"><span class="track ${pct == null ? "unknown" : ""}"><i style="width:${pct ?? 0}%"></i></span><span class="t">${esc(label || clock(elapsed(job)))}</span></div>
      <div class="np_meta">${isAnswer(job) ? answerMini(run) : recentCells(key(job.platform, job.course))}
        ${others ? `<button class="btn" data-go="#/jobs" title="查看全部任务">另有 ${others} 个</button>` : ""}
        ${sheet.classList.contains("open") ? '<button class="btn" data-close>收起 <span class="kbd">F</span></button>' : `<button class="btn" data-open="${job.id}">展开 <span class="kbd">F</span></button>`}<button class="btn danger" data-stop="${job.id}" data-confirm="确认停止" title="⇧S">停止</button></div>`);
  } else {
    player.classList.add("ended");
    patch(player, `
      <div class="np"><span class="art ${done.state === "waiting" ? "waiting" : "still"}">${ICON[done.state] || ICON.stopped}</span>
        <span class="what"><small>${esc(done.title)} · ${esc(done.course_name)} · ${STATE_WORD[done.state] || ""}</small><b>${esc(done.summary || "已结束")}</b></span></div>
      <div class="np_meta"><button class="btn" data-go="#/jobs">查看</button><button class="btn" data-dismiss>关闭</button></div>`);
  }
  if (sheet.classList.contains("open")) renderFocus();
}

function renderFocus() {
  const live = focusedJob();
  const job = live || state.lastDone;
  const body = $(".sheet_body", sheet);
  // Stop and collapse live on the player bar below; the top bar only appears to switch between several jobs.
  $(".sheet_bar", sheet).hidden = state.jobs.length < 2;
  patch($(".sheet_tag", sheet), state.jobs.length > 1
    ? state.jobs.map((j) => `<button class="chip" data-focus="${j.id}" aria-pressed="${j.id === live.id}">${esc(j.title)} · ${esc(j.course_name)}</button>`).join("") : "");
  if (!job) { patch(body, `<div class="focus"><div><div class="clock">—</div><p class="of">现在没有任务。</p></div></div>`); return; }
  // A finished job keeps its last progress, so its answer sheet stays filled in.
  const run = live ? runOf(live.id) : job.run || Object.assign(freshRun(), job.progress);
  const { pct, label } = progressOf(run);
  const k = key(job.platform, job.course);
  body.style.setProperty("--c", inkOf({ id: job.course }));
  const units = learns(job) && unitsOf(k), t = units && tally(units);
  const rows = isAnswer(job) ? answerRows(run) : [], paper = live && rows.find((r) => r.state === "running");
  const grid = units
    ? `<div class="section"><h2>整门课</h2><span class="aside mono">${t.done}/${t.all} · ${Math.round((t.done / (t.all || 1)) * 100)}%</span></div>${gridHtml(k)}`
    : answerSheetHtml(rows);
  const spot = live && learns(job) && spotOf(job, run);
  const chapter = run.unit && (units || []).find((ch) => ch.units.some((u) => u.id === run.unit.key));
  const headline = live
    ? `<div class="clock" data-clock="${live.id}">${clock(elapsed(job))}<small>已用时</small></div>
       <div class="now">${esc(paper?.name || run.unit?.name || bare(run.detail, job.course_name).replace(/ · [\d:]+\/[\d:]+$/, "") || "准备中…")}</div>
       <div class="of">${paper ? `<span class="stage">${esc(paper.stage)}</span> · ` : chapter ? `${esc(chapter.name)} · ` : ""}${esc(job.course_name)}</div>
       ${spot ? `<div class="spot"><div class="track"><i style="width:${spot.pct}%"></i></div><span class="mono">${spot.label}</span></div>`
         : !units ? `<div class="spot"><div class="track ${pct == null ? "unknown" : ""}"><i style="width:${pct ?? 0}%"></i></div><span class="mono">${esc(label)}</span></div>` : ""}`
    : `<div class="clock">${STATE_WORD[job.state] || "结束"}<small>${duration(elapsed(job))}</small></div>
       <div class="now">${esc(job.summary || "")}</div><div class="of">${esc(job.title)} · ${esc(job.course_name)}</div>`;
  patch(body, `<div class="focus"><div>${headline}${grid}</div>
    <div class="log"><div class="log_head"><span class="grow">日志</span>
      ${[["all", "全部"], ["warn", "提醒"], ["err", "错误"]].map(([f, l]) => `<button class="chip" data-filter="${f}" aria-pressed="${state.logFilter === f}">${l}</button>`).join("")}</div>
      <div class="log_body">${logHtml(live ? run.lines : job.lines || [], state.logFilter, job.course_name, Boolean(live))}</div></div></div>`);
  // Long courses: keep the chapter being studied in view inside the grid, once per chapter change.
  const box = $(".focus .chapters", body), current = box && $(".chapter.current", box);
  const mark = current && `${job.id}:${current.querySelector(".name").textContent}`;
  if (current && mark !== state.shownChapter) {
    state.shownChapter = mark;
    box.scrollTo({ top: current.offsetTop - box.clientHeight / 2 + current.offsetHeight / 2, behavior: sheet.classList.contains("open") ? "smooth" : "auto" });
  }
}
// The position inside the current video, from details like "课程 · 视频 · 01:58/19:43" (or seconds, "118/1183").
function spotOf(job, run) {
  const m = (run.detail || "").match(/ · (\d+(?::\d+)*)\/(\d+(?::\d+)*)$/);
  if (!m) return null;
  const secs = (v) => v.split(":").reduce((a, b) => a * 60 + Number(b), 0);
  const at = secs(m[1]), of = secs(m[2]);
  return of ? { pct: Math.min(100, (at / of) * 100), label: `${clock(at)} / ${clock(of)}` } : null;
}
function openSheet(id) {
  if (id) state.focus = id;
  if (!focusedJob() && !state.lastDone) return;
  renderFocus();
  sheet.classList.add("open");
  document.documentElement.classList.add("locked");
  renderPlayer();
}
function closeSheet() { sheet.classList.remove("open"); document.documentElement.classList.remove("locked"); renderPlayer(); }

setInterval(() => {
  const byId = (id) => state.jobs.find((j) => j.id === id);
  document.querySelectorAll("[data-clock]").forEach((el) => { const j = byId(el.dataset.clock); if (j) el.firstChild.textContent = clock(elapsed(j)); });
  document.querySelectorAll("[data-elapsed]").forEach((el) => { const j = byId(el.dataset.elapsed); if (j) el.textContent = duration(elapsed(j)); });
  document.querySelectorAll("[data-qa-left]").forEach((el) => { const p = platformOf(el.dataset.qaLeft); if (p && qaLeft(p) > 0) el.textContent = hoursLeft(qaLeft(p)); });
  document.querySelectorAll("[data-qa-clock]").forEach((el) => {
    const p = platformOf(el.dataset.qaClock);
    if (!p || p.rescan) return;
    const left = qaLeft(p);
    if (!(left > 0)) return;
    const parts = qaClockParts(left);
    const num = el.querySelector("[data-qa-clock-num]");
    if (num) num.textContent = parts.text;
    const arc = el.querySelector("[data-qa-arc]");
    if (arc) arc.setAttribute("stroke-dashoffset", (QA_RING_C * (1 - parts.ratio)).toFixed(2));
    const h = el.querySelector("[data-qa-h]");
    if (h) h.setAttribute("transform", `rotate(${parts.hDeg.toFixed(1)} 18 18)`);
    const m = el.querySelector("[data-qa-m]");
    if (m) m.setAttribute("transform", `rotate(${parts.mDeg.toFixed(1)} 18 18)`);
    const s = el.querySelector("[data-qa-s]");
    if (s) s.setAttribute("transform", `rotate(${parts.sDeg.toFixed(1)} 18 18)`);
  });
}, 1000);

export {
  LIVE_WORD, PAPER_TONE, answerRows, cellsHtml, closeSheet, isAnswer, logHtml, nowText, openSheet, paperWord,
  progressOf, questionStates, renderFocus, renderPlayer, sheet,
};
