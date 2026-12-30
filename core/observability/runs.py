# -*- coding: utf-8 -*-
"""What one task did, kept for the site's 时间线 and its「适配上报」.

While a job runs the server collects, besides its log lines (the trail, for AI repair), what a person can read:
how each learning unit ended, each paper's result, the course's discussions and evaluation, and its problems
(the story). A paper that went wrong keeps all its questions (captures), and a unit or course type the code
didn't know keeps its raw node, so a fix can be replayed (web/replay.py); everything else is checked again by
the next real run of the course (rerun), which the same story feeds."""
from __future__ import annotations

import json
from typing import Any, Optional

from core.observability.findings import FIXTURE_PARSERS, _cap_text, replay_options
from core.observability.redact import fixture

MAX_TRAIL = 400  # log lines kept per run: the first TRAIL_HEAD of them, then the latest ones
TRAIL_HEAD = 60
MAX_TRAIL_TEXT = 300
MAX_PAPERS = 5  # captured papers per run
MAX_PAPER_QUESTIONS = 300
MAX_PAPERS_CHARS = 1_500_000  # all captured questions of one run, as JSON
MAX_UNITS = 5000  # unit names remembered per run, to check report items against
MAX_STORY_PAPERS = 50
MAX_STORY_PROBLEMS = 30
# A unit, paper or course type the code didn't know, kept whole so the code running later can read it again:
# mooc.unit and zjy.unit (a MOOC / 职教云 node, by fileType), zhs.ai_unit (智慧课程 resource, by resourcesType pair), zhs.course
# (a course kind).
UNIT_PARSERS = ("mooc.unit", "zjy.unit", "zhs.ai_unit", "zhs.course", "cx.unit")
PAPER_DONE = ("submitted", "saved", "preview")
UNIT_RANK = {"failed": 3, "skipped": 2, "done": 1}  # one name on several units: the worst outcome stands


def trail_add(job: dict, entry: dict) -> None:
    """Keep the opening, per-paper evidence from the middle, and at least the latest TRAIL_HEAD lines."""
    trail = job.setdefault("trail", [])
    trail.append(entry)
    if len(trail) > MAX_TRAIL:
        discard = TRAIL_HEAD
        end = MAX_TRAIL - TRAIL_HEAD
        while discard < end and (trail[discard].get("paper_diagnostic") or trail[discard].get("level") in ("warn", "error")):
            discard += 1
        if discard == end:
            # With no ordinary progress lines left, protect receipts ahead of repeated warnings.
            discard = next((i for i in range(TRAIL_HEAD, end) if not trail[i].get("paper_diagnostic")), TRAIL_HEAD)
        del trail[discard]
        job["trail_cut"] = int(job.get("trail_cut") or 0) + 1


def unit_add(job: dict, name: Any, status: Any) -> None:
    """How one learning unit ended (done / skipped / failed), counted and remembered by name."""
    if status not in UNIT_RANK:
        return
    counts = job.setdefault("unit_counts", {"done": 0, "skipped": 0, "failed": 0})
    counts[status] += 1
    states = job.setdefault("unit_states", {})
    name = str(name or "")[:120]
    if name in states:
        if UNIT_RANK[status] > UNIT_RANK[states[name]]:
            states[name] = status
    elif len(states) < MAX_UNITS:
        states[name] = status


