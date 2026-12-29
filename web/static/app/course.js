// A course's page: its units, papers and Q&A board.
import { $, ICON, esc, inkOf, store } from "./base.js";
import { ago, api, blocker, key, runOf, selectedOf, session, state, toast } from "./api.js";
import { hoursLeft, qaClock, qaLeft, qaSoon, rescanLink } from "./sidebar.js";
import { LABEL, page, setPage, setQuiet } from "./motion.js";
import { forgetUnits, gridHtml, hasUnfinishedVideos, loadUnits, refreshingUnits, unitsOf, unitsSyncState } from "./units.js";
import { PAPER_TONE, answerRows, cellsHtml, isAnswer, paperWord, questionStates } from "./player.js";
import { examCode, repaint, startJob } from "./jobs.js";

/* ---------------------------------------------------------------- course page */

// A course's cover is its own answer sheet: one cell per unit, estimated from the progress until the units arrive.
function coverHtml(p, c) {
  const units = (unitsOf(key(p.id, c.id)) || []).flatMap((ch) => ch.units).map((u) => u.state);
  const cells = units.length ? units : c.bare ? [] : Array.from({ length: 40 }, (_, i) => (i < Math.round((Number(c.progress) || 0) * 0.4) ? "done" : "queued"));
  return `<span class="cover" aria-hidden="true">${cells.slice(0, 72).map((x) => `<i class="cell ${x}"></i>`).join("")}</span>`;
}

// The server decides per course what can run (web/server.py course_features): review and Q&A only
// where the course's assessment rule gives them points.
function studyActions(p, c) {
  const f = c.features || {};
  const study = p.id === "zhs" ? (c.kind === "shared" ? "1.5 倍速看完剩下的视频，弹题自动答" : "完成文档、课件和视频")
    : ["zyk", "zjy"].includes(c.kind) ? "完成文档、课件、音频和视频"
    : p.id === "cx" ? "学完任务点"
    : "学完课件和视频，自动讨论和评价";
  const none = c.bare || (c.kind === "zjy" && unitsOf(key(p.id, c.id))?.length === 0);
  return [...(p.features?.study === false || f.study === false || none ? [] : [["study", ICON.play, "自动学习", study]]),
    ...(f.review ? [["review", ICON.repeat, "每日复习", "每天重看 30 分钟"]] : [])];
}
// "#/course/p/c/<tab>": the Q&A tab only exists on courses whose assessment counts it.
// A read-only course (智慧树 翻转课) has no answer page: send it back to study.
const courseTab = (c, tab) => tab === "answer" && c.features?.answer !== false ? "answer"
  : tab === "qa" && c.features?.qa ? "qa" : "study";

