// The pages the router opens (VIEWS).
import { $, ICON, SCAN_APP, esc, inkOf } from "./base.js";
import { WAIT_WORD, ago, api, courseOf, duration, go, key, platformOf, session, state, toast } from "./api.js";
import {
  accountGroups, currentPlatform, homeOf, learnt, qaSoon, rescanLink, rescannable,
} from "./sidebar.js";
import { EASE_IO, STATE_WORD, TYPE_OF, moves, page, scanned, setPage } from "./motion.js";
import { TOUCH } from "./units.js";
import { adminView } from "./admin.js";
import { board, boardCount, siteCount } from "./board.js";
import { openEmailModal, openPasswordModal, openUsernameModal } from "./account.js";
import { openIssueModal } from "./issues.js";
import { adaptVisible, fixButtons, loadMyReports, paintAdapt, unseenFixed } from "./adapt.js";
import { SETTINGS_TABS, paintSettings, settingsHead } from "./settings.js";
import { courseTab, coverHtml, renderCourse } from "./course.js";
import { LIVE_WORD, logHtml } from "./player.js";
import { startJob } from "./jobs.js";
import { browserLogin, qrLogin, refreshState } from "./login.js";

const VIEWS = {
  admin: adminView,

  jobs(scope) {
    const admin = session.user?.role === "admin", all = admin && scope === "all";
    const head = `<h1 class="title">任务</h1>
            ${admin ? `<div class="tabs" role="tablist"><button class="tab" role="tab" aria-selected="${!all}" data-go="#/jobs">我的${state.jobs.length ? `<span class="n">${state.jobs.length}</span>` : ""}</button>
        <button class="tab" role="tab" aria-selected="${all}" data-go="#/jobs/all">全站${siteCount() ? `<span class="n">${siteCount()}</span>` : ""}</button></div>` : ""}`;
    if (all) {
      const people = state.sitePeople;
      setPage(head + (!people ? `<div class="empty loading">正在读取…</div>` : !people.length ? `<div class="empty">现在没有任务在运行</div>`
        : people.map((u) => `<div class="section"><h2>${esc(u.username)}</h2><span class="aside">${boardCount(u.jobs, u.limit)}</span></div>${board(u.jobs, u.limit, u.id)}`).join("")));
      return;
    }
    const open = new Set([...page.querySelectorAll(".run_lines:not([hidden])")].map((el) => el.dataset.lines));
    const live = state.jobs.length ? `<div class="section"><h2>进行中</h2><span class="aside">${boardCount(state.jobs, state.jobLimit)}</span></div>
      ${board(state.jobs, state.jobLimit)}` : "";
    const rows = state.history.map((j, i) => { const past = retried(j, i); return `<div class="run ${open.has(String(i)) ? "open" : ""} ${past ? "past" : ""}" data-key="${esc(j.id)}" data-history="${i}">${ICON[j.state] || ICON.stopped}
        <span class="t1">${esc(j.title)} · ${esc(j.course_name)}<small>${esc(platformOf(j.platform)?.short || "")} · ${esc(j.summary)}</small></span>
        <span class="fix">${past ? "" : fixButtons(j, i)}</span>
        <span class="state ${past ? "stopped" : j.state}">${past ? "已重试" : STATE_WORD[j.state] || ""}<span class="mono">${j.ended ? duration(j.ended - j.started) : ""}</span></span>
        <span class="when">${ago(j.ended || j.started)}</span><span class="chev_r" aria-hidden="true"></span></div>
      <div class="run_lines" data-lines="${i}" ${open.has(String(i)) ? "" : "hidden"}>${open.has(String(i)) ? logHtml(j.lines || [], "all", j.course_name) : ""}</div>`; }).join("");
    setPage(`${head}
      ${live}
      <div class="section"><h2>历史</h2></div>
      ${rows ? `<div class="runs">${rows}</div>` : `<div class="empty">还没有运行过任务</div>`}`);
    page.querySelectorAll("[data-history]").forEach((el) => (el.onclick = (event) => {
      if (event.target.closest("button, a")) return;
      const lines = page.querySelector(`[data-lines="${el.dataset.history}"]`);
      const j = state.history[el.dataset.history];
      lines.hidden = !lines.hidden;
      lines.innerHTML = lines.hidden ? "" : logHtml(j.lines || [], "all", j.course_name);
      el.classList.toggle("open", !lines.hidden);
      if (!lines.hidden) moves(lines, scanned(-6), { duration: 520, easing: EASE_IO });
    }));
    page.querySelectorAll("[data-retry]").forEach((el) => (el.onclick = () => {
      const j = state.history[el.dataset.retry];
      startJob({ platform: j.platform, course: j.course, type: TYPE_OF[j.title] });
    }));
    page.querySelectorAll("[data-history-issue]").forEach((el) => (el.onclick = () => {
      const j = state.history[el.dataset.historyIssue];
      if (j?.issue_check) openIssueModal(j.issue_check);
    }));
  },

  home() {
    const p = currentPlatform();
    if (!p.logged_in) return go(`#/login/${p.id}`);
    const list = state.courses[p.id];
    const busy = (list || []).filter((c) => state.jobs.some((j) => j.platform === p.id && j.course === c.id)).length;
    const head = `<h1 class="title">课程</h1><p class="sub">${esc(p.name)}${list ? ` · ${list.length} 门${busy ? ` · ${busy} 门进行中` : ""}` : ""}</p>`;
    if (!list) return setPage(`${head}<div class="empty loading">正在读取课程…</div>`);
    const card = (c) => {
      const job = state.jobs.find((j) => j.platform === p.id && j.course === c.id);
      const last = state.history.find((j) => j.platform === p.id && j.course === c.id);
      const open = (state.papers[key(p.id, c.id)] || []).filter((x) => x.available && !x.done && !x.redo && x.status !== "读取失败").length;
      // What is running and what is left to answer are separate facts: show both, never one hiding the other.
      const status = job ? `<span class="live">${WAIT_WORD[job.state] || LIVE_WORD[job.title] || "进行中"}</span>`
        : last?.state === "waiting" ? '<span class="live waiting">等你操作</span>' : "";
      // The history keeps only the latest jobs; lastRun remembers every course.
      const ran = last ? last.ended || last.started : state.lastRun?.[key(p.id, c.id)];
      const papers = open ? `<span class="todo">${open} 份未作答</span>` : state.paperErrors[key(p.id, c.id)] ? "试卷没读到" : "";
      const line = [status, papers].filter(Boolean).join('<span class="sep">·</span>') || (ran ? `上次 ${ago(ran)}` : learnt(c));
      return `<button class="course_card" style="--c:${inkOf(c)}" data-key="${esc(c.id)}" data-go="#/course/${p.id}/${c.id}">${coverHtml(p, c)}
        <span class="cc_body"><b>${esc(c.name)}</b><small>${esc(c.type || p.short)}</small>
          <span class="cc_bar"><span class="bar"><i style="width:${Number(c.progress) || 0}%"></i></span><span class="mono">${c.progress == null ? "—" : `${esc(c.progress)}%`}</span></span>
          <span class="cc_line">${line}</span></span></button>`;
    };
    setPage(`${head}${list.length ? `<div class="course_cards">${list.map(card).join("")}</div>` : '<div class="empty">这个账号下没有课程</div>'}`);
  },

  me() {
    const me = session.user;
    const row = (attrs, icon, label, sub = "", end = ICON.chev) =>
      `<button class="lrow" ${attrs}>${icon}<span class="lrow_t"><b>${esc(label)}</b>${sub ? `<small>${esc(sub)}</small>` : ""}</span>${end}</button>`;
    const card = me
      ? `<button class="me_card me_link" data-go="#/profile"><span class="avatar big">${esc(me.username.slice(0, 1).toUpperCase())}</span>
          <span class="who"><h1>${esc(me.username)}</h1><small>${me.role === "admin" ? "管理员" : "成员"}${me.linuxdo ? ` · Linux DO @${esc(me.linuxdo.username || me.linuxdo.id)}` : ""}</small></span>${ICON.chev}</button>`
      : `<div class="me_card"><span class="avatar big">本</span><span class="who"><h1>本机</h1><small>只有这台电脑能访问</small></span></div>`;
    const platTarget = me ? "#/profile" : "#/settings/study";
    setPage(`${card}
      <div class="section"><h2>平台账号</h2></div>
      <div class="lrows">${accountGroups().map((g) => row(`data-go="${g.rescan || qaSoon(g) ? rescanLink(g) : g.needs_login ? `#/login/${g.loginId}` : platTarget}"`,
        `<span class="plat ${g.icon}">${g.initial}</span>`, g.name, g.status,
        g.rescan || qaSoon(g) ? '<span class="lrow_go">扫码</span>' : g.needs_login ? `<span class="lrow_go">${g.loginLabel}</span>` : ICON.chev)).join("")}</div>
      ${adaptVisible() ? `<div class="lrows" style="margin-top:14px">${row('data-go="#/adapt"', ICON.cells, "适配进度",
        unseenFixed().length ? `${unseenFixed().length} 项已修好` : "")}</div>` : ""}
      <div class="section"><h2>设置</h2></div>
      <div class="lrows">${row('data-go="#/settings/models"', ICON.spark, "AI 模型")}${row('data-go="#/settings/study"', ICON.gear, "偏好")}${me?.role === "admin" ? row('data-go="#/admin"', ICON.shield, "管理后台") : ""}</div>
      <div class="lrows" style="margin-top:14px">${row("data-toggle-theme", ICON.moon, "夜读模式", "", '<span class="switch" aria-hidden="true"></span>')}</div>
      ${me ? '<button class="btn danger me_out" data-signout>退出 Studia</button>' : ""}`);
  },

  async adapt() {
    if (!adaptVisible()) return go("#/me");
    if (!state.myReports) setPage(`<h1 class="title">适配进度</h1><div class="empty loading">正在读取…</div>`);
    else paintAdapt();
    await loadMyReports();
    if (state.view === "#/adapt") paintAdapt();
  },

  login(pid, again) {
    const p = platformOf(pid);
    if (!p) return setPage(`<div class="empty">不支持这个平台</div>`);
    again = again && rescannable(p);
    if (p.logged_in && !again) return go(homeOf(p));
    const head = p.login === "browser"
      ? `<div class="crumb"><span class="dot ${pid}"></span>MOOC / 资源库</div><h1 class="title">职教云登录</h1>`
      : `<div class="crumb"><span class="dot ${pid}"></span>${esc(p.name)}</div><h1 class="title">${again ? "重新扫码" : `登录${/^[A-Za-z]/.test(p.short) ? " " : ""}${esc(p.short)}`}</h1>`;
    if (p.login === "qr") {
      // Which app scans it is the platform's own: 学习通 with its own, 智慧树 with 知到.
      const app = SCAN_APP[p.id] || { scan: esc(`${p.short} App`), album: esc(`${p.short} App`) };
      setPage(`${head}<p class="sub">${again ? `${p.rescan ? "问答区要重新扫码" : "扫完问答区再用 8 小时"}` : p.lapsed ? `登录已过期，用${app.scan} 重新扫码` : `用${app.scan} 扫码`}</p>
        <div class="login_card"><div class="qr"><div class="qr_empty">正在获取二维码…</div></div>
          <div class="login_status"><div data-status><b>等待扫码</b><p>${TOUCH ? `长按保存二维码，在${app.album} 里从相册扫码` : "二维码过期会自动刷新"}</p></div>
            <button class="btn" data-start-login>刷新二维码</button></div></div>`);
      $("[data-start-login]", page).onclick = () => qrLogin(pid);
      qrLogin(pid);
    } else {
      setPage(`${head}<p class="sub">${p.lapsed ? "登录已过期，请重新登录" : "登录一次，两个平台同时接入"}</p>
        <div class="login_card"><div class="login_status"><div data-status><b>在浏览器中登录</b><p>登录完成后自动回到这里</p></div>
          <button class="btn primary" data-start-login>登录</button></div></div>`);
      $("[data-start-login]", page).onclick = () => browserLogin(pid);
      browserLogin(pid, true);  // came back from the SSO page (callback or a swipe back): pick up its result
    }
  },

  course(pid, cid, tab) {
    const p = platformOf(pid);
    if (!p || !p.logged_in) return go(p ? `#/login/${pid}` : homeOf(currentPlatform()));
    const c = courseOf(pid, cid);
    if (!c) return setPage(`<div class="empty ${state.courses[pid] ? "" : "loading"}">${state.courses[pid] ? "没有找到这门课程" : "正在读取课程…"}</div>`);
    renderCourse(p, c, courseTab(c, tab), true);
  },

  profile() {
    const me = session.user;
    if (!me) return go("#/settings");
    const admin = me.role === "admin", hasPassword = me.has_password !== false, ld = me.linuxdo;
    const connected = state.platforms.filter((p) => p.logged_in);
    const loadingCourses = connected.some((p) => !state.courses[p.id]);
    const totalCourses = connected.reduce((sum, p) => sum + (state.courses[p.id]?.length || 0), 0);
    const doneJobs = state.history.filter((j) => j.state === "done").length;
    const running = state.jobs.filter((j) => j.state === "running").length;
    const queued = Math.max(0, state.jobs.length - running);
    const joined = me.created ? `${new Date(me.created * 1000).toLocaleDateString()} 加入` : "";

    const hero = `<section class="profile_hero">
      <div class="profile_head">
        <span class="profile_avatar ${admin ? "admin" : ""}">${esc(me.username.slice(0, 1).toUpperCase())}</span>
        <div class="profile_who">
          <div class="profile_name">
            <h1>${esc(me.username)}</h1>
            <span class="pill ${admin ? "blue" : ""}">${admin ? "管理员" : "成员"}</span>
          </div>
          ${joined ? `<p class="profile_meta">${esc(joined)}</p>` : ""}
        </div>
        <button class="btn small" data-account-edit="username">修改用户名</button>
      </div>
      <div class="profile_stats">
        <div class="pstat">
          <span class="pstat_label"><span class="pstat_ico celadon">${ICON.cells}</span>在学课程</span>
          <strong class="pstat_val mono">${connected.length && loadingCourses ? "—" : `${totalCourses}`}<small>门</small></strong>
        </div>
        <div class="pstat">
          <span class="pstat_label"><span class="pstat_ico indigo">${ICON.pulse}</span>并行任务</span>
          <strong class="pstat_val mono">${running}<small>/ ${state.jobLimit}</small></strong>
          ${queued ? `<span class="pstat_sub">排队 ${queued} 个</span>` : ""}
        </div>
        <div class="pstat">
          <span class="pstat_label"><span class="pstat_ico ink">${ICON.spark}</span>已完成任务</span>
          <strong class="pstat_val mono">${doneJobs}<small>次</small></strong>
        </div>
      </div>
    </section>`;

    const linuxdoRow = (ld || session.oauth?.linuxdo) ? `<div class="pcard_row"><span class="m1"><b>Linux DO</b>
          <small class="sans">${ld ? `@${esc(ld.username || ld.id)}${ld.trust_level != null ? ` · ${ld.trust_level} 级` : ""}` : "未绑定"}</small></span>
          <span class="row_btns">${ld
            ? (hasPassword ? '<button class="btn small danger" data-linuxdo-unbind data-confirm="确认解绑">解绑</button>' : '<span class="pill">主登录方式</span>')
            : '<button class="btn small primary" data-linuxdo-bind>绑定</button>'}</span></div>` : "";
    const emailRow = `<div class="pcard_row"><span class="m1"><b>邮箱</b>
          <small class="sans">${me.email ? esc(me.email) : session.mail ? "未绑定" : "未配置邮件服务"}</small></span>
          <span class="row_btns">${session.mail ? `<button class="btn small ${me.email ? "" : "primary"}" data-account-edit="email">${me.email ? "更换" : "绑定"}</button>`
            : admin ? '<button class="btn small" data-go="#/admin/site">去配置</button>' : ""}</span></div>`;
    const pwHint = hasPassword
      ? (!session.mail ? "需先配置邮件服务" : !me.email ? "需先绑定邮箱" : "")
      : "未设置";
    const passwordRow = `<div class="pcard_row"><span class="m1"><b>密码</b>${pwHint ? `<small class="sans">${pwHint}</small>` : ""}</span>
          <span class="row_btns">${hasPassword
            ? `<button class="btn small" data-account-edit="password" ${me.email && session.mail ? "" : "disabled"}>修改密码</button>`
            : '<button class="btn small primary" data-account-edit="password">设置密码</button>'}</span></div>`;

    const securityCard = `<section class="profile_card">
      <div class="pcard_head"><span class="pcard_ico indigo">${ICON.shield}</span><h2>账号与安全</h2></div>
      <div class="pcard_body">${linuxdoRow}${emailRow}${passwordRow}</div>
    </section>`;

    const platformCard = `<section class="profile_card">
      <div class="pcard_head"><span class="pcard_ico celadon">${ICON.key}</span><h2>学习平台</h2></div>
      <div class="pcard_body">${accountGroups().map((g) => `<div class="pcard_row plat_row">
        <span class="plat ${g.icon}">${g.initial}</span>
        <span class="m1"><b>${esc(g.name)}</b>
          <small class="sans">${esc(g.status)}</small></span>
        <span class="row_btns">${g.rescan || qaSoon(g) ? `<button class="btn small primary" data-go="${rescanLink(g)}">重新扫码</button>` : ""}${g.logged_in ? `<button class="btn small danger" data-logout="${g.id}" data-confirm="确认退出">退出</button>` : ""}${g.needs_login ? `<button class="btn small primary" data-go="#/login/${g.loginId}">${g.loginLabel}</button>` : ""}</span></div>`).join("")}</div>
    </section>`;

    setPage(`${hero}<div class="profile_grid">${platformCard}${securityCard}</div>`);

    page.querySelectorAll("[data-logout]").forEach((el) => (el.onclick = async () => {
      try { await api(`/api/platforms/${el.dataset.logout}/logout`, { method: "POST" }); } catch (e) { toast(e.message); return; }
      await refreshState();
      toast("已退出登录");
      VIEWS.profile();
    }));
    page.querySelectorAll("[data-account-edit]").forEach((el) => (el.onclick = () => {
      const kind = el.dataset.accountEdit;
      if (kind === "username") openUsernameModal();
      else if (kind === "email") openEmailModal();
      else if (kind === "password") openPasswordModal();
    }));
    const bindBtn = $("[data-linuxdo-bind]", page);
    if (bindBtn) bindBtn.onclick = async () => {
      bindBtn.disabled = true;
      bindBtn.textContent = "跳转中…";
      try {
        const { url } = await api("/api/auth/linuxdo/bind", { method: "POST" });
        location.href = url;
      } catch (e) {
        toast(e.message);
        bindBtn.disabled = false;
        bindBtn.textContent = "绑定";
      }
    };
    const unbindBtn = $("[data-linuxdo-unbind]", page);
    if (unbindBtn) unbindBtn.onclick = async () => {
      try {
        ({ user: session.user } = await api("/api/auth/linuxdo/unbind", { method: "POST" }));
        toast("已解绑 Linux DO");
        VIEWS.profile();
      } catch (e) { toast(e.message); }
    };
  },

  async settings(tab = SETTINGS_TABS[0][0]) {
    tab = SETTINGS_TABS.some(([k]) => k === tab) ? tab : SETTINGS_TABS[0][0];
    const head = settingsHead(tab, "");
    // Draw from the last copy at once; repaint only if the server's copy differs.
    const cached = state.settings;
    if (cached) paintSettings(tab, head, cached, false);
    else setPage(`${head}<div class="empty loading">正在读取…</div>`);
    try { state.settings = await api("/api/settings"); } catch (error) { if (!cached) toast(error.message); return; }
    if (location.hash.startsWith("#/settings")) {
      if (!cached || JSON.stringify(cached) !== JSON.stringify(state.settings)) paintSettings(tab, head, state.settings, true);
    }
  },
};

// A waiting or failed run the user has since started again (or that is running now) needs no button.
const retried = (j, i) => (j.state === "waiting" || j.state === "error")
  && [...state.jobs, ...state.history.slice(0, i)].some((x) => x.platform === j.platform && x.course === j.course && x.title === j.title);

export { VIEWS };
