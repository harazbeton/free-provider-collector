#!/usr/bin/env python3
"""Free-provider collector, MVP v1.

Four parts only, per the 2026-12-21 spec: sources.yaml (human-edited),
this collector, state.jsonl (machine-written history), and a diff report.
No agent, no database, no scoring. Standard library only, so it runs the
same on a small PC and on a GitHub Actions runner.

A source is not a provider and not an offer. This program only watches
sources and reports relevant changes; Provider/Offer extraction is a
later phase and is deliberately not faked here.
"""

from __future__ import annotations

import argparse
import difflib
import gzip
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

KEYWORDS = [
    "free", "credit", "trial", "limit", "quota", "pricing", "rate limit",
    "رایگان", "اعتبار", "سهمیه", "محدودیت",
    "免费", "额度", "限额", "试用",
]
KEYWORD_RE = re.compile("|".join(re.escape(k) for k in KEYWORDS), re.IGNORECASE)
EVERY_DAYS = {"1d": 1, "3d": 3, "7d": 7, "30d": 30}
SOURCE_TYPES = {"page", "api", "dataset", "github"}
MAX_BODY = 8 * 1024 * 1024
MIN_TEXT = 100  # chars; below this a page is JS-empty, an error, not "unchanged"
USER_AGENT = "free-provider-collector/0.1 (personal source watcher)"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------- sources.yaml
def _scalar(raw: str):
    raw = raw.strip()
    if raw in ("null", "~", ""):
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def parse_sources(text: str) -> list[dict]:
    """Parse the flat list-of-mappings subset of YAML that sources.yaml uses.

    Keeping the parser tiny is what lets the collector stay dependency-free;
    sources.yaml must therefore stay flat (no nested maps or lists).
    """
    sources: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("- "):
            current = {}
            sources.append(current)
            line = "  " + line[2:]
        if current is None:
            raise ValueError(f"sources.yaml: content before first item: {line!r}")
        key, sep, value = line.strip().partition(":")
        if not sep:
            raise ValueError(f"sources.yaml: bad line: {line!r}")
        current[key.strip()] = _scalar(value)
    ids = [s.get("id") for s in sources]
    if len(ids) != len(set(ids)):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        raise ValueError(f"sources.yaml: duplicate ids: {dupes}")
    for s in sources:
        if not s.get("id") or not s.get("url"):
            raise ValueError(f"sources.yaml: source missing id/url: {s!r}")
        source_type = s.get("type")
        if source_type not in SOURCE_TYPES:
            raise ValueError(
                f"sources.yaml: source {s['id']!r} has unsupported type {source_type!r}; "
                f"expected one of {sorted(SOURCE_TYPES)}")
        every = s.get("every") or "1d"
        if every not in EVERY_DAYS:
            raise ValueError(
                f"sources.yaml: source {s['id']!r} has invalid every {every!r}; "
                f"expected one of {sorted(EVERY_DAYS)}")
        parsed_url = urllib.parse.urlparse(str(s["url"]))
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise ValueError(
                f"sources.yaml: source {s['id']!r} URL must be an absolute http(s) URL")
    return sources


# ---------------------------------------------------------------- text extraction
class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer",
            "form", "button", "select", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.links: list[str] = []
        self._skip_depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
        if not self._skip_depth and tag == "tr" and self._row is None:
            self._row = []
        elif not self._skip_depth and tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            value = " ".join(self._cell).strip()
            if value:
                self._row.append(value)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._cell is not None:
                value = " ".join(self._cell).strip()
                if value:
                    self._row.append(value)
                self._cell = None
            if self._row:
                self.chunks.append(" | ".join(self._row))
            self._row = None
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth or not data.strip():
            return
        value = data.strip()
        if self._cell is not None:
            self._cell.append(value)
        elif self._row is None:
            self.chunks.append(value)


def _clean_lines(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) < 2 or re.fullmatch(r"[\d\s.,:%/+-]+", line):
            continue
        if out and out[-1] == line:
            continue
        out.append(line)
    return out


VOLATILE_KEYS = {"params", "processingTimeMS", "serverTimeMS", "exhaustive",
                 "queryID", "nbHits", "nbPages", "page", "hitsPerPage",
                 # probe/registry bookkeeping: changes every run even when
                 # nothing about the offer changed (observed 2026-12-22)
                 "generated_at", "checked_at", "last_verified", "latency_ms"}


def _is_volatile(key: str) -> bool:
    # quota *remaining/reset* counters move on every probe; the limit
    # itself (x-ratelimit-limit-*) is offer data and stays.
    return key in VOLATILE_KEYS or "remaining" in key or "reset" in key


