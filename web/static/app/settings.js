// 设置: concurrency, answer pace and the AI models.
import { $, esc } from "./base.js";
import { api, session, state, toast } from "./api.js";
import { PHONE, accountGroups, qaSoon, rescanLink } from "./sidebar.js";
import { page, setPage, setQuiet } from "./motion.js";
import { TOUCH } from "./units.js";
import { pageHead } from "./admin.js";
import { VIEWS } from "./views.js";
import { closeModal } from "./account.js";
import { refreshState } from "./login.js";

const SETTINGS_TABS = [["models", "AI 模型"], ["study", "偏好"]];
// Phones arrive from the list on 我的, which already names each tab: show just that one, titled by it.
const settingsHead = (tab, sub) => PHONE.matches
  ? `<h1 class="title">${SETTINGS_TABS.find(([k]) => k === tab)[1]}</h1><p class="sub">${sub}</p>`
  : pageHead("设置", sub, "#/settings", SETTINGS_TABS, tab);

let stepTimer = 0;
function paintSettings(tab, head, data, again) {
  if (tab === "study") {
    // Small numbers: tap − / +, saved as soon as the taps stop. No keyboard, no save button.
    // The pace takes effect on its own tap; 快速 asks twice, since it risks the platform's slider check.
    // On a hosted site the pace is the admin's, set for everyone in 管理后台 → 站点; 偏好 only has it locally.
    const fast = data.pace === "fast";
    const paceButtons = `<button class="btn small" data-pace="steady" aria-pressed="${!fast}">稳妥</button><button class="btn small" data-pace="fast" aria-pressed="${fast}" ${fast ? "" : 'data-confirm="确认用快速"'}>快速</button>`;
    const row = (k, label, note) => `<div class="model plain stepper_row"><span class="m1"><b>${label}</b><small class="sans">${note}</small></span>
      <span class="stepper"><button class="btn small" data-step="${k}" data-d="-1" aria-label="减少" ${data.concurrency[k] <= 1 ? "disabled" : ""}>−</button>
        <output>${data.concurrency[k]}</output><button class="btn small" data-step="${k}" data-d="1" aria-label="增加" ${data.concurrency[k] >= 8 ? "disabled" : ""}>＋</button></span></div>`;
    const localPlatforms = session.mode === "local" ? `<div class="section"><h2>学习平台</h2></div>
      <div class="models">${accountGroups().map((g) => `<div class="model"><span class="plat ${g.icon}">${g.initial}</span>
        <span class="m1"><b>${esc(g.name)}</b><small class="sans">${esc(g.logged_in ? g.status : `${g.status} · ${g.login === "qr" ? "App 扫码" : "浏览器授权"}`)}</small></span><span></span>
        <span class="row_btns">${g.rescan || qaSoon(g) ? `<button class="btn small primary" data-go="${rescanLink(g)}">重新扫码</button>` : ""}${g.logged_in ? `<button class="btn small danger" data-logout="${g.id}" data-confirm="确认退出">退出</button>` : ""}${g.needs_login ? `<button class="btn small primary" data-go="#/login/${g.loginId}">${g.loginLabel}</button>` : ""}</span></div>`).join("")}</div>` : "";
    const localIssue = data.issue_report_locked ? "" : `<div class="section"><h2>适配检查</h2></div>
      <div class="models"><div class="model plain stepper_row"><span class="m1"><b>完成后检查弹窗</b>${data.issue_report !== false ? '<small class="sans">遇到未适配项时弹窗，方便复制诊断</small>' : ""}</span>
        <span class="row_btns"><button class="btn small" data-local-issue-toggle="0" aria-pressed="${data.issue_report === false}">关闭</button><button class="btn small" data-local-issue-toggle="1" aria-pressed="${data.issue_report !== false}">开启</button></span></div></div>`;
    setQuiet(again);
    setPage(`${head}<div class="section"><h2>并发数量</h2><span class="aside">1–8</span></div>
      <div class="models">${row("ai", "AI 答题", "同时作答的题数")}${row("study", "自动学习", "同时学的资源数")}</div>
      ${data.pace_locked ? "" : `<div class="section"><h2>答题节奏</h2><span class="aside">只影响智慧树</span></div>
      <div class="models"><div class="model plain stepper_row"><span class="m1"><b>${fast ? "快速" : "稳妥"}</b><small class="sans">${fast
        ? "每步间隔 0.1–0.5 秒"
        : "每步间隔 0.5–2 秒"}</small></span>
        <span class="row_btns">${paceButtons}</span></div></div>`}${localIssue}${localPlatforms}`);
    setQuiet(false);
    page.querySelectorAll("[data-local-issue-toggle]").forEach((el) => (el.onclick = async () => {
      if (el.getAttribute("aria-pressed") === "true") return;
      const enabled = el.dataset.localIssueToggle === "1";
      try {
        await api("/api/settings/issue-report", { method: "POST", body: { enabled } });
        state.settings.issue_report = enabled;
        state.issueReport = enabled;
        toast(enabled ? "已开启完成后问题检查" : "已关闭完成后问题检查");
      } catch (e) { toast(e.message); }
      paintSettings(tab, head, state.settings, true);
    }));
    page.querySelectorAll("[data-logout]").forEach((el) => (el.onclick = async () => {
      try { await api(`/api/platforms/${el.dataset.logout}/logout`, { method: "POST" }); } catch (e) { toast(e.message); return; }
      await refreshState();
      toast("已退出登录");
      paintSettings(tab, head, state.settings, true);
    }));
    page.querySelectorAll("[data-pace]").forEach((el) => (el.onclick = async () => {
      const pace = el.dataset.pace;
      if ((state.settings.pace || "steady") === pace) return;
      try {
        await api("/api/settings/pace", { method: "POST", body: { pace } });
        state.settings.pace = pace;
        toast(`已改为${pace === "fast" ? "快速" : "稳妥"}`);
      } catch (e) { toast(e.message); }
      paintSettings(tab, head, state.settings, true);
    }));
    page.querySelectorAll("[data-step]").forEach((el) => (el.onclick = () => {
      const c = state.settings.concurrency, k = el.dataset.step;
      c[k] = Math.max(1, Math.min(8, c[k] + Number(el.dataset.d)));
      paintSettings(tab, head, state.settings, true);
      clearTimeout(stepTimer);
      stepTimer = setTimeout(async () => {
        try { await api("/api/settings/concurrency", { method: "POST", body: { ai: c.ai, study: c.study } }); toast("已保存"); }
        catch (e) { toast(e.message); state.settings = null; VIEWS.settings(tab); }
      }, 600);
    }));
    return;
  }
  renderModels(head, data.models, again);
}

