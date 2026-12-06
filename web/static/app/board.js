// The job board: running slots, the queue, each job's ⋯ menu, and dragging jobs into order.
import { ICON, esc, inkOf } from "./base.js";
import { api, duration, learns, runOf, state, toast } from "./api.js";
import { renderSidebar } from "./sidebar.js";
import { EASE_IO, moves } from "./motion.js";
import { nowText, progressOf } from "./player.js";
import { repaint } from "./jobs.js";

/* A person's jobs as a board: one slot per job they may run at once, the queue below in the order it will run,
   the paused ones folded away. A queued job is dragged by its grip, within the queue to reorder it or onto a slot
   to take that job's place (which then waits at the front of the queue). The person and an administrator see
   the same board; owner is "" for one's own jobs, else the user id the admin routes take. */
const isPaused = (j) => j.state === "paused" || j.hold === "pause";
const inSlot = (j) => j.state === "running" && !j.hold;
const byOrder = (a, b) => a.order - b.order;
function boardParts(jobs, limit) {
  const live = jobs.filter((j) => !isPaused(j)).sort(byOrder), running = live.filter(inSlot), rest = live.filter((j) => !inSlot(j));
  // A queued job just moved into a slot (its place in line is within the limit) starts in a moment: show it there.
  const incoming = rest.filter((j) => j.state === "queued" && j.order < limit).slice(0, Math.max(0, limit - running.length));
  return { slots: [...running, ...incoming].sort(byOrder), queue: rest.filter((j) => !incoming.includes(j)),
           incoming: incoming.length, paused: jobs.filter(isPaused).sort(byOrder) };
}
const hhmm = (sec) => new Date(sec * 1000).toTimeString().slice(0, 5);
const TIMER = (j) => j.pause_at ? `<span class="pill blue">${hhmm(j.pause_at)} 暂停</span>` : "";
const DOTS = (j) => `<button class="dots" data-job-menu="${esc(j.id)}" aria-label="更多操作">${ICON.dots}</button>`;
function slotCard(j, owner) {
  const run = owner ? j.progress || {} : runOf(j.id), starting = j.state !== "running", { pct, label } = progressOf(run);
  return `<div class="slot" data-key="${esc(j.id)}" data-slot="${esc(j.id)}" ${starting || !learns(j) ? "data-locked" : ""} style="--c:${inkOf({ id: j.course })}">
    <span class="slot_head"><b>${esc(j.course_name)}</b>${TIMER(j)}${DOTS(j)}</span>
    <small>${esc(j.title)} · ${esc(starting ? "准备中…" : nowText(j, run))}</small>
    <span class="slot_foot"><span class="bar"><i style="width:${pct ?? 0}%"></i></span><span class="mono">${esc(label || duration(Date.now() / 1000 - (j.running_since || j.started)))}</span></span>
  </div>`;
}
const queueRow = (j, i) => `<div class="qrow" data-key="${esc(j.id)}" data-drag="${esc(j.id)}">
    ${j.hold ? '<span class="grip off"></span>' : `<span class="grip" data-grip aria-hidden="true">${ICON.grip}</span>`}<span class="place mono">${i + 1}</span>
    <span class="t1">${esc(j.course_name)}<small>${esc(j.title)}${j.hold ? " · 正在让位" : ""}</small></span>${TIMER(j)}${DOTS(j)}</div>`;
const pausedRow = (j) => `<div class="qrow" data-key="${esc(j.id)}"><span class="grip off"></span><span class="place"></span>
    <span class="t1">${esc(j.course_name)}<small>${esc(j.title)}${j.hold ? " · 正在暂停" : ""}</small></span>
    ${j.hold ? "" : `<button class="btn small" data-job-act="continue" data-id="${esc(j.id)}">继续</button>`}${DOTS(j)}</div>`;
function board(jobs, limit, owner = "") {
  const { slots, queue, incoming, paused } = boardParts(jobs, limit), open = state.pausedOpen.has(owner);
  // Empty slots only matter as drop targets for the queue; otherwise 名额 n/limit in the heading says it.
  const empty = queue.length ? Math.max(0, limit - slots.length) : 0;
  return `<div class="board" data-board data-owner="${esc(owner)}" data-incoming="${incoming}">
    <div class="slots">${slots.map((j) => slotCard(j, owner)).join("")}${'<div class="slot vacant" data-slot=""><span>空位</span></div>'.repeat(empty)}</div>
    ${queue.length ? `<div class="board_head">排队<small>拖动排序，拖进格子即替换</small></div><div class="runs queue">${queue.map(queueRow).join("")}</div>` : ""}
    ${paused.length ? `<button class="board_head fold" data-paused-fold="${esc(owner)}" aria-expanded="${open}">已暂停 ${paused.length}<span class="chev_r" aria-hidden="true"></span></button>
      ${open ? `<div class="runs">${paused.map(pausedRow).join("")}</div>` : ""}` : ""}
  </div>`;
}
const boardCount = (jobs, limit) => { const n = boardParts(jobs, limit).slots.filter((j) => j.state === "running").length; return `名额 ${n}/${limit}`; };
const jobsOf = (owner) => owner ? state.sitePeople?.find((u) => u.id === owner)?.jobs || [] : state.jobs;
function jobAct(owner, id, action, body = {}) {
  const url = owner ? `/api/admin/users/${owner}/jobs/${id}/${action}` : action === "stop" ? "/api/jobs/stop" : `/api/jobs/${action}`;
  return api(url, { method: "POST", body: owner ? body : { id, ...body } })
    .then((r) => {
      const text = r?.message || (action === "timer" ? (body.at ? `定时 ${hhmm(body.at)} 暂停` : "已取消定时暂停")
        : { stop: "正在停止…", pause: "已暂停", continue: "已排到最后" }[action]);
      if (text) toast(text);
      if (owner) loadSiteJobs();
    },
          (e) => toast(e.message));
}

