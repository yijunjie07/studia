// 管理后台: its lists (paged, filtered, searched) and the console page.
import { $, ICON, esc, store } from "./base.js";
import { ago, api, go, session, state, toast } from "./api.js";
import { INITIAL } from "./sidebar.js";
import { EASE_IO, LABEL, STATE_WORD, applySpeed, demoSpeed, filled, moves, page, scanned, setPage, setQuiet } from "./motion.js";
import { TOUCH } from "./units.js";
import { VIEWS } from "./views.js";
import { ISSUE_PILL, SHARE_LABEL } from "./account.js";
import { formatIssueMarkdown, issueEvidenceHtml, issueEvidenceLine, snapshotJson } from "./issues.js";
import { ADAPT_STATUS, shortTime } from "./adapt.js";
import { startJob } from "./jobs.js";
import {
  HEALTH, openDefaultModelModal, openLinuxdoModal, openSmtpModal, openUserLimitModal, openUserPasswordModal,
} from "./settings.js";

/* ---------------------------------------------------------------- views */

/* 适配上报: the runs kept with a report, each with its whole log, read when its card opens (they can be long).
   A report's newest run is part of the key, so a run filed since is read again. */
const reportRuns = new Map();  // report id -> { key, runs } | { key, promise } | { key, error }
const runsKey = (r) => `${r.id}:${r.runs?.[0]?.id || ""}`;
function loadRuns(r) {
  const key = runsKey(r), have = reportRuns.get(r.id);
  if (!r.runs?.length) return Promise.resolve([]);
  if (have?.key === key && !have.error) return have.promise || Promise.resolve(have.runs);
  const promise = api(`/api/admin/reports/${encodeURIComponent(r.id)}/runs`).then(
    (data) => { reportRuns.set(r.id, { key, runs: data.runs || [] }); return data.runs || []; },
    () => { reportRuns.set(r.id, { key, error: true }); return null; });
  reportRuns.set(r.id, { key, promise });
  return promise;
}
// How a report item is being checked (web/hosting.py report_checks), in the words used everywhere.
const CHECK_WORD = {
  "replay:pass": ["blue", "回放通过"], "replay:fail": ["wait", "回放未过"], "replay:again": ["red", "又出现"],
  "rerun:pass": ["blue", "重跑通过"], "rerun:again": ["red", "又出现"], "rerun:wait": ["", "等重跑"],
};
const checkPill = (check) => {
  const [cls, word] = CHECK_WORD[`${check?.how}:${check?.state}`] || [];
  return word ? `<span class="pill ${cls}">${word}</span>` : "";
};
/* 时间线: one line through time, oldest on the left and 现在 at its right end. Evenly spaced, not to scale (a quiet
   week would be all line). Everything that happened is a node: a dot on a stem with its time, who and what, and one
   word, above and below the line by turns. Only what needs a look is coloured; the rest is plain graphite. */
const TL_RANGES = [[1, "今天"], [7, "7 天"], [30, "30 天"]];
// What an event comes to, as a colour (the legend and the 结果 filter use the same words).
const TONE_WORD = { ok: "正常", warn: "有问题", err: "失败", pass: "通过", status: "状态变化" };
const REPORT_EVENT = { found: ["warn", "发现问题"], regressed: ["err", "又出现"], replay_passed: ["pass", "回放通过"],
  replay_ok: ["pass", "回放跑完了"], replay_failed: ["err", "回放没跑完"], replay_wait: ["warn", "等待重新采集"] };
function toneOf(e) {
  if (e.type === "action") return "ok";
  if (e.type === "report") return REPORT_EVENT[e.event]?.[0] || "status";
  if (e.state === "error" || e.checks?.fail?.length) return "err";
  if (e.problems > 0) return "warn";
  return e.checks?.pass?.length ? "pass" : "ok";
}
// The node's one word: what really happened (a run's is how it ended; a report's is its own event).
function outcomeOf(e) {
  if (e.type === "action") return actionWord(e);
  if (e.type === "report") return REPORT_EVENT[e.event]?.[1] || `设为${ADAPT_STATUS[e.status]?.[1] || e.status}`;
  // A run that ended because someone stopped it says who did (see mergeStops).
  if (e.type === "run" && e.stopped_by !== undefined) return stopWord(e.stopped_by);
  // A waiting run says what it is waiting for; 等你操作 is said to the member, and this line is not.
  if (e.type === "run" && e.state === "waiting") return waitingWord(e);
  return STATE_WORD[e.state] || e.state;
}
// 卡住的原因：summary 里第一个「，」或「；」之前的那一段，太长就截断；整句进悬停提示。
const WAITING_CHARS = 12;
function waitingWord(e) {
  const reason = String(e.summary || "").trim().split(/[，；]/)[0].trim();
  if (!reason) return "等成员处理";
  const chars = [...reason];
  return chars.length > WAITING_CHARS ? `${chars.slice(0, WAITING_CHARS).join("")}…` : reason;
}
// 合并后的词：谁停的（成员自己点的仍是「已停止」）。
function stopWord(by) { return by === "系统" || by === "定时" ? `${by}停止` : by ? "管理员停止" : "已停止"; }
// Who stopped it, for the hover line.
const stopWho = (by) => (by === "系统" || by === "定时" ? by : by ? "管理员" : "本人");
// What a person did, in a word or two; who did it for them leads the word.
const PLATFORM_FACET = [["mooc", "智慧职教"], ["zhs", "智慧树"], ["cx", "学习通"]];
// 资源库 was a platform of its own once; its old records are found under 智慧职教.
const OLD_PLATFORM = { zyk: "mooc" };
const ACTION_PLATFORM = { mooc: "智慧职教", zhs: "智慧树", zyk: "资源库", cx: "学习通" };
const ACTION_WORD = { pause: "暂停", continue: "继续", timer_off: "取消定时暂停", move: "调整顺序", stop: "停止",
  restart_resume: "服务重启后接着跑", signin: "登录 Studia" };
function actionWord(e) {
  const platform = ACTION_PLATFORM[e.platform] || "";
  const title = e.kind === "start" ? e.job_title || LABEL[e.job_kind] || "任务" : "";
  // 中英文之间留一个空格：开始 AI 答题, not 开始AI 答题.
  const word = e.kind === "start" ? `开始${/^[A-Za-z0-9]/.test(title) ? " " : ""}${title}`
    : e.kind === "timer" ? `定时 ${e.note || ""} 暂停`.replace(/\s+/g, " ")
    : e.kind === "platform_login" ? `登录${platform}` : e.kind === "platform_logout" ? `退出${platform}`
    // 带回时还暂停着的任务：note 是 "paused"，词要说清楚它现在是停着的。
    : e.kind === "restart_resume" && e.note === "paused" ? "服务重启后带回（暂停中）"
    : ACTION_WORD[e.kind] || "操作";
  // 服务重启后接着跑 already says the service did it, so 系统 is not put in front of it.
  const system = e.by === "系统" && e.kind === "restart_resume";
  const by = system ? "" : e.by === "定时" || e.by === "系统" ? e.by : e.by ? "管理员" : "";
  return `${by}${word}`;
}
// Who it belongs to: the member of a run or an action; the site itself for what it noticed; whoever moved a report by hand.
const whoOf = (e) => (e.type === "run" || e.type === "action" ? e.username : REPORT_EVENT[e.event] ? "系统" : e.by || "管理员");
// The label's second line: 成员 · 课程名 (a report is the site's own, so it keeps the course alone).
const subjectOf = (e) => (e.type === "report" ? e.course_name || "" : [whoOf(e), e.course_name].filter(Boolean).join(" · "));
// The line shown on hover: 成员 · 课程 · 任务 · 时间 · 结果 (a run adds what it found and how its checks went).
function tipOf(e) {
  const word = outcomeOf(e), run = e.type === "run";
  const what = run ? e.job_title || LABEL[e.job_kind] || "任务" : e.type === "action" ? e.job_title : "适配上报";
  const more = run ? [e.problems > 0 ? `${e.problems} 个问题` : "", e.checks?.fail?.length ? "又出现" : e.checks?.pass?.length ? "重跑通过" : ""] : [];
  // The result word is said once: with a note it becomes 词：note. A waiting run's node only carries the first
  // clause of its summary, so the whole sentence is said here instead.
  const whole = run && e.state === "waiting" && e.summary ? String(e.summary).trim() : "";
  const result = whole || (e.note && e.type !== "action" ? `${word}：${e.note}` : word);
  // A run that ended because someone stopped it says when and who.
  const stopped = run && e.stopped_by !== undefined ? `停止于 ${shortTime(e.stopped_at)}（${stopWho(e.stopped_by)}）` : "";
  return [whoOf(e), e.course_name, what, shortTime(e.at), result, ...more, stopped].filter(Boolean).join(" · ");
}
// What the search looks through: who, the course, the task, what it said, the node's word.
const timelineText = (e) => [whoOf(e), e.course_name, e.job_title, e.summary, e.note, outcomeOf(e), e.stopped_by || "",
  ...((e.story?.problems) || []).map((p) => `${p.label} ${p.name}`), ...((e.story?.papers) || []).map((p) => p.name)].join(" ").toLowerCase();
// The filters: 结果 (what it came to; 操作 is everything a person did), 成员, 平台, 任务.
function timelineFacets(events) {
  const evs = mergeStops(events);
  return [
    ["result", "结果", [...Object.entries(TONE_WORD).map(([k, name]) => [k, name, (e) => e.type !== "action" && toneOf(e) === k]),
      ["action", "操作", (e) => e.type === "action"]]],
    ["who", "成员", [...new Set(evs.map(whoOf))].map((name) => [name, name, (e) => whoOf(e) === name])],
    ["platform", "平台", PLATFORM_FACET.map(([k, name]) => [k, name, (e) => (OLD_PLATFORM[e.platform] || e.platform) === k])],
    ["job", "任务", [["study", "自动学习", (e) => e.job_kind === "study"], ["answer", "AI 答题", (e) => e.job_kind === "answer"],
      ["other", "其他", (e) => e.type === "run" && e.job_kind !== "study" && e.job_kind !== "answer"]]],
  ];
}
const dayOf = (t) => new Date(t * 1000).toDateString();
// Where a report stands now, read off the newest event about it (for a run that does not say so itself).
function newestReportStatus(events) {
  const newest = new Map();
  for (const e of events) if (e.type === "report" && e.report_id && (!newest.has(e.report_id) || e.at >= newest.get(e.report_id).at)) newest.set(e.report_id, e);
  return (id) => { const r = newest.get(id); return r ? (r.event === "found" ? "open" : r.status || "") : ""; };
}
// 适配进度 as a tiny state machine: 待处理 → 处理中 → 已修好, the steps reached inked; 不支持 is one plain capsule.
const FSM_STEPS = ["open", "fixing", "resolved"];
function fsmHtml(status) {
  if (!ADAPT_STATUS[status]) return "";
  const word = esc(ADAPT_STATUS[status][1]);
  if (status === "ignored") return `<span class="tl_fsm off"><small>${word}</small></span>`;
  const at = FSM_STEPS.indexOf(status);
  return `<span class="tl_fsm" aria-label="适配进度：${word}">${FSM_STEPS.map((s, i) => `<i class="st-${s}${i <= at ? " on" : ""}"></i>`).join("")}<small>${word}</small></span>`;
}
/* 任务带: under the line, one thin bracket per task, from the node where it started to the node where it ended (or to
   现在 while it is still going), with how long it took in the middle. Nodes are evenly spaced, so a bracket is as wide
   as the nodes it spans; its x is read off the page once the nodes are laid out (layoutBands). */
