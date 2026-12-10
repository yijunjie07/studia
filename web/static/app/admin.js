// 管理后台: its lists (paged, filtered, searched) and the console page.
import { $, ICON, esc, store } from "./base.js";
import { ago, api, go, session, state, toast } from "./api.js";
import { INITIAL } from "./sidebar.js";
import { EASE_IO, LABEL, STATE_WORD, applySpeed, demoSpeed, moves, page, scanned, setPage, setQuiet } from "./motion.js";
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
    (error) => { reportRuns.set(r.id, { key, error: error.message }); return []; });
  reportRuns.set(r.id, { key, promise });
  return promise;
}
// A report's status as a pill: the reports tab's colours, ADAPT_STATUS's words.
const STATUS_META_OF = (status) => [{ open: "wait", fixing: "blue" }[status] || "", ADAPT_STATUS[status]?.[1] || status];
// How a report item is being checked (web/hosting.py report_checks), in the words used everywhere.
const CHECK_WORD = {
  "replay:pass": ["blue", "回放通过"], "replay:fail": ["wait", "回放未过"], "replay:again": ["red", "又出现"],
  "rerun:pass": ["blue", "重跑通过"], "rerun:again": ["red", "又出现"], "rerun:wait": ["", "等重跑"],
};
const checkPill = (check) => {
  const [cls, word] = CHECK_WORD[`${check?.how}:${check?.state}`] || [];
  return word ? `<span class="pill ${cls}">${word}</span>` : "";
};
// A paper's result, as the task page says it (jobs.js STATUS).
const PAPER_WORD = { submitted: "已交卷", saved: "已保存答案", preview: "已生成答案", error: "出错", ai_error: "AI 出错", skipped: "跳过",
  submission_unknown: "交卷结果未知", waiting: "等你操作", paused: "已暂停", success: "完成" };