/* ---------------------------------------------------------------- settings: models */

function wireReveal(root) {
  root.querySelectorAll("[data-reveal]").forEach((el) => (el.onclick = () => {
    const input = el.previousElementSibling, show = input.type === "password";
    input.type = show ? "text" : "password";
    el.textContent = show ? "隐藏" : "显示";
    el.setAttribute("aria-label", show ? "隐藏内容" : "显示内容");
  }));
}

function openModelModal(m, onDone) {
  const dialog = document.createElement("dialog");
  dialog.className = "modal model_modal";
  dialog.setAttribute("aria-labelledby", "model-modal-title");
  dialog.innerHTML = `<form data-form="${m ? esc(m.id) : "new"}">
      <h3 id="model-modal-title" tabindex="-1" autofocus>${m ? "编辑模型" : "添加模型"}</h3>
      ${m ? "" : '<p class="sub">OpenAI 兼容接口</p>'}
      <div class="form_grid">
        <label class="auth_field"><span>名称</span>
          <input name="provider_name" value="${esc(m?.provider || "")}" placeholder="如 DeepSeek 官方"></label>
        <label class="auth_field"><span>模型</span>
          <input class="mono_in" name="model" value="${esc(m?.model || "")}" placeholder="如 deepseek-chat" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
      </div>
      <label class="auth_field"><span>服务地址</span>
        <input class="mono_in" name="base_url" inputmode="url" value="${esc(m?.base_url || "")}" placeholder="https://api.example.com/v1" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
      <label class="auth_field"><span>API Key</span>
        <span class="pw"><input class="mono_in" name="api_key" type="password" autocomplete="off" autocapitalize="off" spellcheck="false" ${m ? `placeholder="留空不修改（${esc(m.key_hint)}）"` : 'placeholder="sk-..." required'}>
          <button type="button" class="pw_eye" data-reveal aria-label="显示密钥">显示</button></span></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns">
        ${m?.deletable ? '<button type="button" class="btn danger" data-delete data-confirm="确认删除">删除</button>' : ""}
        <span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">${m ? "保存" : "保存并测试"}</button>
      </div>
    </form>`;
  document.body.appendChild(dialog);
  const formEl = $("form", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog), del = $("[data-delete]", dialog);
  wireReveal(dialog);
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  if (del) del.onclick = async () => {
    del.disabled = ok.disabled = true;
    try {
      await api(`/api/settings/models/${m.id}/delete`, { method: "POST" });
      closeModal(dialog); toast("已删除"); onDone();
    } catch (e) { msg.textContent = e.message; del.disabled = ok.disabled = false; }
  };
  formEl.onsubmit = async (event) => {
    event.preventDefault();
    msg.textContent = "";
    const body = Object.fromEntries(new FormData(formEl));
    const isNew = !m;
    ok.disabled = true;
    if (del) del.disabled = true;
    ok.textContent = isNew ? "保存并测试中…" : "保存中…";
    try {
      const r = await api(isNew ? "/api/settings/models" : `/api/settings/models/${m.id}`, { method: "POST", body });
      if (isNew) {
        const t = await api(`/api/settings/models/${r.id}/test`, { method: "POST" });
        closeModal(dialog);
        toast(t.health === "ok" ? "模型可用，已设为使用中" : `已保存，但连接失败：${t.message}`);
      } else {
        closeModal(dialog);
        toast("已保存");
      }
      onDone();
    } catch (e) {
      msg.textContent = e.message;
      ok.disabled = false;
      if (del) del.disabled = false;
      ok.textContent = isNew ? "保存并测试" : "保存";
    }
  };
  dialog.showModal();
  if (!TOUCH) formEl.elements.provider_name.focus();
}