const BAND_ROWS = 6;
const REPLAY_END = ["replay_ok", "replay_failed", "replay_wait"];
const jobOf = (e) => (e?.job_id ? String(e.job_id) : "");
// Only a task's own moments carry its id: what a person did to it, its run, and a replay's end.
const nodeJob = (e) => (e.type === "action" || e.type === "run" || (e.type === "report" && REPLAY_END.includes(e.event)) ? jobOf(e) : "");
/* 停止 和 已停止 是同一件事: someone pressed 停止 and the task then ended as a stopped run, moments apart. When a
   task's end is a run in state stopped, the 停止 actions before it are folded into that run's node (which keeps who
   stopped it and when), so the line says it once. A 停止 with no such run after it — a replay stopped midway, or a
   task that ended some other way — stays a node of its own. Idempotent: a merged run carries stopped_by and its
   actions are already gone. */
function mergeStops(events) {
  const list = [...(events || [])];
  const ends = new Map(), stops = new Map();  // job id -> the node that ends it; job id -> its 停止 actions
  for (const e of [...list].sort((a, b) => a.at - b.at)) {
    const id = nodeJob(e);
    if (!id) continue;
    if (e.type === "action") { if (e.kind === "stop") stops.set(id, [...(stops.get(id) || []), e]); }
    else if (!ends.has(id)) ends.set(id, e.type === "run" && e.state === "stopped" ? e : null);
  }
  const gone = new Set(), merged = new Map();
  for (const [id, run] of ends) {
    if (!run) continue;
    const before = (stops.get(id) || []).filter((s) => s.at <= run.at);
    const last = before[before.length - 1];
    if (!last) continue;
    for (const s of before) gone.add(s);
    merged.set(run, { ...run, stopped_by: last.by || "", stopped_at: last.at });
  }
  if (!gone.size) return list;
  return list.filter((e) => !gone.has(e)).map((e) => merged.get(e) || e);
}
const hm = (t) => {
  const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");
  return `${two(d.getHours())}:${two(d.getMinutes())}`;
};
// 不到 1 分钟 / N 分钟 / N 小时 M 分钟（整小时就只写「N 小时」）
function spanWord(seconds) {
  const s = Math.max(0, Math.floor(seconds)), m = Math.floor(s / 60);
  if (s < 60) return "不到 1 分钟";
  if (m < 60) return `${m} 分钟`;
  const hours = Math.floor(m / 60), rest = m % 60;
  return rest ? `${hours} 小时 ${rest} 分钟` : `${hours} 小时`;
}
/* rows: what is on the line. active: the tasks that have not ended yet. all: everything loaded for the range, so a
   start node hidden by the search is told apart from one that began before the range. since: where the range on
   screen begins (seconds), so a task with no start node can be told apart from one whose start event is simply
   missing. Returns one band per task: where it runs (node index, "edge" for the left end, "now" for 现在), its
   paused stretches, its word and its tip. */
const secOf = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
function timelineBands(rows, { active = [], all = rows, now = Date.now() / 1000, since = null } = {}) {
  const asc = [...mergeStops(rows)].sort((a, b) => a.at - b.at);
  const started = new Set();  // tasks whose start is among the events loaded, even if a filter hid it
  for (const e of all || []) if (e.type === "action" && (e.kind === "start" || e.kind === "restart_resume") && jobOf(e)) started.add(jobOf(e));
  const live = new Map((active || []).map((a) => [String(a.job_id), a]));
  const jobs = new Map();
  asc.forEach((e, i) => {
    const id = nodeJob(e);
    if (!id) return;
    const job = jobs.get(id) || { id, from: -1, to: -1, startAt: null, endAt: null, end: null, head: null, acts: [] };
    if (e.type === "action") {
      job.acts.push({ kind: e.kind, at: e.at, i, e });
      if ((e.kind === "start" || e.kind === "restart_resume") && job.from < 0) { job.from = i; job.startAt = e.at; job.head = e; }
    } else if (job.to < 0) { job.to = i; job.endAt = e.at; job.end = e; }
    jobs.set(id, job);
  });
  // A task still going may have no node on the line at all (it began before the range): it still gets a bracket.
  for (const id of live.keys()) if (!jobs.has(id)) jobs.set(id, { id, from: -1, to: -1, startAt: null, endAt: null, end: null, head: null, acts: [] });
  const bands = [];
  for (const job of jobs.values()) {
    const running = job.end ? null : live.get(job.id);
    if (!job.end && !running) {
      // A task that was stopped leaves nothing behind (a replay stopped midway: no run, no replay_ok/replay_failed).
      // If its last action was the 停止, that is how it ended; otherwise nothing says how it did — draw nothing.
      const last = job.acts[job.acts.length - 1];
      if (last?.kind !== "stop") continue;
      job.to = last.i; job.endAt = last.at; job.end = last.e;
    }
    if (job.from < 0 && started.has(job.id)) continue;  // its start node is only filtered out
    // No start node on the line: only a task that really began before the range may be drawn from the left edge,
    // and only when its run says when it began. Otherwise (it began inside the range, or nobody says when) nothing
    // is drawn: a bracket from the edge would say it ran through the whole range. A task still going is left alone.
    const began = job.from >= 0 || running ? null : secOf(job.end?.started);
    if (job.from < 0 && !running && (began === null || since === null || !(began < since))) continue;
    // A bracket drawn from the edge is timed by the run's own started/ended; one that starts at a node keeps its
    // node's time.
    const stopAt = job.end ? (job.from < 0 ? secOf(job.end.ended) ?? job.endAt : job.endAt) : now;
    const startAt = job.from >= 0 ? job.startAt : began;
    // Paused time: each pause up to the next continue, the last one up to the end.
    const gaps = [];
    let paused = 0, pausedSince = null;
    for (const a of job.acts) {
      if (a.kind === "pause" && pausedSince === null) pausedSince = a;
      else if (a.kind === "continue" && pausedSince) { paused += a.at - pausedSince.at; gaps.push([pausedSince.i, a.i]); pausedSince = null; }
    }
    if (pausedSince) { paused += stopAt - pausedSince.at; gaps.push([pausedSince.i, job.to >= 0 ? job.to : "now"]); }
    const took = startAt === null ? "" : spanWord(stopAt - startAt);
    const state = running ? running.state : "";
    const text = !running ? (took ? `${took}${paused > 0 ? `（暂停 ${spanWord(paused)}）` : ""}` : "")
      : state === "queued" ? "排队中" : `${state === "paused" ? "已暂停" : "正在跑"}${took ? ` · ${took}` : ""}`;
    const head = job.head || job.end || running;
    const span = startAt === null ? "" : `${hm(startAt)}–${job.end ? hm(stopAt) : "现在"}`;
    bands.push({
      id: job.id, tone: job.end ? toneOf(job.end) : "ok", from: job.from < 0 ? "edge" : job.from, to: job.to < 0 ? "now" : job.to,
      gaps, text, row: 0, tip: [head?.username || "", head?.course_name || "", span, text].filter(Boolean).join(" · "),
    });
  }
  // Greedy rows: a band goes on the first row whose last band ended before it starts; past BAND_ROWS rows the rest
  // keep their nodes and lose their bracket.
  const last = asc.length, key = (v) => (v === "edge" ? -1 : v === "now" ? last : v);
  bands.sort((a, b) => key(a.from) - key(b.from) || key(b.to) - key(a.to));
  const ends = [];
  for (const band of bands) {
    const row = ends.findIndex((end) => end < key(band.from));
    if (row >= 0) { band.row = row; ends[row] = key(band.to); }
    else if (ends.length < BAND_ROWS) { band.row = ends.length; ends.push(key(band.to)); }
    else band.drop = true;
  }
  return bands.filter((b) => !b.drop);
}
const bandHtml = (bands) => bands.map((b) => `<div class="tl_band ${b.tone}" style="--r:${b.row}" data-tl-job="${esc(b.id)}" data-from="${b.from}" data-to="${b.to}" tabindex="0" role="img" data-tl-tip="${esc(b.tip)}" aria-label="${esc(b.tip)}"><i class="tl_bar"></i>${b.from === "edge" ? "" : '<i class="tl_cap l"></i>'}<i class="tl_cap r"></i>${b.gaps.map(([g1, g2]) => `<i class="tl_gap" data-from="${g1}" data-to="${g2}"></i>`).join("")}<small>${esc(b.text)}</small></div>`).join("");
/* rows: what the search and filters leave, newest first. reportOf: a course's report, for a run that checked it
   without filing anything itself (a run carries report_id only when it filed). statusOf: a report's status, for a
   run that does not carry report_status. opts: { active, all, now } for the task bands. */
function timelineHtml(rows, reportOf, statusOf = newestReportStatus(rows), opts = {}) {
  const asc = [...mergeStops(rows)].sort((a, b) => a.at - b.at), last = asc[asc.length - 1], today = dayOf(Date.now() / 1000);
  const bands = timelineBands(asc, opts), bandRows = bands.reduce((n, b) => Math.max(n, b.row + 1), 0);
  const parts = [];
  let day = "", turn = 0, i = -1;
  for (const e of asc) {
    i++;
    if (dayOf(e.at) !== day) {
      day = dayOf(e.at);
      parts.push(`<span class="tl_day"><i></i><small>${day === today ? "今天" : shortTime(e.at).slice(0, 5)}</small></span>`);
    }
    const tone = toneOf(e), tip = tipOf(e), job = nodeJob(e);
    // Anything about a report opens it; a plain run and an action just show their line.
    const report = e.type === "action" ? "" : e.type === "report" ? e.report_id || "" : e.report_id || (e.checks ? reportOf(e) : "");
    const fsm = e.type === "run" && e.report_id ? fsmHtml(typeof e.report_status === "string" ? e.report_status : statusOf(e.report_id)) : "";
    parts.push(`<button type="button" class="tl_ms ${turn++ % 2 ? "down" : "up"} ${tone}${e === last ? " latest" : ""}" data-tl-tip="${esc(tip)}" aria-label="${esc(tip)}" data-tl-i="${i}"${job ? ` data-tl-job="${esc(job)}"` : ""}${
      report ? ` data-timeline-report="${esc(report)}" data-course="${esc(e.course_name)}"` : ""}>
      <span class="tl_label"><small>${shortTime(e.at)}</small><b>${esc(subjectOf(e))}</b><span class="tl_out"><em>${esc(outcomeOf(e))}</em>${fsm}</span></span><i class="tl_stem"></i><i class="tl_dot"></i></button>`);
  }
  return `<div class="tl" style="--rows:${bandRows}"><div class="tl_scroll"><div class="tl_track"><i class="tl_line"></i>${parts.join("")}<span class="tl_now"><i></i><small>现在</small></span><div class="tl_bands">${bandHtml(bands)}</div></div></div>
    <div class="legend tl_legend">${["ok", "warn", "err", "pass"].map((k) => `<span><i class="tl_key ${k}"></i>${TONE_WORD[k]}</span>`).join("")}</div></div>`;
}
/* The brackets are placed once the nodes are on the page: x comes from where the nodes really sit. Every x the
   brackets and their gaps point at is read once into a map first, then all the styles are written, so a long line
   costs one layout instead of one per bracket. */