const EVALUATION_WORD = { submitted: "已提交五星评价", evaluated: "之前评价过", failed: "没能提交", skipped: "跳过" };
// 时间线: what one run did, in words, oldest first (time, level, text), from its story (core/observability/runs.py).
function storyRows(e) {
  const s = e.story || {}, rows = [];
  rows.push({ time: e.started ? shortTime(e.started) : "", level: "", text: `开始${e.job_title || LABEL[e.job_kind] || "任务"}` });
  if (s.units) {
    const u = s.units;
    rows.push({ time: "", level: u.failed ? "error" : u.skipped ? "warn" : "",
      text: [`完成 ${u.done} 个资源`, u.skipped ? `跳过 ${u.skipped} 个` : "", u.failed ? `失败 ${u.failed} 个` : ""].filter(Boolean).join("，") });
  }
  for (const p of s.papers || []) {
    rows.push({ time: "", level: ["error", "ai_error"].includes(p.status) ? "error" : ["submitted", "saved", "preview"].includes(p.status) ? "" : "warn",
      text: `${p.name}：${PAPER_WORD[p.status] || p.status || "未完成"}` });
  }
  for (const a of s.activities || []) {
    const text = a.name === "课程评价" ? `课程评价：${EVALUATION_WORD[a.status] || a.status}`
      : a.status === "failed" && !a.done && !a.failed ? `${a.name}：没能完成`
      : `${a.name}：${[a.done || a.failed || a.skipped ? `参与 ${a.done} 个` : "没有要参与的", a.skipped ? `跳过 ${a.skipped} 个` : "", a.failed ? `失败 ${a.failed} 个` : ""].filter(Boolean).join("，")}`;
    rows.push({ time: "", level: a.status === "failed" ? "error" : "", text });
  }
  for (const p of s.problems || []) {
    rows.push({ time: "", level: p.bucket === "failed" ? "error" : "warn", text: `${p.label}：${p.name}${p.detail && p.detail !== p.label ? `（${p.detail}）` : ""}` });
  }
  if (e.checks?.pass?.length) rows.push({ time: "", level: "", text: `重跑通过：${e.checks.pass.join("、")}` });
  if (e.checks?.fail?.length) rows.push({ time: "", level: "error", text: `又出现：${e.checks.fail.join("、")}` });
  rows.push({ time: e.ended ? shortTime(e.ended) : "", level: e.state === "error" ? "error" : "",
    text: `结束 · ${[STATE_WORD[e.state] || e.state, e.summary].filter(Boolean).join(" · ")}` });
  return rows;
}
// "13:14:05": the lines of one run sit within a day.
const clock = (t) => {
  const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");
  return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
};
const levelClass = (level) => (level === "error" ? "err" : level === "warn" ? "warn" : "");
// A run's lines in order; where a long run had its middle dropped, a line says how many.
function trailRows(run) {
  const rows = (run.trail || []).map((l) => ({ time: l.t ? clock(l.t) : "", level: l.level, text: l.text }));
  if (run.cut) rows.splice(run.cut_at || 60, 0, { time: "", level: "", text: `… 中间省略 ${run.cut} 行` });
  return rows;
}
function runMarkdown(runs) {
  const run = runs?.[0];
  if (!run?.trail?.length) return "";
  const head = [run.username, shortTime(run.started || run.at), run.job_title, STATE_WORD[run.state] || run.state].filter(Boolean).join(" · ");
  return `\n\n#### 最近一次运行（${head}）\n${trailRows(run).map((l) => `- ${l.time ? `[${l.time}] ` : ""}${l.text}`).join("\n")}`;
}
function replayMarkdown(replay) {
  if (!replay?.papers?.length) return "";
  return `\n\n#### 题目回放（当前代码）\n${replay.papers.map((p) => `- ${p.name}${p.kind ? `（${p.kind}）` : ""}：${p.ok}/${p.total} 题能解析${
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
    const events = data.timeline?.events || [];
    const who = (e) => (e.type === "run" ? e.username : ["found", "regressed", "replay_passed"].includes(e.event) ? "系统" : e.by || "管理员");
    const isProblem = (e) => e.type === "run" && (e.problems > 0 || e.state === "error" || e.checks?.fail?.length > 0);
    const people = [...new Set(events.map(who))];
    const FACETS = [
      ["result", "结果", [["problem", "出问题", isProblem], ["ok", "正常", (e) => e.type === "run" && !isProblem(e)],
        ["report", "上报变化", (e) => e.type === "report"]]],
      ["who", "成员", people.map((name) => [name, name, (e) => who(e) === name])],
      ["platform", "平台", [["mooc", "MOOC"], ["zhs", "智慧树"], ["zyk", "资源库"]].map(([k, name]) => [k, name, (e) => e.platform === k])],
      ["job", "任务", [["study", "自动学习", (e) => e.job_kind === "study"], ["answer", "AI 答题", (e) => e.job_kind === "answer"],
        ["other", "其他", (e) => e.type === "run" && e.job_kind !== "study" && e.job_kind !== "answer"]]],
    ];
    const text = (e) => [who(e), e.course_name, e.job_title, e.summary, e.note,
      ...((e.story?.problems) || []).map((p) => `${p.label} ${p.name}`), ...((e.story?.papers) || []).map((p) => p.name)].join(" ").toLowerCase();
    const found = events.filter((e) => !q || text(e).includes(q));
    const { rows, counts } = facetFilter("timeline", found, FACETS);
    // A report line says what happened to the report; a run's pill says how it went.
    const REPORT_WORD = { found: ["wait", "发现问题"], regressed: ["red", "又出现"], replay_passed: ["blue", "回放通过"] };
    const runPill = (e) => {
      const pills = [];
      const fresh = e.problems - (e.checks?.fail?.length || 0);  // a problem met again is counted as 又出现
      if (fresh > 0) pills.push(["wait", `${fresh} 个问题`]);
      if (e.checks?.pass?.length) pills.push(["blue", `重跑通过 ${e.checks.pass.length} 项`]);
      if (e.checks?.fail?.length) pills.push(["red", `又出现 ${e.checks.fail.length} 项`]);
      if (!pills.length) pills.push({ done: ["", "正常"], error: ["red", "失败"], waiting: ["wait", "等你操作"], stopped: ["", "已停止"] }[e.state] || ["", STATE_WORD[e.state] || e.state]);
      return pills.map(([cls, word]) => `<span class="pill ${cls}">${esc(word)}</span>`).join("");
    };
    const timelineRow = (e) => {
      const plat = `<span class="plat ${esc(e.platform)}">${INITIAL[e.platform] || "?"}</span>`;
      if (e.type === "report") {
        const [cls, word] = REPORT_WORD[e.event] || [STATUS_META_OF(e.status)[0], `设为${STATUS_META_OF(e.status)[1]}`];
        return `<div class="report_entry" data-key="${esc(e.id)}">
          <div class="model report_row timeline_row" role="button" tabindex="0" data-timeline-report="${esc(e.report_id)}" data-course="${esc(e.course_name)}">
            ${plat}<span class="m1"><b>${esc(who(e))}</b><span class="timeline_course">${esc(e.course_name)}</span>
            <small class="sans">${shortTime(e.at)} · 适配上报${e.note ? ` · ${esc(e.note)}` : ""}</small></span>
            <span class="row_btns"><span class="pill ${cls}">${esc(word)}</span></span></div></div>`;
      }
      const open = state.timelineOpen === e.id;
      return `<div class="report_entry ${open ? "open" : ""}" data-key="${esc(e.id)}">
        <div class="model report_row timeline_row" role="button" tabindex="0" data-timeline-open="${esc(e.id)}" aria-expanded="${open}">
          ${plat}<span class="m1"><b>${esc(e.username)}</b><span class="timeline_course">${esc(e.course_name)}</span>
          <small class="sans">${shortTime(e.ended || e.at)} · ${esc(e.job_title || LABEL[e.job_kind] || "任务")}</small></span>
          <span class="row_btns">${runPill(e)}</span></div>
        ${open ? `<div class="report_detail" data-timeline-detail="${esc(e.id)}">
          <div class="report_logs timeline_story">${storyRows(e).map((l) => `<div class="line ${levelClass(l.level)}">
            <time>${esc(l.time)}</time><span class="lv"></span><span class="msg">${esc(l.text)}</span></div>`).join("")}</div>
          ${e.report_id ? `<button class="link" data-timeline-report="${esc(e.report_id)}" data-course="${esc(e.course_name)}">去看上报 →</button>` : ""}</div>` : ""}</div>`;
    };
    body = `${listTools("timeline", "搜索成员或课程", FACETS, counts)}
      <div class="models">${pageOf("timeline", rows).map(timelineRow).join("")
        || `<div class="model plain"><span class="m1"><small class="sans">${events.length ? "没有符合条件的记录" : `最近 ${data.timeline?.days || 30} 天没有记录`}</small></span></div>`}</div>
      ${pagerHtml("timeline", rows.length, "条")}`;
  } else if (tab === "reports") {
    const list = adminList("reports"), q = list.q.trim().toLowerCase();
    const reports = data.reports?.reports || [];
    const gaps = data.reports?.gaps || [];
    const enabled = data.reports?.enabled !== false;
    const STATUS_META = Object.fromEntries(Object.entries(ADAPT_STATUS).map(([k, [, word]]) => [k, [{ open: "wait", fixing: "blue" }[k] || "", word]]));
    const TIMELINE_WORD = { open: "发现", fixing: "处理中", resolved: "已修好", ignored: "不支持" };
    const PLAT_NAME = { mooc: "MOOC", zhs: "智慧树", zyk: "资源库" };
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
      ["platform", "平台", [["mooc", "MOOC"], ["zhs", "智慧树"], ["zyk", "资源库"]].map(([k, name]) => [k, name, (r) => r.platform === k])],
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
      const last = [...(r.timeline || [])].reverse().find((e) => e.event === "replay_ok" || e.event === "replay_failed");
      const what = [can.answer ? `${can.answer} 份试卷` : "", can.study ? `${can.study} 个资源` : ""].filter(Boolean).join(" · ");
      const replayHtml = can.answer || can.study || kept ? `<div class="report_subhead report_subhead_bar">回放<span class="grow"></span>
          ${can.answer ? `<button class="btn small" data-replay-kind="answer" data-replay-report="${esc(r.id)}">回放答题</button>` : ""}
          ${can.study ? `<button class="btn small" data-replay-kind="study" data-replay-report="${esc(r.id)}">回放学习</button>` : ""}
          ${kept ? `<button class="btn small" data-report-questions="${esc(r.id)}">下载题目</button>` : ""}</div>
        <div class="report_people"><div class="report_person"><span class="sub">${esc(what || "存下的题目还不能回放")}</span>
          ${last ? `<span class="grow"></span><span class="when">${ago(last.at)}</span>
            <span class="pill ${last.event === "replay_ok" ? "blue" : "wait"}">${last.event === "replay_ok" ? "跑完了" : "没跑完"}</span>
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
        <div class="model plain"><span class="m1"><b>MOOC ${data.memory.mooc.questions} 题</b><small class="sans">平台公布的标准答案</small></span></div></div>`;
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
  setQuiet(!(cached && !inConsole));  // cached lists on arrival get the page's entrance
  setPage(adminHead(tab) + body);
  setQuiet(false);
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
  // 时间线: a run opens on what it did; a report line, or a run's「去看上报」, opens its report.
  on("[data-timeline-open]", (el) => {
    const id = el.dataset.timelineOpen;
    state.timelineOpen = state.timelineOpen === id ? null : id;
    VIEWS.admin("local", tab).then(() => {
      const panel = state.timelineOpen && page.querySelector(`[data-timeline-detail="${CSS.escape(state.timelineOpen)}"]`);
      if (panel) moves(panel, scanned(-6), { duration: 420, easing: EASE_IO });
    });
  });
  on("[data-timeline-report]", (el) => {
    const list = adminList("reports");
    Object.assign(list, { q: el.dataset.course || "", page: 1, facets: {}, open: null });
    state.reportOpen = el.dataset.timelineReport;
    go("#/admin/reports");
  });
  page.querySelectorAll(".timeline_row[role=button]").forEach((el) => (el.onkeydown = (event) => {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); el.click(); }
  }));
  on("[data-timeline-course]", (el) => {
    Object.assign(adminList("timeline"), { q: el.dataset.timelineCourse, page: 1, facets: {}, open: null });
    state.timelineOpen = null;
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
    const text = formatIssueMarkdown(report.payload || report, notes) + replayMarkdown(report.replay);
    copyText(loadRuns(report).then((runs) => text + runMarkdown(runs)))
      .then(() => toast("已复制诊断详情"), () => toast("复制失败，请手动展开查看"));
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

export { adminCache, adminView, closeFacet, pageHead, reportCount };