// Q&A tab. Where the interaction share stands, then two actions: answer a few questions now, or have
// AI draft new ones that the person edits before they go out. Everything posted is listed below.
// The board's own rules (智慧树问答规则): 10 valid questions and 20 valid answers fill their quantity scores; its data updates
// the next morning, and a few a day per course keeps clear of its flood checks. The server says how many are left
// today (room) and why when none are. Each lane is one part of the score, drawn as cells like the course grid:
// counted, posted today (counted tomorrow), still open.
const QA_LANES = { ask: { cap: 10, daily: 5, size: 3, key: "studia-ask-size" }, answer: { cap: 20, daily: 10, size: 5, key: "studia-qa-size" } };
function qaCount(kind, room) {
  const lane = QA_LANES[kind], left = room ? room[kind] : lane.daily;
  return Math.max(1, Math.min(Number(store.get(lane.key, lane.size)) || lane.size, left || 1, lane.daily));
}
function qaLane(kind, room, { title, valid, today, reason, note, button, off }) {
  const lane = QA_LANES[kind], counted = Math.min(valid || 0, lane.cap), pending = Math.max(0, Math.min(today, lane.cap - counted));
  const cells = Array.from({ length: lane.cap }, (_, i) => `<i class="cell ${i < counted ? "done" : i < counted + pending ? "pending" : ""}"></i>`).join("");
  const n = qaCount(kind, room), most = Math.min(room ? room[kind] : lane.daily, lane.daily);
  const stepper = `<span class="stepper"><button class="btn small" data-qa-step="${kind}" data-d="-1" aria-label="少一条" ${n <= 1 ? "disabled" : ""}>−</button>
    <output>${n}</output><button class="btn small" data-qa-step="${kind}" data-d="1" aria-label="多一条" ${n >= most ? "disabled" : ""}>+</button></span>`;
  return `<section class="qa_lane"><header><b>${title}</b><span class="qa_num">${valid ?? "—"}<span class="of">/${lane.cap}</span></span></header>
    <div class="qa_cells" title="实心：已算分 · 斜纹：今天发的，明天上午算 · 空：还能拿分">${cells}</div>
    <small class="sans">${esc(reason || note)}</small>
    <div class="qa_act">${reason || off ? "" : stepper}${button(n, !!reason || off)}</div></section>`;
}
function qaBody(p, c) {
  const k = key(p.id, c.id), earned = state.earned[k], q = earned?.qa;
  const draft = state.qaDraft[k], posts = state.qaPosts[k], room = state.qaRoom[k], today = room?.posted || { ask: 0, answer: 0 };
  const texts = draft?.texts || [];
  const askBlock = blocker(p.id, c.id, "ask") || (room && !room.ask ? room.why.ask : "");
  const answerBlock = blocker(p.id, c.id, "qa") || (room && !room.answer ? room.why.answer : "");
  const head = `<div class="qa_head"><div class="qa_head_main"><span class="qa_score"><b>${earned ? pts(earned.interactive) : "—"}</b><span class="of">/${c.shares?.interactive || 10}</span> 分</span>
    <small class="sans">斜纹：今日发布</small></div>${qaClock(p)}</div>`;
  const ask = qaLane("ask", room, { title: "提问", valid: q?.questions, today: today.ask,
    reason: draft?.loading ? `正在出第 ${draft.loading}/${draft.total} 条…` : askBlock,
    note: draft?.error || `今天还能问 ${room ? room.ask : "—"} 条 · 收获回答 ${q?.received ?? "—"}`,
    button: (n, off) => `<button class="btn" data-qa-draft ${off ? "disabled" : ""}>${texts.length ? "换一批" : `出 ${n} 条题`}</button>`, off: p.rescan });
  const answerFull = (q?.answers || 0) >= QA_LANES.answer.cap;
  const answer = qaLane("answer", room, { title: "回答", valid: q?.answers, today: today.answer, reason: answerBlock,
    note: answerFull ? `回答数量分已满，今天还能再答 ${room ? room.answer : "—"} 条` : `今天还能答 ${room ? room.answer : "—"} 条`,
    button: (n, off) => `<button class="btn primary" data-qa-start ${off ? "disabled" : ""}>答 ${n} 条</button>`, off: p.rescan });
  const tooMany = room && texts.length > room.ask;
  const drafts = texts.map((t, i) => `<div class="model plain qa_draft"><textarea rows="2" data-qa-edit="${i}" maxlength="200">${esc(t)}</textarea>
      <button class="btn small" data-qa-drop="${i}" aria-label="删掉这条">删掉</button></div>`).join("")
    + (texts.length ? `<div class="model plain qa_row"><span class="m1"><small class="sans">${esc(askBlock ||
      (tooMany ? `今天还能发 ${room.ask} 条，删掉几条` : "隔 10–20 分钟发一条"))}</small></span>
      <span class="row_btns"><button class="btn primary" data-qa-ask ${p.rescan || askBlock || tooMany || draft?.loading ? "disabled" : ""}>发布 ${texts.length} 条</button></span></div>` : "");
  // Only a hosted site has classmates to answer; the person opts in, both ways.
  const peers = session.mode === "hosted" ? `<div class="model plain qa_row qa_switch"><span class="m1"><b>站内互答</b><small class="sans">${
      state.qaPeers ? "先答同学的提问" : "和同班同学互相回答"}</small></span>
    <span class="row_btns"><button class="switch ${state.qaPeers ? "on" : ""}" role="switch" aria-checked="${!!state.qaPeers}" aria-label="站内互答" data-qa-peers></button></span></div>` : "";
  const list = !posts ? '<div class="empty loading">正在读取…</div>' : !posts.length ? '<div class="empty">还没在这门课发过</div>'
    : `<div class="runs">${posts.map((x) => {
      // Keyed by the post itself, so a new post on top does not move which one is open.
      const open = state.qaOpen.has(`${k}:${x.kind}:${x.at}`);
      return `<div class="run qa_post ${open ? "open" : ""}" data-key="${esc(`${x.kind}:${x.at}`)}" data-qa-post="${esc(`${x.kind}:${x.at}`)}"><span class="stamp ${x.kind === "ask" ? "k" : ""}">${x.kind === "ask" ? "问" : "答"}</span>
        <span class="t1">${esc(x.question)}<small>${ago(x.at)}</small></span><span></span><span></span>
        <span class="when"></span></div>
        ${x.kind === "answer" && open ? `<div class="qa_text">${esc(x.text)}</div>` : ""}`;
    }).join("")}</div>`;
  const rescan = p.rescan ? `<div class="model plain qa_row qa_rescan"><span class="m1"><b>问答区要重新扫码</b></span>
    <span class="row_btns"><button class="btn small primary" data-go="${rescanLink(p)}">重新扫码</button></span></div>`
    : qaSoon(p) ? `<div class="model plain qa_row qa_rescan"><span class="m1"><b>问答区还能用 <span data-qa-left="${p.id}">${hoursLeft(qaLeft(p))}</span></b>
      <small class="sans">扫码后再用 8 小时</small></span>
    <span class="row_btns"><button class="btn small" data-go="${rescanLink(p)}">现在扫码</button></span></div>` : "";
  return `<div class="models qa_board">${head}${rescan}<div class="qa_lanes">${ask}${answer}</div>
    <div class="qa_rule"><header><b>获得至少 5 个有效回答的提问</b><span class="qa_num">${esc(q?.qualified ?? "—")}<span class="of"> 条</span></span></header></div>${drafts}${peers}</div>
    <div class="section"><h2>已发布</h2></div>${list}`;
}
const loadingPosts = new Set();
async function loadQaPosts(p, c) {
  const k = key(p.id, c.id);
  if (loadingPosts.has(k) || state.qaPosts[k]) return;
  loadingPosts.add(k);
  try { ({ posts: state.qaPosts[k], room: state.qaRoom[k], peers: state.qaPeers } = await api(`/api/platforms/${p.id}/qa?course=${encodeURIComponent(c.id)}`)); }
  catch { state.qaPosts[k] = []; }
  finally { loadingPosts.delete(k); }
  repaint();
}
// One question per request, shown as it comes: a slow model takes a minute or two for each,
// and one request for all of them could outlast the browser or a proxy in between.
async function draftQuestions(p, c) {
  const room = state.qaRoom[key(p.id, c.id)];
  const draft = state.qaDraft[key(p.id, c.id)] = { texts: [], total: qaCount("ask", room), loading: 1 };
  for (; draft.loading <= draft.total; draft.loading++) {
    repaint();
    try { draft.texts.push(...(await api(`/api/platforms/${p.id}/qa/draft`, { method: "POST", body: { course: c.id, have: draft.texts } })).questions); }
    catch (error) { draft.error = error.message; break; }
  }
  draft.loading = 0;
  if (!draft.texts.length && !draft.error) draft.error = "AI 这次没出成，换一批试试";
  repaint();
}