def _strip_volatile(data):
    """Drop bookkeeping fields; they change every call and would
    otherwise look like a relevant change (HN Algolia, probe registries)."""
    if isinstance(data, dict):
        return {k: _strip_volatile(v) for k, v in data.items()
                if not _is_volatile(k)}
    if isinstance(data, list):
        return [_strip_volatile(v) for v in data]
    return data


# Discovery searches return whole objects; keeping every field made one
# day's GitHub-search diff 1,024 "relevant" lines of *_url boilerplate
# (2026-12-22). Keep only the fields a human triages by.
_GITHUB_REPO_FIELDS = ("full_name", "html_url", "description", "language",
                       "stargazers_count", "forks_count", "topics",
                       "created_at", "pushed_at", "archived")
_HN_HIT_FIELDS = ("objectID", "title", "url", "author", "points",
                  "num_comments", "created_at")


def _prune_search(data, url: str):
    host = urllib.parse.urlparse(url).netloc
    if host == "api.github.com" and isinstance(data, dict) \
            and isinstance(data.get("items"), list):
        return {"total_count": data.get("total_count"),
                "items": [{k: item.get(k) for k in _GITHUB_REPO_FIELDS}
                          for item in data["items"] if isinstance(item, dict)]}
    if host.endswith("algolia.com") and isinstance(data, dict) \
            and isinstance(data.get("hits"), list):
        return {"hits": [{k: hit.get(k) for k in _HN_HIT_FIELDS}
                         for hit in data["hits"] if isinstance(hit, dict)]}
    return data


def extract(body: bytes, content_type: str, url: str) -> tuple[str, list[str]]:
    """Return (main text, outbound links). JSON is canonicalised, HTML stripped."""
    text = body.decode("utf-8", errors="replace")
    looks_json = "json" in content_type or urllib.parse.urlparse(url).path.endswith(".json")
    if looks_json:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            lines = json.dumps(_strip_volatile(_prune_search(data, url)),
                               ensure_ascii=False,
                               sort_keys=True, indent=1).splitlines()
            return "\n".join(_clean_lines(lines)), []
    if "<html" in text[:2000].lower() or "html" in content_type:
        parser = _TextExtractor()
        parser.feed(text)
        links = [urllib.parse.urljoin(url, href) for href in parser.links]
        return "\n".join(_clean_lines(parser.chunks)), links
    return "\n".join(_clean_lines(text.splitlines())), []


_CONTEXT_RE = re.compile(r'"(?:id|full_name|title|name)": "([^"]+)"')


def _with_context(lines: list[str], index: int, line: str) -> str:
    """Prefix a changed line with the nearest identifying line above it,
    so '"status": "rate-limited"' says *which* model flipped."""
    if _CONTEXT_RE.search(line):
        return line
    for above in range(index - 1, max(-1, index - 41), -1):
        match = _CONTEXT_RE.search(lines[above])
        if match:
            return f"{match.group(1)} → {line.strip()}"
    return line


