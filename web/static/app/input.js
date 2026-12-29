// The command palette, and the page-wide click and key handling.
import { $, COLOR, ICON, esc, ring } from "./base.js";
import { courseOf, focusedJob, go, key, platformOf, session, state, toggleTheme } from "./api.js";
import { closeMe, closePlat, homeOf, openPlat, platKey, renderSidebar, switchPlatform } from "./sidebar.js";
import { page } from "./motion.js";
import { loadUnits, stopUnitsSync, toggleUnitsSync } from "./units.js";
import { closeJobMenu, jobAct, jobMenu, openJobMenu } from "./board.js";
import { STAMP, loadEarned, loadPapers } from "./course.js";
import { closeSheet, openSheet, renderFocus, renderPlayer, sheet } from "./player.js";
import { repaint, stopJob } from "./jobs.js";
import { signOut } from "./router.js";

/* ---------------------------------------------------------------- palette */

const overlay = $("[data-overlay]");
const finderInput = $("input", overlay);
const finderList = $(".rows", overlay);
let finderItems = [], finderIndex = 0;
function openFinder() { overlay.classList.add("open"); finderInput.value = ""; finderIndex = 0; paintFinder(); finderInput.focus(); }
function closeFinder() { overlay.classList.remove("open"); }
function paintFinder() {
  const q = finderInput.value.trim().toLowerCase();
  const match = (text) => !q || text.toLowerCase().includes(q);
  const pages = [["#/jobs", ICON.pulse, "任务"], ["#/settings", ICON.gear, "设置"], ...(session.user?.role === "admin" ? [["#/admin", ICON.shield, "管理后台"]] : []),
    ...state.platforms.map((p) => [homeOf(p), `<span class="dot ${p.id}"></span>`, `切换到 ${p.name}`])]
    .filter(([, , label]) => match(label)).map(([hash, icon, label]) => ({ hash, icon, label, meta: "页面" }));
  const courses = state.platforms.flatMap((p) => (state.courses[p.id] || []).filter((c) => match(c.name))
    .map((c) => ({ hash: `#/course/${p.id}/${c.id}`, icon: ring(c.progress, COLOR[p.id]), label: c.name, meta: `${p.short} 课程` })));
  const papers = q ? state.platforms.flatMap((p) => (state.courses[p.id] || []).flatMap((c) => (state.papers[key(p.id, c.id)] || [])
    .filter((x) => match(x.name)).map((x) => ({ hash: `#/course/${p.id}/${c.id}/answer`, icon: `<span class="stamp ${STAMP[x.category] || ""}">${esc((x.category || "作")[0])}</span>`, label: x.name, meta: c.name })))).slice(0, 8) : [];
  finderItems = [...courses, ...pages, ...papers];
  finderIndex = Math.min(finderIndex, Math.max(0, finderItems.length - 1));
  let i = 0;
  const groups = [courses, pages, papers].filter((g) => g.length).map((g) => g.map(() => {
    const it = finderItems[i];
    const html = `<button class="prow" data-i="${i}" aria-selected="${i === finderIndex}">${it.icon}<span>${esc(it.label)}</span><span class="meta">${esc(it.meta)}</span></button>`;
    i += 1;
    return html;
  }).join(""));
  finderList.innerHTML = groups.join('<div class="psep"></div>') || `<div class="prow_empty">没有找到匹配的课程、试卷或页面</div>`;
  finderList.querySelectorAll("[data-i]").forEach((el) => (el.onclick = () => { closeFinder(); go(finderItems[el.dataset.i].hash); }));
  finderList.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
}
finderInput.addEventListener("input", () => { finderIndex = 0; paintFinder(); });
overlay.addEventListener("click", (event) => { if (event.target === overlay) closeFinder(); });

/* ---------------------------------------------------------------- global input */