// The course's fingerprint: where its points come from, one box per share sized by its weight.
// Boxes Studia can fill are inked; the rest (mastery, meet sessions) stay outlined.
const SHARES = [["progress", "学习", 1], ["habit", "习惯", 1], ["interactive", "互动", 1], ["knowledge", "掌握度", 0],
  ["test", "测试", 1], ["meet", "见面课", 0], ["final", "期末", 1]];
// Each box is exactly as wide as its share and fills as far as the points earned; a ruler underneath
// reads the 0–100 scale, with a long tick and its number where one share ends and the next begins.
const finiteNum = (n) => typeof n === "number" && Number.isFinite(n);
const pts = (n) => (!finiteNum(n) ? "—" : Number.isInteger(n) ? String(n) : n.toFixed(1));
function fingerprint(shares, earned) {
  const parts = shares ? SHARES.filter(([k]) => shares[k] > 0) : [];
  if (!parts.length) return "";
  let at = 0;
  const edges = [0], boxes = parts.map(([k, word, auto]) => {
    const got = earned?.[k], hasGot = finiteNum(got), none = hasGot && !got && (k === "final" || k === "meet");
    const fill = hasGot && !none ? Math.max(0, Math.min(100, (got / shares[k]) * 100)) : 0;
    edges.push((at += shares[k]));
    return `<span class="share ${auto ? "auto" : ""}" style="--fill:${fill}%" title="${word} ${hasGot ? `${none ? "未开始" : pts(got)} / ` : ""}${shares[k]} 分">${word}</span>`;
  });
  const ticks = [...new Set([...edges, ...Array.from({ length: Math.floor(at / 5) + 1 }, (_, i) => i * 5)])].sort((a, b) => a - b);
  const ruler = ticks.map((v) => `<i class="${edges.includes(v) ? "edge" : v % 10 ? "" : "ten"}" style="left:${(v / at) * 100}%">${edges.includes(v) ? `<span>${v}</span>` : ""}</i>`).join("");
  return `<div class="fp"><div class="shares" style="grid-template-columns:${parts.map(([k]) => `minmax(0, ${shares[k]}fr)`).join(" ")}">${boxes.join("")}</div>
    <div class="ruler" aria-hidden="true">${ruler}</div></div>`;
}
// Under the progress digits: the course's current score where the platform gives one.
function scoreNote(c, papers, earned) {
  const full = (n) => `<span class="of">/${n}</span>`;
  if (earned && finiteNum(earned.total)) return `当前 <b>${pts(earned.total)}</b>${full(Object.values(c.shares || {}).reduce((a, b) => a + b, 0) || 100)} 分`;
  const scores = c.kind === "ai" ? (papers || []).map((x) => Number(x.score)).filter((n) => Number.isFinite(n) && n > 0) : [];
  return scores.length ? `作业均分 <b>${(scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(1)}</b>${full(100)}` : "";
}
const loadingEarned = new Set(), earnedErrors = new Set(), earnedRetry = new Set();
async function loadEarned(p, c, fresh = false) {
  const k = key(p.id, c.id);
  if (loadingEarned.has(k) || (!fresh && (earnedErrors.has(k) || state.earned[k]))) return;
  loadingEarned.add(k);
  if (fresh) earnedErrors.delete(k);
  try { state.earned[k] = (await api(`/api/platforms/${p.id}/score?course=${encodeURIComponent(c.id)}${fresh ? "&fresh=1" : ""}`)).earned; }
  catch { if (!earnedRetry.has(k)) earnedErrors.add(k); }  // retry on re-entry, not on every repaint
  finally { loadingEarned.delete(k); earnedRetry.delete(k); }
  repaint();
}
const STAMP = { 考试: "k", 测验: "c" };

