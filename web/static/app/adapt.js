import { $, esc } from "./base.js";
import { api, platformOf, session, state } from "./api.js";
import { renderSidebar, rescanLink } from "./sidebar.js";
import { TYPE_OF, setPage } from "./motion.js";
import { closeModal } from "./account.js";

/* ---------------------------------------------------------------- 适配进度 (members, hosted): the problems they ran into */

// One answer-sheet cell says where a problem is: waiting (marker), being fixed (filling), fixed (inked), not
// supported (dashed). Members get just that; the evidence and the work stay in 管理后台 · 适配上报.
// The same four words on both sides: the admin panel, 适配进度 and the task history.
const ADAPT_STATUS = {
  open: ["waiting", "待处理", "waiting"], fixing: ["running", "处理中", ""],
  resolved: ["done", "已修好", "done"], ignored: ["skipped", "不支持", "stopped"],
};
// "12-01 13:14". (Not named when: Chrome has a global when() of its own, and a missing helper would silently call it.)
const shortTime = (t) => {
  const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");
  return `${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}`;
};
const lastAt = (r, status) => [...(r.timeline || [])].reverse().find((e) => !status || e.status === status)?.at || 0;
const reportOf = (check) => {
  if (!check) return null;
  const platform = String(check.platform || "").slice(0, 32), course = String(check.course_id || "").slice(0, 128);
  return (state.myReports || []).find((r) => course
    ? r.platform === platform && r.course_id === course : r.fingerprint === check.fingerprint) || null;
};
const unseenFixed = () => (state.myReports || []).filter((r) => r.status === "resolved" && lastAt(r, "resolved") > state.myReportsSeen);
// Administrators already see every report, with its evidence, in the admin panel.
const adaptVisible = () => session.mode === "hosted" && Boolean(session.user) && session.user.role !== "admin" && state.issueReport;

async function loadMyReports() {
  if (!adaptVisible()) return null;
  try {
    const data = await api("/api/my/reports");
    state.myReports = data.reports || [];
    state.myReportsSeen = data.seen_at || 0;
    state.adaptOn = data.enabled !== false;
    return data;
  } catch { return null; }
}

function markFixedSeen() {
  if (!unseenFixed().length) return;
  state.myReportsSeen = Date.now() / 1000;
  api("/api/my/reports/seen", { method: "POST", body: {} }).catch(() => {});
  renderSidebar();
}

// Course, then one line: what failed, or for 不支持 what to do instead (the admin's note, never cut off).
function adaptItem(r) {
  const [cell, word, tone] = ADAPT_STATUS[r.status] || ["", r.status, ""];
  const first = r.items?.[0];
  const note = r.status === "ignored" && r.note;
  const line = note ? [first?.name, note].filter(Boolean).join("：")
    : (first ? [first.name, first.detail || first.label].filter(Boolean).join(" · ") : "")
      + ((r.items?.length || 0) > 1 ? ` 等 ${r.items.length} 项` : "");
  return `<div class="adapt_item" data-key="${esc(r.id)}"><i class="cell ${cell}"></i>
      <span class="t1">${esc(r.course_name)}<small${note ? ' class="adapt_note"' : ""}>${esc(line)}</small></span>
      <span class="state ${tone}">${word}</span></div>`;
}

function paintAdapt() {
  const list = state.myReports || [];
  const head = `<h1 class="title">适配进度</h1>`;
  if (!state.adaptOn) return setPage(`${head}<div class="empty">管理员已关闭适配上报</div>`);
  if (!list.length) return setPage(`${head}<div class="empty">还没有遇到需要适配的问题</div>`);
  const group = (title, rows) => rows.length ? `<div class="section"><h2>${title}</h2><span class="aside">${rows.length}</span></div>
      <div class="runs">${rows.map((r) => adaptItem(r)).join("")}</div>` : "";
  setPage(head + group("未解决", list.filter((r) => r.status === "open" || r.status === "fixing"))
    + group("已解决", list.filter((r) => r.status === "resolved" || r.status === "ignored")));
  markFixedSeen();
}