function layoutBands(scroller) {
  const track = $(".tl_track", scroller);
  if (!track) return;
  clearLit(scroller.closest?.(".tl") || scroller);  // the line was drawn anew: nothing is lit on it, nor dimmed
  const base = track.getBoundingClientRect().left;
  const middle = (el) => { const r = ($(".tl_dot", el) || el).getBoundingClientRect(); return r.left - base + r.width / 2; };
  const nodes = new Map([...track.querySelectorAll("[data-tl-i]")].map((el) => [el.dataset.tlI, el]));
  const nowDot = $(".tl_now i", track);
  const bands = [...track.querySelectorAll(".tl_band")];
  const keys = new Set(["edge", "now"]);
  for (const band of bands) {
    keys.add(band.dataset.from); keys.add(band.dataset.to);
    for (const gap of band.querySelectorAll(".tl_gap")) { keys.add(gap.dataset.from); keys.add(gap.dataset.to); }
  }
  // Reads only from here to the end of this statement.
  const x = new Map([...keys].map((key) => [key, key === "edge" ? 0 : key === "now" ? (nowDot ? middle(nowDot) : track.scrollWidth)
    : (nodes.has(key) ? middle(nodes.get(key)) : null)]));
  for (const band of bands) {
    const a = x.get(band.dataset.from), b = x.get(band.dataset.to);
    if (a === null || b === null || b <= a) { band.hidden = true; continue; }
    band.hidden = false;
    band.style.left = `${a}px`;
    band.style.width = `${b - a}px`;
    for (const gap of band.querySelectorAll(".tl_gap")) {
      const g1 = x.get(gap.dataset.from), g2 = x.get(gap.dataset.to);
      if (g1 === null || g2 === null || g2 <= g1) { gap.hidden = true; continue; }
      gap.hidden = false;
      gap.style.left = `${g1 - a}px`;
      gap.style.width = `${g2 - g1}px`;
    }
  }
  placeBandWords(scroller);
}
/* 括号上的字跟着可视区域走: the word sits in the middle of the part of its bracket that is on screen, so a long
   bracket still says what it is while it is scrolled; when that part is too narrow for the word, the word hugs the
   left end of it. Reads first, then writes, as in layoutBands. */
function placeBandWords(scroller) {
  const track = $(".tl_track", scroller);
  if (!track) return;
  const view = scroller.getBoundingClientRect(), reads = [];
  for (const band of track.querySelectorAll(".tl_band")) {
    const word = $("small", band);
    if (band.hidden || !word) continue;
    const r = band.getBoundingClientRect();
    reads.push([word, r.left, r.right, word.getBoundingClientRect().width]);
  }
  for (const [word, left, right, width] of reads) {
    const from = Math.max(left, view.left), to = Math.min(right, view.right);
    if (to <= from) continue;  // off screen: it will be placed when it scrolls in
    const x = Math.max(from, Math.min(to - width, (from + to) / 2 - width / 2));
    word.style.left = `${x - left}px`;
  }
}
// Lighting one task: all of its nodes and its bracket together, the rest of the line a little dimmer.
let tlLit = "";
function lightTimeline(jobId, root = $(".tl")) {
  if (!root || jobId === tlLit) return;
  tlLit = jobId;
  root.classList.toggle("has_job", Boolean(jobId));
  for (const el of root.querySelectorAll("[data-tl-job]")) el.classList.toggle("tl_on", Boolean(jobId) && el.dataset.tlJob === jobId);
}
// The line was drawn anew: nothing is lit on it yet, so the dimming goes too (lightTimeline("") alone would be
// turned away as "already lit nothing").
function clearLit(root = $(".tl")) {
  tlLit = "";
  if (!root) return;
  root.classList.remove("has_job");
  for (const el of root.querySelectorAll("[data-tl-job]")) el.classList.remove("tl_on");
}
// A burst of resizes or scrolls costs one layout: they wait for the next frame.
let tlFrame = 0;
function nextFrame(fn) {
  if (tlFrame) return;
  tlFrame = requestAnimationFrame(() => { tlFrame = 0; fn(); });
}
addEventListener("resize", () => nextFrame(() => { const scroller = $(".tl_scroll"); if (scroller) layoutBands(scroller); }));
document.addEventListener("scroll", (event) => {
  if (event.target?.closest?.(".tl_scroll")) nextFrame(() => { const scroller = $(".tl_scroll"); if (scroller) placeBandWords(scroller); });
}, true);
/* Drawn in like the rest of Studia: the line is swept out left to right across what is in view, and each node in
   view is inked as it passes (its dot pressed in, the stem drawn, the label filled from the left). Hundreds of
   nodes stay cheap: only the ones on screen are animated, the rest are simply there. */
function drawTimeline(scroller, delay) {
  const box = scroller.getBoundingClientRect(), span = 640, line = $(".tl_line", scroller);
  if (line) {
    line.style.transformOrigin = `${scroller.scrollLeft - line.offsetLeft}px 50%`;
    moves(line, [{ transform: "scaleX(0)" }, { transform: "none" }], { duration: span + 260, easing: EASE_IO, delay, fill: "backwards" });
  }
  const press = [{ transform: "scale(0)" }, { transform: "none" }], drawn = [{ transform: "scaleY(0)" }, { transform: "none" }];
  const ink = (el, frames, options) => el && moves(el, frames, { duration: 420, easing: EASE_IO, fill: "backwards", ...options });
  for (const el of scroller.querySelectorAll(".tl_day, .tl_ms, .tl_now")) {
    const x = (el.getBoundingClientRect().left - box.left) / box.width;
    if (x < -0.1 || x > 1) continue;
    const at = delay + Math.max(0, x) * span;
    if (el.matches(".tl_day")) ink(el.querySelector("i"), drawn, { delay: at });
    else ink(el.querySelector(".tl_dot") || el.querySelector("i"), press, { delay: at });
    ink(el.querySelector(".tl_stem"), drawn, { delay: at + 70 });
    ink(el.querySelector(".tl_label") || el.querySelector("small"), filled(-1), { duration: 480, delay: at + 120 });
  }
  // A bracket is drawn from left to right, its caps and its word following.
  for (const el of scroller.querySelectorAll(".tl_band")) {
    const x = (el.getBoundingClientRect().left - box.left) / box.width;
    if (x < -0.1 || x > 1) continue;
    const at = delay + Math.max(0, x) * span + 120;
    ink(el.querySelector(".tl_bar"), [{ transform: "scaleX(0)" }, { transform: "none" }], { duration: 520, delay: at });
    for (const cap of el.querySelectorAll(".tl_cap")) ink(cap, drawn, { delay: at + 80 });
    ink(el.querySelector("small"), filled(-1), { duration: 480, delay: at + 200 });
  }
}
// Hovering or focusing a dot or a milestone shows its one line, on the far side of the line from the label.
const tlTip = document.body.appendChild(Object.assign(document.createElement("div"), { className: "tip tl_tip" }));
tlTip.setAttribute("aria-hidden", "true");
function showTlTip(el) {
  if (!el?.dataset.tlTip) { tlTip.classList.remove("show"); return; }
  const [head, ...rest] = el.dataset.tlTip.split(" · ");
  tlTip.innerHTML = `<b>${esc(head)}</b>${rest.length ? ` · ${esc(rest.join(" · "))}` : ""}`;
  const r = ($(".tl_dot", el) || el).getBoundingClientRect(), above = el.matches(".tl_ms.down");
  tlTip.style.left = `${Math.max(8, Math.min(innerWidth - tlTip.offsetWidth - 8, r.left + r.width / 2 - 16))}px`;
  tlTip.style.top = `${above ? r.top - tlTip.offsetHeight - 10 : r.bottom + 10}px`;
  tlTip.classList.add("show");
}
const tlJobOf = (event) => event.target.closest?.("[data-tl-job]")?.dataset.tlJob || "";
document.addEventListener("mouseover", (event) => { showTlTip(event.target.closest?.("[data-tl-tip]")); lightTimeline(tlJobOf(event)); });
document.addEventListener("focusin", (event) => { showTlTip(event.target.closest?.("[data-tl-tip]")); lightTimeline(tlJobOf(event)); });
document.addEventListener("focusout", () => { tlTip.classList.remove("show"); lightTimeline(""); });
document.addEventListener("scroll", () => tlTip.classList.remove("show"), true);
addEventListener("hashchange", () => tlTip.classList.remove("show"));
let tlDraw = false;  // the range just changed: draw the line in again
// "13:14:05": the lines of one run sit within a day.
const clock = (t) => {
  const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");
  return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
};
// A run's lines in order; where a long run had its middle dropped, a line says how many.
function trailRows(run) {
  const rows = (run.trail || []).map((l) => ({ time: l.t ? clock(l.t) : "", level: l.level, text: l.text }));
  if (run.cut) rows.splice(run.cut_at || 60, 0, { time: "", level: "", text: `… 中间省略 ${run.cut} 行` });
  return rows;
}
function runMarkdown(runs) {
  if (runs === null) return "\n\n#### 运行日志读取失败，请重新复制诊断";
  const run = runs?.[0];
  if (!run?.trail?.length && !run?.previous_submission?.trail?.length) return "";
  const head = [run.username, shortTime(run.started || run.at), run.job_title, STATE_WORD[run.state] || run.state].filter(Boolean).join(" · ");
  const lines = (entry) => trailRows(entry).map((l) => `- ${l.time ? `[${l.time}] ` : ""}${l.text}`).join("\n");
  const previous = run.previous_submission;
  const history = previous?.trail?.length
    ? `\n\n#### 上次交卷记录（${shortTime(previous.at)}）\n${lines(previous)}` : "";
  return `\n\n#### 最近一次运行（${head}）\n${lines(run)}${history}`;
}
function lastReplay(report) {
  return [...(report.timeline || [])].reverse().find((e) => ["replay_ok", "replay_failed", "replay_wait"].includes(e.event));
}
function replayMarkdown(report) {
  const last = lastReplay(report);
  const result = last ? [shortTime(last.at), last.job_id,
    last.event === "replay_ok" ? "已完成" : last.event === "replay_wait" ? "等待重新采集" : "未完成"].filter(Boolean).join(" · ") : "";
  const task = last ? `\n\n#### 最近一次管理员回放（${result}）${last.note ? `\n- ${last.note}` : ""}` : "";
  const papers = report.replay?.papers;
  if (!papers?.length) return task;
  return task + `\n\n#### 题目回放（当前代码）\n${papers.map((p) => `- ${p.name}${p.kind ? `（${p.kind}）` : ""}：${p.ok}/${p.total} 题能解析${
    (p.failed || []).length ? "；" + p.failed.slice(0, 10).map((f) => `第 ${f.no} 题 ${f.error}`).join("；") : ""}`).join("\n")}`;
}
// Safari lets a page write the clipboard only during the click: hand it the text while it is still being read.
function copyText(text) {
  if (window.ClipboardItem && navigator.clipboard?.write) {
    try {
      return navigator.clipboard.write([new ClipboardItem({ "text/plain": text.then((t) => new Blob([t], { type: "text/plain" })) })])
        .catch(() => text.then((t) => navigator.clipboard.writeText(t)));
    } catch { /* an older ClipboardItem without promises: write it once read */ }
  }
  return text.then((t) => navigator.clipboard.writeText(t));
}