// Draft preview: fetched on click and kept only in this closure and dialog, never in state, logs or storage.
// Editable only when the server gives a version and every question is a plain single/multiple/judge; otherwise read-only.
function openHomeworkPreview(c, x) {
  document.querySelectorAll("dialog.draft_preview").forEach((el) => el.close());
  const owner = `${session.mode}:${session.user?.id || "local"}`;
  const dialog = document.createElement("dialog");
  dialog.className = "modal draft_preview";
  dialog.setAttribute("aria-labelledby", "draft-preview-title");
  dialog.innerHTML = `<h3 id="draft-preview-title">预览草稿</h3><p class="modal_paper">${esc(x.name)}</p>
    <div class="draft_body"><p class="draft_status" role="status">正在读取草稿…</p></div>
    <p class="form_msg" role="alert"></p>
    <div class="modal_btns"><span class="grow"></span><button type="button" class="btn" data-cancel>关闭</button></div>`;
  document.body.appendChild(dialog);
  let closed = false, busy = "", failed = false, result = null, saved = [], answers = [];
  const alive = () => !closed && dialog.open && owner === `${session.mode}:${session.user?.id || "local"}`;
  const cleanup = () => { window.removeEventListener("hashchange", close); dialog.remove(); };
  const close = () => {
    if (closed) return;
    closed = true;
    if (dialog.open) dialog.close();
    cleanup();
  };
  dialog.addEventListener("close", () => { closed = true; cleanup(); });
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
  $("[data-cancel]", dialog).onclick = close;
  window.addEventListener("hashchange", close);
  dialog.showModal();

  const KINDS = ["single", "multiple", "judge"];
  const hasCompound = (q) => q?.material != null || q?.parts != null || q?.groups != null;
  const forcesReadonly = (q) => hasCompound(q) || q?.hasFormula === true;
  const isEditable = (r) => typeof r?.version === "string" && r.version.trim() !== ""
    && Array.isArray(r.questions) && r.questions.length > 0
    && r.questions.every((q) => KINDS.includes(q?.kind) && !forcesReadonly(q));
  const letterOf = (o) => (String(o).trim().match(/^([A-Z])/) || ["", ""])[1];
  const normAnswer = (q) => {
    const a = String(q?.answer ?? "").trim();
    return q.kind === "multiple" ? [...new Set(a.split(""))].sort().join("") : a;
  };
  const dirty = () => answers.some((a, i) => a !== saved[i]);

  const syncActions = () => {
    if (!result || !isEditable(result)) return;
    dialog.querySelectorAll("[data-draft-opt]").forEach((el) => { el.disabled = !!busy || failed; });
    const changed = dirty(), canSubmit = !failed && !changed && answers.every(Boolean);
    const cleared = answers.some((a, i) => !a && saved[i]);
    const bar = $(".modal_btns", dialog);
    bar.innerHTML = `<span class="grow"></span><button type="button" class="btn" data-cancel>关闭</button>
      <button type="button" class="btn" data-hw-save ${!changed || cleared || busy || failed ? "disabled" : ""}>${busy === "save" ? "暂存中…" : "暂存"}</button>
      ${canSubmit ? `<button type="button" class="btn primary" data-hw-submit data-confirm="确认交卷" ${busy ? "disabled" : ""}>${busy === "submit" ? "交卷中…" : "交卷"}</button>` : ""}`;
    $("[data-cancel]", bar).onclick = close;
    $("[data-hw-save]", bar).onclick = saveDraft;
    const submitBtn = $("[data-hw-submit]", bar);
    if (submitBtn) submitBtn.onclick = submitDraft;
  };

  const paintEditable = () => {
    $(".draft_body", dialog).innerHTML = result.questions.map((q, i) => {
      const opts = q.kind === "judge" ? ["对", "错"] : Array.isArray(q.options) ? q.options : [];
      const type = q.kind === "multiple" ? "checkbox" : "radio";
      const choices = opts.map((o) => {
        const letter = q.kind === "judge" ? o : letterOf(o);
        const on = q.kind === "multiple" ? answers[i].includes(letter) : answers[i] === letter;
        return `<label class="draft_choice"><input type="${type}" name="draft-q-${i}" value="${esc(letter)}" data-draft-opt="${i}"${on ? " checked" : ""}><span>${esc(o)}</span></label>`;
      }).join("");
      return `<div class="draft_q"><p class="draft_qtitle">${esc(q?.title)}</p>
        <div class="draft_choices">${choices}</div></div>`;
    }).join("");
    syncActions();
  };

  const paintReadonly = (questions) => {
    const optionsHtml = (items) => Array.isArray(items) && items.length
      ? `<ul class="draft_opts">${items.map((o) => `<li>${esc(o)}</li>`).join("")}</ul>` : "";
    const answerHtml = (q) => {
      if (hasCompound(q)) return "";
      if (String(q?.answer ?? "").trim()) return `<p class="draft_ans">暂存答案：${esc(q.answer)}</p>`;
      return `<p class="draft_ans note">${esc(String(q?.note ?? "").trim() || "未暂存答案")}</p>`;
    };
    const partAnswerHtml = (p) => {
      const answer = p.savedAnswer;
      if (typeof answer !== "string" || !answer) return "";
      if (answer !== "对" && answer !== "错") {
        if (!/^[A-Z]+$/.test(answer) || new Set(answer).size !== answer.length) return "";
        if (!Array.isArray(p.options) || ![...answer].every((letter) =>
          p.options.some((option) => typeof option === "string" && option.startsWith(letter + ". ")))) return "";
      }
      return `<p class="draft_ans">暂存答案：${esc(answer)}</p>`;
    };
    if (questions.some(forcesReadonly)) {
      $(".draft_body", dialog).insertAdjacentHTML("beforebegin",
        '<p class="draft_ans note">整份只读，暂存答案请在学习通核对</p>');
    }
    $(".draft_body", dialog).innerHTML = questions.length ? questions.map((q) => {
      const parts = Array.isArray(q?.parts) ? q.parts.filter(Boolean) : [];
      const groups = Array.isArray(q?.groups) ? q.groups.filter(Array.isArray) : [];
      const material = typeof q?.material === "string" ? q.material : "";
      return `<div class="draft_q"><p class="draft_qtitle">${esc(q?.title)}</p>
        ${material.trim() ? `<p class="draft_material">${esc(material)}</p>` : ""}
        ${optionsHtml(q?.options)}
        ${parts.map((p) => `<div class="draft_part"><p class="draft_qtitle">${esc(p.title)}</p>
          ${optionsHtml(p.options)}${partAnswerHtml(p)}</div>`).join("")}
        ${groups.map((g, i) => `<div class="draft_group"><p class="draft_grouptitle">第 ${i + 1} 组</p>
          ${optionsHtml(g)}</div>`).join("")}
        ${answerHtml(q)}</div>`;
    }).join("") : '<p class="draft_status">没有可预览的题目</p>';
  };

  dialog.addEventListener("change", (event) => {
    const input = event.target.closest("[data-draft-opt]");
    if (!input) return;
    if (!alive()) { close(); return; }
    if (!result || busy || failed) return;
    const i = Number(input.dataset.draftOpt);
    if (result.questions[i]?.kind === "multiple") {
      answers[i] = [...dialog.querySelectorAll(`input[data-draft-opt="${i}"]:checked`)].map((el) => el.value).sort().join("");
    } else {
      answers[i] = input.value;
    }
    $(".form_msg", dialog).textContent = answers.some((a, j) => !a && saved[j]) ? "已暂存的题目请至少保留一个选项" : "";
    syncActions();
  });

  // A failed write locks retry until the dialog is closed and reopened to read a fresh version.
  const writeFailed = (error, fallback) => {
    busy = "";
    failed = true;
    $(".form_msg", dialog).textContent = `${error?.message || fallback}，请关闭后重新预览`;
    syncActions();
  };

  async function saveDraft() {
    if (!alive()) { close(); return; }
    if (busy || failed || !dirty()) return;
    busy = "save";
    $(".form_msg", dialog).textContent = "";
    syncActions();
    try {
      const next = await api("/api/platforms/cx/homework-save", { method: "POST",
        body: { course: c.id, task: x.id, version: result.version, answers: [...answers] } });
      if (!alive()) return;
      if (!isEditable(next)) throw new Error("暂存后返回的草稿无法确认");
      result = next;
      answers = result.questions.map(normAnswer);
      saved = [...answers];
      busy = "";
      paintEditable();
      toast("已暂存");
    } catch (error) {
      if (alive()) writeFailed(error, "暂存失败");
    }
  }

  async function submitDraft() {
    if (!alive()) { close(); return; }
    if (busy || failed || dirty() || !answers.every(Boolean)) return;
    busy = "submit";
    $(".form_msg", dialog).textContent = "";
    syncActions();
    try {
      const res = await api("/api/platforms/cx/homework-submit", { method: "POST",
        body: { course: c.id, task: x.id, version: result.version, confirmed: true } });
      if (!alive()) return;
      if (res?.submitted !== true) throw new Error("交卷结果未确认");
      close();
      toast("已交卷");
      loadPapers({ id: "cx" }, c, true, true);
    } catch (error) {
      if (alive()) writeFailed(error, "交卷失败");
    }
  }

  (async () => {
    try {
      const loaded = await api("/api/platforms/cx/homework-preview", { method: "POST", body: { course: c.id, task: x.id } });
      if (!alive()) { close(); return; }
      result = loaded;
      const questions = Array.isArray(loaded?.questions) ? loaded.questions : [];
      if (isEditable(loaded)) {
        answers = result.questions.map(normAnswer);
        saved = [...answers];
        paintEditable();
      } else {
        paintReadonly(questions);
      }
    } catch (error) {
      if (!alive()) { close(); return; }
      $(".draft_body", dialog).innerHTML = "";
      $(".form_msg", dialog).textContent = error.message || "读取失败，稍后再试";
    }
  })();
}