function openDefaultModelModal(saved, onDone) {
  const model = saved || {};
  const dialog = document.createElement("dialog");
  dialog.className = "modal model_modal";
  dialog.setAttribute("aria-labelledby", "default-model-title");
  dialog.innerHTML = `<form data-default-model>
      <h3 id="default-model-title" tabindex="-1" autofocus>${saved ? "编辑全站默认模型" : "配置全站默认模型"}</h3>
      <p class="sub">未自配模型的成员默认使用此服务。</p>
      <div class="form_grid">
        <label class="auth_field"><span>名称</span>
          <input name="provider_name" value="${esc(model.provider_name || "")}" placeholder="默认供应商"></label>
        <label class="auth_field"><span>模型</span>
          <input class="mono_in" name="model" value="${esc(model.model || "")}" placeholder="例如 deepseek-chat" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
      </div>
      <label class="auth_field"><span>服务地址</span>
        <input class="mono_in" name="base_url" inputmode="url" value="${esc(model.base_url || "")}" placeholder="https://api.example.com/v1" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
      <label class="auth_field"><span>API Key</span>
        <span class="pw"><input class="mono_in" name="api_key" type="password" autocomplete="off" autocapitalize="off" spellcheck="false">
          <button type="button" class="pw_eye" data-reveal aria-label="显示密钥">显示</button></span></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">测试并保存</button></div>
    </form>`;
  document.body.appendChild(dialog);
  const form = $("form", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog);
  const { base_url, api_key } = form.elements;
  const sameHost = () => { try { return saved && new URL(base_url.value.trim()).hostname === new URL(saved.base_url).hostname; } catch { return false; } };
  const keyRule = () => {
    api_key.required = !sameHost();
    api_key.placeholder = !saved ? "sk-..." : sameHost() ? `留空不修改（${saved.key_hint}）` : "换了服务地址，请重新填写";
  };
  wireReveal(dialog);
  base_url.oninput = keyRule;
  keyRule();
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  form.oninput = () => (msg.textContent = "");
  form.onsubmit = async (event) => {
    event.preventDefault();
    msg.textContent = "";
    ok.disabled = true; ok.textContent = "测试并保存中…";
    try {
      await api("/api/admin/settings", { method: "POST", body: { default_model: Object.fromEntries(new FormData(form)) } });
      closeModal(dialog); toast("已测试并保存"); onDone();
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "测试并保存"; }
  };
  dialog.showModal();
  if (!TOUCH) form.elements.provider_name.focus();
}