const ADMIN_TABS = [["people", "用户"], ["timeline", "时间线"], ["invites", "邀请码"], ["reports", "适配上报"], ["oauth", "OAuth"], ["site", "站点"], ["logs", "日志"]];
/* 用户 and 邀请码 grow with the site, so each is a list that pages, filters and searches. What a list is
   showing stays while the console is open; the page size is remembered in the browser. */
const PAGE_SIZES = [10, 20, 50, 100];
let adminData = null;  // the lists last read, so searching, filtering and paging redraw without asking again
const adminCache = {};  // each tab's lists as last read: a tab opened again shows them at once, then reads them anew
// facets: the options picked per filter; open: the filter whose menu shows, with facetQ typed in its box.
const adminList = (kind) => (state.adminLists[kind] ||= { q: "", page: 1, facets: {}, open: null, facetQ: "" });
const pageSize = (kind) => { const n = store.get("studia-admin-size", {})[kind]; return PAGE_SIZES.includes(n) ? n : PAGE_SIZES[0]; };
function pageOf(kind, rows) {
  const list = adminList(kind), size = pageSize(kind);
  list.page = Math.min(Math.max(1, list.page), Math.max(1, Math.ceil(rows.length / size)));
  return rows.slice((list.page - 1) * size, list.page * size);
}
/* Filters as in a data table: each is a ⊕ button whose menu ticks any of its options (any of them matches; every
   filter must). facets: [key, label, [[value, label, test(row)]]]. Each option counts the rows it would leave,
   given the search and the other filters. */
function facetFilter(kind, rows, facets) {
  const chosen = adminList(kind).facets;
  const pass = (row, skip) => facets.every(([key, , options]) => key === skip || !chosen[key]?.length
    || options.some(([value, , test]) => chosen[key].includes(value) && test(row)));
  const counts = Object.fromEntries(facets.map(([key, , options]) =>
    [key, Object.fromEntries(options.map(([value, , test]) => [value, rows.filter((row) => pass(row, key) && test(row)).length]))]));
  return { rows: rows.filter((row) => pass(row)), counts };
}
function listTools(kind, placeholder, facets, counts, extra = "") {
  const list = adminList(kind);
  const buttons = facets.map(([key, label, options]) => {
    const picked = options.filter(([value]) => list.facets[key]?.includes(value)), open = list.open === key;
    const q = open ? list.facetQ.trim().toLowerCase() : "";
    const shown = options.filter(([, name]) => !q || name.toLowerCase().includes(q));
    return `<div class="facet"><button class="facet_btn" data-facet="${key}" aria-haspopup="listbox" aria-expanded="${open}">${ICON.plusCircle}${label}${picked.length
        ? `<span class="facet_sep"></span>${picked.length > 2 ? `<span class="pill">已选 ${picked.length} 项</span>` : picked.map(([, name]) => `<span class="pill">${esc(name)}</span>`).join("")}` : ""}</button>
      ${open ? `<div class="facet_pop"><label class="facet_find">${ICON.find}<input data-facet-search value="${esc(list.facetQ)}" placeholder="${label}" autocomplete="off" spellcheck="false"></label>
        <div class="facet_opts" role="listbox" aria-multiselectable="true" aria-label="${label}">${shown.map(([value, name]) =>
          `<button class="facet_opt" role="option" data-facet-opt="${esc(value)}" aria-selected="${picked.some(([v]) => v === value)}"><span class="facet_tick"></span><span class="grow" title="${esc(name)}">${esc(name)}</span><span class="n">${counts[key][value]}</span></button>`).join("")
          || '<div class="facet_none">没有匹配的选项</div>'}</div>
        ${picked.length ? '<button class="facet_clear" data-facet-clear>清除筛选</button>' : ""}</div>` : ""}</div>`;
  }).join("");
  const any = facets.some(([key]) => list.facets[key]?.length);
  return `<div class="list_tools"><input class="row_input" type="search" data-list-search value="${esc(list.q)}" placeholder="${placeholder}" autocomplete="off" autocapitalize="off" spellcheck="false">
    ${buttons}${any ? '<button class="facet_reset" data-facet-reset>重置<span aria-hidden="true">×</span></button>' : ""}${extra}</div>`;
}
// A filter menu closes on a click outside it, or on Esc.
function closeFacet(event) {
  const list = state.view === "#/admin" ? state.adminLists[state.adminTab] : null;
  if (!list?.open || (event.type === "click" ? event.target.closest?.(".facet") : event.key !== "Escape")) return;
  const key = list.open;
  list.open = null;
  VIEWS.admin("local", state.adminTab);
  if (event.type === "keydown") $(`[data-facet="${key}"]`, page)?.focus();
}
  // before the click's own handler repaints the page

// Lists that fit the smallest page need no bar.
function pagerHtml(kind, total, unit) {
  if (total <= PAGE_SIZES[0]) return "";
  const list = adminList(kind), size = pageSize(kind), pages = Math.ceil(total / size), from = (list.page - 1) * size;
  return `<div class="pager"><span>${from + 1}–${Math.min(from + size, total)}，共 ${total} ${unit}</span>
    <label class="pager_size">每页<select data-list-size>${PAGE_SIZES.map((n) => `<option value="${n}" ${n === size ? "selected" : ""}>${n}</option>`).join("")}</select></label>
    <span class="pager_nav"><button class="btn small" data-list-page="${list.page - 1}" ${list.page <= 1 ? "disabled" : ""}>上一页</button>
      <span class="mono">${list.page} / ${pages}</span>
      <button class="btn small" data-list-page="${list.page + 1}" ${list.page >= pages ? "disabled" : ""}>下一页</button></span></div>`;
}
// 适配上报 carries how many reports wait for a first look (待处理), the way 任务 · 全站 carries its jobs.
const tabLabel = (k, label) => (k === "reports" && state.openReports ? `${label}<span class="n">${state.openReports}</span>` : label);
const adminHead = (active) => pageHead("管理后台", "", "#/admin", ADMIN_TABS.map(([k, label]) => [k, tabLabel(k, label)]), active);
// The open_reports event: a new report on the 适配上报 tab reads the list again (not while a note is being typed);
// otherwise only the number changes.
function reportCount(count) {
  const more = count > state.openReports;
  state.openReports = count;
  if (state.view !== "#/admin") return;
  if (more && state.adminTab === "reports" && adminData?.tab === "reports" && !state.reportNote) { VIEWS.admin(true, "reports"); return; }
  const tab = page.querySelector(':scope > .tabs [data-go="#/admin/reports"]');
  if (tab) tab.innerHTML = tabLabel("reports", "适配上报");
}
function pageHead(title, sub, base, tabs, active) {
  return `<h1 class="title">${title}</h1>${sub ? `<p class="sub">${sub}</p>` : ""}
    <div class="tabs" role="tablist">${tabs.map(([k, label]) => `<button class="tab" role="tab" aria-selected="${k === active}" data-go="${base}/${k}">${label}</button>`).join("")}</div>`;
}

