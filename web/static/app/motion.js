// Page changes and Studia's scan-and-fill motion (setPage, sweep, moves).
import { $ } from "./base.js";

/* ---------------------------------------------------------------- page helpers */

const page = $(".page");
// Bars that stay on screen while the document scrolls. Their heights, kept in CSS variables, let the job sheet, the
// answer dock and scrolled-to rows clear them (a phone's bars change height with its safe areas and font size).
const bars = { "--mbar-h": $(".mbar"), "--mtabs-h": $(".mtabs"), "--player-h": $(".player") };
const barSizes = new ResizeObserver(() => {
  for (const [name, el] of Object.entries(bars)) document.documentElement.style.setProperty(name, `${el.getClientRects().length ? el.offsetHeight : 0}px`);
});
Object.values(bars).forEach((el) => barSizes.observe(el));
// Live progress repaints several times a second. Patch the existing DOM instead of
// replacing it, so buttons, running animations and a finger mid-tap survive the update.
/* ---------------------------------------------------------------- motion
   Studia moves like a scanner and a pen over an answer sheet: blocks are swept in from the top (a clip passing down
   them), rows are filled in from the left like bubbles, digits roll up like a counter, and things travelling from one
   place to another go decisively. Web Animations (el.animate) rather than classes: nothing to clean up, and a later
   repaint cannot restart them. The clips reach 24px past the edges so rings and shadows are not cut. */
const STILL = matchMedia("(prefers-reduced-motion: reduce)");
const EASE = "cubic-bezier(.16, 1, .3, 1)", EASE_IO = "cubic-bezier(.65, .05, 0, 1)";  // the stylesheet's --ease, --ease-io
// The stylesheet's --pace scales every length here too, so one number sets the tempo of the whole site. The admin's
// speed (管理后台 → 站点, 1.0× = the stylesheet's tempo) divides it: at 1.5× everything takes two thirds as long.
const BASE_PACE = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--pace")) || 1;
let PACE = BASE_PACE;
function applySpeed(speed) {
  if (!(speed > 0)) return;
  PACE = BASE_PACE / speed;
  document.documentElement.style.setProperty("--pace", PACE.toFixed(3));
}
// Six cells filled in turn at the tempo just set, so a nudge can be felt without leaving the page.
function demoSpeed() {
  page.querySelectorAll(".pace_demo .cell").forEach((c, i) => moves(c, filled(-1), { duration: 420, easing: EASE_IO, delay: i * 70, fill: "backwards" }));
}
const moves = (el, frames, options) => {
  if (STILL.matches || !el.animate) return null;
  const o = { duration: 420, easing: EASE, ...options };
  return el.animate(frames, { ...o, duration: o.duration * PACE, delay: (o.delay || 0) * PACE });
};
// Swept in from the top edge down, settling `lift` pixels.
const scanned = (lift = 10) => [{ clipPath: "inset(-24px -24px calc(100% + 24px) -24px)", transform: `translateY(${lift}px)` }, { clipPath: "inset(-24px)", transform: "none" }];
// Filled in from one side: -1 from the left, 1 from the right.
const filled = (side = -1) => [{ clipPath: side < 0 ? "inset(-24px calc(100% + 24px) -24px -24px)" : "inset(-24px -24px -24px calc(100% + 24px))",
  transform: `translateX(${side * 14}px)` }, { clipPath: "inset(-24px)", transform: "none" }];
