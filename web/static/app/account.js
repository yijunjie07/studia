// Account dialogs (username, email, password) and the email prompt.
import { $, esc, sleep, store } from "./base.js";
import { api, session, state, toast } from "./api.js";
import { renderSidebar } from "./sidebar.js";
import { EASE_IO, moves } from "./motion.js";
import { TOUCH } from "./units.js";
import { VIEWS } from "./views.js";
import { flushPendingIssues } from "./issues.js";
import { wireReveal } from "./settings.js";

// The resend button of the 修改密码 panel counts down from the last send.
function resendAfter(button, sentAt) {
  if (!button.isConnected) return;
  const left = Math.ceil(60 - (Date.now() - sentAt) / 1000);
  button.disabled = left > 0;
  button.textContent = left > 0 ? `${left} 秒后可重新发送` : "重新发送";
  if (left > 0) setTimeout(() => resendAfter(button, sentAt), 1000);
}

// Binding an email: a code mailed to the address. In 个人资料 and in the prompt when the page opens.
// Replacing a bound address asks for the password when the account has one (a stolen session alone can't redirect reset links).
const emailFields = () => `${session.user?.email && session.user?.has_password !== false ? `<label class="auth_field"><span>当前密码</span><span class="pw"><input name="password" type="password" autocomplete="current-password" required><button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span></label>` : ""}
  <label class="auth_field"><span>${session.user?.email ? "新邮箱" : "邮箱"}</span><span class="code_row">
    <input name="email" type="email" autocomplete="email" autocapitalize="off" placeholder="name@example.com" required>
    <button type="button" class="btn" data-send-code>发送验证码</button></span></label>
  <label class="auth_field"><span>验证码</span><input class="mono_in" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="邮件里的 6 位数字" required></label>
  <p class="form_msg" role="alert"></p>`;