function renderCourse(p, c, tab, full = false) {
  tab = courseTab(c, tab);
  const k = key(p.id, c.id);
  syncPapersOwner();
  const papers = state.papers[k];
  const open = (papers || []).filter((x) => x.available && !x.done).length;
  const answerBlock = blocker(p.id, c.id, "answer");
  const readOnly = c.kind === "hike";
  const canAnswer = p.features.answer && c.features?.answer !== false;
  const refreshing = refreshingUnits(k);
  const unitsRefresh = p.id === "cx" || (p.id === "zhs" && c.kind === "hike")
    ? `<button class="link" data-units-fresh="${esc(k)}" ${refreshing ? "disabled" : ""}>${refreshing ? "正在刷新…" : "刷新目录"}</button>` : "";
  const head = `
    <section class="hero">
      <div class="hero_main">
        <div class="crumb"><span class="dot ${p.id}"></span>${esc(p.short)}${c.type && c.type !== p.short ? `<span>/</span>${esc(c.type)}` : ""}</div>
        <h1 class="title">${esc(c.name)}</h1>
        ${fingerprint(c.shares, state.earned[k])}
      </div>
      ${readOnly ? "" : `<div class="hero_side">
        <div class="hero_stat"><span class="hero_label">学习进度</span>
          ${c.progress == null ? '<span class="digits"><i>—</i></span>' : `<span class="digits">${[...String(c.progress)].map((d) => `<i><span>${esc(d)}</span></i>`).join("")}<small>%</small></span>`}
          <span class="hero_note score_note">${scoreNote(c, papers, state.earned[k])}</span></div>
        ${canAnswer ? `<button class="hero_stat" data-go="#/course/${p.id}/${c.id}/answer"><span class="hero_label">可作答</span>
          <span class="pen_num">${papers ? open : "—"}</span><span class="hero_note">份试卷 ›</span></button>` : ""}
      </div>`}
    </section>
    ${readOnly ? "" : `<div class="tabs seg" role="tablist">
      <button class="tab" role="tab" aria-selected="${tab === "study"}" data-go="#/course/${p.id}/${c.id}">学习</button>
      ${canAnswer ? `<button class="tab" role="tab" aria-selected="${tab === "answer"}" data-go="#/course/${p.id}/${c.id}/answer">答题${open ? `<span class="n">${open}</span>` : ""}</button>` : ""}
      ${c.features?.qa ? `<button class="tab" role="tab" aria-selected="${tab === "qa"}" data-go="#/course/${p.id}/${c.id}/qa">问答区</button>` : ""}
    </div>`}`;
  let body;
  if (readOnly) {
    const sync = unitsSyncState(k);
    const syncBtn = p.id === "zhs" && hasUnfinishedVideos(unitsOf(k))
      ? `<button class="link" data-units-sync="${esc(k)}">${sync.active ? "停止同步" : "同步进度"}</button>` : "";
    body = `<div class="section"><h2>学习单元</h2><span class="aside">请在智慧树学习</span>${syncBtn}${unitsRefresh}</div>${sync.error ? `<p class="form_msg" role="alert">${esc(sync.error)}</p>` : ""}${gridHtml(k, true)}`;
  } else if (tab === "study") {
    body = `<div class="acts">${studyActions(p, c).map(([type, icon, label, text], i) => {
      const lastOf = state.history.find((j) => j.platform === p.id && j.course === c.id && j.title === LABEL[type]);
      const block = blocker(p.id, c.id, type);
      const foot = block || (lastOf ? `上次 ${ago(lastOf.ended || lastOf.started)} · ${lastOf.summary}` : "还没有运行过");
      return `<button class="act" data-start="${type}" ${block ? "disabled" : ""}><span class="act_head"><span class="glyph">${icon}</span>${label}</span>
        <p>${text}</p><span class="foot"><span>${esc(foot)}</span>${i === 0 ? '<span class="kbd">S</span>' : ""}</span></button>`;
    }).join("")}</div>
      <div class="section"><h2>学习单元</h2>${unitsRefresh}</div>
      ${gridHtml(k)}`;
  } else if (tab === "qa") {
    body = qaBody(p, c);
  } else if (!canAnswer) {
    body = `<div class="notice">${esc(p.name)} 的答题还在接入中。</div>`;
  } else if (!papers) {
    const failed = state.paperErrors[k];
    body = failed ? `<div class="empty">${esc(failed)} · <button class="link" data-papers-retry="${esc(k)}">重试</button></div>` : `<div class="empty loading">正在读取试卷…</div>`;
  } else {
    const selected = selectedOf(k);
    for (const id of selected) if (!papers.some((x) => x.id === id && x.available)) selected.delete(id);
    // While this course is being answered, each paper shows how far the job got with it instead of a box to tick.
    const job = state.jobs.find((j) => j.platform === p.id && j.course === c.id && isAnswer(j) && j.state === "running");
    const sheet = job ? answerRows(runOf(job.id)) : null;
    const rowOf = (x) => sheet?.find((r) => (r.id != null ? String(r.id) === String(x.id) : r.name === x.name));
    const readonlyCategory = (label) => p.id === "cx" && (label === "独立作业" || label === "随堂测验");
    const row = (x) => {
      if (readonlyCategory(x.category)) {
        const note = [x.status, x.deadline].filter(Boolean).join(" · ");
        const preview = x.category === "独立作业" && x.status === "暂存" && x.preview === true;
        return `<div class="paper readonly${preview ? " has_preview" : ""}" data-key="${esc(x.id)}"><span class="pname"><b>${esc(x.name)}</b><small>${esc(note)}</small></span>${preview ? `<button type="button" class="link" data-hw-preview="${esc(x.id)}">预览草稿</button>` : ""}</div>`;
      }
      const r = rowOf(x), on = sheet ? Boolean(r) : selected.has(x.id);
      const pill = r ? (r.state === "running" ? `<span class="pq"><span class="cells">${cellsHtml(questionStates(r))}</span><small>${esc(r.stage)}</small></span>`
          : `<span class="state ${PAPER_TONE[r.state] || "stopped"}">${esc(paperWord(r.state))}</span>`)
        : sheet || !x.available ? ""
        : x.redo_left != null ? `<span class="pill blue">可重做 · 剩 ${esc(x.redo_left)} 次</span>`
        : x.redo ? '<span class="pill blue">可重做</span>'
        : x.start && !x.done ? `<span class="pill blue">${x.captcha ? "输验证码开考" : "打开就计时"}</span>`
        : x.done ? `<span class="pill">已提交</span>` : "";
      const note = x.reason || (x.available ? x.status : "");
      return `<button class="paper ${on ? "on" : ""} ${r?.state === "running" ? "now" : ""} ${x.available && !(sheet && !r) ? "" : "off"}" data-key="${esc(x.id)}" data-paper="${esc(x.id)}">
        <span class="box">${on ? ICON.tick : ""}</span><span class="stamp ${STAMP[x.category] || ""}">${esc((x.category || "作")[0])}</span>
        <span class="pname"><b>${esc(x.name)}</b><small title="${esc(x.hint || note)}">${esc(note)}</small></span>
        <span>${pill}</span>
        <span class="score ${x.score == null ? "none" : /满分/.test(x.status) ? "full" : ""}">${x.score == null ? "—" : esc(x.score)}</span></button>`;
    };
    const order = ["作业", "附件作业", "测验", "章节测验", "独立作业", "随堂测验", "考试"];
    const rank = (label) => (order.includes(label) ? order.indexOf(label) : order.length);
    const categories = [...new Set(papers.map((x) => x.category))].sort((a, b) => rank(a) - rank(b));
    const n = selected.size;
    const notices = state.paperNotices?.[k] || [];
    const noticeHtml = notices.map((message) => `<div class="notice">${esc(message)}</div>`).join("");
    const onlyReadonly = categories.length > 0 && categories.every(readonlyCategory);
    // The list is kept for a while; an exam opened on the platform or a paper the teacher just added shows after this.
    const refresh = `<button class="link" data-papers-fresh="${esc(k)}" ${loadingPapers.has(k) ? "disabled" : ""}>${loadingPapers.has(k) ? "正在刷新…" : "刷新列表"}</button>`;
    const listHtml = categories.map((label) => {
      const list = papers.filter((x) => x.category === label);
      const open = readonlyCategory(label) ? [] : list.filter((x) => x.available);
      const all = open.length && open.every((x) => selected.has(x.id));
      const aside = readonlyCategory(label) ? (label === "随堂测验" ? "仅查看" : "请在学习通处理")
        : `${open.length} / ${list.length} 份可选`;
      return `<div class="section"><h2>${esc(label)}</h2><span class="aside">${aside}</span>${onlyReadonly && label === categories[0] ? refresh : ""}
          ${open.length > 1 && !sheet ? `<button class="link" data-pick-all="${esc(label)}">${all ? "取消全选" : "全选"}</button>` : ""}</div>
        <div class="papers">${list.map(row).join("")}</div>`;
    }).join("");
    body = noticeHtml + (listHtml || `<div class="empty">${notices.length ? refresh : `这门课没有作业、测验或考试 · ${refresh}`}</div>`);
    // While it runs, the player bar below carries the progress and the stop button.
    // A page with only read-only items has nothing to submit: keep one refresh, skip the action bar.
    if (categories.length && !sheet && !onlyReadonly) body += `<div class="dock"><span class="info"><span>${answerBlock ? esc(answerBlock) : n ? `已选 <b>${n}</b> 份` : "勾选要作答的试卷"}</span>${refresh}</span>
      <button class="btn" data-save ${n && !answerBlock ? "" : "disabled"}>仅生成答案</button>
      <button class="btn primary" data-submit data-confirm="再按一次，交 ${n} 份卷" ${n && !answerBlock ? "" : "disabled"}>AI 作答并交卷</button></div>`;
  }
  page.style.setProperty("--c", inkOf(c));
  if (full) setPage(head + body); else { setQuiet(true); setPage(head + body); setQuiet(false); }

  page.querySelectorAll("[data-start]").forEach((el) => (el.onclick = () => startJob({ platform: p.id, course: c.id, type: el.dataset.start })));
  page.querySelectorAll("[data-qa-step]").forEach((el) => (el.onclick = () => {
    const kind = el.dataset.qaStep;
    store.set(QA_LANES[kind].key, qaCount(kind, state.qaRoom[k]) + Number(el.dataset.d));  // qaCount clamps it on the way back
    renderCourse(p, c, tab);
  }));
  const qaStart = $("[data-qa-start]", page);
  if (qaStart) qaStart.onclick = () => startJob({ platform: p.id, course: c.id, type: "qa", limit: qaCount("answer", state.qaRoom[k]) });
  const qaPeers = $("[data-qa-peers]", page);
  if (qaPeers) qaPeers.onclick = async () => {
    const on = !state.qaPeers;
    state.qaPeers = on;  // flip at once; put back if the server says no
    renderCourse(p, c, tab);
    try { state.qaPeers = (await api(`/api/platforms/${p.id}/qa/peers`, { method: "POST", body: { on } })).peers; toast(on ? "已开启站内互答" : "已关闭站内互答"); }
    catch (error) { state.qaPeers = !on; toast(error.message); }
    renderCourse(p, c, tab);
  };
  const qaDraft = $("[data-qa-draft]", page);
  if (qaDraft) qaDraft.onclick = () => draftQuestions(p, c);
  // Edits go straight into the draft, so a background repaint writes back what was typed.
  page.querySelectorAll("[data-qa-edit]").forEach((el) => (el.oninput = () => { state.qaDraft[k].texts[el.dataset.qaEdit] = el.value; }));
  page.querySelectorAll("[data-qa-drop]").forEach((el) => (el.onclick = () => { state.qaDraft[k].texts.splice(Number(el.dataset.qaDrop), 1); renderCourse(p, c, tab); }));
  const qaAsk = $("[data-qa-ask]", page);
  if (qaAsk) qaAsk.onclick = async () => {
    if (await startJob({ platform: p.id, course: c.id, type: "ask", texts: state.qaDraft[k].texts })) { delete state.qaDraft[k]; renderCourse(p, c, tab); }
  };
  page.querySelectorAll("[data-qa-post]").forEach((el) => (el.onclick = () => {
    const id = `${k}:${el.dataset.qaPost}`;  // "kind:at" of that post
    state.qaOpen.has(id) ? state.qaOpen.delete(id) : state.qaOpen.add(id);
    renderCourse(p, c, tab);
  }));
  if (tab === "qa") loadQaPosts(p, c);
  page.querySelectorAll("[data-paper]").forEach((el) => (el.onclick = () => {
    const x = papers.find((y) => String(y.id) === el.dataset.paper);
    if (!x.available || answerBlock) { toast(answerBlock || x.reason || "这份试卷暂不可选"); return; }
    const selected = selectedOf(k);
    selected.has(x.id) ? selected.delete(x.id) : selected.add(x.id);
    renderCourse(p, c, tab);
  }));
  page.querySelectorAll("[data-hw-preview]").forEach((el) => (el.onclick = () => {
    const x = papers.find((y) => String(y.id) === el.dataset.hwPreview);
    if (x) openHomeworkPreview(c, x);
  }));
  page.querySelectorAll("[data-pick-all]").forEach((el) => (el.onclick = () => {
    const open = papers.filter((x) => x.category === el.dataset.pickAll && x.available), selected = selectedOf(k);
    const all = open.every((x) => selected.has(x.id));
    open.forEach((x) => (all ? selected.delete(x.id) : selected.add(x.id)));
    renderCourse(p, c, tab);
  }));
  const tasks = () => [...selectedOf(k)];
  // An exam the platform enters with a picture code: the person types it first, as on the platform's own page.
  const answer = async (auto_submit) => {
    const picked = tasks(), gated = (papers || []).filter((y) => y.captcha && picked.includes(y.id)).map((y) => y.id);
    for (const id of gated) if (!(await examCode(p, c, papers.find((y) => y.id === id)))) return;
    // Such an exam goes first, opened while the platform still has its code, not after the other papers.
    startJob({ platform: p.id, course: c.id, type: "answer", tasks: [...gated, ...picked.filter((id) => !gated.includes(id))], auto_submit });
  };
  const save = $("[data-save]", page);
  if (save) save.onclick = () => answer(false);
  const submit = $("[data-submit]", page);
  if (submit) submit.onclick = () => answer(true);
  if (tab === "study") loadUnits(p.id, c.id);
  if (c.shares) loadEarned(p, c);
  if (tab === "answer" && canAnswer && !papers && !state.paperErrors[k]) loadPapers(p, c);
}