// The same sweep without repainting: a cover in the colour behind the block slides off it (transform only, so the
// GPU runs it) while the block moves into place. Clipping the block instead looks identical, but phones repaint a
// clipped block on every frame (Safari always, Chrome too), which is what made page changes stutter there.
// dir: "down" (scanned: top edge first) or -1 / 1 (filled from the left / right). Blocks in fixed panels or in a
// box that scrolls on its own keep the clip: a cover placed on the page would not follow them.
const wipes = document.body.appendChild(Object.assign(document.createElement("div"), { className: "wipes" }));
let wipeSize = "";
const pageExtent = () => `${page.offsetWidth}x${page.offsetHeight}`;
function behind(el) {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const color = getComputedStyle(p).backgroundColor;
    if (!/^(transparent|rgba\(.*,\s*0\))$/.test(color)) return color;
  }
  return getComputedStyle(document.body).backgroundColor;
}
function ownScroll(el) {
  for (let p = el.parentElement; p && p !== page; p = p.parentElement) {
    const style = getComputedStyle(p);
    if (/auto|scroll/.test(style.overflowY + style.overflowX) || style.position === "fixed" || style.position === "sticky") return true;
  }
  return false;
}
// A cover over where its block sits (less the slide the block is doing), plus the strip it slides in from; never past
// the page's edges, so it can't make the page scroll sideways.
// A few pixels round it too: shadows, outlines and glyphs reach a little past a block's box (the gaps between blocks
// are wider than that).
function place(box) {
  const { el, way, lift, from } = box.sweep, down = way === "down", r = el.getBoundingClientRect();
  const m = new DOMMatrixReadOnly(getComputedStyle(el).transform);
  let x = r.left - (m.m41 - from.m41) + scrollX - 4, y = r.top - (m.m42 - from.m42) + scrollY - 3, w = r.width + 8, h = r.height + 9;
  if (down) { y += Math.min(lift, 0); h += Math.abs(lift); } else { w += 14; if (way < 0) x -= 14; }
  const docW = document.documentElement.clientWidth, docH = document.documentElement.scrollHeight;
  const left = Math.max(0, x), top = Math.max(0, y);
  Object.assign(box.style, { left: `${left}px`, top: `${top}px`, width: `${Math.max(0, Math.min(x + w, docW) - left)}px`,
    height: `${Math.max(0, Math.min(y + h, docH) - top)}px` });
}
function sweep(el, dir, { lift = 10, ...options } = {}) {
  if (STILL.matches || !el.animate) return null;
  const down = dir === "down", r = el.getBoundingClientRect();
  if (!r.width || !r.height || !page.contains(el) || ownScroll(el)) return moves(el, down ? scanned(lift) : filled(dir), options);
  const box = document.createElement("div");
  box.sweep = { el, way: dir, lift, from: new DOMMatrixReadOnly(getComputedStyle(el).transform) };
  const cover = box.appendChild(document.createElement("i"));
  cover.style.background = behind(el);
  place(box);
  wipes.appendChild(box);
  wipeSize = pageExtent();
  const a = moves(cover, [{ transform: "none" }, { transform: down ? "translateY(101%)" : `translateX(${dir < 0 ? 101 : -101}%)` }], { ...options, fill: "both" });
  moves(el, [{ transform: down ? `translateY(${lift}px)` : `translateX(${dir * 14}px)` }, { transform: "none" }], options);
  const done = () => box.remove();
  a.finished.then(done, done);
  return a;
}
// A new page ends the covers still running; data arriving mid-sweep (the page changing size) moves each cover along
// with its block, before that frame is painted.
function clearWipes() { for (const box of [...wipes.children]) box.firstChild.getAnimations().forEach((a) => a.finish()); }
new ResizeObserver(() => {
  if (!wipes.firstChild || pageExtent() === wipeSize) return;
  wipeSize = pageExtent();
  for (const box of [...wipes.children]) box.sweep.el.isConnected ? place(box) : box.firstChild.getAnimations().forEach((a) => a.finish());
}).observe(page);

// The loading sheet index.html paints before anything else (while the script, the styles and the first reads arrive):
// swept off top to bottom, like a scanner pass, once a real page (not a placeholder) or the sign-in form is drawn.
const bootSheet = document.querySelector(".boot");
function unboot() {
  if (!bootSheet?.isConnected || bootSheet.dataset.out) return;
  bootSheet.dataset.out = "1";
  bootSheet.style.pointerEvents = "none";
  const out = moves(bootSheet, [{ clipPath: "inset(0 0 0 0)" }, { clipPath: "inset(100% 0 0 0)" }], { duration: 560, easing: EASE_IO, fill: "forwards" });
  if (out) out.onfinish = () => bootSheet.remove(); else bootSheet.remove();
}
setTimeout(unboot, 8000);  // whatever went wrong, the page behind is never held back for long
let born = [], rolled = new Set();  // what a patch inserted (to fade in) and the numbers it changed (to roll)