// Once, after signing in: what got fixed since this person last looked.
function noticeFixed(tries = 0) {
  const fixed = unseenFixed();
  if (!fixed.length || state.view === "#/adapt") return;
  if (document.querySelector("dialog[open]")) {  // after the dialog that is up (an issue check, binding an email)
    if (tries < 30) setTimeout(() => noticeFixed(tries + 1), 4000);
    return;
  }
  const dialog = document.createElement("dialog");
  dialog.className = "modal fixed_modal";
  dialog.setAttribute("aria-labelledby", "fixed-modal-title");
  dialog.innerHTML = `<form method="dialog">
      <h3 id="fixed-modal-title" tabindex="-1" autofocus>适配好了</h3>
      <p class="sub">你之前遇到的问题已经修好</p>
      <div class="runs">${fixed.slice(0, 5).map((r) => adaptItem(r)).join("")}</div>
      ${fixed.length > 5 ? `<p class="issue_more">还有 ${fixed.length - 5} 项，见「我的 · 适配进度」</p>` : ""}
      <div class="modal_btns"><span class="grow"></span><button type="button" class="btn primary" data-fixed-close>知道了</button></div></form>`;
  document.body.appendChild(dialog);
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-fixed-close]", dialog).onclick = () => closeModal(dialog);
  markFixedSeen();
  dialog.showModal();
}

function fixButtons(j, i) {
  if (j.replay_of) return "";  // a 回放 says how it went on its report
  const type = TYPE_OF[j.title];
  // On a site the server already reported the problem: say where it is. A settled one links to 适配进度; an open one
  // opens the notice, where a note can still be added. Locally (nothing recorded) it is the plain report button.
  const known = reportOf(j.issue_check);
  const word = known && ADAPT_STATUS[known.status]?.[1];
  const issueBtn = !(state.issueReport && j.issue_check?.items?.length) ? ""
    : word && (known.status === "resolved" || known.status === "ignored") ? `<button class="btn small" data-go="#/adapt">${word}</button>`
    : `<button class="btn small" data-history-issue="${i}">${word || (session.mode === "hosted"
      ? (j.issue_check.filed ? "已上报" : "查看问题") : "上报问题")}</button>`;
  // An update stopped it and it was not restarted on its own (answering, or interrupted too long ago).
  if (j.state === "stopped" && j.summary === "更新时中断" && i === state.history.findIndex((x) => x.course === j.course && x.title === j.title)) {
    return type === "answer" ? `<button class="btn small" data-go="#/course/${j.platform}/${j.course}/answer">重新作答</button>`
      : `<button class="btn small primary" data-retry="${i}">重试</button>`;
  }
  if (j.state === "waiting") {
    const p = platformOf(j.platform);
    if ((type === "qa" || type === "ask") && p?.rescan) return `<button class="btn small primary" data-go="${rescanLink(p)}">重新扫码</button>`;
    if (/登录/.test(j.summary)) return `<button class="btn small primary" data-go="#/login/${j.platform}">重新登录</button>`;
    if (/时长/.test(j.summary)) return "";
    if (type === "qa" || type === "ask") return `<button class="btn small" data-retry="${i}">重试</button>`;
    if (type === "answer") return `<button class="btn small" data-go="#/course/${j.platform}/${j.course}/answer">验证后重新作答</button>`;
    return `<button class="btn small" data-retry="${i}">验证后重试</button>`;
  }
  if (j.state !== "error" || i !== state.history.findIndex((x) => x.course === j.course && x.title === j.title)) return issueBtn;
  if (type === "answer") return `${issueBtn}<button class="btn small" data-go="#/course/${j.platform}/${j.course}/answer">重新选择试卷</button>`;
  return `${issueBtn}<button class="btn small primary" data-retry="${i}">重试</button>`;
}

export { ADAPT_STATUS, adaptVisible, fixButtons, loadMyReports, noticeFixed, paintAdapt, shortTime, unseenFixed };