def relevant_changes(old: str, new: str) -> tuple[list[str], list[str]]:
    """Changed lines that mention free/credit/limit/... (removed ones too)."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    removed, added = [], []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("delete", "replace"):
            removed += [_with_context(old_lines, i, old_lines[i])
                        for i in range(i1, i2) if KEYWORD_RE.search(old_lines[i])]
        if tag in ("insert", "replace"):
            added += [_with_context(new_lines, j, new_lines[j])
                      for j in range(j1, j2) if KEYWORD_RE.search(new_lines[j])]
    return removed, added


# ---------------------------------------------------------------- fetching
def fetch(url: str, etag: str | None, last_modified: str | None,
          timeout: float) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json,*/*"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return {"status": resp.status, "final_url": resp.geturl(),
                    "content_type": resp.headers.get("Content-Type", ""),
                    "etag": resp.headers.get("ETag"),
                    "last_modified": resp.headers.get("Last-Modified"),
                    "body": resp.read(MAX_BODY + 1)[:MAX_BODY]}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "error": f"http_{exc.code}"}
    except Exception as exc:  # timeout, DNS, TLS, reset: one bucket, retried once
        return {"status": None, "error": f"{type(exc).__name__}: {exc}"[:200]}


def fetch_with_retry(url, etag, last_modified, timeout, fetcher=fetch) -> dict:
    result = fetcher(url, etag, last_modified, timeout)
    retryable = result.get("status") is None or (result.get("status") or 0) >= 500
    if retryable:  # 403/429 are never retried or worked around
        result = fetcher(url, etag, last_modified, timeout)
    return result


# ---------------------------------------------------------------- state
def load_state(path: Path) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                latest[row["id"]] = row  # history file: last row per id wins
    return latest


def is_due(source: dict, state: dict | None, now: datetime, force: bool) -> bool:
    if force or state is None:
        return True
    last = parse_iso(state.get("last_checked"))
    if last is None:
        return True
    days = EVERY_DAYS.get(source.get("every") or "1d", 1)
    if state.get("status") == "slow":
        days = max(days, 7)
    return now - last >= timedelta(days=days) - timedelta(hours=1)


def snapshot_path(snapshots: Path, source_id: str) -> Path:
    return snapshots / f"{source_id}.txt.gz"


def read_snapshot(snapshots: Path, source_id: str) -> str | None:
    path = snapshot_path(snapshots, source_id)
    if not path.exists():
        return None
    return gzip.decompress(path.read_bytes()).decode("utf-8", errors="replace")


def write_snapshot(snapshots: Path, source_id: str, text: str) -> None:
    snapshots.mkdir(parents=True, exist_ok=True)
    # mtime=0 keeps the .gz byte-identical when the text is unchanged
    snapshot_path(snapshots, source_id).write_bytes(
        gzip.compress(text.encode("utf-8"), mtime=0))


# ---------------------------------------------------------------- one source
def check_source(source: dict, state: dict | None, snapshots: Path,
                 now: datetime, timeout: float, fetcher=fetch) -> dict:
    sid = source["id"]
    base = {"id": sid, "status": (state or {}).get("status", "candidate"),
            "last_checked": iso(now), "last_ok": (state or {}).get("last_ok"),
            "etag": (state or {}).get("etag"),
            "last_modified": (state or {}).get("last_modified"),
            "hash": (state or {}).get("hash"), "fails": (state or {}).get("fails", 0),
            "hits": (state or {}).get("hits", 0),
            "last_change": (state or {}).get("last_change")}
    result = {"source": source, "state": base, "outcome": None,
              "removed": [], "added": [], "error": None, "candidate_domains": []}

    fetched = fetch_with_retry(source["url"], base["etag"], base["last_modified"],
                               timeout, fetcher)
    status = fetched.get("status")

    if status == 304:
        # A 304 is a successful conditional fetch: the source is reachable
        # even though its representation has not changed.
        base.update(status="active", last_ok=iso(now), fails=0)
        result["outcome"] = "unchanged"
        return result

    if status in (403, 429):  # blocked/rate-limited: slow down, never bypass
        base["status"] = "slow"
        result.update(outcome="blocked", error=fetched.get("error") or f"http_{status}")
        return result

    if status is None or status >= 400:
        base["fails"] += 1
        if base["fails"] >= 3:
            base["status"] = "broken"
        result.update(outcome="error", error=fetched.get("error") or f"http_{status}")
        return result

    text, links = extract(fetched["body"], fetched.get("content_type", ""),
                          fetched.get("final_url") or source["url"])
    if len(text) < MIN_TEXT:  # JS-empty page: an error, not "no change"
        base["fails"] += 1
        if base["fails"] >= 3:
            base["status"] = "broken"
        result.update(outcome="error", error=f"empty_content ({len(text)} chars)")
        return result

    new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    base.update(last_ok=iso(now), fails=0, etag=fetched.get("etag") or base["etag"],
                last_modified=fetched.get("last_modified") or base["last_modified"])
    if base["status"] in ("candidate", "broken", "slow"):
        base["status"] = "active"

    if base["hash"] == new_hash:
        # Older runs ignored snapshots/ in git. Re-seed a missing snapshot
        # from the current successful response so future diffs have a base.
        if read_snapshot(snapshots, sid) is None:
            write_snapshot(snapshots, sid, text)
        result["outcome"] = "unchanged"
        # 60 days without a change: check monthly, never delete
        last_change = parse_iso(base["last_change"]) or parse_iso(base["last_ok"])
        if last_change and now - last_change >= timedelta(days=60):
            base["status"] = "slow"
        return result

    old_text = read_snapshot(snapshots, sid)
    write_snapshot(snapshots, sid, text)
    base["hash"] = new_hash
    base["last_change"] = iso(now)
    if old_text is None:
        result["outcome"] = "baseline"
        return result

    removed, added = relevant_changes(old_text, text)
    result.update(removed=removed, added=added,
                  outcome="relevant_change" if (removed or added) else "change")
    if removed or added:
        base["hits"] += 1
        known = {urllib.parse.urlparse(source["url"]).netloc}
        result["candidate_domains"] = sorted(
            {urllib.parse.urlparse(link).netloc for link in links} - known - {""})[:20]
    return result


# ---------------------------------------------------------------- report
def render_report(results: list[dict], skipped: int, started: datetime,
                  elapsed: float) -> str:
    counts: dict[str, int] = {}
    for r in results:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    lines = [f"# گزارش کالکتور — {iso(started)}", "",
             f"- چک‌شده: {len(results)} | ردشده (هنوز موعدشان نیست): {skipped} "
             f"| زمان اجرا: {elapsed:.0f} ثانیه",
             "- نتیجه‌ها: " + "، ".join(f"{k}={v}" for k, v in sorted(counts.items())), ""]

    relevant = [r for r in results if r["outcome"] == "relevant_change"]
    lines += [f"## تغییرات مرتبط ({len(relevant)})", ""]
    if not relevant:
        lines += ["تغییر مرتبطی نیست.", ""]
    for r in relevant:
        s = r["source"]
        lines += [f"### {s['id']} — {s['url']}", ""]
        for line in r["removed"][:10]:
            lines.append(f"- حذف شد: {line[:300]}")
        for line in r["added"][:10]:
            lines.append(f"- اضافه شد: {line[:300]}")
        if len(r["removed"]) + len(r["added"]) > 20:
            lines.append(f"- … و {len(r['removed']) + len(r['added']) - 20} خط مرتبط دیگر")
        lines.append("")

    broken = [r for r in results if r["state"]["status"] == "broken"]
    slow = [r for r in results if r["state"]["status"] == "slow"]
    errors = [r for r in results if r["outcome"] in ("error", "blocked")]
    lines += [f"## خطاها ({len(errors)}) — broken: {len(broken)}، slow: {len(slow)}", ""]
    for r in errors:
        lines.append(f"- `{r['source']['id']}` [{r['state']['status']}, "
                     f"fails={r['state']['fails']}] {r['error']} — {r['source']['url']}")
    if not errors:
        lines.append("خطایی نیست.")
    lines.append("")

    candidates = sorted({d for r in results for d in r["candidate_domains"]})
    lines += [f"## دامنه‌های نامزد کشف‌شده ({len(candidates)})", "",
              "فقط سرنخ‌اند؛ تا صفحهٔ رسمی و پروب تأییدشان نکند وارد کاتالوگ نمی‌شوند.", ""]
    lines += [f"- {d}" for d in candidates] or ["نامزد تازه‌ای نیست."]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- main
def run(sources: list[dict], state_path: Path, snapshots: Path,
        report_path: Path, now: datetime, force=False, workers=8,
        timeout=20.0, fetcher=fetch) -> list[dict]:
    started = time.monotonic()
    state = load_state(state_path)
    due = [s for s in sources if is_due(s, state.get(s["id"]), now, force)]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(
            lambda s: check_source(s, state.get(s["id"]), snapshots, now,
                                   timeout, fetcher), due))
    results.sort(key=lambda r: r["source"]["id"])
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("a", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r["state"], ensure_ascii=False) + "\n")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        render_report(results, len(sources) - len(due), now,
                      time.monotonic() - started), encoding="utf-8")
    return results


def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sources", type=Path, default=here / "sources.yaml")
    ap.add_argument("--state", type=Path, default=here / "state.jsonl")
    ap.add_argument("--snapshots", type=Path, default=here / "snapshots")
    ap.add_argument("--report", type=Path, default=here / "report.md")
    ap.add_argument("--force", action="store_true", help="check everything now")
    ap.add_argument("--only", help="comma-separated source ids")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=20.0)
    args = ap.parse_args(argv)

    try:
        sources = parse_sources(args.sources.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.only:
        wanted = set(args.only.split(","))
        sources = [s for s in sources if s["id"] in wanted]
    if args.limit:
        sources = sources[:args.limit]
    results = run(sources, args.state, args.snapshots, args.report, utcnow(),
                  force=args.force or bool(args.only), workers=args.workers,
                  timeout=args.timeout)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    print(f"checked {len(results)} sources: {counts}")
    print(f"report: {args.report}")
    failures = sum(r["outcome"] in ("error", "blocked") for r in results)
    if results and failures > len(results) / 2:
        print(
            f"collector unhealthy: {failures}/{len(results)} checked sources failed",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
