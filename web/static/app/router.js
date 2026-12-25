// The router and the page's start (boot).
import { $, MOCK, OAUTH_NOTICE, RESET, esc, params, repoTag, store } from "./base.js";
import { api, courseOf, go, key, platformOf, session, state, toast } from "./api.js";
import { currentPlatform, homeOf, renderSidebar } from "./sidebar.js";
import { applySpeed, page, rise, unboot } from "./motion.js";
import { TOUCH } from "./units.js";
import { closeJobMenu, loadSiteJobs } from "./board.js";
import { VIEWS } from "./views.js";
import { promptEmail } from "./account.js";
import { adaptVisible, loadMyReports } from "./adapt.js";
import { earnedErrors, earnedRetry, loadPapers, loadingEarned } from "./course.js";
import { renderPlayer } from "./player.js";
import { connectEvents } from "./jobs.js";
import { loadCourses, refreshState, unshelveCourses } from "./login.js";

/* ---------------------------------------------------------------- router */

const parseHash = (hash) => (hash || "").match(/^#\/(\w+)(?:\/([^/]+))?(?:\/([^/]+))?(?:\/([^/]+))?/) || [];

function route(event) {
  const [, name, a, b, c] = parseHash(location.hash);
  if (name === "reset" && event) { location.reload(); return; }  // a mailed link opened over this tab: boot shows its page
  if (!name || name === "all") { go(homeOf(currentPlatform())); return; }
  if (name === "settings" && a === "admin") { go(`#/admin${b ? `/${b}` : ""}`); return; }  // old links
  if (name === "admin" && a === "jobs") { go("#/jobs/all"); return; }
  if ((name === "course" || name === "login") && platformOf(a) && state.current !== a) { state.current = a; store.set("studia-platform", a); }
  if (name !== "login") state.loginToken.cancelled = true;
  if (name !== "login") state.returnTo = "";
  else if (b === "again" && event?.oldURL) state.returnTo = new URL(event.oldURL).hash;
  if (name === "course") {
    const k = key(a, decodeURIComponent(b || ""));
    earnedErrors.delete(k);
    if (loadingEarned.has(k)) earnedRetry.add(k);
    // Papers or units that failed to read (often while warming up in the background) are read again on
    // entering the course or switching its tab, as a browser refresh did; a repaint does not retry.
    delete state.paperErrors[k];
    if (state.units[k]?.error) delete state.units[k];
  }
  state.adminEdit = null;
  state.view = name === "course" ? `#/course/${a}/${b}` : name === "login" ? `#/login/${a}` : `#/${name}`;
  page.style.removeProperty("--c");
  renderSidebar();
  renderPlayer();
  scrollTo({ top: 0, behavior: "instant" });
  if (name === "admin") { if (session.user?.role === "admin") VIEWS.admin(false, a); else go("#/settings"); }
  else if (name === "jobs") {
    VIEWS.jobs(a);
    if (a === "all" && session.user?.role === "admin") loadSiteJobs();
    else if (adaptVisible()) loadMyReports().then(() => { if (state.view === "#/jobs") VIEWS.jobs(a); });
  }
  else if (name === "profile") { state.accountEdit = state.passwordSent = null; VIEWS.profile(); }
  else if (name === "settings") { state.accountEdit = state.passwordSent = null; VIEWS.settings(a); }
  else if (name === "course") { VIEWS.course(a, decodeURIComponent(b || ""), c); recheckWaiting(); }
  else if (name === "login") VIEWS.login(a, b === "again");
  else if (VIEWS[name]) VIEWS[name]();
  else go(homeOf(currentPlatform()));
}
window.addEventListener("hashchange", route);
window.addEventListener("hashchange", closeJobMenu);

// A paper waiting on the platform (an exam to open there, or its identity check) changes there, not here: coming
// back to this page or to the course's 答题 tab reads the list again past the server's cache, at most every 5 s.
let waitingRead = 0;
function recheckWaiting() {
  const [, name, pid, cid, tab] = parseHash(location.hash);
  if (name !== "course" || tab !== "answer" || document.visibilityState !== "visible" || Date.now() - waitingRead < 5000) return;
  if (document.querySelector("dialog.exam_code[open]")) return;
  const p = platformOf(pid), c = courseOf(pid, decodeURIComponent(cid || ""));
  if (!p || !c || !state.papers[key(pid, c.id)]?.some((x) => x.waiting)) return;
  waitingRead = Date.now();
  loadPapers(p, c, true, true);
}
document.addEventListener("visibilitychange", recheckWaiting);
addEventListener("focus", recheckWaiting);
addEventListener("scroll", closeJobMenu, { passive: true });
window.addEventListener("resize", closeJobMenu);

// The sign-in page's left half: a course grid quietly studying itself.
function authGrid() {
  const rows = [9, 7, 11, 8, 10, 6];
  let n = 0;
  return rows.map((count) => `<span class="cells">${Array.from({ length: count }, () => {
    n += 1;
    const state = n % 13 === 0 ? "skipped" : n < 34 ? "done" : "queued";
    return `<i class="cell ${state}"></i>`;
  }).join("")}</span>`).join("");
}
let authTimer = 0;
function animateAuthGrid(box) {
  clearInterval(authTimer);
  authTimer = setInterval(() => {
    if (!box.isConnected) { clearInterval(authTimer); return; }
    const running = $(".auth_grid .cell.running", box);
    if (running) running.className = "cell done";
    const next = $(".auth_grid .cell.queued", box);
    if (next) next.className = "cell running";
    else box.querySelectorAll(".auth_grid .cell.done").forEach((c, i) => { if (i > 20) c.className = "cell queued"; });
  }, 900);
}

const AUTH = {
  login: { title: "登录", lead: "", button: "登录", switch: ["还没有账号？", "注册", "register"] },
  register: { title: "注册", lead: "", button: "注册并登录", switch: ["已经有账号？", "去登录", "login"] },
  setup: { title: "创建管理员", lead: "设置码在服务器日志里（docker compose logs studia）。", button: "创建并进入" },
  forgot: { title: "找回密码", lead: "链接会发到绑定的邮箱。", button: "发送链接", switch: ["想起来了？", "去登录", "login"] },
  reset: { title: "设置新密码", lead: "", button: "保存并登录" },
};
function showAuth(mode = "login") {
  unboot();
  document.body.classList.add("signed-out");
  let box = $(".auth");
  const switching = Boolean(box);  // 登录 ↔ 注册 ↔ 找回密码: the form changes, the page around it does not
  if (!box) { box = document.createElement("div"); box.className = "auth"; document.body.appendChild(box); }
  const rules = session.register || { open: false };
  if (mode === "register" && !rules.open) mode = "login";  // sign-ups closed since this page was opened
  const text = { ...AUTH[mode] };
  if (mode === "login") text.switch = rules.open ? ["还没有账号？", rules.invite ? "用邀请码注册" : "注册", "register"] : null;
  const field = (name, label, attrs) => `<label class="auth_field"><span>${label}</span>${attrs.includes("password")
    ? `<span class="pw"><input name="${name}" ${attrs}><button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span>`
    : `<input name="${name}" ${attrs}>`}</label>`;
  box.innerHTML = `
    <section class="auth_art">
      <div class="brand"><img class="mark" src="icon.svg" alt=""><b>Studia</b></div>
      <div class="auth_pitch"><h1>课程、视频、作业，<br>一格一格替你涂满。</h1>
        <p>自动学完没学的单元，AI 帮你作答试卷。</p></div>
      <div class="auth_grid" aria-hidden="true">${authGrid()}</div>
      <div class="auth_foot"><span>智慧职教 · 智慧树 · 学习通</span>${repoTag()}</div>
    </section>
    <section class="auth_side">
      <form class="auth_card" data-auth novalidate>
        <h2>${text.title}</h2><p class="auth_lead">${esc(text.lead)}</p>
        ${mode === "setup" ? field("code", "设置码", 'required autocomplete="off" autocapitalize="characters" placeholder="例如 2593-2D9E-D41F"') : ""}
        ${mode === "register" && rules.invite ? field("invite", "邀请码", 'required autocomplete="off" autocapitalize="characters" placeholder="例如 3F2A-91BC-04DE"') : ""}
        ${mode === "forgot" ? field("login", "用户名或邮箱", 'required autocomplete="username" autocapitalize="off"') : ""}
        ${mode === "reset" || mode === "forgot" ? "" : field("username", mode === "setup" ? "管理员用户名" : mode === "login" ? "用户名或邮箱" : "用户名", `required autocomplete="username" autocapitalize="off" ${mode === "login" ? "" : 'minlength="2" maxlength="32"'}`)}
        ${mode === "register" && rules.email ? `${field("email", "邮箱", 'type="email" required autocomplete="email" autocapitalize="off"')}
          <label class="auth_field"><span>验证码</span><span class="pw"><input name="code" required inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="6 位数字">
            <button type="button" class="pw_eye code_send" data-send-code>发送验证码</button></span></label>` : ""}
        ${mode === "forgot" ? "" : field("password", mode === "reset" ? "新密码" : "密码", `type="password" required autocomplete="${mode === "login" ? "current-password" : "new-password"}" ${mode === "login" ? "" : 'minlength="8" placeholder="至少 8 位"'}`)}
        ${mode === "login" ? '<p class="auth_forgot"><button type="button" class="link" data-auth-mode="forgot">忘记密码？</button></p>' : ""}
        ${mode === "setup" || mode === "reset" ? field("again", "再输一次密码", 'type="password" required autocomplete="new-password" minlength="8"') : ""}
        <p class="auth_error" role="alert"></p>
        <button class="btn primary auth_submit">${esc(text.button)}</button>
        ${mode === "login" && session.oauth?.linuxdo ? '<div class="auth_or"><span>或</span></div><a class="btn auth_oauth" href="/auth/linuxdo/start">使用 Linux DO 登录</a>' : ""}
        ${text.switch ? `<p class="auth_note">${text.switch[0]}<button type="button" class="link" data-auth-mode="${text.switch[2]}">${text.switch[1]}</button></p>` : ""}
      </form>
    </section>`;
  animateAuthGrid(box);
  if (switching) rise([...$(".auth_card", box).children], 6);
  box.querySelectorAll("[data-auth-mode]").forEach((el) => (el.onclick = () => showAuth(el.dataset.authMode)));
  box.querySelectorAll("[data-reveal]").forEach((el) => (el.onclick = () => {
    const input = el.previousElementSibling, show = input.type === "password";
    input.type = show ? "text" : "password";
    el.textContent = show ? "隐藏" : "显示";
    el.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
  }));
  const form = $("[data-auth]", box);
  const error = $(".auth_error", form);
  const send = $("[data-send-code]", form);
  if (send) send.onclick = async () => {
    const email = form.elements.email;
    if (!email.value.trim() || !email.checkValidity()) { error.textContent = email.value.trim() ? "邮箱格式不正确" : "请填写邮箱"; email.focus(); return; }
    send.disabled = true;
    send.textContent = "发送中…";
    try {
      await api("/api/auth/register/code", { method: "POST", body: { email: email.value.trim() } });
      $(".auth_lead", form).textContent = `验证码已发到 ${email.value.trim()}，10 分钟内有效。`;
      form.elements.code.focus();
      let left = 60;
      const tick = () => {
        if (!send.isConnected) return;
        send.textContent = left ? `${left} 秒后重发` : "重新发送";
        send.disabled = left > 0;
        if (left--) setTimeout(tick, 1000);
      };
      tick();
    } catch (failure) {
      error.textContent = failure.message;
      send.disabled = false;
      send.textContent = "发送验证码";
    }
  };
  if (!TOUCH) form.querySelector("input").focus();  // on a phone this would pop the keyboard over the page
  form.oninput = () => { error.textContent = ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    const missing = [...form.querySelectorAll("input")].find((input) => !input.checkValidity());
    if (missing) {
      const label = missing.closest("label").firstElementChild.textContent;
      error.textContent = missing.validity.tooShort ? `${label}至少 ${missing.minLength} 位`
        : missing.validity.typeMismatch ? `${label}格式不正确` : `请填写${label}`;
      missing.focus();
      return;
    }
    const body = Object.fromEntries(new FormData(form));
    if ((mode === "setup" || mode === "reset") && body.password !== body.again) { error.textContent = "两次输入的密码不一致"; return; }
    if (mode === "reset") body.token = RESET;
    const button = $(".auth_submit", form);
    button.disabled = true;
    button.textContent = "请稍候…";
    try {
      await api(`/api/auth/${mode}`, { method: "POST", body });
      if (mode === "forgot") {
        $(".auth_lead", form).textContent = "如果这个账号绑定了邮箱，链接已经发过去了。";
        button.disabled = false;
        button.textContent = "重新发送";
        return;
      }
      if (mode === "reset") { location.replace(location.pathname); return; }  // drop the used token from the address
      location.reload();
    } catch (failure) {
      error.textContent = failure.message;
      button.disabled = false;
      button.textContent = text.button;
    }
  };
}

async function signOut() {
  try { await api("/api/auth/logout", { method: "POST" }); } catch { /* already gone */ }
  location.reload();
}

async function loadMe() {
  try {
    const me = await api("/api/auth/me");
    Object.assign(session, {
      user: me.user,
      csrf: me.csrf,
      mail: Boolean(me.mail),
      emailPrompt: me.email_prompt !== undefined ? Boolean(me.email_prompt) : Boolean(me.mail),
      oauth: me.oauth || session.oauth,
    });
    return true;
  } catch { return false; }
}

async function boot() {
  let setup = false, speed = 1;
  if (!MOCK) { try { ({ mode: session.mode, setup, register: session.register = null, oauth: session.oauth = null, speed = 1 } = await api("/api/mode")); } catch { /* old server: local */ } }
  applySpeed(speed);
  if (MOCK && params.has("auth")) { showAuth(params.get("auth") || "login"); return; }
  if (MOCK && params.has("hosted")) session.mode = "hosted";  // ?mock&hosted previews what a hosted site shows
  if (setup) { showAuth("setup"); return; }
  if (RESET && session.mode === "hosted") { showAuth("reset"); return; }  // the link mailed for a new password
  if (session.mode === "hosted" && !(await loadMe())) { showAuth(); return; }
  await refreshState();
  unshelveCourses();
  connectEvents();
  promptEmail();
  state.platforms.filter((p) => p.logged_in).forEach((p) => loadCourses(p.id));
  if (!location.hash && currentPlatform()?.logged_in) {
    state.view = "#/home";
    renderSidebar();
    VIEWS.home();
    await loadCourses(currentPlatform().id);
    if (location.hash) return;  // navigation already rendered the page the user chose
  }
  route();
  if (OAUTH_NOTICE === "bound") toast("已绑定 Linux DO");
}

export { boot, loadMe, parseHash, route, showAuth, signOut };