const loadingPapers = new Map(), papersAgain = new Map();  // course -> in-flight request, and whether another read is queued
// The last request for each course owns the result. Removing it also retires in-flight reads.
let papersOwner;
function syncPapersOwner() {
  const owner = `${session.mode}:${session.user?.id || "local"}`;
  if (papersOwner !== undefined && owner !== papersOwner) {
    document.querySelector?.("dialog.draft_preview")?.close();
    state.papers = {};
    state.paperErrors = {};
    state.paperNotices = {};
    state.selected = {};
    loadingPapers.clear();
    papersAgain.clear();
  }
  papersOwner = owner;
}

// Papers read under an earlier platform login (or logged-out state) belong to that session: retire their reads.
function forgetPapers(pid, cid) {
  if (pid === "cx") document.querySelector?.("dialog.draft_preview")?.close();
  const matches = (k) => cid ? k === key(pid, cid) : k.startsWith(`${pid}:`);
  for (const cache of [state.papers, state.paperErrors, state.paperNotices, state.selected]) {
    if (!cache) continue;
    for (const k of Object.keys(cache)) if (matches(k)) delete cache[k];
  }
  for (const k of loadingPapers.keys()) if (matches(k)) loadingPapers.delete(k);
  for (const k of papersAgain.keys()) if (matches(k)) papersAgain.delete(k);
}

