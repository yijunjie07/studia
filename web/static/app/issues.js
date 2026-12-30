// 适配上报: the issue dialog and its Markdown, which must read exactly like format_issue_markdown in
// core/observability/findings.py (tests/test_issue_reports.py runs both).
import { $, esc } from "./base.js";
import { api, session, state, toast } from "./api.js";
import { INITIAL } from "./sidebar.js";
import { adminCache } from "./admin.js";
import { ISSUE_PILL, SHARE_LABEL, closeModal } from "./account.js";

// Same wording as _format_evidence_summary in core/observability/findings.py.
function issueEvidenceLine(ev) {
  if (!ev || typeof ev !== "object" || Array.isArray(ev)) return "";
  const has = (v) => v != null && v !== "";
  const parts = [];
  if (ev.stage) parts.push(`阶段=${ev.stage}`);
  if (ev.question_no) parts.push(`题号=${ev.question_no}`);
  const tname = ev.type_name || "";
  if (has(ev.type_id) && tname) parts.push(`题型=${ev.type_id}（${tname}）`);
  else if (has(ev.type_id)) parts.push(`题型=${ev.type_id}`);
  else if (tname) parts.push(`题型=${tname}`);
  if (ev.title) parts.push(`题干=${ev.title}`);
  const api = [];
  if (ev.endpoint) api.push(String(ev.endpoint));
  if (has(ev.http_status)) api.push(`HTTP ${ev.http_status}`);
  if (has(ev.biz_code)) api.push(`biz=${ev.biz_code}`);
  if (api.length) parts.push(`接口=${api.join(" ")}`);
  if (ev.fixture_note) parts.push(ev.fixture_note);
  return parts.join(", ");
}

// Key-sorted compact JSON, byte-for-byte what Python's json.dumps(sort_keys=True) gives;
// "" for an absent or empty snapshot.
function snapshotJson(snap) {
  if (snap == null || snap === "" || (typeof snap === "object" && !Object.keys(snap).length)) return "";
  const enc = (x) => Array.isArray(x) ? `[${x.map(enc).join(",")}]`
    : x && typeof x === "object" ? `{${Object.keys(x).sort().map((k) => `${JSON.stringify(k)}:${enc(x[k])}`).join(",")}}`
    : JSON.stringify(x) ?? "null";
  try { return enc(snap); } catch { return ""; }
}

// Same heading as FIXTURE_HEADING in core/observability/findings.py.
const FIXTURE_HEADING = "完整题目结构（存成 tests/fixtures/adaptation/ 下的 .json 即可回放）";

// fixtureRef ("<report id>:<item index>") adds a button that copies the replayable question.
function issueEvidenceHtml(ev, fixtureRef = "") {
  const line = issueEvidenceLine(ev);
  const snap = snapshotJson(ev?.snapshot);
  let pretty = "";
  if (snap) { try { pretty = JSON.stringify(JSON.parse(snap), null, 2); } catch { pretty = snap; } }
  return (line ? `<p class="issue_evidence">${esc(line)}</p>` : "")
    + (pretty ? `<details class="issue_snap"><summary>结构快照</summary><pre>${esc(pretty)}</pre></details>` : "")
    + (fixtureRef && snapshotJson(ev?.fixture)
      ? `<button type="button" class="link issue_fixture" data-report-fixture="${esc(fixtureRef)}">复制测试数据</button>` : "");
}