// The ⋯ menu of one job, floating above the page so live repaints leave it alone.
const jobMenu = document.createElement("div");
jobMenu.className = "menu job_menu";
jobMenu.setAttribute("role", "menu");
jobMenu.hidden = true;
document.body.appendChild(jobMenu);
let menuAt = null, pick = null;
function placeJobMenu() {
  const h = jobMenu.offsetHeight, w = jobMenu.offsetWidth;
  jobMenu.style.left = `${Math.max(8, Math.min(menuAt.right - w, innerWidth - w - 8))}px`;
  jobMenu.style.top = `${menuAt.bottom + 4 + h > innerHeight - 8 ? menuAt.top - h - 4 : menuAt.bottom + 4}px`;
}
function openJobMenu(button) {
  const owner = button.closest("[data-board]").dataset.owner, id = button.dataset.jobMenu;
  const j = jobsOf(owner).find((x) => x.id === id);
  if (!j) return;
  const row = (act, label, extra = "") => `<button class="menu_row${act === "stop" ? " danger" : ""}" role="menuitem" data-job-act="${act}" data-id="${esc(id)}" data-owner="${esc(owner)}" ${extra}><span class="grow">${label}</span></button>`;
  jobMenu.innerHTML = [
    owner ? "" : `<button class="menu_row" role="menuitem" data-open="${esc(id)}"><span class="grow">查看</span></button>`,
    j.state === "queued" && !j.hold ? row("move", "移到最前", 'data-to="0"') : "",
    !j.hold && (j.state === "queued" || (inSlot(j) && learns(j))) ? row("pause", "暂停") : "",
    j.pause_at ? row("timer", "取消定时暂停", 'data-at=""')
      : learns(j) && !j.hold && !isPaused(j) ? `<button class="menu_row" role="menuitem" data-timer-pick="${esc(id)}" data-owner="${esc(owner)}" data-menu-keep><span class="grow">定时暂停</span></button>` : "",
    j.state === "paused" ? row("continue", "继续") : "",
    row("stop", "停止", 'data-confirm="确认停止"'),
  ].join("");
  jobMenu.getAnimations().filter((a) => a.id === "out").forEach((a) => a.cancel());  // reopened while fading out
  jobMenu.classList.remove("picking");
  jobMenu.hidden = false;
  menuAt = button.getBoundingClientRect();
  placeJobMenu();
}
/* 定时暂停: the menu turns into a picker of half-hour marks, from five minutes out to a day ahead (the server's limit).
   Steps keep the menu open (data-menu-keep); 确定 is a plain job action. */
const HALF = 1800, MARKS = 47;
function paintPick() {
  const { owner, id, first, i } = pick, at = first + i * HALF;
  jobMenu.innerHTML = `<div class="timer_pick" data-menu-keep><span>暂停于</span>
      <span class="stepper"><button class="btn small" data-timer-step="-1" aria-label="提前" ${i <= 0 ? "disabled" : ""}>−</button>
        <output>${hhmm(at)}</output><button class="btn small" data-timer-step="1" aria-label="推后" ${i >= MARKS - 1 ? "disabled" : ""}>＋</button></span></div>
    <div class="timer_ok"><button class="btn small primary" data-job-act="timer" data-id="${esc(id)}" data-owner="${esc(owner)}" data-at="${at}">确定</button></div>`;
}
jobMenu.addEventListener("click", (event) => {
  const start = event.target.closest("[data-timer-pick]"), step = event.target.closest("[data-timer-step]");
  if (start) {
    const soon = new Date(Date.now() + 5 * 60e3);
    soon.setMinutes(soon.getMinutes() < 30 ? 30 : 60, 0, 0);
    pick = { owner: start.dataset.owner, id: start.dataset.timerPick, first: soon / 1000, i: 2 };
    jobMenu.classList.add("picking");
    paintPick();
    placeJobMenu();
  } else if (step && pick) {
    pick.i = Math.max(0, Math.min(MARKS - 1, pick.i + Number(step.dataset.timerStep)));
    paintPick();
  }
});
function closeJobMenu() {
  if (jobMenu.hidden || jobMenu.getAnimations().some((a) => a.id === "out")) return;
  const out = moves(jobMenu, [{ clipPath: "inset(-30px)" }, { clipPath: "inset(-30px -30px calc(100% + 30px) -30px)", transform: "translateY(-4px)" }],
    { duration: 240, easing: EASE_IO, id: "out" });
  if (out) out.onfinish = () => { jobMenu.hidden = true; jobMenu.classList.remove("picking"); out.cancel(); };
  else { jobMenu.hidden = true; jobMenu.classList.remove("picking"); }
}