// again: the list on the page is out of date (a paper was handed in), read it once more even if a read is under way.
// fresh: past the server's cache too (刷新列表, or coming back after opening an exam on the platform).
async function loadPapers(p, c, again = false, fresh = false) {
  syncPapersOwner();
  const k = key(p.id, c.id);
  if (loadingPapers.has(k)) {
    // A fresh read under way already answers a refresh; a handed-in paper needs a read begun after it.
    if (again || (fresh && !loadingPapers.get(k).fresh)) papersAgain.set(k, fresh || papersAgain.get(k) || false);
    return;
  }
  const request = { fresh };
  loadingPapers.set(k, request);
  if (fresh) repaint();  // 刷新列表 shows it is reading
  try {
    const before = state.papers[k];
    const result = await api(`/api/platforms/${p.id}/tasks?course=${encodeURIComponent(c.id)}${fresh ? "&fresh=1" : ""}`);
    syncPapersOwner();
    if (loadingPapers.get(k) !== request) return;
    const papers = result.tasks;
    state.papers[k] = papers;
    if (result.notices?.length) state.paperNotices[k] = result.notices;
    else delete state.paperNotices[k];
    delete state.paperErrors[k];
    // 学习通 shares chapter cards between papers and units: a fresh paper read drops the old unit cache.
    // (again=true, fresh=false is also what 刷新目录 chains after loadUnits; leave that fresh grid alone.)
    if (p.id === "cx" && fresh) forgetUnits(p.id, c.id);
    const selected = selectedOf(k);
    // Starting an exam cannot be undone (its clock runs, an attempt is used): that one is only ever ticked by hand.
    if (!again && !selected.size) papers.filter((x) => x.available && !x.done && !x.start && x.status !== "状态未知" && x.status !== "读取失败").forEach((x) => selected.add(x.id));
    // An exam just opened on the platform is ticked, as it would have been had it been open from the start.
    else if (before) papers.filter((x) => x.available && !x.done && !x.start && before.some((y) => y.id === x.id && !y.available)).forEach((x) => selected.add(x.id));
  } catch (error) {
    syncPapersOwner();
    if (loadingPapers.get(k) !== request) return;
    // A failed read is not an empty course: keep it unloaded so a retry or the next login reads it again.
    // A failed reread keeps the list already shown.
    if (!again || !state.papers[k]) state.paperErrors[k] = error.message;
    else if (fresh) toast(error.message);
  } finally {
    if (loadingPapers.get(k) === request) {
      loadingPapers.delete(k);
      if (papersAgain.has(k)) { const f = papersAgain.get(k); papersAgain.delete(k); loadPapers(p, c, true, f); }
      repaint();
    }
  }
}
// The papers changed on the platform: drop the list, and a read already under way (begun before) runs again.
function stalePapers(pid, cid) {
  syncPapersOwner();
  const k = key(pid, cid);
  delete state.papers[k];
  delete state.paperNotices[k];
  delete state.earned[k];
  earnedErrors.delete(k);
  if (loadingPapers.has(k)) papersAgain.set(k, true);
  if (rereads[k]?.timer) { clearTimeout(rereads[k].timer); rereads[k].timer = 0; }  // the next look reads it anyway
}
// A paper handed in mid-run: its score shows without waiting for the whole job. At most one read per 15 s,
// the last one always made: 智慧树 reads its list one knowledge point at a time.
const rereads = {};
function rereadPapers(pid, cid) {
  const k = key(pid, cid), r = (rereads[k] ||= { last: 0, timer: 0 });
  if (r.timer || !state.papers[k]) return;  // not shown yet: the first look reads it afresh anyway
  r.timer = setTimeout(() => {
    r.timer = 0;
    r.last = Date.now();
    if (state.papers[k]) loadPapers({ id: pid }, { id: cid }, true);
  }, Math.max(0, r.last + 15000 - Date.now()));
}

export {
  STAMP, courseTab, coverHtml, earnedErrors, earnedRetry, forgetPapers, loadEarned, loadPapers, loadingEarned, renderCourse,
  rereadPapers, stalePapers, studyActions,
};