function formatIssueMarkdown(check, note = "") {
  const lines = [
    "### 课程适配问题诊断",
    `- 平台：${check.platform_name || check.platform || "未知"}${check.course_type ? `（${check.course_type}）` : ""}`,
    `- 课程：${check.course_name || "未知课程"}（ID: \`${check.course_id || ""}\`，课型: \`${check.course_kind || ""}\`）`,
    `- 任务：${check.job_title || check.job_kind || "任务"} · 状态：${check.job_state || ""}${check.job_summary ? `（${check.job_summary}）` : ""}`,
  ];
  if (check.progress != null) lines.push(`- 当前进度：${check.progress}%`);
  if (check.shares) {
    const parts = Object.entries(check.shares).filter(([, v]) => v > 0).map(([k, v]) => `${SHARE_LABEL[k] || k} ${v} 分`);
    if (parts.length) lines.push(`- 考核占比：${parts.join(" / ")}`);
  }
  if (note && note.trim()) lines.push(`- 补充说明：${note.trim()}`);
  const items = check.items || [];
  lines.push("", `#### 检测到的问题（共 ${items.length} 项）`);
  items.forEach((it, idx) => {
    lines.push(`${idx + 1}. [${it.label || it.code}] ${it.name || "未命名"}${it.kind ? `（类型：\`${it.kind}\`）` : ""}`);
    if (it.detail) lines.push(`   - 说明：${it.detail}`);
    if (it.fields) lines.push(`   - 字段：\`${it.fields}\``);
    const ev = it.evidence;
    if (ev && typeof ev === "object" && !Array.isArray(ev)) {
      const line = issueEvidenceLine(ev);
      if (line) lines.push(`   - 证据：${line}`);
      const snap = snapshotJson(ev.snapshot);
      if (snap) lines.push("   - 结构快照：", "     ```json", `     ${snap}`, "     ```");
      const fx = snapshotJson(ev.fixture);
      if (fx) lines.push(`   - ${FIXTURE_HEADING}：`, "     ```json", `     ${fx}`, "     ```");
      for (const [no, sample] of Object.entries(ev.related_fixtures || {})) {
        lines.push(`   - 第 ${no} 题 · ${FIXTURE_HEADING}：`, "     ```json", `     ${snapshotJson(sample)}`, "     ```");
      }
    }
  });
  const logs = check.logs || [];
  if (logs.length) {
    lines.push("", "#### 相关日志");
    logs.slice(0, 25).forEach((l) => lines.push(`- ${l.time ? `[${l.time}] ` : ""}${l.text || ""}`));
  }
  return lines.join("\n");
}

function flushPendingIssues() {
  if (!state.issueReport || document.querySelector("dialog[open]") || !state.pendingIssues.length) return;
  const next = state.pendingIssues.shift();
  if (next) openIssueModal(next);
}

function queueIssueModal(check) {
  if (!state.issueReport || !check?.items?.length) return;
  const jid = check.job_id || "";
  if (jid && state.shownIssueJobs.has(jid)) return;
  if (jid) state.shownIssueJobs.add(jid);
  if (document.querySelector("dialog[open]")) {
    state.pendingIssues.push(check);
    return;
  }
  openIssueModal(check);
}

