// A course's unit grid and the tips over its cells.
import { $, esc } from "./base.js";
import { api, key, runOf, session, state, toast } from "./api.js";
import { repaint } from "./jobs.js";

/* ---------------------------------------------------------------- units (course grid) */

const UNIT_WORD = { done: "已完成", queued: "待学", running: "正在学习", failed: "失败", skipped: "跳过", waiting: "等你操作" };
// Every platform's own type names, looked up in lower case: the common file types, plus the ones 超星学习通 sends
// (cx/rules.py: document / read / book / work …).
const KIND_WORD = {
  video: "视频", mp4: "视频", flv: "视频", avi: "视频", mov: "视频", webm: "视频", m3u8: "视频",
  audio: "音频", mp3: "音频", wav: "音频", m4a: "音频", aac: "音频",
  doc: "文档", docx: "文档", pdf: "文档", ppt: "文档", pptx: "文档", xls: "文档", xlsx: "文档", txt: "文档",
  document: "文档", office: "文档", wps: "文档", word: "文档", excel: "文档",
  img: "图片", image: "图片", jpg: "图片", jpeg: "图片", png: "图片", gif: "图片",
  link: "链接", url: "链接", 网页: "链接",
  swf: "动画", flash: "动画",
  read: "阅读", book: "图书", work: "章节测验", workid: "章节测验", live: "直播", vote: "投票", questionnaire: "问卷",
  discussion: "讨论",
};
// A type the table cannot name reads as 其他, never as the platform's English word; a type the platform already
// writes in Chinese (资源库's 资源 …) is kept.
const kindWord = (kind) => {
  const raw = String(kind ?? "");
  return KIND_WORD[raw.toLowerCase()] || (/[A-Za-z]/.test(raw) ? "其他" : raw || "其他");
};
function tally(chapters) {
  const t = { all: 0, done: 0, running: 0, queued: 0, failed: 0, skipped: 0, waiting: 0 };
  for (const ch of chapters) for (const u of ch.units) { t.all += 1; t[u.state] = (t[u.state] || 0) + 1; }
  return t;
}

// The last request for each course owns the result. Removing it also retires in-flight reads.
const unitReads = new Map();
const syncOwner = () => `${session.mode}:${session.user?.id || "local"}`;
let unitsOwner;
function syncUnitsOwner() {
  const owner = syncOwner();
  if (unitsOwner !== undefined && owner !== unitsOwner) {
    cancelSync();
    syncError = null;
    state.units = {};
    unitReads.clear();
  }
  unitsOwner = owner;
}

function forgetUnits(pid, cid) {
  const matches = (k) => cid ? k === key(pid, cid) : k.startsWith(`${pid}:`);
  if (syncRun && matches(syncRun.k)) cancelSync();
  if (syncError && matches(syncError.k)) syncError = null;
  for (const k of Object.keys(state.units)) if (matches(k)) delete state.units[k];
  for (const k of unitReads.keys()) if (matches(k)) unitReads.delete(k);
}

const refreshingUnits = (k) => unitReads.get(k)?.force;
const unitsOf = (k) => { syncUnitsOwner(); return state.units[k]?.chapters || null; };
function findUnit(k, id) {
  for (const ch of unitsOf(k) || []) for (const u of ch.units) if (u.id === id) return u;
  return null;
}

function gridHtml(k, readOnly = false) {
  syncUnitsOwner();
  const data = state.units[k];
  if (!data) return `<div class="grid loading">正在读取学习单元…</div>`;
  if (data.error) return `<div class="grid loading">${esc(data.error)} · <button class="link" data-units-retry="${esc(k)}">重试</button></div>`;
  if (!data.chapters.length) return `<div class="empty">${state.units[k].bare ? "老师没有在这门课放课件" : "这门课没有可学习的单元"}</div>`;
  const t = tally(data.chapters);
  const locked = t.waiting && data.chapters.some((ch) => ch.units.some((u) => u.state === "waiting" && u.kind === "章节"));
  const legend = readOnly ? [["done", "完成"], ["skipped", "待确认"]] :
    [["done", "完成"], ["running", "进行中"], ["queued", "待学"], ["waiting", locked ? "未解锁" : "等你操作"], ["failed", "失败"], ["skipped", "跳过"]]
    .filter(([s]) => t[s] || s === "done" || s === "queued");
  const fresh = state.stamped && Date.now() - state.stamped.at < 900 ? state.stamped.id : null;
  // The chapter being studied; between two units nothing runs, so fall back to the next unfinished one.
  let current = data.chapters.findIndex((ch) => ch.units.some((u) => u.state === "running"));
  if (current < 0) current = data.chapters.findIndex((ch) => ch.units.some((u) => u.state === "queued" || u.state === "waiting"));
  return `<div class="grid" data-k="${esc(k)}"><div class="chapters">${data.chapters.map((ch, ci) => `<div class="chapter ${ci === current ? "current" : ""}"><span class="name" title="${esc(ch.name)}">${esc(ch.name)}</span>
      <span class="cells">${ch.units.map((u, ui) => `<i class="cell ${u.state}${u.id === fresh ? " stamp" : ""}" data-u="${ci}:${ui}"></i>`).join("")}</span>
      <span class="tally">${ch.units.filter((u) => u.state === "done").length}/${ch.units.length}</span></div>`).join("")}</div>
    <div class="legend">${legend.map(([s, label]) => `<span><i class="cell ${s}"></i>${label}</span>`).join("")}</div></div>`;
}