let stepTimer = 0;  // the site speed is saved once the taps stop
async function adminView(refresh = false, tab = state.adminTab) {
  tab = ADMIN_TABS.some(([k]) => k === tab) ? tab : "people";
  state.adminTab = tab;
  const head = adminHead(tab);
  // Show the tab at once: its lists as last read if it was open before (read again below), or a placeholder they fill.
  // Switching tabs inside the console swaps the content in place; arriving from elsewhere animates.
  const inConsole = state.view === "#/admin" && Boolean(page.querySelector('[data-go^="#/admin/"]'));
  const cached = !refresh && adminCache[tab];
  if (!refresh) {
    for (const list of Object.values(state.adminLists)) list.open = null;  // arriving: no filter menu left open
    if (!cached) {
      setQuiet(inConsole);
      setPage(`${head}<div class="empty loading">正在读取…</div>`);
      setQuiet(false);
    }
  }
  const need = { people: ["users"], timeline: ["timeline"], invites: ["invites", "users"], reports: ["reports"], oauth: ["settings"], site: ["settings", "memory"], logs: [] }[tab];
  let data;
  // "local": the same lists drawn again (a search, a filter, another page), without reading them again.
  if (refresh === "local" && adminData?.tab === tab) data = adminData.data;
  else if (cached) data = cached;
  else {
    try { data = Object.fromEntries(await Promise.all(need.map(async (x) => [x, await api(`/api/admin/${x}`)]))); }
    catch (error) { if (!refresh) setPage(`${head}<div class="empty">${esc(error.message)}</div>`); return; }
    adminCache[tab] = data;
    if (data.reports) state.openReports = (data.reports.reports || []).filter((r) => r.status === "open").length;
  }
  adminData = { tab, data };
  if (state.view !== "#/admin" || state.adminTab !== tab) return;
  const users = data.users?.users || [];
  let body = "";
  if (tab === "people") {
    const list = adminList("people"), q = list.q.trim().toLowerCase();
    // Busy people first, then whoever was around last; stopped accounts at the end.
    const rank = (u) => (u.disabled ? 2 : u.jobs?.length ? 0 : 1);
    const seen = (u) => u.last_login || u.created || 0;
    const running = (u) => u.jobs?.some((j) => j.state === "running"), queued = (u) => !running(u) && u.jobs?.some((j) => j.state === "queued");
    const FACETS = [
      ["status", "状态", [["on", "已启用", (u) => !u.disabled], ["off", "已停用", (u) => u.disabled]]],
      ["role", "角色", [["admin", "管理员", (u) => u.role === "admin"], ["user", "普通用户", (u) => u.role !== "admin"]]],
      ["jobs", "任务", [["running", "学习中", running], ["queued", "排队中", queued],
        ["paused", "已暂停", (u) => u.jobs?.length > 0 && !running(u) && !queued(u)], ["none", "没有任务", (u) => !u.jobs?.length]]],
    ];
    const found = users.filter((u) => !q || `${u.username} ${u.email || ""} ${u.linuxdo?.username || ""}`.toLowerCase().includes(q))
      .sort((a, b) => rank(a) - rank(b) || seen(b) - seen(a));
    const { rows, counts } = facetFilter("people", found, FACETS);
    const userRow = (u) => `<div class="model user_row ${state.adminOpen === u.id ? "open" : ""}" data-key="${esc(u.id)}" data-user-row="${esc(u.id)}">
          <span class="avatar big">${esc(u.username.slice(0, 1).toUpperCase())}</span>
          <span class="m1"><b>${esc(u.username)}</b>${u.role === "admin" ? '<span class="pill blue">管理员</span>' : ""}${u.disabled ? '<span class="pill red">已停用</span>' : ""}${u.max_jobs ? `<span class="pill">同时 ${u.max_jobs} 个</span>` : ""}
          <small class="sans">${u.jobs?.some((j) => j.state === "running") ? "学习中" : u.jobs?.some((j) => j.state === "queued") ? "排队中" : u.jobs?.length ? "已暂停" : u.last_login ? `上次在线 ${ago(u.last_login)}` : "未登录过"}${u.email ? ` · ${esc(u.email)}` : ""}${u.linuxdo ? ` · Linux DO @${esc(u.linuxdo.username || u.linuxdo.id)}${u.linuxdo.trust_level != null ? ` (${u.linuxdo.trust_level} 级)` : ""}` : ""}</small></span>
          <button class="btn small row_more" data-user-more="${esc(u.id)}" aria-expanded="${state.adminOpen === u.id}">管理</button>
          <span class="row_btns">${u.jobs?.length ? `<button class="btn small danger" data-stop-user="${u.id}" data-confirm="确认全部停止">停止全部任务</button>` : ""}
            <button class="btn small" data-row-edit="limit" data-uid="${u.id}">任务上限</button>
            <button class="btn small" data-row-edit="password" data-uid="${u.id}">${u.has_password === false ? "设置密码" : "重置密码"}</button>
            ${u.id === session.user.id ? "" : u.disabled ? `<button class="btn small" data-enable="${u.id}">启用</button>` : `<button class="btn small danger" data-disable="${u.id}" data-confirm="确认停用">停用</button>`}</span></div>`;
    body = `${listTools("people", "搜索用户", FACETS, counts)}
      <div class="models">${pageOf("people", rows).map(userRow).join("")
        || `<div class="model plain"><span class="m1"><small class="sans">${users.length ? "没有符合条件的用户" : "还没有用户"}</small></span></div>`}</div>
      ${pagerHtml("people", rows.length, "人")}`;
  } else if (tab === "invites") {
    const list = adminList("invites"), q = list.q.trim().toLowerCase();
    const invites = data.invites.invites;
    const nameOf = (uid) => users.find((u) => u.id === uid)?.username || "—";
    const inviteState = { open: ["blue", "可用"], used: ["", "已使用"], expired: ["", "已过期"] };
    // A code is found with or without its dashes, or by the person who signed up with it.
    const found = invites.filter((i) => !q || `${i.code} ${i.code.replace(/-/g, "")} ${i.used_by ? nameOf(i.used_by) : ""}`.toLowerCase().includes(q));
    const FACETS = [
      ["state", "状态", [["open", "可用"], ["used", "已使用"], ["expired", "已过期"]].map(([k, name]) => [k, name, (i) => i.state === k])],
    ];
    const { rows, counts } = facetFilter("invites", found, FACETS);
    const inviteRow = (i) => `<div class="model plain invite_row" data-key="${esc(i.code)}"><span class="m1"><b><code>${esc(i.code)}</code></b><span class="pill ${inviteState[i.state][0]}">${inviteState[i.state][1]}</span>
          <small class="sans">${i.used_by ? `${esc(nameOf(i.used_by))} 已注册` : `创建于 ${ago(i.created)} · ${new Date(i.expires * 1000).toLocaleDateString()} 过期`}</small></span>
        <span class="row_btns">${i.state === "open" ? `<button class="btn small" data-copy="${esc(i.code)}">复制</button><button class="btn small danger" data-revoke="${esc(i.code)}" data-confirm="确认作废">作废</button>` : ""}</span></div>`;
    const reg = data.invites.registration, idle = !reg ? "" : !reg.open ? "注册已关闭，邀请码用不上" : reg.invite ? "" : "注册不需要邀请码";
    body = `${listTools("invites", "搜索邀请码或注册的用户", FACETS, counts, '<button class="btn small primary" data-invite>生成邀请码</button>')}
      ${idle ? `<p class="list_note">${idle}<button class="link" data-go="#/admin/site">去设置</button></p>` : ""}
      <div class="models">${pageOf("invites", rows).map(inviteRow).join("")
        || `<div class="model plain"><span class="m1"><small class="sans">${invites.length ? "没有符合条件的邀请码" : "还没有邀请码"}</small></span></div>`}</div>
      ${pagerHtml("invites", rows.length, "个")}`;
  } else if (tab === "timeline") {
    const list = adminList("timeline"), q = list.q.trim().toLowerCase();
    // A run that filed a report and the report's 发现问题 / 又出现 are one moment: the run's milestone says it once.
    const filed = new Map();
    for (const e of data.timeline?.events || []) if (e.type === "run" && e.report_id) filed.set(e.report_id, [...(filed.get(e.report_id) || []), e.at]);
    const events = mergeStops((data.timeline?.events || []).filter((e) => !(e.type === "report" && ["found", "regressed"].includes(e.event)
      && filed.get(e.report_id)?.some((at) => Math.abs(at - e.at) < 120))));
    const days = TL_RANGES.some(([n]) => n === state.timelineRange) ? state.timelineRange : 7;
    const from = new Date(); from.setHours(0, 0, 0, 0); from.setDate(from.getDate() - (days - 1));
    const FACETS = timelineFacets(events);
    const found = events.filter((e) => e.at >= from.getTime() / 1000 && (!q || timelineText(e).includes(q)));
    const { rows, counts } = facetFilter("timeline", found, FACETS);
    const reports = new Map(events.filter((e) => e.report_id).map((e) => [`${e.platform}|${e.course_id}`, e.report_id]));
    const range = `<div class="tabs seg tl_range" role="radiogroup" aria-label="时间范围">${TL_RANGES.map(([n, word]) =>
      `<button class="tab" role="radio" aria-checked="${n === days}" data-tl-range="${n}">${word}</button>`).join("")}</div>`;
    const filtered = q || Object.values(list.facets).some((v) => v?.length);
    body = `${listTools("timeline", "搜索成员或课程", FACETS, counts, range)}
      ${rows.length ? timelineHtml(rows, (e) => reports.get(`${e.platform}|${e.course_id}`) || "", newestReportStatus(data.timeline?.events || []),
        { active: data.timeline?.active || [], all: found, since: from.getTime() / 1000 })
        : `<div class="models"><div class="model plain"><span class="m1"><small class="sans">${!events.length ? `最近 ${data.timeline?.days || 30} 天没有记录`
          : filtered ? "没有符合条件的记录" : "这段时间没有记录"}</small></span></div></div>`}`;
  } else if (tab === "reports") {
    const list = adminList("reports"), q = list.q.trim().toLowerCase();
    const reports = data.reports?.reports || [];
    const gaps = data.reports?.gaps || [];
    const enabled = data.reports?.enabled !== false;
    const STATUS_META = Object.fromEntries(Object.entries(ADAPT_STATUS).map(([k, [, word]]) => [k, [{ open: "wait", fixing: "blue" }[k] || "", word]]));
    const TIMELINE_WORD = { open: "发现", fixing: "处理中", resolved: "已修好", ignored: "不支持" };
    const PLAT_NAME = { mooc: "智慧职教", zhs: "智慧树", zyk: "资源库", cx: "学习通" };
    const gapTagOf = (platform, item) => `${platform}|${item?.kind || item?.code || "job_error"}`;
    const gapOptions = [];
    const seenGap = new Set();
    for (const g of gaps) {
      const tag = gapTagOf(g.platform, g);
      if (seenGap.has(tag)) continue;
      seenGap.add(tag);
      const name = `${PLAT_NAME[g.platform] || g.platform} · ${g.kind || g.label || g.code}`;
      gapOptions.push([tag, name, (r) => ((r.payload?.items) || []).some((it) => gapTagOf(r.platform, it) === tag)]);
    }
    for (const r of reports) {
      for (const it of r.payload?.items || []) {
        const tag = gapTagOf(r.platform, it);
        if (seenGap.has(tag)) continue;
        seenGap.add(tag);
        const name = `${PLAT_NAME[r.platform] || r.platform} · ${it.kind || it.label || it.code}`;
        gapOptions.push([tag, name, (row) => ((row.payload?.items) || []).some((x) => gapTagOf(row.platform, x) === tag)]);
      }
    }
    const FACETS = [
      ["status", "状态", Object.keys(ADAPT_STATUS).map((k) => [k, ADAPT_STATUS[k][1]]).map(([k, name]) => [k, name, (r) => r.status === k])],
      ...(gapOptions.length ? [["gap", "缺口", gapOptions]] : []),
      ["platform", "平台", PLATFORM_FACET.map(([k, name]) => [k, name, (r) => (OLD_PLATFORM[r.platform] || r.platform) === k])],
      ["job", "任务", [["study", "自动学习", (r) => r.job_kind === "study"], ["answer", "AI 答题", (r) => r.job_kind === "answer"],
        ["other", "其他", (r) => r.job_kind !== "study" && r.job_kind !== "answer"]]],
    ];
    const matchText = (r) => [
      r.course_name, r.course_id, r.course_type, r.course_kind, r.headline, r.platform, PLAT_NAME[r.platform],
      ...(r.reporters || []).map((x) => `${x.username} ${x.note || ""}`),
      ...((r.payload?.items) || []).map((x) => `${x.label} ${x.name} ${x.kind} ${x.detail} ${x.fields} ${x.reason_key || ""} ${issueEvidenceLine(x.evidence)}`),
    ].join(" ").toLowerCase();
    const found = reports.filter((r) => !q || matchText(r).includes(q));
    const { rows, counts } = facetFilter("reports", found, FACETS);
    const reportDetail = (r) => {
      const p = r.payload || {};
      const items = p.items || [];
      const shares = p.shares ? Object.entries(p.shares).filter(([, v]) => v > 0).map(([k, v]) => `${SHARE_LABEL[k] || k} ${v} 分`).join(" · ") : "";
      const metaLine = [
        `平台：${PLAT_NAME[r.platform] || r.platform}`,
        r.course_type ? `课型：${r.course_type}` : (r.course_kind ? `课型：${r.course_kind}` : ""),
        r.course_id ? `课程 ID：${r.course_id}` : "",
        p.progress != null ? `进度：${p.progress}%` : "",
        shares ? `考核：${shares}` : "",
      ].filter(Boolean).join(" · ");
      // 回放: run what the report kept (its papers, its unknown units) as the admin's own task, on a stand-in platform;
      // the line says what there is and how the latest 回放 went (web/hosting.py start_replay, record_replay).
      const can = r.replayable || {}, kept = r.replay?.papers?.length;
      const last = lastReplay(r);
      const what = [can.answer ? `${can.answer} 份试卷` : "", can.study ? `${can.study} 个资源` : ""].filter(Boolean).join(" · ");
      const replayHtml = can.answer || can.study || kept ? `<div class="report_subhead report_subhead_bar">回放<span class="grow"></span>
          ${can.answer ? `<button class="btn small" data-replay-kind="answer" data-replay-report="${esc(r.id)}">回放答题</button>` : ""}
          ${can.study ? `<button class="btn small" data-replay-kind="study" data-replay-report="${esc(r.id)}">回放学习</button>` : ""}
          ${kept ? `<button class="btn small" data-report-questions="${esc(r.id)}">下载题目</button>` : ""}</div>
        <div class="report_people"><div class="report_person"><span class="sub">${esc(what || "存下的题目还不能回放")}</span>
          ${last ? `<span class="grow"></span><span class="when">${ago(last.at)}</span>
            <span class="pill ${last.event === "replay_ok" ? "blue" : last.event === "replay_wait" ? "" : "wait"}">${last.event === "replay_ok" ? "跑完了" : last.event === "replay_wait" ? "等重新采集" : "没跑完"}</span>
            ${last.note ? `<span class="report_fail">${esc(last.note)}</span>` : ""}` : ""}</div></div>` : "";
      const memberNote = r.status === "ignored" ? [...(r.timeline || [])].reverse().find((e) => e.status === "ignored")?.note || "" : "";
      const noteForm = state.reportNote === r.id ? `<form class="report_note" data-report-note="${esc(r.id)}">
          <input class="row_input" name="note" maxlength="120" required autocomplete="off" value="${esc(memberNote)}"
            placeholder="告诉成员怎么办，比如：附件作业需要在平台上传文件" aria-label="给成员的说明">
          <button class="btn small primary">${r.status === "ignored" ? "保存说明" : "设为不支持"}</button>
          <button type="button" class="btn small" data-report-note-cancel>取消</button></form>`
        : memberNote ? `<p class="report_member_note">给成员的说明：${esc(memberNote)}<button class="link" data-report-note-edit="${esc(r.id)}">修改</button></p>` : "";
      return `<div class="report_detail" data-report-detail="${esc(r.id)}">
        <div class="report_meta">${esc(metaLine)}<button class="link report_timeline_link" data-timeline-course="${esc(r.course_name)}">看这门课的时间线</button></div>
        <div class="report_subhead">问题（${items.length}）</div>
        <div class="issue_list">${items.map((it, i) => `<div class="issue_item">
          <div class="issue_item_head"><span class="pill ${ISSUE_PILL[it.bucket] || ""}">${esc(it.label || it.code)}</span>
            <b>${esc(it.name || "未命名")}</b>${it.kind ? `<code class="issue_kind">${esc(it.kind)}</code>` : ""}
            <span class="grow"></span>${checkPill(it.check)}</div>
          ${it.detail ? `<p class="issue_desc">${esc(it.detail)}</p>` : ""}
          ${it.fields ? `<code class="issue_fields">${esc(it.fields)}</code>` : ""}
          ${issueEvidenceHtml(it.evidence, `${r.id}:${i}`)}</div>`).join("") || '<p class="issue_desc">无条目明细</p>'}</div>
        ${replayHtml}
        ${(r.reporters || []).length ? `<div class="report_subhead">成员（${r.reporter_count} 人 · ${r.report_count} 次）</div>
          <div class="report_people">${r.reporters.slice(0, 10).map((u) => `<div class="report_person"><b>${esc(u.username)}</b>
            ${u.count > 1 ? `<span class="when">${u.count} 次</span>` : ""}
            <span class="when">${u.at ? ago(u.at) : ""}</span>${u.note ? `<span class="report_note">${esc(u.note)}</span>` : ""}</div>`).join("")}</div>` : ""}
        ${noteForm}
        <div class="report_actions">
          <div class="tabs seg report_status" role="radiogroup" aria-label="处理状态">${["open", "fixing", "resolved", "ignored"].map((k) =>
            `<button class="tab" role="radio" aria-checked="${r.status === k}" data-report-status="${esc(r.id)}" data-to-status="${k}">${STATUS_META[k][1]}</button>`).join("")}</div>
          <span class="grow"></span>
          <button class="btn small" data-report-copy="${esc(r.id)}">复制诊断</button>
          <button class="btn small danger" data-report-delete="${esc(r.id)}" data-confirm="确认删除">删除</button>
        </div></div>`;
    };
    const reportRow = (r) => {
      const open = state.reportOpen === r.id;
      const [pillCls, pillWord] = STATUS_META[r.status] || ["", r.status];
      return `<div class="report_entry ${open ? "open" : ""}" data-key="${esc(r.id)}">
        <div class="model report_row">
          <span class="plat ${esc(r.platform)}">${INITIAL[r.platform] || "?"}</span>
          <span class="m1"><b>${esc(r.course_name)}</b><span class="pill ${pillCls}">${pillWord}</span>${r.verified && (r.status === "open" || r.status === "fixing")
            ? '<span class="pill blue">验证通过</span>' : ""}<span class="pill">${r.reporter_count} 人 · ${r.report_count} 次</span>
            <small class="sans">${esc(r.headline)} · ${esc(LABEL[r.job_kind] || r.job_kind)}${r.course_type ? ` · ${esc(r.course_type)}` : ""} · ${ago(r.updated)}</small></span>
          <span class="row_btns">
            <button class="btn small" data-report-expand="${esc(r.id)}" aria-expanded="${open}">${open ? "收起" : "详情"}</button>
            <button class="btn small" data-report-copy="${esc(r.id)}">复制</button>
            ${r.status !== "resolved"
              ? `<button class="btn small primary" data-report-status="${esc(r.id)}" data-to-status="resolved">已处理</button>`
              : `<button class="btn small" data-report-status="${esc(r.id)}" data-to-status="open">重开</button>`}
          </span></div>
        ${open ? reportDetail(r) : ""}</div>`;
    };
    body = `${listTools("reports", "搜索课程或问题", FACETS, counts)}
      ${enabled ? "" : '<p class="list_note">已关闭自动检测与上报<button class="link" data-go="#/admin/site">去开启</button></p>'}
      <div class="models">${pageOf("reports", rows).map(reportRow).join("")
        || `<div class="model plain"><span class="m1"><small class="sans">${reports.length ? "没有符合条件的记录" : "暂无适配记录"}</small></span></div>`}</div>
      ${pagerHtml("reports", rows.length, "条")}`;
  } else if (tab === "oauth") {
    const oauth = data.settings.oauth || {
      enabled: false,
      callback_url: `${location.origin}/auth/linuxdo/callback`,
      icon_url: `${location.origin}/icon-512.png`,
      linuxdo: null,
    };
    const ld = oauth.linuxdo;
    const oauthChoice = (value, label, attrs = "") =>
      `<button class="btn small" data-oauth-enabled="${value ? 1 : 0}" aria-pressed="${Boolean(oauth.enabled) === value}" ${attrs}>${label}</button>`;
    const ldRow = ld
      ? `<div class="model plain"><span class="m1"><b>Linux DO</b><span class="pill blue">已配置</span>
          <small>Client ID：${esc(ld.client_id)} · Secret：${esc(ld.secret_hint)}${ld.api_base ? ` · 反代：${esc(ld.api_base)}` : ""}</small></span>
        <span class="row_btns"><button class="btn small" data-linuxdo-edit>编辑</button>
          <button class="btn small danger" data-linuxdo-clear data-confirm="确认清除">清除</button></span></div>`
      : `<div class="model plain"><span class="m1"><b>Linux DO</b><small class="sans">未配置</small></span>
        <span class="row_btns"><button class="btn small primary" data-linuxdo-edit>配置</button></span></div>`;
    const oauthHint = !ld ? "先配置下方应用" : oauth.enabled ? "首次登录自动创建账号" : "";
    body = `<div class="section"><h2>OAuth 总开关</h2></div>
      <div class="models"><div class="model plain stepper_row"><span class="m1"><b>允许 OAuth 登录</b>${oauthHint ? `<small class="sans">${oauthHint}</small>` : ""}</span>
        <span class="row_btns">${oauthChoice(false, "关闭")}${oauthChoice(true, "开启", ld ? "" : "disabled")}</span></div></div>
      <div class="section"><h2>Linux DO Connect</h2><span class="aside">connect.linux.do</span></div>
      <div class="models">${ldRow}
        <div class="model plain"><span class="m1"><b>回调地址</b><small>${esc(oauth.callback_url)}</small></span>
          <span class="row_btns"><button class="btn small" data-copy="${esc(oauth.callback_url)}">复制</button></span></div>
        <div class="model plain"><span class="m1"><b>应用图标</b><small>${esc(oauth.icon_url)}</small></span>
          <span class="row_btns"><button class="btn small" data-copy="${esc(oauth.icon_url)}">复制</button></span></div></div>`;
  } else if (tab === "site") {
    const settings = data.settings;
    const current = settings.default_model;
    const kept = (name, fallback) => $(`[name="${name}"]`, page)?.value || fallback;
    state.zhsParallel = settings.zhs_parallel_study;
    const fast = settings.answer_pace === "fast";
    const smtp = settings.smtp;
    const SECURITY = { ssl: "SSL", starttls: "STARTTLS", none: "不加密" };
    const smtpRow = smtp
      ? `<div class="model plain"><span class="m1"><b>${esc(smtp.sender_name || "Studia")} &lt;${esc(smtp.sender)}&gt;</b>
          <small class="sans">${esc(smtp.host)}:${smtp.port} · ${SECURITY[smtp.security]}${smtp.username ? ` · ${esc(smtp.username)}` : ""}</small></span>
        <span class="row_btns"><button class="btn small" data-smtp-edit>编辑</button>
          <button class="btn small danger" data-smtp-clear data-confirm="确认清除">清除</button></span></div>`
      : `<div class="model plain"><span class="m1"><small class="sans">还没有配置</small></span>
        <span class="row_btns"><button class="btn small primary" data-smtp-edit>配置</button></span></div>`;
    const emailPromptOn = Boolean(smtp && settings.email_prompt);
    const emailPromptRow = `<div class="model plain stepper_row"><span class="m1"><b>绑定邮箱提醒</b><small class="sans">${smtp
      ? (emailPromptOn ? "未绑定邮箱的成员打开页面时弹窗提醒" : "成员仍可在个人资料中手动绑定")
      : "先配置邮件服务"}</small></span>
      <span class="row_btns"><button class="btn small" data-email-prompt="0" aria-pressed="${!emailPromptOn}">关闭</button><button class="btn small" data-email-prompt="1" aria-pressed="${emailPromptOn}" ${smtp ? "" : "disabled"}>开启</button></span></div>`;
    const [cls, label] = HEALTH[current?.health] || ["", "未测试"];
    const hostOf = (url) => { try { return new URL(url).host; } catch { return url || ""; } };
    const modelRow = current
      ? `<div class="model ai on"><span class="m1"><b>${esc(current.provider_name || "默认供应商")}</b><span class="pill">${current.source === "site" ? "站点配置" : "内置"}</span>
          <small>${esc(current.model)} · ${esc(hostOf(current.base_url))} · ${esc(current.key_hint)}</small></span>
        <span class="health ${cls}" data-default-health title="${esc(current.health_message || (current.checked_at ? `测试于 ${current.checked_at.replace("T", " ")}` : ""))}">${label}</span>
        <span class="row_btns"><button class="btn small" data-default-test>测试</button>
          <button class="btn small" data-default-edit>编辑</button>
          ${current.source === "site" && settings.builtin_available ? '<button class="btn small danger" data-default-reset data-confirm="确认恢复">恢复内置</button>' : ""}</span></div>`
      : `<div class="model plain"><span class="m1"><small class="sans">还没有默认模型</small></span>
        <span class="row_btns"><button class="btn small primary" data-default-edit>配置</button></span></div>`;
    // Who may sign up: closed, the two rules below have nothing to apply to and stay hidden.
    const reg = settings.registration;
    const choice = (key, value, label, attrs = "") =>
      `<button class="btn small" data-registration="${key}" data-value="${value ? 1 : 0}" aria-pressed="${reg[key] === value}" ${attrs}>${label}</button>`;
    const registrationRows = `<div class="model plain stepper_row"><span class="m1"><b>允许注册</b></span>
        <span class="row_btns">${choice("open", false, "关闭")}${choice("open", true, "开放")}</span></div>
      ${reg.open ? `<div class="model plain stepper_row"><span class="m1"><b>邀请码</b>${reg.invite || reg.email ? "" : '<small class="sans">任何人都能注册</small>'}</span>
        <span class="row_btns">${choice("invite", true, "需要")}${choice("invite", false, "不需要", reg.invite ? 'data-confirm="确认不需要"' : "")}</span></div>
      <div class="model plain stepper_row"><span class="m1"><b>验证邮箱</b>${smtp ? "" : '<small class="sans">先配置邮件服务</small>'}</span>
        <span class="row_btns">${choice("email", true, "需要", smtp ? "" : "disabled")}${choice("email", false, "不需要")}</span></div>` : ""}`;
    body = `<div class="section"><h2>全站默认 AI 模型</h2></div>
      <div class="models">${modelRow}</div>
      <div class="section"><h2>邮件服务</h2></div>
      <div class="models">${smtpRow}${emailPromptRow}</div>
      <div class="section"><h2>注册</h2></div>
      <div class="models">${registrationRows}</div>
      <div class="section"><h2>界面</h2><span class="aside">0.5–2.0×</span></div>
      <div class="models"><div class="model plain stepper_row"><span class="m1"><b>动画速度</b><small class="sans">越大越快</small></span>
        <span class="row_btns"><span class="pace_demo" aria-hidden="true">${'<i class="cell done"></i>'.repeat(6)}</span>
          <span class="stepper"><button class="btn small" data-ui-speed="-1" aria-label="慢一点" ${settings.ui_speed <= 0.5 ? "disabled" : ""}>−</button>
            <output>${(settings.ui_speed ?? 1).toFixed(1)}×</output><button class="btn small" data-ui-speed="1" aria-label="快一点" ${settings.ui_speed >= 2 ? "disabled" : ""}>＋</button></span></span></div></div>
      <div class="section"><h2>任务上限</h2></div>
      <div class="models"><div class="model plain"><span class="m1"><b>默认每人同时 <input class="inline_num" type="number" min="1" max="20" name="max_jobs" value="${esc(kept("max_jobs", settings.max_jobs))}"> 个任务</b></span>
        <span class="row_btns"><button class="btn small primary" data-save-limit>保存</button></span></div></div>
      <div class="section"><h2>适配上报</h2></div>
      <div class="models"><div class="model plain stepper_row"><span class="m1"><b>自动检测与上报</b>${settings.issue_report !== false ? '<small class="sans">任务结束后记录未适配项并弹窗</small>' : ""}</span>
        <span class="row_btns"><button class="btn small" data-issue-report-toggle="0" aria-pressed="${settings.issue_report === false}">关闭</button><button class="btn small" data-issue-report-toggle="1" aria-pressed="${settings.issue_report !== false}">开启</button></span></div></div>
      <div class="section"><h2>智慧树</h2></div>
      <div class="models"><div class="model plain"><span class="m1"><b>多并发学习</b><span class="pill ${settings.zhs_parallel_study ? "wait" : ""}">${settings.zhs_parallel_study ? "已开启" : "已关闭"}</span></span>
        <span class="row_btns"><button class="btn small ${settings.zhs_parallel_study ? "" : "danger"}" data-zhs-parallel="${settings.zhs_parallel_study ? "off" : "on"}" ${settings.zhs_parallel_study ? "" : 'data-confirm="确认开启"'}>${settings.zhs_parallel_study ? "关闭" : "开启"}</button></span></div>
        <div class="model plain stepper_row"><span class="m1"><b>答题节奏 · ${fast ? "快速" : "稳妥"}</b><small class="sans">${fast
          ? "每步间隔 0.1–0.5 秒"
          : "每步间隔 0.5–2 秒"}</small></span>
          <span class="row_btns"><button class="btn small" data-site-pace="steady" aria-pressed="${!fast}">稳妥</button><button class="btn small" data-site-pace="fast" aria-pressed="${fast}" ${fast ? "" : 'data-confirm="确认用快速"'}>快速</button></span></div></div>
      <div class="section"><h2>答案记忆</h2></div>
      <div class="models"><div class="model plain"><span class="m1"><b>智慧树 ${data.memory.questions} 题</b><small class="sans">${data.memory.confirmed} 题已确认正确</small></span></div>
        <div class="model plain"><span class="m1"><b>智慧职教 ${data.memory.mooc.questions} 题</b><small class="sans">平台公布的标准答案</small></span></div></div>`;
  } else {
    const pad2 = (n) => String(n).padStart(2, "0");
    const local = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    const today = new Date(); today.setHours(0, 0, 0, 0);
    body = `<div class="section"><h2>日志导出</h2><span class="aside">最长 92 天</span></div>
      <div class="models"><div class="model plain log_export"><span class="log_range">
          <label>从 <input type="datetime-local" name="log_from" value="${esc(local(today))}"></label>
          <label>到 <input type="datetime-local" name="log_to" value="${esc(local(new Date()))}"></label>
          <label>类型 <select name="log_kind"><option value="app">运行日志</option><option value="audit">操作记录</option></select></label></span>
        <span class="row_btns"><button class="btn small primary" data-export-logs>导出</button></span></div></div>`;
  }
  // 时间线 opens on its newest end, and stays there as runs arrive unless it was scrolled back to look at older ones.
  const shown = $(".tl_scroll", page), atEnd = !shown || shown.scrollLeft + shown.clientWidth >= shown.scrollWidth - 8;
  setQuiet(!(cached && !inConsole));  // cached lists on arrival get the page's entrance
  setPage(adminHead(tab) + body);
  setQuiet(false);
  const scroller = tab === "timeline" && $(".tl_scroll", page);
  if (scroller) {
    if (refresh !== true || atEnd) scroller.scrollLeft = scroller.scrollWidth;
    layoutBands(scroller);
    if (!refresh || tlDraw) drawTimeline(scroller, refresh ? 0 : 240);  // arriving: after the page's own sweep has begun
  }
  tlDraw = false;
  if (cached) VIEWS.admin(true, tab);  // then read them anew; what changed patches in
  const act = async (path, payload, message) => {
    try { await api(path, { method: "POST", body: payload || {} }); toast(message); VIEWS.admin(true, tab); } catch (e) { toast(e.message); }
  };
  const on = (selector, handler) => page.querySelectorAll(selector).forEach((el) => (el.onclick = () => handler(el)));
  on("[data-smtp-edit]", () => openSmtpModal(data.settings.smtp, (res) => {
    session.mail = true;
    session.emailPrompt = Boolean(res?.email_prompt);
    if (state.view === "#/admin" && state.adminTab === tab) VIEWS.admin(true, tab);
  }));
  on("[data-smtp-clear]", async () => {
    try {
      await api("/api/admin/settings", { method: "POST", body: { smtp: null } });
      session.mail = false;
      session.emailPrompt = false;
      toast("已清除邮件服务");
      VIEWS.admin(true, tab);
    } catch (e) { toast(e.message); }
  });
  on("[data-email-prompt]", async (el) => {
    if (el.getAttribute("aria-pressed") === "true") return;
    const enabled = el.dataset.emailPrompt === "1";
    try {
      const res = await api("/api/admin/settings", { method: "POST", body: { email_prompt: enabled } });
      session.emailPrompt = Boolean(res.email_prompt);
      toast(enabled ? "已开启绑定邮箱提醒" : "已关闭绑定邮箱提醒");
      VIEWS.admin(true, tab);
    } catch (e) { toast(e.message); }
  });
  on("[data-oauth-enabled]", async (el) => {
    if (el.getAttribute("aria-pressed") === "true") return;
    const enabled = el.dataset.oauthEnabled === "1";
    try {
      const res = await api("/api/admin/settings", { method: "POST", body: { oauth: { enabled } } });
      session.oauth = { enabled: Boolean(res.oauth?.enabled), linuxdo: Boolean(res.oauth?.enabled && res.oauth?.linuxdo) };
      toast(enabled ? "已开启 OAuth 登录" : "已关闭 OAuth 登录");
      VIEWS.admin(true, tab);
    } catch (e) { toast(e.message); }
  });
  on("[data-linuxdo-edit]", () => openLinuxdoModal(data.settings.oauth, (res) => {
    session.oauth = { enabled: Boolean(res.oauth?.enabled), linuxdo: Boolean(res.oauth?.enabled && res.oauth?.linuxdo) };
    if (state.view === "#/admin" && state.adminTab === tab) VIEWS.admin(true, tab);
  }));
  on("[data-linuxdo-clear]", async () => {
    try {
      const res = await api("/api/admin/settings", { method: "POST", body: { oauth: { linuxdo: null } } });
      session.oauth = { enabled: Boolean(res.oauth?.enabled), linuxdo: Boolean(res.oauth?.enabled && res.oauth?.linuxdo) };
      toast("已清除 Linux DO 配置");
      VIEWS.admin(true, tab);
    } catch (e) { toast(e.message); }
  });
  on("[data-default-edit]", () => openDefaultModelModal(data.settings.default_model, () => {
    state.settings = null;
    if (state.view === "#/admin" && state.adminTab === tab) VIEWS.admin(true, tab);
  }));
  on("[data-default-test]", async (el) => {
    const chip = $("[data-default-health]", page);
    el.disabled = true; chip.className = "health busy"; chip.textContent = "测试中";
    try { const r = await api("/api/admin/default-model/test", { method: "POST" }); toast(r.health === "ok" ? "连接正常" : r.message); }
    catch (e) { toast(e.message); }
    VIEWS.admin(true, tab);
  });
  on("[data-default-reset]", () => { state.adminEdit = null; state.settings = null; act("/api/admin/settings", { default_model: null }, "已恢复内置默认模型"); });
  on("[data-invite]", async () => {
    try {
      const { code } = await api("/api/admin/invites", { method: "POST", body: { days: 7 } });
      navigator.clipboard?.writeText(code).catch(() => {});
      toast(`邀请码 ${code} 已复制`);
      const list = adminList("invites");  // the new code heads the list: make sure it is on the page shown
      const keep = (list.facets.state || []).includes("open") ? { state: ["open"] } : {};
      Object.assign(list, { q: "", page: 1, facets: keep, open: null });
      VIEWS.admin(true, tab);
    }
    catch (e) { toast(e.message); }
  });
  on("[data-save-limit]", () => act("/api/admin/settings", { max_jobs: Number($('[name="max_jobs"]', page).value) }, "已保存"));
  on("[data-issue-report-toggle]", async (el) => {
    if (el.getAttribute("aria-pressed") === "true") return;
    const enabled = el.dataset.issueReportToggle === "1";
    try {
      await api("/api/admin/settings", { method: "POST", body: { issue_report: enabled } });
      state.issueReport = enabled;
      session.issueReport = enabled;
      delete adminCache.reports;
      toast(enabled ? "已开启适配检查与上报" : "已关闭适配检查与上报");
      VIEWS.admin(true, tab);
    } catch (e) { toast(e.message); }
  });
  on("[data-report-expand]", (el) => {
    const id = el.dataset.reportExpand;
    state.reportOpen = state.reportOpen === id ? null : id;
    VIEWS.admin("local", tab).then(() => {
      if (state.reportOpen) {
        const panel = page.querySelector(`[data-report-detail="${CSS.escape(state.reportOpen)}"]`);
        if (panel) moves(panel, scanned(-6), { duration: 420, easing: EASE_IO });
      }
    });
  });
  // 时间线: a node that needs a look opens its report; a plain one shows its line; the range switch draws the line again, its thumb gliding over.
  on("[data-timeline-report]", (el) => {
    const list = adminList("reports");
    Object.assign(list, { q: el.dataset.course || "", page: 1, facets: {}, open: null });
    state.reportOpen = el.dataset.timelineReport;
    go("#/admin/reports");
  });
  on(".tl_ms:not([data-timeline-report])", (el) => showTlTip(el));
  on(".tl_band", (el) => showTlTip(el));
  on("[data-tl-range]", (el) => {
    if (el.getAttribute("aria-checked") === "true") return;
    const was = $('.tl_range [aria-checked="true"]', page)?.getBoundingClientRect();
    state.timelineRange = Number(el.dataset.tlRange);
    tlDraw = true;
    redraw().then(() => {
      const on = $('.tl_range [aria-checked="true"]', page), now = on?.getBoundingClientRect();
      if (!was || !now) return;
      try {
        moves(on, [{ transform: `translateX(${was.left - now.left}px) scaleX(${was.width / now.width})` }, { transform: "none" }],
          { pseudoElement: "::before", duration: 520, easing: EASE_IO });
      } catch { /* no pseudo-element animations: the thumb just moves */ }
    });
  });
  // 适配上报's「看这门课的时间线」: everything kept about that course.
  on("[data-timeline-course]", (el) => {
    Object.assign(adminList("timeline"), { q: el.dataset.timelineCourse, page: 1, facets: {}, open: null });
    state.timelineRange = 30;
    go("#/admin/timeline");
  });
  // 回放: the task starts in the admin's own line; the task page shows it running.
  on("[data-replay-kind]", async (el) => {
    el.disabled = true;
    if (await startJob({ kind: el.dataset.replayKind }, `/api/admin/reports/${encodeURIComponent(el.dataset.replayReport)}/replay`)) {
      toast("回放已开始");
      go("#/jobs");
    } else el.disabled = false;
  });
  on("[data-report-questions]", (el) => {
    location.href = `/api/admin/reports/${encodeURIComponent(el.dataset.reportQuestions)}/questions`;
  });
  on("[data-report-copy]", (el) => {
    const report = (data.reports?.reports || []).find((x) => x.id === el.dataset.reportCopy);
    if (!report) return;
    const notes = (report.reporters || []).filter((u) => u.note).map((u) => `${u.username}: ${u.note}`).join("；");
    // The diagnostic, then what the code running now makes of the papers, then the latest run's whole log.
    const text = formatIssueMarkdown(report.payload || report, notes) + replayMarkdown(report);
    const runs = loadRuns(report);
    copyText(runs.then((entries) => text + runMarkdown(entries)))
      .then(async () => toast(await runs === null ? "已复制诊断，运行日志读取失败" : "已复制诊断详情"),
        () => toast("复制失败，请手动展开查看"));
  });
  on("[data-report-fixture]", (el) => {
    const ref = el.dataset.reportFixture, cut = ref.lastIndexOf(":");
    const report = (data.reports?.reports || []).find((x) => x.id === ref.slice(0, cut));
    const fx = snapshotJson(report?.payload?.items?.[Number(ref.slice(cut + 1))]?.evidence?.fixture);
    if (!fx) return;
    navigator.clipboard?.writeText(JSON.stringify(JSON.parse(fx), null, 2) + "\n").then(
      () => toast("已复制测试数据，存进 tests/fixtures/adaptation/ 即可回放"), () => toast("复制失败，请用「复制诊断」"));
  });
  // 不支持 asks for a note to members first (an inline field above the status switch).
  const openNote = (id) => {
    state.reportNote = id;
    VIEWS.admin("local", tab).then(() => page.querySelector(`[data-report-note="${CSS.escape(id)}"] input`)?.focus());
  };
  on("[data-report-status]", (el) => {
    if (el.getAttribute("aria-checked") === "true") return;
    const to = el.dataset.toStatus;
    if (to === "ignored") return openNote(el.dataset.reportStatus);
    state.reportNote = null;
    const word = { open: "已改回待处理", fixing: "已标记处理中", resolved: "已标记已修好，碰到过的成员登录后会收到提示" }[to] || "已更新";
    act(`/api/admin/reports/${el.dataset.reportStatus}/status`, { status: to }, word);
  });
  on("[data-report-note-edit]", (el) => openNote(el.dataset.reportNoteEdit));
  on("[data-report-note-cancel]", () => { state.reportNote = null; VIEWS.admin("local", tab); });
  page.querySelectorAll("[data-report-note]").forEach((form) => (form.onsubmit = (e) => {
    e.preventDefault();
    const note = form.elements.note.value.trim();
    if (!note) return form.elements.note.focus();
    state.reportNote = null;
    act(`/api/admin/reports/${form.dataset.reportNote}/status`, { status: "ignored", note }, "已标记不支持，成员能看到这句说明");
  }));
  on("[data-report-delete]", (el) => {
    if (state.reportOpen === el.dataset.reportDelete) state.reportOpen = null;
    act(`/api/admin/reports/${el.dataset.reportDelete}/delete`, {}, "已删除上报记录");
  });
  on("[data-zhs-parallel]", (el) => {
    const enable = el.dataset.zhsParallel === "on";
    act("/api/admin/settings", { zhs_parallel_study: enable }, enable ? "已开启" : "已关闭");
  });
  on("[data-registration]", (el) => {
    if (el.getAttribute("aria-pressed") === "true") return;
    act("/api/admin/settings", { registration: { [el.dataset.registration]: el.dataset.value === "1" } }, "已保存");
  });
  // Tap − / + as often as needed: this page follows at once (the strip plays at the new tempo); saved once the taps stop.
  on("[data-ui-speed]", (el) => {
    const settings = adminData.data.settings;
    settings.ui_speed = Math.round(Math.min(2, Math.max(0.5, (settings.ui_speed ?? 1) + Number(el.dataset.uiSpeed) * 0.1)) * 10) / 10;
    applySpeed(settings.ui_speed);
    VIEWS.admin("local", tab).then(demoSpeed);
    clearTimeout(stepTimer);
    stepTimer = setTimeout(async () => {
      try { await api("/api/admin/settings", { method: "POST", body: { ui_speed: settings.ui_speed } }); toast("已保存"); }
      catch (e) { toast(e.message); VIEWS.admin(true, tab); }
    }, 600);
  });
  on("[data-site-pace]", (el) => {
    if (el.getAttribute("aria-pressed") === "true") return;
    state.settings = null;  // 偏好 shows the site pace too; read it again there
    act("/api/admin/settings", { answer_pace: el.dataset.sitePace }, `已改为${el.dataset.sitePace === "fast" ? "快速" : "稳妥"}`);
  });
  on("[data-export-logs]", () => {
    const from = new Date($('[name="log_from"]', page).value).getTime() / 1000;
    const to = new Date($('[name="log_to"]', page).value).getTime() / 1000;
    if (!(from < to)) { toast("请选择正确的时间段"); return; }
    location.href = `/api/admin/logs?kind=${$('[name="log_kind"]', page).value}&from=${Math.floor(from)}&to=${Math.ceil(to)}`;
  });
  // Limit and password open in a modal so background refreshes never disturb typing.
  on("[data-row-edit]", (el) => {
    const u = users.find((x) => String(x.id) === el.dataset.uid);
    if (!u) return;
    if (el.dataset.rowEdit === "limit") openUserLimitModal(u, () => VIEWS.admin(true, tab));
    else openUserPasswordModal(u, () => VIEWS.admin(true, tab));
  });
  on("[data-copy]", (el) => navigator.clipboard?.writeText(el.dataset.copy).then(() => toast("已复制"), () => toast(el.dataset.copy)));
  on("[data-revoke]", (el) => act(`/api/admin/invites/${el.dataset.revoke}/revoke`, null, "邀请码已作废"));
  on("[data-stop-user]", (el) => act(`/api/admin/users/${el.dataset.stopUser}/stop`, null, "已发出停止指令"));
  on("[data-enable]", (el) => act(`/api/admin/users/${el.dataset.enable}/enable`, null, "已启用"));
  on("[data-disable]", (el) => act(`/api/admin/users/${el.dataset.disable}/disable`, null, "已停用"));
  // Searching, filtering and paging redraw from the lists in hand; the patch keeps the search box and its focus.
  const redraw = () => VIEWS.admin("local", tab);
  const search = $("[data-list-search]", page);
  if (search) {
    const find = () => { Object.assign(adminList(tab), { q: search.value, page: 1 }); redraw(); };
    search.oninput = (event) => { if (!event.isComposing) find(); };  // pinyin: wait for the characters
    // No oncompositionend property exists; the patch keeps this element, so listen once and swap the target.
    if (!search.findOnEnd) search.addEventListener("compositionend", () => search.findOnEnd());
    search.findOnEnd = find;
  }
  on("[data-facet]", (el) => {
    const list = adminList(tab);
    Object.assign(list, { open: list.open === el.dataset.facet ? null : el.dataset.facet, facetQ: "" });
    redraw();
    if (!TOUCH) $("[data-facet-search]", page)?.focus();  // a phone would pop its keyboard over a short menu
  });
  on("[data-facet-opt]", (el) => {
    const list = adminList(tab), picked = new Set(list.facets[list.open]);
    picked.has(el.dataset.facetOpt) ? picked.delete(el.dataset.facetOpt) : picked.add(el.dataset.facetOpt);
    Object.assign(list, { facets: { ...list.facets, [list.open]: [...picked] }, page: 1 });
    redraw();
  });
  on("[data-facet-clear]", () => { const list = adminList(tab); Object.assign(list, { facets: { ...list.facets, [list.open]: [] }, page: 1 }); redraw(); });
  on("[data-facet-reset]", () => { Object.assign(adminList(tab), { facets: {}, open: null, page: 1 }); redraw(); });
  const facetFind = $("[data-facet-search]", page);
  if (facetFind) {
    const narrow = () => { adminList(tab).facetQ = facetFind.value; redraw(); };
    facetFind.oninput = (event) => { if (!event.isComposing) narrow(); };
    if (!facetFind.findOnEnd) facetFind.addEventListener("compositionend", () => facetFind.findOnEnd());
    facetFind.findOnEnd = narrow;
    // Enter ticks the first option left, as in a command menu.
    facetFind.onkeydown = (event) => { if (event.key === "Enter" && !event.isComposing) $("[data-facet-opt]", page)?.click(); };
  }
  // A menu near the right edge (phones) slides left to stay on screen.
  const pop = $(".facet_pop", page);
  if (pop) { const over = pop.getBoundingClientRect().right - (innerWidth - 12); if (over > 0) pop.style.left = `${-over}px`; }
  on("[data-list-page]", (el) => {
    adminList(tab).page = Number(el.dataset.listPage);
    redraw().then(() => $(".list_tools", page)?.scrollIntoView({ block: "nearest" }));
  });
  const sizes = $("[data-list-size]", page);
  if (sizes) sizes.onchange = () => {
    const list = adminList(tab), first = (list.page - 1) * pageSize(tab), size = Number(sizes.value);
    store.set("studia-admin-size", { ...store.get("studia-admin-size", {}), [tab]: size });
    list.page = Math.floor(first / size) + 1;  // keep the first row in view
    redraw();
  };
  on("[data-user-more]", (el) => {
    state.adminOpen = state.adminOpen === el.dataset.userMore ? null : el.dataset.userMore;
    page.querySelectorAll("[data-user-row]").forEach((row) => {
      const open = row.dataset.userRow === state.adminOpen || row.dataset.userRow === state.adminEdit?.uid;
      row.classList.toggle("open", open);
      $("[data-user-more]", row).setAttribute("aria-expanded", open);
    });
  });
}

export { actionWord, adminCache, adminView, closeFacet, layoutBands, lightTimeline, mergeStops, pageHead, placeBandWords, reportCount, timelineBands, timelineFacets, timelineHtml, timelineText };
