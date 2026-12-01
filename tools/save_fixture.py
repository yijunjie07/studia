"""Save the replayable questions of a「适配上报」diagnostic as test fixtures.

    pbpaste | python -m tools.save_fixture            # every 完整题目结构 block in a copied diagnostic
    python -m tools.save_fixture diag.md --keep-text  # keep the real question text (the repo is public)

Each block becomes tests/fixtures/adaptation/<parser>--<type>-<hash>.json. Unless --keep-text, the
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

DIRECTORY = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "adaptation"
_TEXT_KEYS = frozenset({"name", "content", "title", "stem", "text", "analysis", "answer", "description", "desc",
                        "hint", "tip", "explain", "explanation", "option", "optioncontent", "question", "material"})
_KEEP = re.compile(r"(<[^>]*>|&#?\w+;|\s+)")
_HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WORD = re.compile(r"[A-Za-z]{2,}")


def replay(fx):
    """Feed a fixture to the parser it names; returns what it prepared, raises what it raised."""
    from ai.concurrency import prepared_items
    from zhs.answer import prepare, prepare_shared_items

    parser, question = fx["parser"], fx["question"]
    if parser == "zhs.shared":
        return [prepared for _, prepared in prepare_shared_items(question)]
    if parser == "zhs.exam":
        return [prepare(question, fx.get("allow_images", False))]
    if parser == "mooc":
        items = prepared_items([question])
        errors = [error for _, _, error in items if error is not None]
        if errors:
            raise errors[0]
        return [prepared for _, prepared, _ in items]
    raise ValueError("unknown parser %r" % (parser,))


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
    """The fixtures in a copied diagnostic (each 完整题目结构 block), or a bare fixture JSON."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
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
    question = fx["question"]
    kind = question.get("questionType") if "questionType" in question else question.get("typeId")
    if isinstance(kind, dict):
        kind = kind.get("id")
    digest = hashlib.sha1(json.dumps(question, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:6]
    return "%s--qtype%s-%s.json" % (fx["parser"], re.sub(r"\W", "", str(kind)) or "x", digest)


def save(fx, directory=DIRECTORY, keep_text=False):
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
        print("没有找到「完整题目结构」：请用后台的「复制诊断」或「复制测试数据」")
        return 1
    for fx in fixtures:
        path, clean = save(fx, args.dir, args.keep_text)
        try:
            replay(clean)
            verdict = "已能解析"
        except Exception as exc:
            verdict = "解析失败（待适配）：%s" % exc
        print("%s · %s" % (path, verdict))
    return 0


if __name__ == "__main__":
    sys.exit(main())