function patch(target, html, motion = true) {
  const fresh = document.createElement("template");
  fresh.innerHTML = html;
  const before = motion && !STILL.matches ? keyedRects(target) : null;
  born = [];
  rolled = new Set();
  patchChildren(target, fresh.content);
  // A count that changed (可作答 3 → 2, a progress digit) rolls up into place.
  for (const el of rolled) moves(el, el.closest(".digits") ? [{ transform: "translateY(115%)" }, { transform: "none" }]
    : [{ opacity: 0, transform: "translateY(45%)" }, { opacity: 1, transform: "none" }], { duration: 600, easing: EASE_IO });
  if (!before) return;
  // A row that moved (a job leaving the queue for a slot, a list re-sorted) slides from where it was;
  // one that is new fades in. A few at most, so a page of fresh rows does not ripple for long.
  for (const el of target.querySelectorAll("[data-key]")) {
    const was = before.get(el.dataset.key);
    if (!was || born.includes(el)) continue;
    const now = el.getBoundingClientRect(), dx = was.left - now.left, dy = was.top - now.top;
    if (Math.abs(dx) + Math.abs(dy) > 1) moves(el, [{ transform: `translate(${dx}px, ${dy}px)` }, { transform: "none" }], { duration: 560, easing: EASE_IO });
  }
  born.slice(0, 24).forEach((el, i) => sweep(el, -1, { duration: 520, easing: EASE_IO, delay: Math.min(i, 8) * 40, fill: "backwards" }));
}
// Where each keyed row sits now. A key seen twice is ambiguous and left out.
function keyedRects(root) {
  const els = root.querySelectorAll("[data-key]");
  if (!els.length || els.length > 240) return null;
  const rects = new Map(), twice = new Set();
  for (const el of els) {
    const k = el.dataset.key;
    if (rects.has(k)) twice.add(k); else rects.set(k, el.getBoundingClientRect());
  }
  twice.forEach((k) => rects.delete(k));
  return rects;
}
// Rows with a data-key (a job, a paper, a course, a person) are matched by it, not by position: a row inserted above
// them no longer rewrites every row below, and the one that moved keeps its element (and its animation).
function patchChildren(from, to) {
  const next = [...to.childNodes], keyed = new Map();
  for (const n of from.childNodes) if (n.nodeType === 1 && n.dataset.key) keyed.set(n.dataset.key, n);
  next.forEach((node, i) => {
    const at = from.childNodes[i] || null, k = node.nodeType === 1 ? node.dataset.key : undefined;
    if (k) {
      const have = keyed.get(k);
      keyed.delete(k);
      if (!have || have.nodeName !== node.nodeName) { from.insertBefore(node, at); born.push(node); return; }
      if (have !== at) from.insertBefore(have, at);
      patchElement(have, node);
    } else if (!at || (at.nodeType === 1 && at.dataset.key)) from.insertBefore(node, at);
    else if (at.nodeType !== node.nodeType || at.nodeName !== node.nodeName) from.replaceChild(node, at);
    else if (node.nodeType === 1) patchElement(at, node);
    else if (at.nodeValue !== node.nodeValue) {
      at.nodeValue = node.nodeValue;
      if (from.matches?.(".digits span, .pen_num")) rolled.add(from);
    }
  });
  while (from.childNodes.length > next.length) from.lastChild.remove();
}
function patchElement(have, node) {
  // An armed button keeps its confirm label through live repaints.
  if (have.classList.contains("armed") && have.dataset.confirm === node.getAttribute("data-confirm")) return;
  // A reused element may now mean something else; views rebind their handlers after each paint.
  have.onclick = null;
  for (const { name } of [...have.attributes]) if (!node.hasAttribute(name)) have.removeAttribute(name);
  for (const { name, value } of [...node.attributes]) if (have.getAttribute(name) !== value) have.setAttribute(name, value);
  patchChildren(have, node);
}