function openSmtpModal(smtp, onDone) {
  const sm = smtp || { security: "ssl" };
  const SECURITY = { ssl: "SSL", starttls: "STARTTLS", none: "不加密" };
  const dialog = document.createElement("dialog");
  dialog.className = "modal model_modal";
  dialog.setAttribute("aria-labelledby", "smtp-modal-title");
  dialog.innerHTML = `<form data-smtp>
      <h3 id="smtp-modal-title" tabindex="-1" autofocus>${smtp ? "编辑邮件服务" : "配置邮件服务"}</h3>
      <p class="sub">用于验证邮箱与重置密码。</p>
      <div class="form_grid">
        <label class="auth_field"><span>SMTP 服务器</span>
          <input class="mono_in" name="host" value="${esc(sm.host || "")}" placeholder="例如 smtp.qq.com" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
        <label class="auth_field"><span>加密方式</span>
          <select name="security">${Object.entries(SECURITY).map(([k, v]) => `<option value="${k}" ${sm.security === k ? "selected" : ""}>${v}</option>`).join("")}</select></label>
      </div>
      <div class="form_grid">
        <label class="auth_field"><span>端口</span>
          <input class="mono_in" name="port" type="number" min="1" max="65535" value="${esc(sm.port || "")}" placeholder="留空默认 465 / 587 / 25"></label>
        <label class="auth_field"><span>发件人名称</span>
          <input name="sender_name" value="${esc(sm.sender_name || "")}" placeholder="Studia"></label>
      </div>
      <div class="form_grid">
        <label class="auth_field"><span>账号</span>
          <input class="mono_in" name="username" value="${esc(sm.username || "")}" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="通常是完整的邮箱地址"></label>
        <label class="auth_field"><span>发件地址</span>
          <input class="mono_in" name="sender" value="${esc(sm.sender || "")}" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="留空用账号"></label>
      </div>
      <label class="auth_field"><span>密码 / 授权码</span>
        <span class="pw"><input class="mono_in" name="password" type="password" autocomplete="new-password" placeholder="${smtp?.password_hint ? `留空不修改（${esc(smtp.password_hint)}）` : "邮箱的 SMTP 授权码，不是登录密码"}">
          <button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">测试并保存</button></div>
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
    msg.textContent = "";
    ok.disabled = true; ok.textContent = "测试并保存中…";
    try {
      const res = await api("/api/admin/settings", { method: "POST", body: { smtp: Object.fromEntries(new FormData(form)) } });
      closeModal(dialog); toast("已测试并保存"); onDone(res);
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "测试并保存"; }
  };
  dialog.showModal();
  if (!TOUCH) form.elements.host.focus();
}

function openLinuxdoModal(oauth, onDone) {
  const saved = oauth?.linuxdo || null;
  const dialog = document.createElement("dialog");
  dialog.className = "modal model_modal";
  dialog.setAttribute("aria-labelledby", "linuxdo-modal-title");
  dialog.innerHTML = `<form data-linuxdo>
      <h3 id="linuxdo-modal-title" tabindex="-1" autofocus>${saved ? "编辑 Linux DO" : "配置 Linux DO"}</h3>
      <p class="sub">回调地址：<code>${esc(oauth?.callback_url || `${location.origin}/auth/linuxdo/callback`)}</code></p>
      <label class="auth_field"><span>Client ID</span>
        <input class="mono_in" name="client_id" value="${esc(saved?.client_id || "")}" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
      <label class="auth_field"><span>Client Secret</span>
        <span class="pw"><input class="mono_in" name="client_secret" type="password" autocomplete="new-password" spellcheck="false">
          <button type="button" class="pw_eye" data-reveal aria-label="显示密钥">显示</button></span></label>
      <label class="auth_field"><span>服务端接口地址</span>
        <input class="mono_in" name="api_base" inputmode="url" value="${esc(saved?.api_base || "")}" placeholder="选填，默认 https://connect.linux.do" autocomplete="off" autocapitalize="off" spellcheck="false"></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">保存</button></div>
    </form>`;
  document.body.appendChild(dialog);
  const form = $("form", dialog), msg = $(".form_msg", dialog), ok = $("button.primary", dialog);
  const { client_id, client_secret } = form.elements;
  const sameId = () => Boolean(saved && client_id.value.trim() === saved.client_id);
  const secretRule = () => {
    client_secret.required = !sameId();
    client_secret.placeholder = !saved ? "应用密钥" : sameId() ? `留空不修改（${saved.secret_hint}）` : "更换 Client ID 时请重新填写";
  };
  wireReveal(dialog);
  client_id.oninput = secretRule;
  secretRule();
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  $("[data-cancel]", dialog).onclick = () => closeModal(dialog);
  form.oninput = () => (msg.textContent = "");
  form.onsubmit = async (event) => {
    event.preventDefault();
    msg.textContent = "";
    ok.disabled = true; ok.textContent = "保存中…";
    try {
      const res = await api("/api/admin/settings", { method: "POST", body: { oauth: { linuxdo: Object.fromEntries(new FormData(form)) } } });
      closeModal(dialog); toast("已保存"); onDone(res);
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "保存"; }
  };
  dialog.showModal();
  if (!TOUCH) client_id.focus();
}

function openUserLimitModal(u, onDone) {
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "user-limit-title");
  dialog.innerHTML = `<form>
      <h3 id="user-limit-title" tabindex="-1" autofocus>设置任务上限</h3>
      <p class="sub"><b>${esc(u.username)}</b> · 1–20，留空用站点默认（${esc(u.job_limit)}）</p>
      <label class="auth_field"><span>同时最多任务数</span>
        <input class="mono_in" type="number" min="1" max="20" name="value" value="${esc(u.max_jobs || "")}" placeholder="站点默认：${esc(u.job_limit)}"></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">保存</button></div>
    </form>`;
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
      await api(`/api/admin/users/${u.id}/limit`, { method: "POST", body: { max_jobs: form.elements.value.value.trim() } });
      closeModal(dialog); toast("已保存"); onDone();
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "保存"; }
  };
  dialog.showModal();
  if (!TOUCH) form.elements.value.focus();
}

function openUserPasswordModal(u, onDone) {
  const first = u.has_password === false;
  const dialog = document.createElement("dialog");
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "user-pw-title");
  dialog.innerHTML = `<form novalidate>
      <h3 id="user-pw-title" tabindex="-1" autofocus>${first ? "设置成员密码" : "重置成员密码"}</h3>
      <p class="sub"><b>${esc(u.username)}</b> · 至少 8 位</p>
      <label class="auth_field"><span>新密码</span>
        <span class="pw"><input name="value" type="password" minlength="8" autocomplete="new-password" placeholder="至少 8 位" required>
          <button type="button" class="pw_eye" data-reveal aria-label="显示密码">显示</button></span></label>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns"><span class="grow"></span>
        <button type="button" class="btn" data-cancel>取消</button>
        <button class="btn primary">${first ? "设置密码" : "重置密码"}</button></div>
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
    const value = form.elements.value.value.trim();
    if (value.length < 8) { msg.textContent = "新密码至少 8 位"; form.elements.value.focus(); return; }
    ok.disabled = true; ok.textContent = "重置中…";
    try {
      await api(`/api/admin/users/${u.id}/password`, { method: "POST", body: { password: value } });
      closeModal(dialog); toast("密码已重置"); onDone();
    } catch (e) { msg.textContent = e.message; ok.disabled = false; ok.textContent = "重置密码"; }
  };
  dialog.showModal();
  if (!TOUCH) form.elements.value.focus();
}

