// The sidebar, and the phone's top bar and tab bar.
import { $, ICON, esc, inkOf, ring, store } from "./base.js";
import { go, platformOf, session, state } from "./api.js";
import { EASE_IO, moves, patch } from "./motion.js";
import { siteCount } from "./board.js";
import { adaptVisible, unseenFixed } from "./adapt.js";

/* ---------------------------------------------------------------- sidebar */

const INITIAL = { mooc: "M", zhs: "智", zyk: "资", cx: "学" };

// MOOC and 资源库 share one 职教云 SSO login; group them into a single account row while keeping
// their course tabs separate in the sidebar.
function accountGroups(platforms = state.platforms) {
  const groups = [];
  let zjy = null;
  for (const p of platforms) {
    if (p.login === "browser") {
      if (!zjy) {
        zjy = { id: p.id, icon: p.id, initial: "职", name: "职教云", login: "browser", members: [] };
        groups.push(zjy);
      }
      zjy.members.push(p);
    } else {
      groups.push({ id: p.id, icon: p.id, initial: INITIAL[p.id] || p.name.slice(0, 1), name: p.name, login: p.login, members: [p] });
    }
  }
  return groups.map((g) => {
    const logged_in = g.members.some((m) => m.logged_in);
    // Members without a usable login: the row says which, and keeps a sign-in entry for them.
    const missing = g.members.filter((m) => !m.logged_in);
    const lapsed = !logged_in && missing.some((m) => m.lapsed);
    const primary = g.members[0];
    let status;
    if (g.members.length === 1) {
      status = platformStatus(primary);
    } else if (!logged_in) {
      status = lapsed ? "登录已过期 · MOOC / 资源库" : "未登录 · MOOC / 资源库";
    } else {
      status = g.members.map((m) => (m.logged_in
        ? (state.courses[m.id] ? `${m.short} ${state.courses[m.id].length} 门` : `${m.short} 已登录`)
        : `${m.short} ${m.lapsed ? "已过期" : "未登录"}`)).join(" · ");
    }
    return {
      ...g,
      logged_in,
      lapsed,
      needs_login: missing.length > 0,
      // Where the row's sign-in entry goes: the member that still has to sign in.
      loginId: (missing[0] || primary).id,
      rescan: primary.rescan,
      rescan_at: primary.rescan_at,
      status,
      loginLabel: g.login === "browser" ? "职教云登录" : "登录",
    };
  });
}
// The sign-in centre's ticket lapsed: studying carries on, the Q&A board waits for a fresh scan.
const rescanLink = (p) => `#/login/${p.id}/again`;
// It lasts eight hours from the scan (rescan_at); the last stretch is the time to finish today's Q&A or scan early.
const QA_TTL = 8 * 3600;
const QA_SOON = 90 * 60;
const QA_RING_C = 2 * Math.PI * 14;
const qaLeft = (p) => (p.rescan_at ? p.rescan_at - Date.now() / 1000 : null);
const qaSoon = (p) => !p.rescan && qaLeft(p) !== null && qaLeft(p) < QA_SOON;
const rescannable = (p) => p.rescan || Boolean(p.rescan_at);
function hoursLeft(sec) {
  const min = Math.max(1, Math.ceil(sec / 60));
  return min < 60 ? `${min} 分钟` : `${Math.floor(min / 60)} 小时${min % 60 ? ` ${min % 60} 分` : ""}`;
}
function qaClockParts(sec) {
  const total = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  return {
    total,
    text: `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`,
    ratio: Math.max(0, Math.min(1, total / QA_TTL)),
    hDeg: ((h % 12) + m / 60) * 30,
    mDeg: (m + s / 60) * 6,
    sDeg: s * 6,
  };
}
function qaUntil(ts) {
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}
const QA_DIAL_TICKS = Array.from({ length: 12 }, (_, i) => {
  const major = i % 3 === 0;
  return `<line x1="18" y1="${major ? 5.2 : 5.8}" x2="18" y2="${major ? 7.4 : 7.2}" class="qa_tick${major ? " major" : ""}" transform="rotate(${i * 30} 18 18)"/>`;
}).join("");
function qaClock(p) {
  const left = qaLeft(p);
  const lapsed = Boolean(p.rescan) || (left !== null && left <= 0);
  if (!lapsed && !(left > 0)) return "";
  const soon = !lapsed && qaSoon(p);
  const parts = qaClockParts(lapsed ? 0 : left);
  const offset = (QA_RING_C * (1 - parts.ratio)).toFixed(2);
  const stateClass = lapsed ? " lapsed" : soon ? " soon" : "";
  const sub = lapsed ? "问答区已失效" : soon ? `即将到期 · 至 ${qaUntil(p.rescan_at)}` : `有效至 ${qaUntil(p.rescan_at)}`;
  const title = lapsed ? "登录中心票据已失效，重新扫码后问答区可用 8 小时"
    : `问答区有效倒计时（有效期 8 小时，至 ${qaUntil(p.rescan_at)}）`;
  return `<div class="qa_clock${stateClass}" data-qa-clock="${p.id}" title="${title}" aria-label="问答区剩余 ${parts.text}，${sub}">
    <svg class="qa_dial" viewBox="0 0 36 36" width="36" height="36" aria-hidden="true">
      <circle class="qa_face" cx="18" cy="18" r="16.5"/>
      <circle class="qa_track" cx="18" cy="18" r="14"/>
      <circle class="qa_arc" data-qa-arc cx="18" cy="18" r="14" stroke-dasharray="${QA_RING_C.toFixed(2)}" stroke-dashoffset="${offset}" transform="rotate(-90 18 18)"/>
      ${QA_DIAL_TICKS}
      <line class="qa_hand qa_hand_h" data-qa-h x1="18" y1="18" x2="18" y2="11.4" transform="rotate(${parts.hDeg.toFixed(1)} 18 18)"/>
      <line class="qa_hand qa_hand_m" data-qa-m x1="18" y1="18" x2="18" y2="8.8" transform="rotate(${parts.mDeg.toFixed(1)} 18 18)"/>
      ${lapsed ? "" : `<line class="qa_hand qa_hand_s" data-qa-s x1="18" y1="20.4" x2="18" y2="7.8" transform="rotate(${parts.sDeg.toFixed(1)} 18 18)"/>`}
      <circle class="qa_pin" cx="18" cy="18" r="1.5"/>
    </svg>
    <div class="qa_clock_meta">
      <span class="qa_clock_num mono" data-qa-clock-num>${parts.text}</span>
      <span class="qa_clock_sub">${sub}</span>
    </div>
  </div>`;
}
function currentPlatform() {
  return platformOf(state.current) || state.platforms.find((p) => p.logged_in) || state.platforms[state.platforms.length - 1];
}
function platformStatus(p) {
  if (!p.logged_in) return p.lapsed ? "登录已过期" : "未登录";
  if (p.rescan) return "问答区要重新扫码";
  if (qaSoon(p)) return `问答区还能用 ${hoursLeft(qaLeft(p))}`;
  return state.courses[p.id] ? `已登录 · ${state.courses[p.id].length} 门课程` : "已登录";
}
const PHONE = matchMedia("(max-width: 860px)");
// Studia's history keeps only the last few jobs, and courses learnt on the platform never enter it: go by the platform's progress.
const learnt = (c) => Number(c.progress) >= 100 ? "已学完" : Number(c.progress) > 0 ? "还没学完" : "还没学过";
function homeOf(p) {
  if (!p.logged_in) return `#/login/${p.id}`;
  // Phones open the course list (the 课程 tab); the desktop sidebar already lists them, so open the first course.
  const first = (state.courses[p.id] || [])[0];
  return PHONE.matches || !first ? "#/home" : `#/course/${p.id}/${first.id}`;
}
function switchPlatform(pid, navigate = true) {
  state.current = pid;
  store.set("studia-platform", pid);
  if (navigate) go(homeOf(platformOf(pid)));
  else renderSidebar();
}