// Hosted and filed: the server already reported it, so this only says so and takes an optional note.
// Hosted but not filed: read-only. Local: unchanged.
function openIssueModal(check) {
  const hosted = session.mode === "hosted";
  const filed = hosted && check.filed === true;
  const items = check.items || [];
  const shown = items.slice(0, 6);
  const more = Math.max(0, items.length - shown.length);
  const shares = check.shares
    ? Object.entries(check.shares).filter(([, v]) => v > 0).map(([k, v]) => `${SHARE_LABEL[k] || k} ${v}%`).join(" · ")
    : "";
  const dialog = document.createElement("dialog");
  dialog.className = "modal issue_modal";
  dialog.setAttribute("aria-labelledby", "issue-modal-title");
  dialog.innerHTML = `<form data-issue-form>
      <h3 id="issue-modal-title" tabindex="-1" autofocus>${filed ? "已自动上报" : "发现适配问题"}</h3>
      <p class="sub">${esc(check.headline || "检测到未能自动完成的课程内容")}</p>
      <div class="issue_body">
        <div class="issue_card">
          <div class="issue_course">
            <span class="plat ${esc(check.platform || "")}">${INITIAL[check.platform] || "?"}</span>
            <span class="m1"><b>${esc(check.course_name || "未知课程")}</b>
              <small class="sans">${esc([check.platform_name || check.platform, check.course_type || check.course_kind, check.job_title,
                check.progress != null ? `进度 ${check.progress}%` : ""].filter(Boolean).join(" · "))}</small>
              ${shares ? `<small class="sans">考核占比：${esc(shares)}</small>` : ""}</span>
          </div>
          <div class="issue_list">${shown.map((it) => `<div class="issue_item">
            <div class="issue_item_head"><span class="pill ${ISSUE_PILL[it.bucket] || ""}">${esc(it.label || it.code)}</span>
              <b>${esc(it.name || "未命名")}</b>${it.kind ? `<code class="issue_kind">${esc(it.kind)}</code>` : ""}</div>
            ${it.detail ? `<p class="issue_desc">${esc(it.detail)}</p>` : ""}</div>`).join("")}
            ${more ? `<p class="issue_more">其余 ${more} 项${filed ? "已一并上报" : "见脱敏诊断内容"}</p>` : ""}</div>
        </div>
        ${filed ? `<label class="auth_field issue_note_field"><span>补充说明</span>
          <input name="note" maxlength="300" autocomplete="off" placeholder="选填，如卡住的章节或现象"></label>` : ""}
        <details class="issue_preview"><summary>脱敏诊断内容</summary>
          <pre class="issue_code">${esc(formatIssueMarkdown(check))}</pre></details>
      </div>
      <p class="form_msg" role="alert"></p>
      <div class="modal_btns">
        ${hosted
          ? `<button type="button" class="btn" data-issue-copy>复制</button><span class="grow"></span>
             ${filed ? `<button class="btn primary" data-issue-submit>好的</button>`
               : `<button type="button" class="btn primary" data-issue-close>好的</button>`}`
          : `<button type="button" class="link" data-issue-local-off>不再提示</button><span class="grow"></span>
             <button type="button" class="btn" data-issue-close>关闭</button>
             <button type="button" class="btn primary" data-issue-copy>复制诊断</button>`}
      </div></form>`;
  document.body.appendChild(dialog);
  const form = $("form", dialog), msg = $(".form_msg", dialog);
  const preview = $(".issue_preview", dialog);
  if (preview) preview.ontoggle = () => { if (preview.open) preview.scrollIntoView({ block: "nearest" }); };
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeModal(dialog); });
  dialog.addEventListener("close", () => dialog.remove());
  const closeBtn = $("[data-issue-close]", dialog);
  if (closeBtn) closeBtn.onclick = () => closeModal(dialog);
  const copyBtn = $("[data-issue-copy]", dialog);
  if (copyBtn) copyBtn.onclick = () => {
    const note = form.elements.note?.value || "";
    const text = formatIssueMarkdown(check, note);
    navigator.clipboard?.writeText(text).then(
      () => { toast(hosted ? "已复制脱敏诊断信息" : "已复制脱敏诊断信息，可发给开发者或提 Issue"); if (!hosted) closeModal(dialog); },
      () => { msg.textContent = "无法自动复制，请展开上方脱敏内容手动复制"; }
    );
  };
  const offBtn = $("[data-issue-local-off]", dialog);
  if (offBtn) offBtn.onclick = async () => {
    try {
      await api("/api/settings/issue-report", { method: "POST", body: { enabled: false } });
      state.issueReport = false;
      if (state.settings) state.settings.issue_report = false;
      closeModal(dialog);
      toast("已关闭，可在「偏好」重新开启");
    } catch (e) { msg.textContent = e.message; }
  };
  // 好的 (and Enter, which submits the same form): nothing to add, just close; a note goes to the report already made.
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (!hosted) return;
    if (!filed) { closeModal(dialog); return; }
    const note = form.elements.note?.value.trim() || "";
    if (!note) { closeModal(dialog); return; }
    msg.textContent = "";
    const submit = $("[data-issue-submit]", dialog);
    submit.disabled = true;
    try {
      await api("/api/reports", { method: "POST", body: { job_id: check.job_id, note } });
      delete adminCache.reports;
      closeModal(dialog);
      toast("已补充说明");
    } catch (e) {
      msg.textContent = e.message;
      submit.disabled = false;
    }
  };
  dialog.showModal();
}

export {
  flushPendingIssues, formatIssueMarkdown, issueEvidenceHtml, issueEvidenceLine, openIssueModal, queueIssueModal,
  snapshotJson,
};