function pageClick(event) {
  const t = event.target;
  if (!t.closest("[data-job-menu], [data-menu-keep]")) closeJobMenu();  // its items still act below: the hidden menu keeps them
  if (state.meOpen && !t.closest("[data-me]")) closeMe();
  if (state.platOpen && !t.closest(".plat_switch")) closePlat();
  const pick = t.closest("[data-plat-pick]");
  if (pick) { state.platOpen = false; switchPlatform(pick.dataset.platPick); return; }
  const platBtn = t.closest("[data-plat-switch]");
  if (platBtn) { if (state.platOpen) closePlat(); else openPlat(); return; }
  if (t.closest("[data-me]")) { if (state.meOpen) closeMe(); else { state.meOpen = true; renderSidebar(); } return; }
  if (t.closest("[data-signout]")) { stopUnitsSync(); signOut(); return; }
  const target = t.closest("[data-go]"); if (target) { closeSheet(); go(target.dataset.go); }
  if (t.closest("[data-find]")) openFinder();
  if (t.closest("[data-toggle-theme]")) toggleTheme();
  // Opening turns this very button into 收起; stop here so the same click doesn't close it again.
  const open = t.closest("[data-open]"); if (open) { openSheet(open.dataset.open); return; }
  if (t.closest("[data-close]")) closeSheet();
  const stop = t.closest("[data-stop]"); if (stop) stopJob(stop.dataset.stop);
  const menuButton = t.closest("[data-job-menu]");
  if (menuButton) { if (jobMenu.hidden || jobMenu.dataset.for !== menuButton.dataset.jobMenu) { openJobMenu(menuButton); jobMenu.dataset.for = menuButton.dataset.jobMenu; } else closeJobMenu(); }
  const act = t.closest("[data-job-act]");
  if (act) {
    const { id, jobAct: action, to, at } = act.dataset, owner = act.dataset.owner ?? act.closest("[data-board]")?.dataset.owner ?? "";
    jobAct(owner, id, action, to != null ? { to: Number(to) } : at != null ? { at: at ? Number(at) : null } : {});
  }
  const fold = t.closest("[data-paused-fold]");
  if (fold) { const k = fold.dataset.pausedFold; state.pausedOpen.has(k) ? state.pausedOpen.delete(k) : state.pausedOpen.add(k); repaint(); }
  const focus = t.closest("[data-focus]"); if (focus) { state.focus = focus.dataset.focus; renderFocus(); renderPlayer(); }
  if (t.closest("[data-dismiss]")) { state.lastDone = null; repaint(); }
  const filter = t.closest("[data-filter]"); if (filter) { state.logFilter = filter.dataset.filter; renderFocus(); }
  const papersRetry = t.closest("[data-papers-retry]");
  if (papersRetry) {
    const [pid, ...rest] = papersRetry.dataset.papersRetry.split(":"), p = platformOf(pid), c = courseOf(pid, rest.join(":"));
    delete state.paperErrors[papersRetry.dataset.papersRetry];
    if (p && c) loadPapers(p, c);
    repaint();
  }
  const papersFresh = t.closest("[data-papers-fresh]");
  if (papersFresh) {
    const [pid, ...rest] = papersFresh.dataset.papersFresh.split(":"), p = platformOf(pid), c = courseOf(pid, rest.join(":"));
    if (p && c) { loadPapers(p, c, true, true); if (c.shares) loadEarned(p, c, true); }
  }
  const unitsFresh = t.closest("[data-units-fresh]");
  if (unitsFresh) {
    const [pid, ...rest] = unitsFresh.dataset.unitsFresh.split(":");
    const cid = rest.join(":");
    loadUnits(pid, cid, true).then((updated) => {
      if (!updated || pid !== "cx") return;
      const p = platformOf(pid), c = courseOf(pid, cid);
      if (p?.features.answer && c && c.features?.answer !== false) loadPapers(p, c, true);
    });
  }
  const unitsSync = t.closest("[data-units-sync]");
  if (unitsSync) { const [pid, ...rest] = unitsSync.dataset.unitsSync.split(":"); toggleUnitsSync(pid, rest.join(":")); }
  const retry = t.closest("[data-units-retry]");
  if (retry) { const [pid, ...rest] = retry.dataset.unitsRetry.split(":"); delete state.units[retry.dataset.unitsRetry]; loadUnits(pid, rest.join(":")); repaint(); }
}

window.addEventListener("keydown", (event) => {
  const mod = event.metaKey || event.ctrlKey;
  if (event.key === "Escape" && !jobMenu.hidden) { closeJobMenu(); return; }
  // While the platform list is open the keyboard belongs to the list: arrows, Enter and Esc only, and no
  // page-wide shortcut (s / f / ⇧S …) may fire through it.
  if (state.platOpen) { platKey(event); return; }
  if (overlay.classList.contains("open")) {
    if (event.key === "Escape" || (mod && event.key.toLowerCase() === "k")) { event.preventDefault(); closeFinder(); }
    else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      finderIndex = (finderIndex + (event.key === "ArrowDown" ? 1 : -1) + finderItems.length) % Math.max(1, finderItems.length);
      paintFinder();
    } else if (event.key === "Enter" && finderItems[finderIndex]) { closeFinder(); go(finderItems[finderIndex].hash); }
    return;
  }
  // ⌘1…⌘9: one key per platform, however many the server lists.
  if (mod && /^[1-9]$/.test(event.key) && state.platforms[event.key - 1]) { event.preventDefault(); switchPlatform(state.platforms[event.key - 1].id); return; }
  if (mod && event.key.toLowerCase() === "k") { event.preventDefault(); openFinder(); return; }
  if (mod && event.key.toLowerCase() === "j") { event.preventDefault(); toggleTheme(); return; }
  if (mod && event.key === ",") { event.preventDefault(); go("#/settings"); return; }
  if (event.key === "Escape" && state.meOpen) { closeMe(); return; }
  if (event.key === "Escape") { closeSheet(); return; }
  if (mod || event.altKey || event.target.closest("input, textarea, select") || document.body.classList.contains("signed-out")) return;
  if (event.key === "S" && event.shiftKey) { stopJob(focusedJob()?.id); return; }
  if (event.key === "f") { if (sheet.classList.contains("open")) closeSheet(); else openSheet(); return; }
  if (event.key === "s") $('[data-start]:not([disabled])', page)?.click();
});

export { pageClick };
