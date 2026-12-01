"""Download a platform's web front end and search it: how its own pages read questions and save answers.

    python -m tools.platform_frontend                                  # fetch the 智慧树 exam pages (cached)
    python -m tools.platform_frontend --grep saveStudentAnswer --grep "questionType.id==9"
    python -m tools.platform_frontend --refresh                        # fetch again, list what changed
    python -m tools.platform_frontend --url https://example.com/app.html --grep ...

A「适配上报」diagnostic shows what a new question looks like; the platform's page shows what answer it
expects back. Files are cached in ~/.cache/studia/frontend/<site>/ (no login needed: these are public).
"""
import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

SITES = {"zhs-exam": "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html"}
CACHE = Path.home() / ".cache" / "studia" / "frontend"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
_SCRIPT_SRC = re.compile(r"""<script\b[^>]*?\bsrc=(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", re.I)
# webpack's lazy chunk map: "static/js/" + e + "." + {0:"5d32cb…",1:"184ad3…"}[e] + ".js"
_CHUNK_MAP = re.compile(r'"([^"]*)"\s*\+\s*\w+\s*\+\s*"([^"]*)"\s*\+\s*\{((?:\s*\d+\s*:\s*"[0-9a-f]+"\s*,?)+)\}'
                        r'\[\w+\]\s*\+\s*"([^"]*)"')
_CHUNK_ENTRY = re.compile(r'(\d+)\s*:\s*"([0-9a-f]+)"')
_PUBLIC_PATH = re.compile(r'\.p\s*=\s*"([^"]*)"')


def script_urls(html, base):
    """The page's own scripts (same host as the page); CDN libraries are left out."""
    host = urlparse(base).netloc
    urls = []
    for match in _SCRIPT_SRC.finditer(html):
        url = urljoin(base, next(group for group in match.groups() if group))
        if urlparse(url).netloc == host and url not in urls:
            urls.append(url)
    return urls


def chunk_urls(js, page):
    """Lazy chunks a webpack runtime would load. Its public path (n.p) is relative to the page, not the script."""
    public = _PUBLIC_PATH.search(js)
    root = urljoin(page, public.group(1) if public else "./")
    urls = []
    for prefix, sep, table, suffix in _CHUNK_MAP.findall(js):
        for chunk, digest in _CHUNK_ENTRY.findall(table):
            url = urljoin(root, "%s%s%s%s%s" % (prefix, chunk, sep, digest, suffix))
            if url not in urls:
                urls.append(url)
    return urls


def _name(url):
    return Path(urlparse(url).path).name or "index.html"


def _digest(name):
    """The content hash in a webpack file name (vendor.cbe65e56219f0508479c.js -> cbe65e56219f0508479c)."""
    found = re.findall(r"[0-9a-f]{8,}", name)
    return max(found, key=len) if found else None


def fetch_site(entry, directory, *, get=None):
    """Fetch the page, its scripts and their lazy chunks into directory; returns (index, changes)."""
    if get is None:
        import requests
        get = lambda url: requests.get(url, headers=HEADERS, timeout=30)  # noqa: E731
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    old = _load_index(directory)
    files, failed = {}, []

    def keep(url, name=None):
        try:
            response = get(url)
            response.raise_for_status()
        except Exception as exc:
            if name:  # the page itself
                raise
            failed.append("%s（%s）" % (_name(url), getattr(getattr(exc, "response", None), "status_code", None)
                                         or type(exc).__name__))
            return ""
        body = response.content
        name = name or _name(url)
        (directory / name).write_bytes(body)
        files[name] = {"url": url, "sha256": hashlib.sha256(body).hexdigest()}
        return body.decode("utf-8", "replace")

    html = keep(entry, "index.html")
    pending = script_urls(html, entry)
    # Entry chunks the page loads by name (vendor.<hash>.js) are not also served as <id>.<hash>.js.
    loaded = {_digest(_name(url)) for url in pending} - {None}
    seen = set()
    while pending and len(seen) < 300:
        url = pending.pop(0)
        if url in seen:
            continue
        seen.add(url)
        pending.extend(u for u in chunk_urls(keep(url), entry) if u not in seen and _digest(_name(u)) not in loaded)
    index = {"entry": entry, "fetched": time.time(), "files": files, "failed": failed}
    (directory / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    changes = _changes(old.get("files") or {}, files) if old else None
    return index, changes


def _load_index(directory):
    try:
        return json.loads((Path(directory) / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _changes(before, after):
    return {"added": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after)),
            "changed": sorted(n for n in set(before) & set(after) if before[n]["sha256"] != after[n]["sha256"])}


def grep(directory, pattern, *, context=160, limit=20):
    """(file, offset, snippet) for each match of a regex across the cached files, snippet on one line."""
    regex = re.compile(pattern)
    hits = []
    for path in sorted(Path(directory).iterdir()):
        if path.name == "index.json" or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in regex.finditer(text):
            start, end = max(0, match.start() - context), min(len(text), match.end() + context)
            snippet = text[start:match.start()] + "«" + match.group(0) + "»" + text[match.end():end]
            hits.append((path.name, match.start(), " ".join(snippet.split())))
            if len(hits) >= limit:
                return hits
    return hits


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("site", nargs="?", default="zhs-exam", choices=sorted(SITES))
    parser.add_argument("--url", help="any other page instead of a known site")
    parser.add_argument("--refresh", action="store_true", help="fetch again even when cached")
    parser.add_argument("--grep", action="append", default=[], help="regex to search for (repeatable)")
    parser.add_argument("--context", type=int, default=160)
    parser.add_argument("--max", type=int, default=20)
    args = parser.parse_args(argv)
    entry = args.url or SITES[args.site]
    directory = CACHE / (re.sub(r"[^\w.-]", "_", urlparse(entry).netloc + urlparse(entry).path) if args.url else args.site)
    if args.refresh or not (directory / "index.json").exists():
        index, changes = fetch_site(entry, directory)
        print("已下载 %d 个文件到 %s" % (len(index["files"]), directory))
        if index["failed"]:
            print("没下载到（多半是平台其他页面的入口，可忽略）：%s" % "、".join(index["failed"]))
        if changes is not None:
            if any(changes.values()):
                for label, key in (("新增", "added"), ("删除", "removed"), ("内容变化", "changed")):
                    if changes[key]:
                        print("%s：%s" % (label, "、".join(changes[key])))
            else:
                print("和上次相比没有变化")
    else:
        index = _load_index(directory)
        print("使用缓存（%s 下载，%d 个文件）：%s；加 --refresh 重新下载" % (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(index.get("fetched", 0))), len(index.get("files", {})), directory))
    for pattern in args.grep:
        hits = grep(directory, pattern, context=args.context, limit=args.max)
        print("\n== %s：%d 处%s" % (pattern, len(hits), "（只列前 %d 处）" % args.max if len(hits) >= args.max else ""))
        for name, offset, snippet in hits:
            print("%s@%d  %s" % (name, offset, snippet))
    return 0


if __name__ == "__main__":
    sys.exit(main())
