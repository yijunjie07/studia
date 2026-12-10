"""Save the replayable questions of a「适配上报」diagnostic as test fixtures.

    pbpaste | python -m tools.save_fixture            # every 完整题目结构 block in a copied diagnostic
    python -m tools.save_fixture 题目.json             # the whole papers of a report (后台「下载题目」)
    python -m tools.save_fixture diag.md --keep-text  # keep the real question text (the repo is public)

Each block becomes tests/fixtures/adaptation/<parser>--<type>-<hash>.json, each downloaded paper one
<parser>--paper<count>-<hash>.json holding all its questions. Unless --keep-text, the
question's words become placeholders (字 / xxx) while HTML, blanks, punctuation, digits, IDs and type
names stay, which is all a parser looks at. The file is then replayed, saying whether the parser
already handles it; tests/test_adaptation_fixtures.py replays every file on each test run.
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from core.observability.findings import FIXTURE_HEADING, normalize_fixture
from web.replay import replay, replay_paper

DIRECTORY = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "adaptation"
_TEXT_KEYS = frozenset({"name", "content", "title", "stem", "text", "analysis", "answer", "description", "desc",
                        "hint", "tip", "explain", "explanation", "option", "optioncontent", "question", "material"})
_KEEP = re.compile(r"(<[^>]*>|&#?\w+;|\s+)")
_HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WORD = re.compile(r"[A-Za-z]{2,}")


def _neutral_text(text):
    stripped = text.strip()
    if stripped[:1] in ("[", "{"):
        try:
            return json.dumps(neutralize(json.loads(stripped)), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            pass
    parts = _KEEP.split(text)
    return "".join(part if i % 2 else _HAN.sub("字", _WORD.sub(lambda m: "x" * len(m.group()), part))
                   for i, part in enumerate(parts))


def neutralize(value, key="", in_type=False):
    """Placeholder words in question text; structure, markup, IDs and type names untouched."""
    if isinstance(value, dict):
        return {k: neutralize(v, k, in_type or "type" in str(k).lower()) for k, v in value.items()}
    if isinstance(value, list):
        return [neutralize(v, key, in_type) for v in value]
    if isinstance(value, str) and not in_type and (str(key).lower() in _TEXT_KEYS or value.strip()[:1] in ("[", "{")):
        return _neutral_text(value)
    return value


def extract(text):
    """The fixtures in a copied diagnostic (each 完整题目结构 block), a bare fixture JSON, or the papers of a
    downloaded「题目」file (each {"parser", "questions"})."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("papers"), list):
            return [{key: paper[key] for key in ("parser", "questions", "allow_images") if key in paper}
                    for paper in data["papers"] if isinstance(paper, dict)]
        if isinstance(data, dict) and "parser" in data:
            return [data]
    found, lines = [], text.splitlines()
    for i, line in enumerate(lines):
        if FIXTURE_HEADING.split("（")[0] not in line:
            continue
        body = []
        for follow in lines[i + 1:]:
            mark = follow.strip()
            if mark.startswith("```") and body:
                break
            if not mark.startswith("```"):
                body.append(mark)
        try:
            found.append(json.loads("".join(body)))
        except ValueError:
            continue
    return found


def file_name(fx):
    if "questions" in fx:
        digest = hashlib.sha1(json.dumps(fx["questions"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:6]
        return "%s--paper%d-%s.json" % (fx["parser"], len(fx["questions"]), digest)
    question = fx["question"]
    kind = question.get("questionType") if "questionType" in question else question.get("typeId")
    if isinstance(kind, dict):
        kind = kind.get("id")
    digest = hashlib.sha1(json.dumps(question, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:6]
    return "%s--qtype%s-%s.json" % (fx["parser"], re.sub(r"\W", "", str(kind)) or "x", digest)


def clean_paper(fx, keep_text=False):
    """A whole paper as one fixture: {"parser", "questions"[, "allow_images"]}, each question redacted (and
    neutralized unless keep_text); questions that weren't kept (too big) are left out."""
    questions = []
    for question in fx.get("questions") or ():
        one = normalize_fixture({"parser": fx.get("parser"), "question": question})
        if one is None:
            continue
        if not keep_text:
            one = normalize_fixture(dict(one, question=neutralize(one["question"])))
        questions.append(one["question"])
    if not questions:
        raise ValueError("这份试卷没有可回放的题目")
    clean = {"parser": fx["parser"], "questions": questions}
    if fx["parser"] == "zhs.exam" and fx.get("allow_images") is True:
        clean["allow_images"] = True
    return clean


def save(fx, directory=DIRECTORY, keep_text=False):
    if "questions" in fx:
        clean = clean_paper(fx, keep_text)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / file_name(clean)
        path.write_text(json.dumps(clean, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path, clean
    clean = normalize_fixture(fx)
    if clean is None:
        raise ValueError("不是可回放的题目结构（需要 parser 和 question）")
    if not keep_text:
        clean = normalize_fixture(dict(clean, question=neutralize(clean["question"])))
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / file_name(clean)
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path, clean


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", nargs="?", default="-", help="copied diagnostic or fixture JSON; - for stdin")
    parser.add_argument("--keep-text", action="store_true", help="keep the real question text")
    parser.add_argument("--dir", default=str(DIRECTORY))
    args = parser.parse_args(argv)
    text = sys.stdin.read() if args.source == "-" else Path(args.source).read_text(encoding="utf-8")
    fixtures = extract(text)
    if not fixtures:
        print("没有找到「完整题目结构」：请用后台的「复制诊断」「复制测试数据」或「下载题目」")
        return 1
    for fx in fixtures:
        try:
            path, clean = save(fx, args.dir, args.keep_text)
        except ValueError as exc:
            print("跳过：%s" % exc)
            continue
        if "questions" in clean:
            result = replay_paper(clean)
            verdict = ("%d 题全部能解析" % result["total"] if result["ok"] == result["total"] else
                       "%d/%d 题能解析（待适配）：%s" % (result["ok"], result["total"], "；".join(
                           "第 %d 题 %s" % (row["no"], row["error"]) for row in result["failed"][:5])))
        else:
            try:
                replay(clean)
                verdict = "已能解析"
            except Exception as exc:
                verdict = "解析失败（待适配）：%s" % exc
        print("%s · %s" % (path, verdict))
    return 0


if __name__ == "__main__":
    sys.exit(main())