// The platform only knows done and not done; the unit a live job is on comes from the job itself
// (its last "running" event, which the server keeps for pages opened mid-run).
function markLive(k) {
  for (const job of state.jobs) {
    if (key(job.platform, job.course) !== k) continue;
    const u = findUnit(k, runOf(job.id).unit?.key);
    if (u && u.state !== "done") u.state = "running";
  }
}

async function loadUnits(pid, cid, force = false, signal) {
  syncUnitsOwner();
  const k = key(pid, cid);
  if (!force && (state.units[k] || unitReads.has(k))) return;
  // Manual refresh during a sync uses the same single-flight request and resets its timer.
  if (force && !signal && syncRun?.k === k) return runUnitsSync(syncRun);
  const request = { force };
  unitReads.set(k, request);
  if (force) repaint();
  try {
    const read = await api(`/api/platforms/${pid}/units?course=${encodeURIComponent(cid)}${force ? "&fresh=1" : ""}`, { signal });
    syncUnitsOwner();
    if (unitReads.get(k) !== request || signal?.aborted) return;
    const course = (state.courses[pid] || []).find((c) => c.id === cid);
    state.units[k] = { chapters: read.chapters, bare: course?.kind === "zjy" };
    markLive(k);
    // A locked chapter has an unknown number of task points. Clear an older percentage too.
    if (course && "progress" in read) course.progress = read.progress;
    if (syncError?.k === k) syncError = null;
    return true;
  } catch (error) {
    syncUnitsOwner();
    if (unitReads.get(k) !== request || signal?.aborted || error?.name === "AbortError") return;
    if (signal) syncError = { k, owner: syncOwner(), text: error.message || "刷新目录失败，请重试" };
    if (!state.units[k]?.chapters) state.units[k] = { error: error.message };
    else if (force && !signal) toast(error.message || "刷新目录失败，请重试");
  } finally {
    if (unitReads.get(k) === request) {
      unitReads.delete(k);
      repaint();
    }
  }
}

/* Progress sync for 智慧树翻转课: the person studies on 智慧树; we only re-read the read-only catalog. */
const SYNC_INTERVAL = 60000;
let syncRun = null;    // { k, pid, cid, hash, owner, timer, controller }
let syncError = null;  // { k, owner, text }
const hasUnfinishedVideos = (chapters) =>
  !!chapters?.some((ch) => ch.units.some((u) => u.kind === "video" && u.state !== "done"));

const syncContextOk = (run) => location.hash === run.hash && run.owner === syncOwner()
  && !document.body.classList.contains("signed-out");

function cancelSync() {
  if (!syncRun) return;
  clearTimeout(syncRun.timer);
  syncRun.controller?.abort();
  window.removeEventListener("hashchange", stopUnitsSync);
  syncRun = null;
}
function stopUnitsSync() {
  cancelSync();
  repaint();
}
async function runUnitsSync(run) {
  if (syncRun !== run || run.controller) return;
  if (!syncContextOk(run)) { stopUnitsSync(); return; }
  clearTimeout(run.timer);
  const controller = new AbortController();
  run.controller = controller;
  // Reuses loadUnits(force=true) -> fresh=1: a read-only catalog read, never a write or a study job.
  const ok = await loadUnits(run.pid, run.cid, true, controller.signal);
  if (syncRun !== run) return;
  run.controller = null;
  if (!ok || !syncContextOk(run) || !hasUnfinishedVideos(unitsOf(run.k))) {
    stopUnitsSync();
    return;
  }
  run.timer = setTimeout(() => runUnitsSync(run), SYNC_INTERVAL);
}
function toggleUnitsSync(pid, cid) {
  const k = key(pid, cid);
  if (syncRun?.k === k) return stopUnitsSync();
  cancelSync();
  if (pid !== "zhs" || !cid.startsWith("hike-") || unitReads.has(k) || !hasUnfinishedVideos(unitsOf(k))) return;
  syncError = null;
  const run = { k, pid, cid, hash: location.hash, owner: syncOwner(), timer: 0, controller: null };
  syncRun = run;
  window.addEventListener("hashchange", stopUnitsSync);
  runUnitsSync(run);
}
function unitsSyncState(k) {
  if (syncRun && (syncRun.owner !== syncOwner() || location.hash !== syncRun.hash)) cancelSync();
  return {
    active: syncRun?.k === k,
    error: syncError?.k === k && syncError.owner === syncOwner() ? syncError.text : "",
  };
}

const TOUCH = matchMedia("(hover: none)").matches;
const tip = $(".tip");
// Touch screens fire mouseover on tap but never mouseout; hide the tip once the page moves.
document.addEventListener("scroll", () => tip.classList.remove("show"), true);
document.addEventListener("mouseover", (event) => {
  const cell = event.target.closest(".cell[data-u]");
  const grid = cell?.closest("[data-k]");
  const [ci, ui] = (cell?.dataset.u || "").split(":").map(Number);
  const u = grid && unitsOf(grid.dataset.k)?.[ci]?.units[ui];
  if (!u) { tip.classList.remove("show"); return; }
  const kind = kindWord(u.kind);
  tip.innerHTML = `<b>${esc(u.name)}</b><br><span class="mono">${esc([kind, u.minutes ? `${u.minutes} 分钟` : "", u.note || UNIT_WORD[u.state]].filter(Boolean).join(" · "))}</span>`;
  const r = cell.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(innerWidth - 270, r.left - 8))}px`;
  tip.style.top = `${r.bottom + 8}px`;
  tip.classList.add("show");
});

export { TOUCH, findUnit, forgetUnits, gridHtml, hasUnfinishedVideos, loadUnits, markLive, refreshingUnits, stopUnitsSync, tally, toggleUnitsSync, unitsOf, unitsSyncState };