function wireEmailForm(form, done) {
  wireReveal(form);
  const msg = $(".form_msg", form), send = $("[data-send-code]", form), { email, code, password } = form.elements;
  const say = (text, ok = false) => { msg.textContent = text; msg.classList.toggle("ok", ok); };
  form.oninput = () => { if (!msg.classList.contains("ok")) say(""); };
  send.onclick = async () => {
    if (password && !password.value) { say("请先填写当前密码"); password.focus(); return; }
    if (!email.value.trim() || !email.checkValidity()) { say("请填写正确的邮箱"); email.focus(); return; }
    send.disabled = true;
    send.textContent = "发送中…";
    try {
      await api("/api/auth/email/code", { method: "POST", body: { email: email.value.trim(), ...(password ? { password: password.value } : {}) } });
      say(`验证码已发到 ${email.value.trim()}`, true);
      code.focus();
      for (let left = 60; left > 0 && form.isConnected; left -= 1) { send.textContent = `${left} 秒后重发`; await sleep(1000); }
    } catch (e) { say(e.message); }
    send.disabled = false;
    send.textContent = "发送验证码";
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (!code.value.trim()) { say("请填写验证码"); code.focus(); return; }
    const button = $("button.primary", form);
    button.disabled = true;
    button.textContent = "绑定中…";
    try { ({ user: session.user } = await api("/api/auth/email", { method: "POST", body: { code: code.value.trim() } })); done(); }
    catch (e) { say(e.message); button.disabled = false; button.textContent = "绑定"; }
  };
}
function openUsernameModal() {
  const me = session.user;
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "username-modal-title");
  dialog.innerHTML = `<form data-username>
      <h3 id="username-modal-title" tabindex="-1" autofocus>修改用户名</h3>
      <label class="auth_field"><span>新用户名</span>
        <input name="username" value="${esc(me?.username || "")}" placeholder="2–32 个字符" autocomplete="username" autocapitalize="off" minlength="2" maxlength="32" required></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button><button class="btn primary">保存</button></div></form>`;
  document.body.appendChild(dialog);
  const form = $("form", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog);
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  form.oninput = () => (msg.textContent = "");
  form.onsubmit = async (event) => {
    event.preventDefault();
    ok.disabled = true; ok.textContent = "保存中…";
    try {
      ({ user: session.user } = await api("/api/auth/username", { method: "POST", body: { username: form.elements.username.value.trim() } }));
      closeModal(dialog);
      renderSidebar();
      toast("用户名已修改");
      if (state.view === "#/profile") VIEWS.profile();
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "保存"; }
  };
  dialog.showModal();
  if (!TOUCH) { form.elements.username.focus(); form.elements.username.select(); }
}
function openEmailModal() {
  const me = session.user, replacing = Boolean(me?.email);
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "email-modal-title");
  dialog.innerHTML = `<form data-email-form>
      <h3 id="email-modal-title" tabindex="-1" autofocus>${replacing ? "更换邮箱" : "绑定邮箱"}</h3>
      <p class="sub">${replacing ? `当前：${esc(me.email)}` : "用于登录与找回密码"}</p>
      ${emailFields()}
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button><button class="btn primary">${replacing ? "更换" : "绑定"}</button></div></form>`;
  document.body.appendChild(dialog);
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  wireEmailForm($("form", dialog), () => { closeModal(dialog); toast(replacing ? "邮箱已更换" : "邮箱已绑定"); if (state.view === "#/profile") VIEWS.profile(); });
  dialog.showModal();
  if (!TOUCH) $("input", dialog)?.focus();
}
function openSetPasswordModal() {
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "set-password-modal-title");
  dialog.innerHTML = `<form novalidate>
      <h3 id="set-password-modal-title" tabindex="-1" autofocus>设置密码</h3>
      <p class="sub">设置后可用用户名或邮箱加密码登录，也可解绑 Linux DO。</p>
      <label class="auth_field"><span>新密码</span>
        <span class="pw"><input name="password" type="password" minlength="8" autocomplete="new-password" placeholder="至少 8 位" required>
          <button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span></label>
      <label class="auth_field"><span>确认密码</span>
        <span class="pw"><input name="confirm" type="password" minlength="8" autocomplete="new-password" placeholder="再输入一次" required>
          <button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">设置密码</button></div>
    </form>`;
  document.body.appendChild(dialog);
  const form = $("form", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog);
  wireReveal(dialog);
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  form.oninput = () => (msg.textContent = "");
  form.onsubmit = async (event) => {
    event.preventDefault();
    const password = form.elements.password.value, confirm = form.elements.confirm.value;
    if (password.length < 8) { msg.textContent = "密码至少 8 位"; form.elements.password.focus(); return; }
    if (password !== confirm) { msg.textContent = "两次输入的密码不一致"; form.elements.confirm.focus(); return; }
    ok.disabled = true; ok.textContent = "设置中…";
    try {
      ({ user: session.user } = await api("/api/auth/password/set", { method: "POST", body: { password } }));
      closeModal(dialog); toast("密码已设置"); if (state.view === "#/profile") VIEWS.profile();
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "设置密码"; }
  };
  dialog.showModal();
  if (!TOUCH) form.elements.password.focus();
}
function openPasswordModal() {
  const me = session.user;
  if (me?.has_password === false) { openSetPasswordModal(); return; }
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "password-modal-title");
  dialog.innerHTML = `<div data-password-panel>
      <h3 id="password-modal-title" tabindex="-1" autofocus>修改密码</h3>
      <p class="sub" data-pw-sub>将向 <b>${esc(me?.email || "")}</b> 发送重置链接。</p>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button type="button" class="btn primary" data-password-send>发送邮件</button></div></div>`;
  document.body.appendChild(dialog);
  const msg = $(".form_msg", dialog), send = $("[data-password-send]", dialog), cancel = $("[data-cancel]", dialog), sub = $("[data-pw-sub]", dialog);
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  cancel.onclick = () => closeModal(dialog);
  const paintSent = () => {
    sub.innerHTML = `重置链接已发到 <b>${esc(me?.email || "")}</b>，请查收邮件。`;
    cancel.textContent = "完成";
    send.classList.remove("primary");
    resendAfter(send, state.passwordSent);
  };
  if (state.passwordSent && Date.now() - state.passwordSent < 60000) paintSent();
  send.onclick = async () => {
    msg.textContent = "";
    send.disabled = true;
    send.textContent = "发送中…";
    try {
      await api("/api/auth/password", { method: "POST" });
      state.passwordSent = Date.now();
      paintSent();
    } catch (e) {
      msg.textContent = e.message;
      send.disabled = false;
      send.textContent = state.passwordSent ? "重新发送" : "发送邮件";
    }
  };
  dialog.showModal();
}
// Once each time the page opens, until the email is bound or the person picks 今天不显示.
// A dialog sinks and fades (its backdrop with it) before it closes.
function closeModal(dialog) {
  if (dialog.dataset.closing) return;
  dialog.dataset.closing = "1";
  // Folded back to its middle line, as it opened.
  const out = moves(dialog, [{ clipPath: "inset(-40px)" }, { clipPath: "inset(50% -40px 50% -40px)", transform: "scale(.985)" }], { duration: 360, easing: EASE_IO, fill: "forwards" });
  try { moves(dialog, [{ opacity: 1 }, { opacity: 0 }], { duration: 360, pseudoElement: "::backdrop", fill: "forwards" }); } catch { /* backdrop stays until close */ }
  const done = () => { dialog.close(); setTimeout(flushPendingIssues, 160); };
  if (out) out.onfinish = done; else done();
}
const ISSUE_PILL = { failed: "red", unverified: "wait", unknown: "wait", skipped: "" };
const SHARE_LABEL = { progress: "学习", habit: "习惯", interactive: "互动", knowledge: "掌握度", test: "测试", meet: "见面课", final: "期末" };

function promptEmail() {
  const me = session.user, later = `studia-email-later:${me?.id}`;
  if (session.mode !== "hosted" || !me || me.email || !session.mail || !session.emailPrompt || store.get(later, "") === new Date().toDateString()) return;
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "email-prompt");
  // On a phone, focusing the email field would pop the keyboard before the person has read the prompt.
  dialog.innerHTML = `<form data-email-form><h3 id="email-prompt" ${TOUCH ? 'tabindex="-1" autofocus' : ""}>绑定邮箱</h3>
      <p class="sub">绑定邮箱后可用于登录、找回或修改密码。</p>
      ${emailFields()}
      <div class="modal_btns"><button type="button" class="link" data-later>今天不再提醒</button><span class="grow"></span>
        <button type="button" class="btn" data-skip>暂时跳过</button><button class="btn primary">绑定</button></div></form>`;
  document.body.appendChild(dialog);
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-skip]", dialog).onclick = () => closeModal(dialog);
  $("[data-later]", dialog).onclick = () => { store.set(later, new Date().toDateString()); closeModal(dialog); };
  wireEmailForm($("form", dialog), () => { closeModal(dialog); toast("邮箱已绑定"); if (state.view === "#/profile") VIEWS.profile(); });
  dialog.showModal();
}

export { ISSUE_PILL, SHARE_LABEL, closeModal, openEmailModal, openPasswordModal, openUsernameModal, promptEmail };