// Dragging a queued job by its grip (mouse or finger): a ghost follows the pointer; the slot under it, or the gap
// between queue rows, is marked; dropping sends the move. Repaints wait until the drop (see repaint).
let drag = null;
document.addEventListener("pointerdown", (event) => {
  const grip = event.target.closest("[data-grip]");
  if (!grip || event.button > 0) return;
  event.preventDefault();
  closeJobMenu();
  const row = grip.closest("[data-drag]"), at = row.getBoundingClientRect(), ghost = row.cloneNode(true);
  ghost.classList.add("ghost");
  // A card-sized ghost, held where it was grabbed: a full-width row would cover the slots it is dropped on.
  Object.assign(ghost.style, { width: `${Math.min(at.width, 320)}px`, left: `${at.left}px`, top: `${at.top}px` });
  document.body.appendChild(ghost);
  row.classList.add("dragging");
  document.body.classList.add("dragging");
  drag = { row, ghost, box: row.closest("[data-board]"), x: event.clientX - at.left, y: event.clientY - at.top, target: null };
});
document.addEventListener("pointermove", (event) => {
  if (!drag) return;
  drag.ghost.style.left = `${event.clientX - Math.min(drag.x, 300)}px`;
  drag.ghost.style.top = `${event.clientY - drag.y}px`;
  // Near the top or bottom edge the page scrolls, so a long queue can be dragged end to end on a phone.
  if (event.clientY < 72 || event.clientY > innerHeight - 72) scrollBy(0, event.clientY < 72 ? -14 : 14);
  drag.box.querySelectorAll(".drop, .drop_before, .drop_after").forEach((el) => el.classList.remove("drop", "drop_before", "drop_after"));
  drag.target = null;
  const slot = document.elementFromPoint(event.clientX, event.clientY)?.closest("[data-slot]");
  if (slot && drag.box.contains(slot) && !slot.hasAttribute("data-locked")) {
    slot.classList.add("drop");
    drag.target = slot.dataset.slot ? { swap: slot.dataset.slot } : { to: 0 };
    return;
  }
  const list = drag.row.parentElement.getBoundingClientRect();
  if (event.clientY < list.top - 24 || event.clientY > list.bottom + 24) return;
  const rows = [...drag.row.parentElement.querySelectorAll("[data-drag]")].filter((r) => r !== drag.row);
  const before = rows.findIndex((r) => { const b = r.getBoundingClientRect(); return event.clientY < b.top + b.height / 2; });
  if (before >= 0) rows[before].classList.add("drop_before");
  else rows[rows.length - 1]?.classList.add("drop_after");
  // The server's queue also counts the jobs shown starting in a slot, which come first.
  drag.target = { to: (before < 0 ? rows.length : before) + Number(drag.box.dataset.incoming) };
});
function endDrag() {
  if (!drag) return;
  const { row, ghost, box, target } = drag;
  drag = null;
  ghost.remove();
  row.classList.remove("dragging");
  document.body.classList.remove("dragging");
  box.querySelectorAll(".drop, .drop_before, .drop_after").forEach((el) => el.classList.remove("drop", "drop_before", "drop_after"));
  if (target) jobAct(box.dataset.owner, row.dataset.drag, "move", target);
  repaint();
}
document.addEventListener("pointerup", endDrag);
document.addEventListener("pointercancel", endDrag);
const siteCount = () => state.siteJobs || 0;
let siteTimer = 0;
async function loadSiteJobs() {
  clearTimeout(siteTimer);
  const here = () => location.hash === "#/jobs/all";
  // Refresh every 5 seconds while the list is open; paused while hidden or a stop button is armed.
  if (!document.hidden && !document.querySelector(".armed")) {
    try {
      state.sitePeople = (await api("/api/admin/jobs")).people;
      state.siteJobs = state.sitePeople.reduce((sum, u) => sum + u.jobs.length, 0);
    } catch (error) { toast(error.message); state.sitePeople = state.sitePeople || []; }
    renderSidebar();
    if (here()) repaint();
  }
  if (here()) siteTimer = setTimeout(loadSiteJobs, 5000);
}

export { board, boardCount, closeJobMenu, drag, isPaused, jobAct, jobMenu, loadSiteJobs, openJobMenu, siteCount };