const HEALTH = { ok: ["ok", "可用"], error: ["error", "出错"] };
function renderModels(head, models, again = true) {
  const host = (url) => { try { return new URL(url).host; } catch { return url; } };
  const row = (m) => {
    const [cls, label] = HEALTH[m.health] || ["", "未测试"];
    return `<div class="model ai ${m.active ? "on" : ""}" data-id="${esc(m.id)}">
      <span class="m1"><b>${esc(m.provider || "未命名服务")}</b>${m.deletable ? "" : `<span class="pill">${session.mode === "hosted" ? "管理员提供" : "内置"}</span>`}
        <small>${esc(m.model)} · ${esc(host(m.base_url))} · ${esc(m.key_hint)}</small></span>
      <span class="health ${cls}" title="${esc(m.health_message)}">${label}</span>
      <span class="row_btns">${m.active ? '<span class="in_use">使用中</span>' : '<button class="btn small primary" data-activate>改用</button>'}
        <button class="btn small" data-test>测试</button>${m.deletable ? '<button class="btn small" data-edit>编辑</button>' : ""}</span></div>`;
  };
  const list = models || [];
  setQuiet(again);
  setPage(`${head}<div class="section">${PHONE.matches ? '<span class="grow"></span>' : "<h2>AI 模型</h2>"}<button class="link" data-add>＋ 添加模型</button></div>
    <div class="models">${list.map(row).join("") || '<div class="model plain"><span class="m1"><small class="sans">还没有可用的模型</small></span></div>'}</div>`);
  setQuiet(false);
  const reload = async () => {
    try { state.settings = await api("/api/settings"); renderModels(head, state.settings.models); } catch (e) { toast(e.message); }
  };
  $("[data-add]", page).onclick = () => openModelModal(null, reload);
  page.querySelectorAll(".model[data-id]").forEach((rowEl) => {
    const id = rowEl.dataset.id, m = models.find((x) => x.id === id);
    const use = $("[data-activate]", rowEl);
    if (use) use.onclick = async () => {
      try { await api("/api/settings/models/activate", { method: "POST", body: { id } }); toast("已切换模型"); reload(); } catch (e) { toast(e.message); }
    };
    const edit = $("[data-edit]", rowEl);
    if (edit) edit.onclick = () => openModelModal(m, reload);
    $("[data-test]", rowEl).onclick = async () => {
      const chip = $(".health", rowEl);
      chip.className = "health busy"; chip.textContent = "测试中";
      try { const r = await api(`/api/settings/models/${id}/test`, { method: "POST" }); toast(r.health === "ok" ? "连接正常" : r.message); } catch (e) { toast(e.message); }
      reload();
    };
  });
}

export {
  HEALTH, SETTINGS_TABS, openDefaultModelModal, openLinuxdoModal, openSmtpModal, openUserLimitModal,
  openUserPasswordModal, paintSettings, settingsHead, wireReveal,
};