// The page's tab bar: which bar (its links), which tab, and where its marker sits.
function tabBar() {
  const bar = page.querySelector(":scope > .tabs"), on = bar?.querySelector('.tab[aria-selected="true"]');
  if (!on) return null;
  const tabs = [...bar.querySelectorAll(".tab")];
  return { bar, on, links: tabs.map((t) => t.dataset.go).join(" "), index: tabs.indexOf(on), rect: on.getBoundingClientRect() };
}
// Everything below the tab bar (or the whole page without one): what changes when the tab or the data does.
const pageBody = (bar) => (bar ? [...page.children].slice([...page.children].indexOf(bar.bar) + 1) : [...page.children]);
// Blocks rise into place one after another (fill "backwards": one waiting its turn is not shown early). A block below
// the fold waits, paused at its start, and rises once it scrolls into view; cards in a grid go one by one.
const revealer = "IntersectionObserver" in window ? new IntersectionObserver((entries) => {
  for (const e of entries) if (e.isIntersecting) { revealer.unobserve(e.target); e.target.reveal?.play(); }
}, { rootMargin: "0px 0px -6% 0px" }) : null;
function rise(els, lift = 14) {
  revealer?.disconnect();
  clearWipes();
  let turn = 0;
  for (const el of els.flatMap((x) => (x.matches(".course_cards, .acts") ? [...x.children] : [x]))) {
    const below = revealer && el.getBoundingClientRect().top > innerHeight;
    if (!below) { sweep(el, "down", { lift, duration: 680, easing: EASE_IO, delay: Math.min(turn++, 6) * 55, fill: "backwards" }); continue; }
    const hold = moves(el, [{ opacity: 0 }, { opacity: 0 }], { duration: 1, fill: "forwards" });
    if (!hold) continue;
    el.reveal = { play: () => { hold.cancel(); sweep(el, "down", { lift: lift + 6, duration: 760, easing: EASE_IO }); } };
    revealer.observe(el);
  }
}

// Navigating fades the new page in, its blocks one after another. Another tab of the same bar keeps the title and
// tabs still: the marker glides over and the content slides in from that tab's side. Data arriving in place of a
// 正在读取… placeholder fades in. Background repaints patch quietly.
let quiet = false;
// Other parts of the page turn it on around a setPage of their own.
const setQuiet = (on) => { quiet = on; };
function setPage(html) {
  const was = STILL.matches ? null : tabBar(), loading = Boolean(page.querySelector(".loading"));
  if (quiet) patch(page, html, !loading);
  else page.innerHTML = html;
  const now = was && tabBar(), sameBar = now && now.links === was.links;
  if (sameBar && now.index !== was.index) {
    const side = now.index > was.index ? 1 : -1;
    // The title above the tabs was drawn anew but is the same: its own entrance (corners locking on, digits rolling)
    // is already over as far as the reader is concerned.
    for (const el of [...page.children].slice(0, [...page.children].indexOf(now.bar))) el.getAnimations({ subtree: true }).forEach((a) => a.finish());
    const marker = now.bar.classList.contains("seg") ? "::before" : "::after";
    try {
      moves(now.on, [{ transform: `translateX(${was.rect.left - now.rect.left}px) scaleX(${was.rect.width / now.rect.width})` }, { transform: "none" }],
        { pseudoElement: marker, duration: 520, easing: EASE_IO });
    } catch { /* no pseudo-element animations: the marker just moves */ }
    clearWipes();
    pageBody(now).forEach((el, i) => sweep(el, side, { duration: 560, easing: EASE_IO, delay: Math.min(i, 4) * 40, fill: "backwards" }));
  } else if (!quiet) rise([...page.children]);
  else if (loading && !page.querySelector(".loading")) rise(pageBody(tabBar()), 10);
  if (!page.querySelector(".loading")) unboot();
  // Tab bars scroll sideways on narrow phones: keep the current tab in sight.
  const nav = page.querySelector(".tabs"), on = nav?.querySelector('[aria-selected="true"]');
  if (on && (on.offsetLeft < nav.scrollLeft || on.offsetLeft + on.offsetWidth > nav.scrollLeft + nav.clientWidth)) nav.scrollLeft = on.offsetLeft - 16;
}

const LABEL = { study: "自动学习", review: "每日复习", answer: "AI 答题", qa: "问答区答题", ask: "问答区提问" };
const TYPE_OF = Object.fromEntries(Object.entries(LABEL).map(([k, v]) => [v, k]));
const STATE_WORD = { done: "完成", partial: "部分完成", error: "失败", waiting: "等你操作", stopped: "已停止", running: "进行中", queued: "排队中", paused: "已暂停" };
const stateWord = (job) => job?.state === "waiting" && job?.replay_of ? "等待重新采集" : STATE_WORD[job?.state] || "";

export {
  EASE_IO, LABEL, STATE_WORD, STILL, TYPE_OF, applySpeed, demoSpeed, filled, moves, page, patch, rise, scanned,
  setPage, setQuiet, stateWord, unboot,
};