function jobPill() {
  const site = session.user?.role === "admin" ? siteCount() : 0;
  if (site) return `<span class="live">${state.jobs.length + site} 个进行中</span>`;
  if (state.jobs.length) return state.jobs.every((j) => j.state !== "running")
    ? `<span class="live">${state.jobs.some((j) => j.state === "queued") ? "排队中" : "已暂停"}</span>` : `<span class="live">${state.jobs.filter((j) => j.state !== "paused").length} 个进行中</span>`;
  // Only what is running gets a count; past runs are not a number to watch.
  return state.history[0]?.state === "waiting" ? '<span class="live waiting">等你操作</span>' : "";
}

function renderSidebar() {
  const p = currentPlatform();
  if (!p) return;
  const view = state.view;
  const item = (hash, icon, label, extra = "", cls = "") =>
    `<button class="nav_item ${cls}" data-go="${hash}" aria-current="${view === hash || view.startsWith(`${hash}/`)}">${icon}<span class="label">${esc(label)}</span>${extra}</button>`;
  const platforms = `<div class="plat_seg" role="tablist" style="--n:${state.platforms.length};--i:${Math.max(0, state.platforms.indexOf(p))}">${state.platforms.map((x, i) =>
    `<button role="tab" aria-selected="${x.id === p.id}" data-switch="${x.id}" title="${esc(platformStatus(x))} · ⌘${i + 1}">${esc(x.short)}${
      state.jobs.some((j) => j.platform === x.id) ? '<i class="busy"></i>' : ""}</button>`).join("")}</div>`;
  patch($(".switcher_wrap"), platforms);

  const courses = [];
  if (!p.logged_in) {
    const loginText = p.login === "browser"
      ? (p.lapsed ? "重新登录职教云" : "职教云登录")
      : `${p.lapsed ? "重新" : ""}登录${/^[A-Za-z]/.test(p.short) ? " " : ""}${p.short}`;
    courses.push(item(`#/login/${p.id}`, ICON.login, loginText));
  }
  else if (!state.courses[p.id]) courses.push(`<div class="nav_item quiet loading"><span class="label">正在读取课程…</span></div>`);
  else courses.push(...state.courses[p.id].map((c) => {
    const busy = state.jobs.some((j) => j.platform === p.id && j.course === c.id);
    return item(`#/course/${p.id}/${c.id}`, ring(c.progress, inkOf(c)), c.name,
      busy ? '<span class="live"></span>' : c.progress == null ? "" : `<span class="count">${esc(c.progress)}%</span>`);
  }));
  if (!courses.length) courses.push(`<div class="nav_item quiet"><span class="label">没有课程</span></div>`);
  patch($(".nav"), item("#/jobs", ICON.pulse, "任务", jobPill())

    + `<div class="nav_label">${p.logged_in ? "课程" : esc(p.short)}</div>` + courses.join(""));

  // One account button at the bottom; settings, the admin console, theme and sign-out live in its menu.
  const me = session.user;
  const night = document.documentElement.dataset.theme === "night";
  const name = me ? me.username : "本机";
  const initial = me ? me.username.slice(0, 1).toUpperCase() : "本";
  const role = me ? (me.role === "admin" ? "管理员" : "成员") : "只有这台电脑能访问";
  const admin = me?.role === "admin";
  const under = (...prefixes) => prefixes.some((x) => view.startsWith(x));
  patch($(".side_foot"), `<button class="me" data-me aria-haspopup="menu" aria-expanded="${state.meOpen}" aria-current="${under("#/me", "#/profile", "#/settings", "#/admin", "#/adapt")}">
      <span class="avatar">${esc(initial)}</span><span class="who"><b>${esc(name)}</b><small>${role}</small></span>
      <span class="chev">${ICON.updown}</span></button>
    ${state.meOpen ? `<div class="menu me_menu" role="menu">
      ${me ? `<button class="menu_row" role="menuitem" data-go="#/profile">${ICON.user}<span class="grow">个人资料</span></button>` : ""}
      ${adaptVisible() ? `<button class="menu_row" role="menuitem" data-go="#/adapt">${ICON.cells}<span class="grow">适配进度</span>${unseenFixed().length ? `<b class="badge">${unseenFixed().length}</b>` : ""}</button>` : ""}
      <button class="menu_row" role="menuitem" data-go="#/settings">${ICON.gear}<span class="grow">设置</span><span class="kbd">⌘,</span></button>
      ${admin ? `<button class="menu_row" role="menuitem" data-go="#/admin">${ICON.shield}<span class="grow">管理后台</span></button>` : ""}
      <div class="psep"></div>
      <button class="menu_row" role="menuitem" data-toggle-theme>${night ? ICON.sun : ICON.moon}<span class="grow">${night ? "日间模式" : "夜读模式"}</span><span class="kbd">⌘J</span></button>
      ${me ? `<div class="psep"></div><button class="menu_row danger" role="menuitem" data-signout>${ICON.logout}<span class="grow">退出 Studia</span></button>` : ""}
    </div>` : ""}`);

  // Phones: three tabs at the bottom; a page one level down (a course, a settings tab) gets a back
  // button in the top bar instead of the logo. The platform switch only sits on the overview.
  const back = under("#/course") ? ["#/home", "课程"] : under("#/profile", "#/settings", "#/admin", "#/adapt") ? ["#/me", "我的"] : null;
  patch($(".mbar"), back ? `<button class="mback" data-go="${back[0]}">${ICON.back}<span>${back[1]}</span></button><span class="grow"></span>`
    : `<img class="mark" src="icon.svg" alt=""><b>Studia</b><span class="grow"></span>${under("#/home", "#/login") ? platforms : ""}`);
  const jobsBadge = state.jobs.length + (admin ? siteCount() : 0);
  patch($(".mtabs"), `
    <button class="mtab" data-go="#/home" aria-current="${under("#/home", "#/course", "#/login")}">${ICON.cells}<span>课程</span></button>
    <button class="mtab" data-go="#/jobs" aria-current="${view === "#/jobs"}">${ICON.pulse}<span>任务</span>${jobsBadge ? `<b class="badge">${jobsBadge}</b>` : ""}</button>
    <button class="mtab" data-go="#/me" aria-current="${under("#/me", "#/profile", "#/settings", "#/admin", "#/adapt")}"><span class="avatar">${esc(initial)}</span><span>我的</span></button>`);
  placeInk();
}
// The account menu fades down before it is gone; a second close while it fades does nothing.
function closeMe() {
  const menu = $(".me_menu");
  if (menu?.getAnimations().some((a) => a.id === "out")) return;
  const done = () => { state.meOpen = false; renderSidebar(); };
  const out = menu && moves(menu, [{ clipPath: "inset(-30px)" }, { clipPath: "inset(calc(100% + 30px) -30px -30px -30px)", transform: "translateY(4px)" }],
    { duration: 260, easing: EASE_IO, id: "out", fill: "forwards" });
  if (out) out.onfinish = done; else done();
}
// The sidebar's highlight and the phone tab bar's mark sit under the current item and glide when it changes. Placed
// first without a transition (inked is off), so a page load does not slide them in from the top.
function placeInk() {
  const nav = $(".nav"), on = nav.querySelector('.nav_item[aria-current="true"]');
  if (on) {
    nav.style.setProperty("--ink-y", `${on.offsetTop}px`);
    nav.style.setProperty("--ink-h", `${on.offsetHeight}px`);
  }
  const tabs = $(".mtabs"), i = [...tabs.querySelectorAll(".mtab")].findIndex((t) => t.getAttribute("aria-current") === "true");
  if (i >= 0) tabs.style.setProperty("--i", i);
  for (const [el, shown] of [[nav, Boolean(on)], [tabs, i >= 0]]) {
    if (shown && !el.classList.contains("inked")) void el.offsetWidth;  // settle the position before it can animate
    el.classList.toggle("inked", shown);
  }
}

export {
  INITIAL, PHONE, QA_RING_C, QA_SOON, accountGroups, closeMe, currentPlatform, homeOf, hoursLeft, learnt, platformStatus, qaClock,
  qaClockParts, qaLeft, qaSoon, renderSidebar, rescanLink, rescannable, switchPlatform,
};
