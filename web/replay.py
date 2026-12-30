"""Feed captured platform data back to the code that read it on the platform.

A「适配上报」keeps the questions of a paper that went wrong, and the raw node of a unit or course type the
code didn't know (core/observability/runs.py); replaying them with the code that runs now tells whether a fix
reads them. tests/test_adaptation_fixtures.py replays the saved question fixtures the same way."""

from core.observability.findings import replay_options, truncated_options

MAX_FAILED = 50


def _capture_gap(parser, question):
    """Data the parser needs but the archived question cannot supply."""
    if not isinstance(question, dict) or not question:
        return "题目未保留，需重新采集"
    if parser == "mooc" and truncated_options(question):
        return "旧样本选项已截断，需重新采集"
    if parser == "cx.work":
        from cx.questions import FONT_ERROR
        if question.get("error") == FONT_ERROR:
            font = question.get("cxFont")
            if not isinstance(font, dict) or not font.get("glyphs"):
                return "样本缺少字形，需重新采集"
            return "字体识别失败，需重新读取原题页"
    return ""


def paper_gap(paper):
    """A single missing question prevents a simulated hand-in of this paper."""
    for no, question in enumerate(paper.get("questions") or (), 1):
        reason = _capture_gap(paper.get("parser"), question)
        if reason:
            return "第 %d 题：%s" % (no, reason)
    return ""


def replay(fx):
    """Feed one fixture ({"parser", "question"[, "allow_images"]}) to the parser it names; returns what it
    prepared, raises what it raised."""
    from mooc.parallel import prepared_items
    from zhs.answer import prepare, prepare_shared_items

    parser, question = fx["parser"], fx["question"]
    if parser == "zhs.shared":
        return [prepared for _, prepared in prepare_shared_items(question)]
    if parser == "zhs.exam":
        return [prepare(question, fx.get("allow_images", False))]
    if parser == "cx.work":
        # The real answering path (AnswerRunner) reads runner_questions and then mooc's parser:
        # prepare only the way answering does, with its validation.
        from cx.questions import prepare_question as validate_question, runner_questions
        from mooc.parallel import prepared_items
        validate_question(question)  # keep Chaoxing's own validation/error messages before the shared runner
        items = prepared_items(runner_questions([question]))
        errors = [error for _, _, error in items if error is not None]
        if errors:
            raise errors[0]
        return [prepared for _, prepared, _ in items]
    if parser == "mooc":
        items = prepared_items([question], site=fx.get("site") or "mooc")
        errors = [error for _, _, error in items if error is not None]
        if errors:
            raise errors[0]
        return [prepared for _, prepared, _ in items]
    raise ValueError("unknown parser %r" % (parser,))


def replay_paper(paper):
    """{"total", "ok", "failed": [{"no", "error"}]} for every question of one captured paper, numbered as on
    the paper. A question that was too big to keep counts as failed, so "all ok" means every one was read."""
    total, ok, missing, failed = 0, 0, 0, []
    for no, question in enumerate(paper.get("questions") or (), 1):
        total += 1
        error = _capture_gap(paper.get("parser"), question)
        if error:
            missing += 1
        else:
            try:
                prepared = replay({"parser": paper.get("parser"), "question": question, **replay_options(paper)})
                if not prepared or not all(prepared):
                    raise ValueError("没有解析出题目")
                ok += 1
                continue
            except Exception as exc:  # whatever the parser raises is the answer
                error = " ".join((str(exc) or type(exc).__name__).split())[:160]
        if len(failed) < MAX_FAILED:
            failed.append({"no": no, "error": error})
    return {"total": total, "ok": ok, "failed": failed, "missing": missing}