def _number(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def normalize_trail(raw: Any) -> list:
    trail = []
    for entry in (raw if isinstance(raw, list) else ())[:MAX_TRAIL]:
        if not isinstance(entry, dict):
            continue
        text = _cap_text(entry.get("text"), MAX_TRAIL_TEXT)
        if text:
            trail.append({"t": _number(entry.get("t")), "level": entry.get("level") if entry.get("level") in ("error", "warn") else "",
                          "text": text})
            if entry.get("paper_diagnostic") == "submission":
                trail[-1]["paper_diagnostic"] = "submission"
    return trail


def normalize_paper(raw: Any) -> Optional[dict]:
    """{"name", "kind", "status", "parser"[, "allow_images"][, "failed_then"], "questions"}: each question
    redacted by fixture(), in paper order; one too big to keep stays as None so the numbers match the paper."""
    if not isinstance(raw, dict) or raw.get("parser") not in FIXTURE_PARSERS or not isinstance(raw.get("questions"), list):
        return None
    questions = [fixture(q, require_complete=True) if isinstance(q, dict) else None for q in raw["questions"][:MAX_PAPER_QUESTIONS]]
    questions = [q if isinstance(q, dict) and q else None for q in questions]
    if not any(questions):
        return None
    paper = {"name": _cap_text(raw.get("name"), 120) or "试卷", "kind": _cap_text(raw.get("kind"), 40),
             "status": _cap_text(raw.get("status"), 24), "parser": raw["parser"], "questions": questions}
    paper.update(replay_options(raw))
    failed_then = raw.get("failed_then")
    if isinstance(failed_then, int) and not isinstance(failed_then, bool) and failed_then >= 0:
        paper["failed_then"] = failed_then  # questions the run's own code couldn't read (set when filed)
    return paper


def normalize_papers(raw: Any) -> list:
    """At most MAX_PAPERS papers and MAX_PAPERS_CHARS of questions; a paper that doesn't fit is left out whole."""
    papers, used = [], 0
    for item in raw if isinstance(raw, list) else ():
        paper = normalize_paper(item)
        if paper is None:
            continue
        size = len(json.dumps(paper["questions"], ensure_ascii=False, separators=(",", ":"), default=str))
        if len(papers) >= MAX_PAPERS or used + size > MAX_PAPERS_CHARS:
            continue
        used += size
        papers.append(paper)
    return papers


def normalize_unit_capture(raw: Any) -> Optional[dict]:
    """{"parser", "data"}: a unit, resource or course the code didn't know, redacted like a question."""
    if not isinstance(raw, dict) or raw.get("parser") not in UNIT_PARSERS or not isinstance(raw.get("data"), dict):
        return None
    data = fixture(raw["data"])
    return {"parser": raw["parser"], "data": data} if isinstance(data, dict) and data else None


def build_story(job: dict) -> dict:
    """What the run did, in words a person reads: unit outcomes, papers, the course's activities, problems."""
    story: dict = {}
    counts = job.get("unit_counts")
    if isinstance(counts, dict) and any(_count(counts.get(k)) for k in UNIT_RANK):
        story["units"] = {key: _count(counts.get(key)) for key in ("done", "skipped", "failed")}
    overall = (job.get("progress") or {}).get("overall") or {}
    results = overall.get("results") if isinstance(overall, dict) else None
    if isinstance(results, list) and results:
        story["papers"] = [{"name": _cap_text(r.get("name"), 120) or "试卷", "status": str(r.get("status") or "")[:24]}
                           for r in results[:MAX_STORY_PAPERS] if isinstance(r, dict)]
    activities = [{"name": _cap_text(a.get("name"), 40), "status": str(a.get("status") or "")[:24],
                   "done": _count(a.get("done")), "failed": _count(a.get("failed")), "skipped": _count(a.get("skipped"))}
                  for a in (job.get("activities") or ())[:10] if isinstance(a, dict) and a.get("name")]
    if activities:
        story["activities"] = activities
    problems = [{"label": _cap_text(f.get("label"), 40), "name": _cap_text(f.get("name"), 120),
                 "detail": _cap_text(f.get("detail"), 160), "bucket": str(f.get("bucket") or "")[:16]}
                for f in (job.get("findings") or ())[:MAX_STORY_PROBLEMS] if isinstance(f, dict)]
    if problems:
        story["problems"] = problems
    return story


def build_run(job: Any) -> Optional[dict]:
    """The redacted record of one finished run: its job, story, the facts a later check needs (touched), and,
    for the report it may feed, its trail and the papers that went wrong. None when the job is unusable."""
    try:
        if not isinstance(job, dict):
            return None
        overall = (job.get("progress") or {}).get("overall") or {}
        papers = {}
        for result in (overall.get("results") or ()) if isinstance(overall, dict) else ():
            if isinstance(result, dict) and result.get("name"):
                papers[str(result["name"])[:120]] = str(result.get("status") or "")[:24]
        activities = {}
        for act in job.get("activities") or ():
            if isinstance(act, dict) and act.get("key"):
                activities[str(act["key"])[:24]] = str(act.get("status") or "")[:24]
        return {
            "job_id": str(job.get("id") or "")[:32],
            "job_kind": str(job.get("kind") or "")[:32],
            "job_title": _cap_text(job.get("title") or job.get("kind") or "任务", 40),
            "platform": str(job.get("platform") or "")[:32],
            "course_id": str(job.get("course") or "")[:128],
            "course_name": _cap_text(job.get("course_name") or "未知课程", 120),
            "state": str(job.get("state") or "")[:24],
            "summary": _cap_text(job.get("summary"), 180),
            "started": _number(job.get("started")),
            "ended": _number(job.get("ended")),
            "story": build_story(job),
            "touched": {"units": dict(job.get("unit_states") or {}), "papers": papers, "activities": activities},
            "trail": normalize_trail(job.get("trail")),
            "cut": max(0, int(job.get("trail_cut") or 0)),
            "cut_at": TRAIL_HEAD,
            "papers": normalize_papers(job.get("captures")),
        }
    except Exception:
        return None


# What one run did to a report item, judged from its touched facts (see rerun_check).
_UNIT_CODES = ("skipped_unit", "unknown_type", "unverified_unit", "resource_error")
_PAPER_CODES = ("paper_error", "paper_skipped", "paper_unknown")


def rerun_check(item: dict, run: dict) -> Optional[bool]:
    """Whether a later real run got past one report item: True passed, False not, None it didn't reach it.
    (A run that hit the item again is told apart by the caller, from the run's own findings.)"""
    touched = run.get("touched") or {}
    code, name = item.get("code"), str(item.get("name") or "")[:120]
    if code == "paper_grade":
        # A later preview or unrelated successful run cannot verify a corrected grade.
        return None
    if code in _UNIT_CODES:
        state = (touched.get("units") or {}).get(name)
        return None if state is None else state == "done"
    if code in _PAPER_CODES:
        state = (touched.get("papers") or {}).get(name)
        return None if state is None else state in PAPER_DONE
    if code == "activity_error":
        acts = touched.get("activities") or {}
        state = acts.get("evaluation" if item.get("kind") == "evaluation" else "discussion")
        return None if state is None else state in ("ok", "submitted", "evaluated")
    # Course-wide problems (job_error, empty_units, unsupported_course, …): a whole run that ended well.
    if run.get("state") == "done":
        return True
    return False if run.get("state") == "error" else None