def replay_unit(capture):
    """Whether the code running now handles one captured unit / course type: (ok, what it makes of it)."""
    parser, data = capture.get("parser"), capture.get("data") or {}
    if parser == "mooc.unit":
        from mooc.rules import compute_study_total, resolve_mooc_rule

        rule = resolve_mooc_rule(data.get("fileType", "未知类型"))
        if not rule.known or rule.action == "unsupported":
            return False, rule.label or "还不支持这种资源"
        if rule.action == "study":
            from web.sandbox import no_download

            if compute_study_total(rule, data, mp3_duration=no_download) is None:
                return False, "未能确认音视频时长"
        return True, rule.label
    if parser == "zjy.unit":
        from core.util import parse_duration
        from zjy.rules import file_total, resolve_zjy_rule

        rule = resolve_zjy_rule(data.get("fileType"), data.get("fileUrl"))
        if rule.known and rule.strategy in ("seconds", "pages"):
            try:
                file_total(rule, data.get("fileUrl"), lambda _url: {}, parse_duration)
            except RuntimeError as error:
                return False, str(error)
        return rule.known, rule.label
    if parser == "zhs.ai_unit":
        from zhs.rules import resolve_zhs_ai_rule

        rule = resolve_zhs_ai_rule(data.get("detail") or {}, data.get("item") or {})
        if not rule.known or rule.action == "unsupported":
            return False, rule.label or "还不支持这种资源"
        return True, rule.label
    if parser == "zhs.course":
        from zhs.rules import resolve_zhs_course_rule

        rule = resolve_zhs_course_rule(data.get("kind"))
        return (False, "还不支持这种课程") if rule is None else (True, rule.label)
    if parser == "cx.unit":
        from cx.rules import card_kind, card_state
        if (data or {}).get("type") == "workid":
            # Chapter quizzes belong to the answering task, not study progress.
            return True, "章节测验（由答题处理）"
        state = card_state(data if isinstance(data, dict) else {})
        if state == "excluded":
            return True, "不是任务点"
        if state == "unknown":
            return False, "还不支持这种任务点"
        if state == "skipped":
            return False, ("讨论任务点要自己去回帖" if card_kind(data) == "discussion"
                           else "这类任务点暂不支持自动完成")
        return True, str(data.get("type") or "任务点")
    raise ValueError("unknown parser %r" % (parser,))


def replay_item(item, *, papers=(), units=None):
    """What the code running now makes of one report item that it once couldn't read: True reads it now,
    False still not, None the item isn't that kind of problem (the next real run checks it instead).

    papers: the report's replayed papers (latest capture of each); a paper item is judged by its whole paper
    when the run that captured it couldn't read part of it. units: {(code, kind): capture} from all the
    report's items, so every unit of one kind is judged by the node kept for that kind."""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    if item.get("code") in ("paper_error", "paper_skipped", "paper_unknown"):
        if evidence.get("stage") != "parse_question" and not evidence.get("fixture"):
            return None
        if item.get("reason_key") == "font_decrypt_failed" or item.get("detail") == "字体加密，暂无法读题":
            # A report keeps the question, not the page's font: only the course's next real run can tell.
            return None
        paper = next((p for p in papers if p.get("name") == item.get("name") and p.get("failed_then")), None)
        if paper is not None:
            if paper.get("missing") and paper["ok"] + paper["missing"] == paper["total"]:
                return None  # Only a new capture can verify these questions.
            return paper["ok"] == paper["total"]
        if evidence.get("fixture"):
            if evidence.get("fixture_note"):
                return None
            try:
                for sample in [evidence["fixture"], *(evidence.get("related_fixtures") or {}).values()]:
                    if _capture_gap(sample.get("parser"), sample.get("question")):
                        return None
                    prepared = replay(sample)
                    if not prepared or not all(prepared):
                        return False
                return True
            except Exception:
                return False
        return None
    capture = evidence.get("unit") or (units or {}).get((item.get("code"), item.get("kind")))
    if not isinstance(capture, dict):
        return None
    if capture.get("parser") == "cx.unit" and item.get("code") == "unverified_unit":
        # The card itself was readable; the platform never confirmed the write. Only a real rerun tells.
        return None
    try:
        return replay_unit(capture)[0]
    except Exception:
        return False
