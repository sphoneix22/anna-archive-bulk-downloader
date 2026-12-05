#!/usr/bin/env python3
# Copyright (C) 2026 sphoneix22
# SPDX-License-Identifier: GPL-3.0-only
"""Download the files listed in an Anna's Archive manifest, one book at a time.

Typical two-pass usage:
    python3 download-anna-archive.py --csv manifest.csv --libgen-only
    python3 download-anna-archive.py --csv manifest.csv --anna-only --retry

Instead of md5s, a wishlist of titles, authors and ISBNs can be resolved first:
    python3 download-anna-archive.py --wishlist books.csv --resolve-only
    python3 download-anna-archive.py --wishlist books.csv --libgen-only
The resolution is cached in <out>/resolved.json and written to
<out>/wishlist-resolved.csv, which is itself a valid manifest.

Source order: Libgen.li (`ads.php?md5=<md5>` -> direct `get.php` link, no waits
and no browser), then Anna's Archive "Slow Partner Servers" (countdown and
signed link).

Anna's Archive pages and wishlist searches use CloakBrowser (local stealth
Chromium) by default, or FlareSolverr when `--flaresolverr` is set. Both get
past DDoS-Guard; CloakBrowser needs Node.js and the `cloakbrowser` npm module.

With `--aria2 http://127.0.0.1:6800/jsonrpc` downloads go through Aria2
(JSON-RPC), which also exposes them in AriaNg. CloakBrowser resolves links in
batches: `--resolve-parallel N` (default: the same as `--parallel`) opens
several Anna's Archive Slow Partner pages in one browser, so their countdowns
run at the same time. `--parallel N` (default 3) keeps several Aria2 downloads
in flight. Downloads that hit Anna's Archive's HTTP 429 rate limit are retried
with exponential backoff (`--retry-429`, default 3 retries).
`--max-size-mb` skips huge files.

The Anna's Archive md5 is the file hash and is verified on every download.
State is stored in `<out>/state.json`, so the script resumes where it stopped.

This software is provided for educational and illustrative purposes only and is
not intended to facilitate copyright infringement. See the Disclaimer in
README.md.
"""

import argparse
import atexit
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from difflib import SequenceMatcher
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def env_path(name, default):
    """Return an environment variable as an expanded Path, or `default`."""
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def user_cache_dir():
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "anna-archive"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "anna-archive"
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "anna-archive"


def default_cloak_profile():
    return user_cache_dir() / "cloak-profile"


def default_aria2_secret_file():
    if os.environ.get("ARIA2_SECRET_FILE"):
        return Path(os.environ["ARIA2_SECRET_FILE"]).expanduser()
    return Path.home() / ".config" / "aria2" / ".env"


def default_aria2_dir():
    if os.environ.get("ARIA2_DIR"):
        return Path(os.environ["ARIA2_DIR"]).expanduser()
    return Path.home() / "Downloads" / "aria2"


def mirror_host(value):
    host = value.strip()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host.rstrip("/")


DEFAULT_CSV = env_path("ANNA_MANIFEST", ROOT / "manifest.csv")
DEFAULT_OUT = env_path("ANNA_OUT", Path.home() / "Downloads" / "anna-archive")
CLOAK_HELPER = ROOT / "download-anna-cloak.mjs"
CLOAK_PROFILE = env_path("ANNA_CLOAK_PROFILE", default_cloak_profile())
BASE = (os.environ.get("ANNA_BASE") or "https://annas-archive.gl").rstrip("/")
MIRRORS = tuple(
    host
    for host in (
        mirror_host(value)
        for value in (os.environ.get("ANNA_LIBGEN_MIRRORS")
                      or "libgen.li,libgen.bz,libgen.vg,libgen.la").split(",")
    )
    if host
)
NODE = os.environ.get("NODE_BIN") or "node"
CURL = os.environ.get("CURL_BIN") or "curl"
UA = os.environ.get("ANNA_USER_AGENT") or "Mozilla/5.0"  # libgen.li needs a short UA

STATE_FILE = "state.json"
RESOLVED_FILE = "resolved.json"
RESOLVED_CSV = "wishlist-resolved.csv"
UNRESOLVED_CSV = "wishlist-unresolved.csv"
RESOLVED_VERSION = 1
MIN_SEARCH_SCORE = 0.55
MIN_AUTHOR_SCORE = 0.4

MD5 = re.compile(r"^[0-9a-f]{32}$", re.I)
GET_LINK = re.compile(r"get\.php\?md5=[0-9a-f]{32}&key=[A-Za-z0-9]+")
RATE_LIMIT = re.compile(r"\b429\b|too many requests", re.I)
ARIA2 = None
MAX_BYTES = 0
EXTENSIONS = {"epub", "pdf", "mobi", "azw3", "azw", "djvu", "fb2", "cbz", "cbr", "txt", "rtf", "doc", "docx"}


class NotInLibgen(Exception):
    pass


class NotAvailable(Exception):
    pass


class NoPartner(NotAvailable):
    """Anna's Archive has no Libgen/Slow Partner copy for this record."""


class LimitReached(Exception):
    pass


class Blocked(Exception):
    pass


def field(row, *names):
    """Return the first non-empty manifest column among `names`."""
    for name in names:
        value = (row.get(name) or "").strip()
        if value:
            return value
    return ""


def manifest_md5(row):
    return field(row, "link_md5", "md5").rsplit("/", 1)[-1].lower()


def sanitize(name, max_length=120):
    name = unicodedata.normalize("NFC", name or "")
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .-")
    return name[:max_length].rstrip(" .-") or "untitled"


def extension(row, url=""):
    file_format = field(row, "file_format").lower()
    if file_format in EXTENSIONS:
        return file_format
    suffix = Path(url.split("?")[0]).suffix.lstrip(".").lower()
    return suffix if suffix in EXTENSIONS else "bin"


def sniff_format(path):
    """Detect the format from the first bytes, for files without an extension."""
    with path.open("rb") as handle:
        header = handle.read(128)
    if header.startswith(b"PK"):
        return "epub"
    if header.startswith(b"%PDF"):
        return "pdf"
    if header.startswith(b"AT&TFORM"):
        return "djvu"
    if b"BOOKMOBI" in header:
        return "azw3"
    return ""


def validate_file(path, ext):
    """Reject obvious error pages and mismatched ebook formats."""
    detected = sniff_format(path)
    if ext in {"epub", "pdf", "djvu", "azw3"} and detected != ext:
        raise ValueError(f"expected {ext}, found {detected or 'unknown format'}")


def file_name(row, ext):
    authors = field(row, "author") or "Unknown author"
    title = field(row, "title") or "Untitled"
    return f"{sanitize(authors, 80)} - {sanitize(title, 120)}.{ext}"


def read_manifest(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [canonical_row(row) for row in csv.DictReader(handle)]


WISHLIST_FIELDS = {
    "title": ("title", "book title", "book", "name", "titolo"),
    "author": ("author", "authors", "primary author", "writer", "autore"),
    "isbn": ("isbn13", "isbn_13", "isbn-13", "isbn", "isbn10", "isbn-10"),
    "file_format": ("file_format", "file format", "format", "extension", "ext",
                    "formato", "formato_file"),
    "language": ("language", "lang", "lingua"),
    "query": ("query", "search", "search query", "ricerca"),
    "md5": ("link_md5", "md5", "link"),
}
WISHLIST_CSV_FIELDS = [
    "title", "author", "isbn", "file_format", "language", "link_md5",
    "matched_title", "matched_author", "matched_format", "matched_language",
    "score", "status", "note",
]


def normalize_isbn(value):
    """Return a bare ISBN-10/13, or an empty string if the value is not one."""
    value = (value or "").strip().strip('="\'')
    value = re.sub(r"^isbn(?:-1[03])?\s*:?\s*", "", value, flags=re.I)
    digits = re.sub(r"[^0-9Xx]", "", value)
    if re.fullmatch(r"[0-9]{9}[0-9Xx]", digits) or re.fullmatch(r"[0-9]{13}", digits):
        return digits.upper()
    return ""


def md5_from_value(value):
    found = re.search(r"[0-9a-f]{32}", value or "", re.I)
    return found.group(0).lower() if found else ""


def normalize_text(value):
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    return " ".join(re.sub(r"[^\w]+", " ", value, flags=re.UNICODE).split())


def similarity(left, right):
    left_text, right_text = normalize_text(left), normalize_text(right)
    if not left_text or not right_text:
        return 0.0
    if left_text == right_text:
        return 1.0
    left_words, right_words = set(left_text.split()), set(right_text.split())
    coverage = len(left_words & right_words) / len(left_words)
    ratio = SequenceMatcher(None, left_text, right_text).ratio()
    return max(ratio, coverage)


def title_similarity(query, candidate):
    query_text, candidate_text = normalize_text(query), normalize_text(candidate)
    if not query_text or not candidate_text:
        return 0.0
    if query_text == candidate_text:
        return 1.0
    if (len(query_text) >= 6
            and (query_text in candidate_text or candidate_text in query_text)):
        return 0.95
    return similarity(query_text, candidate_text)


def language_matches(wanted, found):
    wanted_text, found_text = normalize_text(wanted), normalize_text(found)
    if not wanted_text or not found_text:
        return True
    if wanted_text in found_text or found_text in wanted_text:
        return True
    return bool(len(wanted_text) <= 3
                and re.search(rf"\b{re.escape(wanted_text)}\b", found_text))


def parse_wishlist_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.lower().startswith("isbn:"):
        line = line.split(":", 1)[1].strip()
    parts = [part.strip() for part in re.split(r"\t|\s*\|\s*", line) if part.strip()]
    if not parts:
        return None
    entry = {"title": "", "author": "", "isbn": "", "file_format": "",
             "language": "", "query": "", "md5": ""}
    entry["title"] = parts[0]
    if normalize_isbn(parts[0]):
        entry["title"] = ""
        entry["isbn"] = parts[0]
    for part in parts[1:]:
        if normalize_isbn(part) and not entry["isbn"]:
            entry["isbn"] = part
        elif part.lower().lstrip(".") in EXTENSIONS and not entry["file_format"]:
            entry["file_format"] = part
        elif not entry["author"]:
            entry["author"] = part
        elif not entry["language"]:
            entry["language"] = part
    if len(parts) == 1 and re.search(r"\s+[—–]\s+", parts[0]):
        entry["title"], entry["author"] = re.split(
            r"\s+[—–]\s+", parts[0], maxsplit=1)
        entry["isbn"] = ""
    return entry


def wishlist_text_header(line):
    names = {alias for aliases in WISHLIST_FIELDS.values() for alias in aliases}
    parts = [part.strip().lower() for part in
             re.split(r"\t|\s*\|\s*", line) if part.strip()]
    return bool(parts) and all(part in names for part in parts)


def canonical_row(raw):
    normalized = {}
    for key, value in raw.items():
        if key is not None:
            normalized[str(key).strip().lower()] = value or ""
    entry = {}
    for name, aliases in WISHLIST_FIELDS.items():
        entry[name] = field(normalized, *aliases)
    return entry


def clean_wishlist_entry(entry, number):
    entry = dict(entry)
    raw_isbn = entry.get("isbn", "")
    entry["isbn"] = normalize_isbn(raw_isbn)
    if raw_isbn and not entry["isbn"]:
        print(f"warning: wishlist entry {number}: invalid ISBN {raw_isbn!r}, ignored",
              flush=True)
    entry["md5"] = md5_from_value(entry.get("md5", ""))
    wanted_format = entry.get("file_format", "").lower().lstrip(".")
    entry["file_format"] = wanted_format if wanted_format in EXTENSIONS else ""
    entry["query"] = entry.get("query", "").strip()
    for name in ("title", "author", "language"):
        entry[name] = entry.get(name, "").strip()
    return entry


def read_wishlist(path):
    """Read a CSV/TSV/TXT list of titles, authors and ISBNs."""
    if path.suffix.lower() in {".csv", ".tsv"}:
        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle, delimiter=delimiter))
        if not rows:
            return []
        if all(len(row) <= 1 for row in rows):
            entries = []
            for row in rows:
                line = row[0] if row else ""
                if wishlist_text_header(line):
                    continue
                entry = parse_wishlist_line(line)
                if entry:
                    entries.append(entry)
        else:
            known_names = {alias for aliases in WISHLIST_FIELDS.values()
                           for alias in aliases}
            header = [cell.strip().lower() for cell in rows[0]]
            entries = []
            if any(cell in known_names for cell in header):
                entries = [canonical_row(dict(zip(header, row)))
                           for row in rows[1:]]
            else:
                # No recognizable header: positional columns, skipping a header line.
                first_has_data = (any(normalize_isbn(cell) for cell in rows[0])
                                  or any(cell.strip().lower().lstrip(".") in EXTENSIONS
                                         for cell in rows[0]))
                for row in rows[0 if first_has_data else 1:]:
                    cells = [cell.strip() for cell in row]
                    cells += [""] * (5 - len(cells))
                    entries.append({
                        "title": cells[0], "author": cells[1], "isbn": cells[2],
                        "file_format": cells[3], "language": cells[4],
                        "query": "", "md5": "",
                    })
    else:
        entries = []
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if wishlist_text_header(line):
                continue
            entry = parse_wishlist_line(line)
            if entry:
                entries.append(entry)
    cleaned = []
    seen = set()
    for number, entry in enumerate(entries, 1):
        entry = clean_wishlist_entry(entry, number)
        if not (entry["md5"] or entry["isbn"] or entry["title"] or entry["query"]):
            continue
        key = wishlist_key(entry)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(entry)
    return cleaned


def attr_value(attrs, name):
    match = re.search(rf'\b{name}\s*=\s*"([^"]*)"', attrs, re.I)
    if not match:
        match = re.search(rf"\b{name}\s*=\s*'([^']*)'", attrs, re.I)
    return unescape(match.group(1)) if match else ""


def clean_html_text(fragment):
    fragment = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ",
                      fragment, flags=re.S | re.I)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", unescape(fragment)).strip()


def parse_search_results(page_html):
    """Extract md5, title, author and format from an Anna's Archive search page."""
    page_html = page_html.replace("<!--", "").replace("-->", "")
    anchors = list(re.finditer(r"<a\b([^>]*)>(.*?)</a>", page_html, re.S | re.I))
    grouped = {}
    order = []
    for position, anchor in enumerate(anchors):
        attrs, body = anchor.group(1), anchor.group(2)
        md5_match = re.search(r"/md5/([0-9a-f]{32})",
                              attr_value(attrs, "href"), re.I)
        if not md5_match:
            continue
        title = clean_html_text(body)
        if not title:
            continue
        md5 = md5_match.group(1).lower()
        if md5 not in grouped:
            grouped[md5] = []
            order.append(md5)
        grouped[md5].append((position, anchor, title))
    has_title_anchors = any(
        "js-vim-focus" in attr_value(anchor.group(1), "class")
        for anchor in anchors)
    hits = []
    for md5 in order:
        candidates = grouped[md5]
        chosen = next(
            (item for item in candidates
             if "js-vim-focus" in attr_value(item[1].group(1), "class")), None)
        if not chosen:
            if has_title_anchors:
                continue
            chosen = max(candidates, key=lambda item: len(item[2]))
        position, anchor, title = chosen
        following = None
        for other in anchors[position + 1:]:
            if "js-vim-focus" not in attr_value(other.group(1), "class"):
                continue
            other_md5 = re.search(
                r"/md5/([0-9a-f]{32})", attr_value(other.group(1), "href"), re.I)
            if not other_md5 or other_md5.group(1).lower() != md5:
                following = other
                break
        segment = page_html[anchor.end():
                            following.start() if following else anchor.end() + 4000]
        author = ""
        author_match = re.search(
            r"mdi--user-edit[^>]*>\s*</span>\s*(.*?)</a>", segment, re.S | re.I)
        if author_match:
            author = clean_html_text(author_match.group(1))
        else:
            author_match = re.search(
                r'<a\b[^>]*href="[^"]*search\?q=[^"]*"[^>]*>(.*?)</a>',
                segment, re.S | re.I)
            if author_match:
                author = clean_html_text(author_match.group(1))
        metadata_match = re.search(
            r'<div class="[^"]*text-gray-800[^"]*"[^>]*>(.*?)</div>',
            segment, re.S | re.I)
        metadata = clean_html_text(
            metadata_match.group(1) if metadata_match else segment)
        language_match = re.search(
            r"([A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*)?)\s*\[([a-z]{2,3})\]", metadata)
        language = (f"{language_match.group(1)} [{language_match.group(2)}]"
                    if language_match else "")
        format_match = re.search(
            r"\b(epub|pdf|mobi|azw3?|djvu|fb2|cbz|cbr|lit|txt|rtf|docx?|html)\b",
            metadata, re.I)
        file_format = format_match.group(1).lower() if format_match else ""
        size_match = re.search(r"([0-9.]+\s*[KMG]?B)\b", metadata, re.I)
        hits.append({
            "md5": md5,
            "title": title,
            "author": author,
            "format": file_format,
            "language": language,
            "size": size_match.group(1).replace(" ", "") if size_match else "",
        })
    return hits


def search_has_no_results(page_html):
    text = clean_html_text(page_html)
    return bool(re.search(
        r"no files found|no results|nothing found|0 results"
        r"|nessun risultato|nessun file trovato"
        r"|aucun résultat|keine ergebnisse|no se encontraron resultados",
        text, re.I))


def challenge_page(content):
    return bool(re.search(
        r"<title>\s*DDoS-Guard</title>|checking your browser before accessing"
        r"|please wait a few seconds", content[:4000], re.I))


def search_url(query):
    return f"{BASE}/search?q={urllib.parse.quote_plus(query)}"


def wishlist_key(entry):
    fields = {name: entry.get(name, "") for name in
              ("title", "author", "isbn", "file_format", "language", "query")}
    digest = hashlib.sha256(
        json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()[:16]


def load_resolved(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != RESOLVED_VERSION:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def save_resolved(path, entries):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(
        {"version": RESOLVED_VERSION, "entries": entries},
        ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def score_search_hit(entry, hit, by_isbn=False):
    if by_isbn:
        return 1.0
    query_title = entry.get("title") or entry.get("query")
    query_author = entry.get("author")
    title_score = title_similarity(query_title, hit["title"])
    if not query_author:
        return title_score
    author_score = similarity(query_author, hit["author"])
    score = 0.85 * title_score + 0.15 * author_score
    if (normalize_text(query_title)
            and normalize_text(query_title) == normalize_text(hit["title"])):
        score += 0.03
    return min(score, 1.0)


def choose_search_hit(entry, hits, by_isbn=False):
    """Pick the best hit, honouring the optional format and language filters."""
    if not hits:
        return None, "no results"
    wanted_format = entry.get("file_format", "")
    wanted_language = entry.get("language", "")
    candidates = hits
    if wanted_format:
        candidates = [hit for hit in candidates if hit["format"] == wanted_format]
        if not candidates:
            return None, f"no {wanted_format} result among {len(hits)}"
    if wanted_language:
        filtered = [hit for hit in candidates
                    if language_matches(wanted_language, hit["language"])]
        if not filtered:
            return None, f"no {wanted_language} result"
        candidates = filtered
    scored = []
    for hit in candidates:
        enriched = dict(hit)
        enriched["score"] = score_search_hit(entry, hit, by_isbn)
        scored.append(enriched)
    scored.sort(key=lambda item: item["score"], reverse=True)
    best = scored[0]
    if by_isbn:
        return best, ""
    if best["score"] < MIN_SEARCH_SCORE:
        return None, (f'no confident match (best: "{best["title"]}" by '
                      f'{best["author"] or "unknown"}, score {best["score"]:.2f})')
    if (entry.get("author") and best["author"]
            and similarity(entry["author"], best["author"]) < MIN_AUTHOR_SCORE):
        return None, (f'author mismatch (best: "{best["title"]}" by '
                      f'{best["author"]})')
    return best, ""


def save_search_debug(out, content):
    path = out / "search-debug.html"
    try:
        path.write_text(content, encoding="utf-8")
    except OSError:
        return None
    return path


def resolve_entry(anna, entry):
    if entry.get("md5"):
        return {"status": "resolved", "note": "md5 from list", "hit": {
            "md5": entry["md5"],
            "title": entry.get("title", ""),
            "author": entry.get("author", ""),
            "format": entry.get("file_format", ""),
            "language": entry.get("language", ""),
            "score": 1.0,
        }}
    queries = []
    if entry.get("query"):
        queries.append(entry["query"])
    if entry.get("isbn"):
        queries.append(entry["isbn"])
    if entry.get("title"):
        queries.append(" ".join(
            part for part in (entry.get("title"), entry.get("author")) if part))
    seen_queries = set()
    last_note = "no query"
    transient = False
    for query in queries:
        if not query or query in seen_queries:
            continue
        seen_queries.add(query)
        by_isbn = bool(normalize_isbn(query))
        try:
            page_html = anna.search_html(search_url(query))
        except (Blocked, NotAvailable):
            raise
        except Exception as error:
            last_note = f"search failed: {error}"
            transient = True
            continue
        hits = parse_search_results(page_html)
        if not hits:
            if search_has_no_results(page_html):
                last_note = "no results"
            else:
                transient = True
                debug_path = save_search_debug(anna.args.out, page_html)
                last_note = "no results parsed (markup may have changed)"
                if debug_path:
                    last_note += f"; see {debug_path}"
            continue
        hit, note = choose_search_hit(entry, hits, by_isbn)
        if hit:
            return {"status": "resolved", "note": "", "hit": hit}
        last_note = note or "no suitable match"
    return {"status": "unresolved", "note": last_note, "hit": None,
            "cache": not transient}


def resolve_wishlist(anna, entries, cache, cache_path, args):
    outcomes = []
    total = len(entries)
    search_stopped = False
    for index, entry in enumerate(entries, 1):
        label = entry.get("title") or entry.get("isbn") or entry.get("query") or "(empty)"
        key = wishlist_key(entry)
        cached = cache.get(key)
        if cached and not args.refresh_search:
            status = cached.get("status")
            if status == "resolved" and cached.get("hit"):
                print(f"[wishlist {index}/{total}] {label[:60]} ... cached",
                      flush=True)
                outcomes.append({"entry": entry, "status": "resolved",
                                 "hit": cached["hit"],
                                 "note": cached.get("note", "")})
                continue
            if status == "unresolved" and not args.retry:
                print(f"[wishlist {index}/{total}] {label[:60]} ... skipped "
                      f"({cached.get('note') or 'known unresolved'})", flush=True)
                outcomes.append({"entry": entry, "status": "unresolved",
                                 "hit": None, "note": cached.get("note", "")})
                continue
        if search_stopped and not entry.get("md5"):
            print(f"[wishlist {index}/{total}] {label[:60]} ... "
                  f"not searched (search stopped)", flush=True)
            outcomes.append({"entry": entry, "status": "unresolved",
                             "hit": None,
                             "note": "not searched (search stopped)"})
            continue
        print(f"[wishlist {index}/{total}] {label[:60]}", end=" ... ", flush=True)
        try:
            outcome = resolve_entry(anna, entry)
        except (Blocked, NotAvailable) as error:
            print(f"search stopped ({error})", flush=True)
            search_stopped = True
            outcomes.append({"entry": entry, "status": "unresolved",
                             "hit": None, "note": str(error)})
            continue
        except Exception as error:
            print(f"error ({error})", flush=True)
            outcomes.append({"entry": entry, "status": "unresolved",
                             "hit": None, "note": f"search failed: {error}"})
            continue
        outcome["entry"] = entry
        hit = outcome.get("hit") or {}
        if outcome["status"] == "resolved":
            print(f'"{hit["title"][:70]}" '
                  f'({hit.get("format") or "format?"}, '
                  f'score {hit.get("score", 1.0):.2f})', flush=True)
        else:
            print(outcome.get("note") or "unresolved", flush=True)
        if outcome.get("cache", True):
            cache[key] = {
                "when": datetime.now().isoformat(timespec="seconds"),
                "entry": entry,
                "status": outcome["status"],
                "hit": outcome.get("hit"),
                "note": outcome.get("note", ""),
            }
            save_resolved(cache_path, cache)
        outcomes.append(outcome)
        if args.pause:
            time.sleep(min(args.pause, 2))
    return outcomes


def wishlist_manifest_rows(outcomes):
    rows = []
    seen = set()
    for outcome in outcomes:
        hit = outcome.get("hit") or {}
        if outcome["status"] != "resolved" or not hit.get("md5"):
            continue
        if hit["md5"] in seen:
            continue
        seen.add(hit["md5"])
        entry = outcome["entry"]
        rows.append({
            "title": entry.get("title") or hit.get("title", ""),
            "author": entry.get("author") or hit.get("author", ""),
            "file_format": entry.get("file_format") or (
                hit.get("format") if hit.get("format") in EXTENSIONS else ""),
            "link_md5": hit["md5"],
        })
    return rows


def write_wishlist_reports(out, outcomes):
    resolved_path = out / RESOLVED_CSV
    unresolved_path = out / UNRESOLVED_CSV
    resolved_rows = []
    unresolved_rows = []
    for outcome in outcomes:
        entry = outcome["entry"]
        hit = outcome.get("hit") or {}
        if outcome["status"] == "resolved" and hit.get("md5"):
            resolved_rows.append({
                "title": entry.get("title") or hit.get("title", ""),
                "author": entry.get("author") or hit.get("author", ""),
                "isbn": entry.get("isbn", ""),
                "file_format": entry.get("file_format") or (
                    hit.get("format") if hit.get("format") in EXTENSIONS else ""),
                "language": entry.get("language") or hit.get("language", ""),
                "link_md5": hit["md5"],
                "matched_title": hit.get("title", ""),
                "matched_author": hit.get("author", ""),
                "matched_format": hit.get("format", ""),
                "matched_language": hit.get("language", ""),
                "score": f"{hit.get('score', 1.0):.3f}",
                "status": "resolved",
                "note": outcome.get("note", ""),
            })
        else:
            unresolved_rows.append({
                "title": entry.get("title") or entry.get("query", ""),
                "author": entry.get("author", ""),
                "isbn": entry.get("isbn", ""),
                "file_format": entry.get("file_format", ""),
                "language": entry.get("language", ""),
                "link_md5": "",
                "matched_title": "",
                "matched_author": "",
                "matched_format": "",
                "matched_language": "",
                "score": "",
                "status": "unresolved",
                "note": outcome.get("note", ""),
            })
    with resolved_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=WISHLIST_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(resolved_rows)
    if unresolved_rows:
        with unresolved_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=WISHLIST_CSV_FIELDS)
            writer.writeheader()
            writer.writerows(unresolved_rows)
    else:
        unresolved_path.unlink(missing_ok=True)
    return resolved_path, unresolved_path, len(resolved_rows), len(unresolved_rows)


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def md5_digest(path):
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_length(url, referer=None):
    command = [CURL, "-sSIL", "--fail", "-A", UA, "--max-time", "60"]
    if referer:
        command += ["-e", referer]
    command.append(url)
    result = subprocess.run(command, capture_output=True, text=True)
    for header in reversed(result.stdout.splitlines()):
        if header.lower().startswith("content-length:"):
            try:
                return int(header.split(":", 1)[1].strip())
            except ValueError:
                break
    return 0


def aria2_call(method, params=None):
    if not ARIA2:
        raise NotAvailable("Aria2 is not configured")
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": "anna-archive",
        "method": method,
        "params": [f"token:{ARIA2['secret']}", *(params or [])],
    }).encode("utf-8")
    request = urllib.request.Request(
        ARIA2["url"], data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            error_body = json.loads(error.read().decode("utf-8"))
            detail = (error_body.get("error") or {}).get("message", "")
        except Exception:
            pass
        raise NotAvailable(
            f"Aria2: HTTP {error.code}" + (f" ({detail})" if detail else ""))
    except Exception as error:
        raise NotAvailable(f"Aria2 is not reachable at {ARIA2['url']}: {error}")
    if "error" in data:
        raise NotAvailable(f"Aria2: {(data['error'] or {}).get('message', 'RPC error')}")
    return data.get("result")


def aria2_secret_from_file(path):
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("ARIA2_RPC_SECRET="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


ARIA2_FIELDS = ["status", "completedLength", "totalLength", "downloadSpeed",
                "errorCode", "errorMessage"]


def aria2_options(expected_md5, referer=None):
    options = {
        "dir": ARIA2["container_dir"],
        "out": f"{expected_md5}.part",
        "user-agent": UA,
        "split": "1",
        "max-connection-per-server": "1",
        "continue": "false",
        "allow-overwrite": "true",
        "auto-file-renaming": "false",
        "max-tries": "3",
        "retry-wait": "30",
        "timeout": "60",
        "connect-timeout": "30",
        "checksum": f"md5={expected_md5}",
    }
    if referer:
        options["referer"] = referer
    return options


def aria2_start_download(expected_md5, url, referer=None):
    """Queue a download on Aria2 and return its gid and staging paths."""
    host_dir = ARIA2["host_dir"]
    host_dir.mkdir(parents=True, exist_ok=True)
    staging = host_dir / f"{expected_md5}.part"
    control_file = Path(str(staging) + ".aria2")
    for path in (staging, control_file):
        path.unlink(missing_ok=True)
    gid = aria2_call("aria2.addUri", [[url], aria2_options(expected_md5, referer)])
    return gid, staging, control_file


def aria2_cleanup(staging, control_file=None):
    for path in (staging, control_file):
        if path:
            Path(path).unlink(missing_ok=True)


def aria2_cancel(gid, staging=None, control_file=None):
    for rpc_method in ("aria2.forceRemove", "aria2.removeDownloadResult"):
        try:
            aria2_call(rpc_method, [gid])
        except NotAvailable:
            pass
    aria2_cleanup(staging, control_file)


def download_with_aria2(url, partial, expected_md5, referer=None):
    """Download with Aria2 into the staging directory, then move the verified file."""
    partial = Path(partial)
    partial.parent.mkdir(parents=True, exist_ok=True)
    gid, staging, control_file = aria2_start_download(
        expected_md5, url, referer)
    print(f"    aria2: started (gid {gid})", flush=True)

    started_at = time.time()
    last_notice = 0
    try:
        while True:
            status_info = aria2_call("aria2.tellStatus", [gid, ARIA2_FIELDS])
            status = status_info.get("status")
            total = int(status_info.get("totalLength") or 0)
            if MAX_BYTES and total and total > MAX_BYTES:
                raise NotAvailable(
                    f"file too large ({total / 1048576:.1f} MB), skipped")
            if status == "complete":
                break
            if status in ("error", "removed"):
                raise NotAvailable(
                    f"Aria2: {status_info.get('errorMessage') or f'status {status}'}")
            if ARIA2["timeout"] and time.time() - started_at > ARIA2["timeout"]:
                raise NotAvailable(f"Aria2: timed out after {ARIA2['timeout']}s")
            now = time.time()
            if now - last_notice >= 10:
                completed = int(status_info.get("completedLength") or 0)
                speed = int(status_info.get("downloadSpeed") or 0)
                print(f"    aria2: {completed / 1048576:.1f}/{total / 1048576:.1f} MB "
                      f"({speed / 1024:.0f} KB/s)", flush=True)
                last_notice = now
            time.sleep(2)
    except Exception:
        aria2_cancel(gid, staging, control_file)
        raise

    if not staging.exists() or staging.stat().st_size == 0:
        aria2_cleanup(staging, control_file)
        raise NotAvailable("Aria2: downloaded file is missing")
    size = staging.stat().st_size
    digest = md5_digest(staging)
    if digest != expected_md5:
        aria2_cleanup(staging, control_file)
        raise NotAvailable(f"Aria2: md5 mismatch ({digest})")
    try:
        os.replace(staging, partial)
    except OSError:
        shutil.move(str(staging), str(partial))
    control_file.unlink(missing_ok=True)
    return size


def download(url, partial, expected_md5, referer=None, attempts=4):
    """Download to `partial` with Aria2 or curl, then verify the md5."""
    expected = expected_length(url, referer)
    if MAX_BYTES and expected and expected > MAX_BYTES:
        raise NotAvailable(f"file too large ({expected / 1048576:.1f} MB), skipped")
    if ARIA2:
        return download_with_aria2(url, partial, expected_md5, referer)
    if expected:
        # Servers may close the connection before the end: allow roughly one
        # attempt every 512 KB.
        attempts = max(attempts, min(12, expected // (512 * 1024) + 2))
    stalled = 0
    previous = -1
    for attempt in range(1, attempts + 1):
        command = [CURL, "-sS", "-L", "--fail", "--retry", "2", "--retry-delay", "2",
                   "-A", UA, "--max-time", "900"]
        if referer:
            command += ["-e", referer]
        if partial.exists() and partial.stat().st_size:
            command += ["-C", "-"]
        command += ["-o", str(partial), url]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode in (33, 36) and partial.exists():
            # The server does not accept resuming: start over.
            partial.unlink(missing_ok=True)
            continue
        if not partial.exists():
            continue
        size = partial.stat().st_size
        if expected and size < expected:
            print(f"    attempt {attempt}: {size} of {expected} bytes, retrying", flush=True)
            # If resuming makes no progress, insisting is useless: change source.
            stalled = stalled + 1 if size <= previous else 0
            previous = max(previous, size)
            if stalled >= 3:
                raise NotAvailable("the server does not resume the download")
            continue
        digest = md5_digest(partial)
        if digest != expected_md5:
            print(f"    attempt {attempt}: md5 mismatch, retrying", flush=True)
            partial.unlink(missing_ok=True)
            continue
        return size
    raise NotAvailable(f"incomplete file after {attempts} attempts")


def find_on_libgen(md5):
    """Return (host, get.php link) for the first mirror that has the file."""
    for host in MIRRORS:
        result = subprocess.run(
            [CURL, "-sS", "-m", "30", "-A", UA, f"https://{host}/ads.php?md5={md5}"],
            capture_output=True, text=True,
        )
        found = GET_LINK.search(result.stdout)
        if found:
            return host, found.group(0)
    return None, ""


def fs_call(base, cmd, **params):
    body = json.dumps({"cmd": cmd, **params})
    result = subprocess.run(
        [CURL, "-sS", "-m", "300", "-X", "POST", base.rstrip("/") + "/v1",
         "-H", "Content-Type: application/json", "--data-binary", body],
        capture_output=True, text=True,
    )
    if not result.stdout.strip():
        raise NotAvailable(f"FlareSolverr is not responding at {base}: {result.stderr.strip()[:120]}")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise NotAvailable("FlareSolverr: non-JSON response")
    if data.get("status") != "ok":
        message = (data.get("message") or "").lower()
        if "captcha" in message:
            raise Blocked("FlareSolverr: captcha required")
        if "timeout" in message:
            raise Blocked("FlareSolverr: challenge not solved in time")
        raise NotAvailable(f"FlareSolverr: {data.get('message') or 'error'}")
    return data


def link_from_html(content):
    for href in re.findall(r'href="([^"]+)"', content):
        href = unescape(href)
        if not href.startswith("http"):
            continue
        if "annas-archive" in href or "z-lib" in href:
            continue
        if re.search(r"/anon/|/dl/|\.(epub|pdf|mobi|azw3?|djvu|fb2|cbz|cbr|txt|rtf|docx?)(\?|$)",
                     href, re.I):
            return href
    return ""


def captcha_ddg(content):
    """True if DDoS-Guard escalated from the JS check to a manual captcha."""
    return bool(re.search(
        r"could not verify your browser automatically|complete the manual check|ddg-captcha",
        content, re.I))


COUNTDOWN = re.compile(
    r"(?:please wait|attendi|veuillez patienter|bitte warten|espere|aguarde)"
    r"\s*(?:<[^>]+>\s*)?(\d+)", re.I)


def countdown_from_html(content):
    found = COUNTDOWN.search(content)
    return int(found.group(1)) if found else 0


def visible_text(content):
    text = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", content, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def resolve_from_libgen(row, md5):
    host, link = find_on_libgen(md5)
    if not link:
        raise NotInLibgen("not on libgen.li")
    return (f"https://{host}/{link}", f"https://{host}/", "libgen.li",
            extension(row, link))


class Anna:
    """CloakBrowser or FlareSolverr transport for Anna's Archive pages and searches."""

    def __init__(self, args):
        self.args = args
        self.fs = args.flaresolverr
        self.session = "anna-archive"
        self.session_ready = False
        if self.fs:
            atexit.register(self.close)

    def search_html(self, url):
        if self.fs:
            data = self.fs_get(url, seconds=self.args.verify_wait)
            content = data["solution"]["response"]
            if captcha_ddg(content):
                raise Blocked("DDoS-Guard: manual captcha (FlareSolverr cannot solve it)")
            if challenge_page(content):
                raise Blocked("DDoS-Guard check not passed")
            return content
        return cloak_page(self, url, self.args.out)

    def fs_get(self, url, seconds=180, wait=None):
        if not self.session_ready:
            try:
                fs_call(self.fs, "sessions.destroy", session=self.session)
            except Exception:
                pass
            fs_call(self.fs, "sessions.create", session=self.session)
            self.session_ready = True
        extra = {"waitInSeconds": wait} if wait else {}
        return fs_call(self.fs, "request.get", url=url, maxTimeout=min(seconds * 1000, 120000),
                       session=self.session, **extra)

    def close(self):
        if self.fs and self.session_ready:
            try:
                fs_call(self.fs, "sessions.destroy", session=self.session)
            except Exception:
                pass
            self.session_ready = False


def cloak_page(anna, url, out):
    """Fetch a page with CloakBrowser and return its HTML."""
    fd, name = tempfile.mkstemp(prefix=".search.", suffix=".json", dir=str(out))
    os.close(fd)
    tmp = Path(name)
    try:
        env = os.environ.copy()
        env["CLOAKBROWSER_SUPPRESS_FONT_WARNING"] = "1"
        env["CLOAKBROWSER_AUTO_UPDATE"] = "false"
        wait_seconds = max(1, int(anna.args.verify_wait))
        proc = subprocess.run(
            [NODE, str(CLOAK_HELPER), url, str(tmp), str(CLOAK_PROFILE),
             "page", str(wait_seconds)],
            stdout=subprocess.DEVNULL, stderr=None,
            timeout=max(90, wait_seconds + 30), env=env)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise NotAvailable(
                f"CloakBrowser: exit {proc.returncode}; "
                f"see {out / 'cloak-progress.log'}")
        data = json.loads(tmp.read_text(encoding="utf-8"))
        if data.get("error"):
            raise NotAvailable(f"CloakBrowser: {data['error']}")
        if data.get("blocked"):
            raise Blocked("DDoS-Guard: manual captcha even with CloakBrowser")
        if data.get("challenge"):
            raise Blocked("DDoS-Guard challenge not completed")
        content = data.get("html") or ""
        if not content.strip():
            raise NotAvailable(f"CloakBrowser: {data.get('note') or 'empty page'}")
        return content
    except subprocess.TimeoutExpired:
        raise NotAvailable("CloakBrowser: timeout")
    finally:
        tmp.unlink(missing_ok=True)


def _resolve_anna_via_fs(anna, row, md5):
    last_error = None
    for index in range(anna.args.server_attempts):
        url = f"{BASE}/slow_download/{md5}/0/{index}"
        try:
            data = anna.fs_get(url)
            content = data["solution"]["response"]
            if captcha_ddg(content):
                raise Blocked("DDoS-Guard: manual captcha (FlareSolverr cannot solve it)")
            link = link_from_html(content)
            reloads = 0
            for _ in range(4):
                if link:
                    break
                if re.search(r"daily\s+(download\s+)?limit|too many requests", content, re.I):
                    raise LimitReached()
                wait_seconds = countdown_from_html(content)
                if wait_seconds:
                    time.sleep(wait_seconds + 2)
                elif reloads == 0:
                    reloads = 1
                    time.sleep(5)
                else:
                    break
                data = anna.fs_get(url)
                content = data["solution"]["response"]
                if captcha_ddg(content):
                    raise Blocked("DDoS-Guard: manual captcha (FlareSolverr cannot solve it)")
                link = link_from_html(content)
            if not link:
                final_url = ((data.get("solution") or {}).get("url") or "")
                if "/md5/" in final_url:
                    raise NoPartner("no Slow Partner download available")
                last_error = "no link on the page"
                text = visible_text(content)
                marker = text.find("Slow Partner")
                print("    anna:", text[marker:marker + 220] if marker >= 0 else text[:220], flush=True)
                continue
            ext = extension(row, link)
            if ext == "bin":
                ext = extension(row)
            return link, None, "anna", ext
        except (LimitReached, Blocked, NoPartner):
            raise
        except Exception as error:
            last_error = str(error)
    raise NotAvailable(last_error or "no server available")


def _resolve_anna_via_cloak(anna, row, md5, out):
    """Resolve an Anna's Archive link with CloakBrowser, which gets past DDoS-Guard."""
    last_error = None
    for index in range(anna.args.server_attempts):
        url = f"{BASE}/slow_download/{md5}/0/{index}"
        fd, name = tempfile.mkstemp(prefix=f".{md5}.", suffix=".json", dir=str(out))
        os.close(fd)
        tmp = Path(name)
        try:
            env = os.environ.copy()
            env["CLOAKBROWSER_SUPPRESS_FONT_WARNING"] = "1"
            env["CLOAKBROWSER_AUTO_UPDATE"] = "false"
            proc = subprocess.run(
                [NODE, str(CLOAK_HELPER), url, str(tmp), str(CLOAK_PROFILE)],
                stdout=subprocess.DEVNULL, stderr=None, timeout=300, env=env)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise NotAvailable(
                    f"CloakBrowser: exit {proc.returncode}; "
                    f"see {out / 'cloak-progress.log'}")
            data = json.loads(tmp.read_text(encoding="utf-8"))
            if data.get("error"):
                raise NotAvailable(f"CloakBrowser: {data['error']}")
            if data.get("blocked"):
                raise Blocked("DDoS-Guard: manual captcha even with CloakBrowser")
            note = data.get("note") or ""
            if "daily limit" in note.lower():
                raise LimitReached(note)
            link = (data.get("link") or "").strip()
            redirected = (bool(data.get("redirected"))
                          or "/md5/" in (data.get("finalUrl") or ""))
            if not link and redirected:
                raise NoPartner(
                    note if "Slow Partner" in note
                    else "no Slow Partner download available")
            if not link:
                last_error = note or "no link on the page"
                snippet = data.get("snippet") or data.get("text") or ""
                print("    anna:", snippet[:300], flush=True)
                continue
            ext = extension(row, link)
            if ext == "bin":
                ext = extension(row)
            return link, None, "anna-cloak", ext
        except (LimitReached, Blocked, NoPartner):
            raise
        except subprocess.TimeoutExpired:
            last_error = "CloakBrowser: timeout"
        except Exception as error:
            last_error = str(error)
        finally:
            tmp.unlink(missing_ok=True)
    raise NotAvailable(last_error or "no server available")


def resolve_from_anna(anna, row, md5, out):
    if anna.fs:
        return _resolve_anna_via_fs(anna, row, md5)
    return _resolve_anna_via_cloak(anna, row, md5, out)


def resolve_book(anna, row, md5, out):
    if anna.args.anna_only:
        return resolve_from_anna(anna, row, md5, out)
    try:
        return resolve_from_libgen(row, md5)
    except NotInLibgen:
        if anna.args.libgen_only:
            raise
    print("    not on libgen, falling back to Anna's Archive", flush=True)
    try:
        return resolve_from_anna(anna, row, md5, out)
    except NotAvailable as error:
        raise NotAvailable(f"not on Libgen.li and {error}") from error


def download_book(anna, row, md5, out):
    link, referer, source, ext = resolve_book(anna, row, md5, out)
    destination = out / file_name(row, ext)
    if anna.args.links_only:
        return destination, link, 0, source, False
    partial = out / f".{md5}.part"
    size = download(link, partial, md5, referer=referer)
    if ext == "bin":
        ext = sniff_format(partial) or "bin"
        destination = out / file_name(row, ext)
    os.replace(partial, destination)
    return destination, link, size, source, True


class Aria2Job:
    """A resolved book whose download is running on Aria2."""

    def __init__(self, number, row, md5, out, link, referer, source, ext, entry):
        self.number = number
        self.row = row
        self.md5 = md5
        self.out = out
        self.link = link
        self.referer = referer
        self.source = source
        self.ext = ext
        self.entry = entry
        self.gid = ""
        self.staging = None
        self.control = None
        self.partial = out / f".{md5}.part"
        self.started_at = 0.0
        self.last_notice = 0.0
        self.retry_count = 0
        self.retry_at = 0.0

    def start(self):
        self.gid, self.staging, self.control = aria2_start_download(
            self.md5, self.link, self.referer)
        self.started_at = time.time()
        self.last_notice = self.started_at
        return self.gid

    def cancel(self):
        if self.gid:
            aria2_cancel(self.gid, self.staging, self.control)
        else:
            aria2_cleanup(self.staging, self.control)
        self.partial.unlink(missing_ok=True)


def finish_aria2_job(job):
    """Verify an Aria2 download and move it to its final name."""
    staging = job.staging
    if not staging or not staging.exists() or staging.stat().st_size == 0:
        raise NotAvailable("Aria2: downloaded file is missing")
    size = staging.stat().st_size
    if MAX_BYTES and size > MAX_BYTES:
        raise NotAvailable(f"file too large ({size / 1048576:.1f} MB), skipped")
    digest = md5_digest(staging)
    if digest != job.md5:
        raise NotAvailable(f"Aria2: md5 mismatch ({digest})")
    ext = job.ext
    if ext == "bin":
        ext = sniff_format(staging) or "bin"
    destination = job.out / file_name(job.row, ext)
    try:
        os.replace(staging, job.partial)
    except OSError:
        shutil.move(str(staging), str(job.partial))
    if job.control:
        job.control.unlink(missing_ok=True)
    os.replace(job.partial, destination)
    return destination, size


def stop_aria2_downloads():
    """Stop Aria2 downloads started by this script (used on interruption)."""
    if not ARIA2:
        return
    fields = ["gid", "files"]
    entries = []
    for method, params in (("aria2.tellActive", [fields]),
                           ("aria2.tellWaiting", [0, 1000, fields])):
        try:
            entries.extend(aria2_call(method, params) or [])
        except NotAvailable:
            return
    host_dir = ARIA2["host_dir"]
    for entry in entries:
        for file in entry.get("files") or []:
            name = Path(file.get("path") or "").name
            if not name.endswith(".part") or not MD5.match(name[:-5]):
                continue
            for method in ("aria2.forceRemove", "aria2.removeDownloadResult"):
                try:
                    aria2_call(method, [entry["gid"]])
                except NotAvailable:
                    pass
            (host_dir / name).unlink(missing_ok=True)
            Path(str(host_dir / name) + ".aria2").unlink(missing_ok=True)
            break
    # Also remove finished-but-unverified staging files left by Ctrl+C.
    for path in host_dir.glob("*.part"):
        if MD5.match(path.stem):
            aria2_cleanup(path, Path(str(path) + ".aria2"))


def resolved(link, referer, source, ext):
    """Build the outcome of a successfully resolved download link."""
    return {"status": "resolved", "link": link, "referer": referer,
            "source": source, "ext": ext, "note": ""}


def resolve_anna_batch(anna, items, out):
    """Resolve several Anna's Archive links in one CloakBrowser session.

    `items` contains (row, md5, server_index) tuples. The helper opens the
    pages concurrently in a single browser, so Anna's Archive countdowns are
    waited out in parallel instead of one after another.
    """
    requests = [
        {"id": md5,
         "url": f"{BASE}/slow_download/{md5}/0/{index}"}
        for row, md5, index in items
    ]
    req_fd, req_name = tempfile.mkstemp(
        prefix=".anna-batch-", suffix="-requests.json", dir=str(out))
    os.close(req_fd)
    res_fd, res_name = tempfile.mkstemp(
        prefix=".anna-batch-", suffix="-results.json", dir=str(out))
    os.close(res_fd)
    req_path, res_path = Path(req_name), Path(res_name)
    try:
        req_path.write_text(json.dumps(requests), encoding="utf-8")
        env = os.environ.copy()
        env["CLOAKBROWSER_SUPPRESS_FONT_WARNING"] = "1"
        env["CLOAKBROWSER_AUTO_UPDATE"] = "false"
        wait_seconds = max(1, int(anna.args.verify_wait))
        proc = subprocess.run(
            [NODE, str(CLOAK_HELPER), "--batch", str(req_path), str(res_path),
             str(CLOAK_PROFILE), str(len(requests)), str(wait_seconds)],
            stdout=subprocess.DEVNULL, stderr=None,
            timeout=max(300, wait_seconds + 600), env=env)
        if not res_path.exists() or res_path.stat().st_size == 0:
            raise NotAvailable(
                f"CloakBrowser: exit {proc.returncode}; "
                f"see {out / 'cloak-progress.log'}")
        data = json.loads(res_path.read_text(encoding="utf-8"))
        if data.get("error"):
            message = str(data["error"])
            if "session limit" in message.lower():
                # Another CloakBrowser session is still holding the seat; keep
                # these books pending instead of marking them unavailable.
                raise Blocked(f"CloakBrowser: {message}")
            raise NotAvailable(f"CloakBrowser: {message}")
        found = {entry.get("id"): entry for entry in data.get("results") or []}
        batch = {}
        for row, md5, index in items:
            entry = found.get(md5)
            if not entry:
                batch[md5] = {
                    "status": "unavailable",
                    "note": "CloakBrowser: missing result for this page",
                }
                continue
            note = entry.get("note") or ""
            if entry.get("link"):
                ext = extension(row, entry["link"])
                if ext == "bin":
                    ext = extension(row)
                batch[md5] = {
                    "status": "resolved",
                    "note": "",
                    "data": (entry["link"], None, "anna-cloak", ext),
                }
            elif entry.get("blocked") or data.get("blocked"):
                batch[md5] = {
                    "status": "blocked",
                    "note": note or "DDoS-Guard: manual captcha even with CloakBrowser",
                }
            elif "daily limit" in note.lower() or data.get("limit"):
                batch[md5] = {"status": "limit", "note": note or "Daily limit"}
            elif entry.get("redirected"):
                batch[md5] = {
                    "status": "nopartner",
                    "note": note or "no Slow Partner download available",
                }
            else:
                batch[md5] = {
                    "status": "unavailable",
                    "note": note or "no link on the page",
                }
        return batch
    except subprocess.TimeoutExpired:
        raise NotAvailable("CloakBrowser: batch timeout")
    finally:
        req_path.unlink(missing_ok=True)
        res_path.unlink(missing_ok=True)


def resolve_entries(anna, entries, out):
    """Resolve a batch of (number, row) entries, overlapping Anna's waits.

    Libgen.li is tried for every entry first. The remaining pages are resolved
    by `resolve_anna_batch`, which waits on their countdowns concurrently.
    Returns (outcomes, fatal), where fatal is "blocked" or "limit" when the
    whole batch must stop.
    """
    outcomes = []
    anna_items = []
    for number, row in entries:
        md5 = manifest_md5(row)
        item = {
            "number": number,
            "row": row,
            "md5": md5,
            "entry": {
                "md5": md5,
                "title": field(row, "title"),
                "when": datetime.now().isoformat(timespec="seconds"),
            },
            "status": "unavailable",
            "note": "",
        }
        outcomes.append(item)
        if not MD5.match(md5):
            item["note"] = f"invalid md5: {md5!r}"
            continue
        if anna.args.anna_only:
            anna_items.append(item)
            continue
        try:
            item.update(resolved(*resolve_from_libgen(row, md5)))
        except NotInLibgen:
            if anna.args.libgen_only:
                item["status"] = "missing_libgen"
            else:
                anna_items.append(item)
        except NotAvailable as error:
            item["note"] = str(error)
        except Exception as error:
            item["note"] = f"resolution failed: {error}"

    if not anna_items:
        return outcomes, None

    if anna.fs:
        for item in anna_items:
            try:
                item.update(resolved(*resolve_from_anna(
                    anna, item["row"], item["md5"], out)))
            except LimitReached as error:
                item.update(status="limit", note=str(error))
                return outcomes, "limit"
            except Blocked as error:
                item.update(status="blocked", note=str(error))
                return outcomes, "blocked"
            except NotAvailable as error:
                item.update(status="unavailable", note=str(error))
            except Exception as error:
                item.update(status="unavailable",
                            note=f"resolution failed: {error}")
        return outcomes, None

    pending = anna_items
    for index in range(anna.args.server_attempts):
        if not pending:
            break
        try:
            batch = resolve_anna_batch(
                anna,
                [(item["row"], item["md5"], index) for item in pending],
                out)
        except (Blocked, LimitReached) as error:
            fatal = "blocked" if isinstance(error, Blocked) else "limit"
            for item in pending:
                item.update(status=fatal, note=str(error))
            return outcomes, fatal
        except NotAvailable as error:
            for item in pending:
                item.update(status="unavailable", note=str(error))
            return outcomes, None

        retry = []
        fatal = None
        for item in pending:
            outcome = batch[item["md5"]]
            if outcome["status"] == "resolved":
                item.update(resolved(*outcome["data"]))
            elif outcome["status"] in ("blocked", "limit"):
                item.update(status=outcome["status"], note=outcome["note"])
                fatal = outcome["status"]
            elif outcome["status"] == "nopartner":
                item.update(status="unavailable",
                            note=outcome["note"])
            elif index + 1 < anna.args.server_attempts:
                retry.append(item)
            else:
                item.update(status="unavailable", note=outcome["note"])
        if fatal:
            for item in retry:
                item.update(status=fatal)
            return outcomes, fatal
        pending = retry
    return outcomes, None


def run_aria2_pipeline(anna, queue, rows, args, state, state_path, result):
    """Resolve links in batches and let Aria2 download them in parallel."""
    pending = {}
    prepared = []
    index = 0
    stopped = False
    total = len(rows)
    # FlareSolverr handles one request at a time, and Libgen-only runs have no
    # countdown to overlap: resolve those one by one as before.
    batch_limit = 1 if (anna.fs or args.libgen_only) else args.resolve_parallel
    retry_queue = []
    rate_limited_until = 0.0

    def record(job, status, **extra):
        job.entry.update(status=status, **extra)
        if status == "ok":
            job.entry.pop("retry_at", None)
        state[job.md5] = job.entry
        save_state(state_path, state)

    def fail(job, message):
        record(job, "unavailable", note=message)
        print(f"    not downloaded [{job.number}]: {message}", flush=True)
        result["failed"] += 1
        job.cancel()

    def retry_later(job, message):
        nonlocal rate_limited_until
        if job.retry_count >= args.retry_429:
            fail(job, f"{message} (after {job.retry_count} retries)")
            return
        job.retry_count += 1
        delay = min(args.retry_429_wait * (2 ** (job.retry_count - 1)), 900)
        job.retry_at = time.time() + delay
        # Do not start other downloads while the server is rate-limiting us.
        rate_limited_until = max(rate_limited_until, job.retry_at)
        job.entry.pop("gid", None)
        job.entry.update(
            status="retry429",
            note=(f"Aria2: 429; retry {job.retry_count}/{args.retry_429} "
                  f"in {delay:.0f}s"),
            retry_at=datetime.fromtimestamp(job.retry_at).isoformat(
                timespec="seconds"),
            retry_count=job.retry_count,
        )
        state[job.md5] = job.entry
        save_state(state_path, state)
        print(f"    aria2 [{job.number}]: 429, retry {job.retry_count}/"
              f"{args.retry_429} in {delay:.0f}s", flush=True)
        job.cancel()
        retry_queue.append(job)

    def promote_retries():
        if stopped or not retry_queue:
            return
        now = time.time()
        due, waiting = [], []
        for job in retry_queue:
            (due if job.retry_at <= now else waiting).append(job)
        retry_queue[:] = waiting
        prepared[0:0] = due

    def start_prepared():
        nonlocal stopped
        promote_retries()
        if time.time() < rate_limited_until:
            return
        while prepared and len(pending) < args.parallel and not stopped:
            job = prepared.pop(0)
            try:
                gid = job.start()
            except NotAvailable as error:
                job.entry.update(status="unavailable", note=f"Aria2: {error}")
                state[job.md5] = job.entry
                save_state(state_path, state)
                print(f"\nAria2: {error}; stopping.", flush=True)
                print("Run the script again when Aria2 is available.", flush=True)
                stopped = True
                break
            note = (f"retry 429 {job.retry_count}/{args.retry_429}"
                    if job.retry_count else "")
            job.entry.pop("retry_at", None)
            job.entry.update(status="downloading", source=job.source,
                             link=job.link, gid=gid, note=note)
            state[job.md5] = job.entry
            save_state(state_path, state)
            pending[gid] = job
            print(f"    aria2: started [{job.number}] (gid {gid}, "
                  f"{len(pending)} active)", flush=True)
            if args.pause:
                time.sleep(args.pause)

    def handle_outcomes(outcomes):
        nonlocal stopped
        for item in outcomes:
            entry = item["entry"]
            if item["status"] == "resolved":
                print(f"    link ready [{item['number']}] ({item['source']})",
                      flush=True)
                prepared.append(Aria2Job(
                    item["number"], item["row"], item["md5"], args.out,
                    item["link"], item["referer"], item["source"],
                    item["ext"], entry))
            elif item["status"] == "missing_libgen":
                entry["status"] = "missing_libgen"
                state[item["md5"]] = entry
                save_state(state_path, state)
                print(f"    not on libgen [{item['number']}], left for the "
                      f"second pass", flush=True)
                result["missing_libgen"] += 1
            elif item["status"] == "limit":
                entry.update(status="limit", note=item["note"])
                state[item["md5"]] = entry
                save_state(state_path, state)
                print(f"    download limit reached [{item['number']}]: stopping.",
                      flush=True)
                print("Run the script again later: it will resume from here.",
                      flush=True)
                stopped = True
            elif item["status"] == "blocked":
                entry.update(status="blocked", note=item["note"])
                state[item["md5"]] = entry
                save_state(state_path, state)
                print(f"    blocked [{item['number']}] ({item['note']}): "
                      f"stopping.", flush=True)
                print("Complete the browser check, then run the script again.",
                      flush=True)
                stopped = True
            else:
                entry.update(status="unavailable", note=item["note"])
                state[item["md5"]] = entry
                save_state(state_path, state)
                print(f"    not downloaded [{item['number']}] ({item['note']})",
                      flush=True)
                result["failed"] += 1

    while pending or (not stopped and (index < len(queue) or prepared
                                        or retry_queue)):
        for gid, job in list(pending.items()):
            try:
                status_info = aria2_call("aria2.tellStatus", [gid, ARIA2_FIELDS])
            except NotAvailable as error:
                if "not found" in str(error).lower():
                    # Aria2 was restarted or lost the download: retry it later.
                    record(job, "unavailable", note=f"Aria2: {error}")
                    print(f"    aria2 [{job.number}]: download lost, will retry later",
                          flush=True)
                    job.cancel()
                    del pending[gid]
                    continue
                raise
            status = status_info.get("status")
            total_bytes = int(status_info.get("totalLength") or 0)
            if MAX_BYTES and total_bytes and total_bytes > MAX_BYTES:
                fail(job, f"file too large ({total_bytes / 1048576:.1f} MB), skipped")
                del pending[gid]
                continue
            if status == "complete":
                try:
                    destination, size = finish_aria2_job(job)
                except (NotAvailable, OSError) as error:
                    fail(job, str(error))
                else:
                    record(job, "ok", file=destination.name, bytes=size,
                           link=job.link, source=job.source, md5_verified=True,
                           note="")
                    result["ok"] += 1
                    result["bytes"] += size
                    print(f"    ok [{job.number}/{total}] "
                          f"{field(job.row, 'title')[:60]}: "
                          f"{size / 1048576:.1f} MB, md5 verified, {job.source}",
                          flush=True)
                del pending[gid]
                continue
            if status in ("error", "removed"):
                error = status_info.get("errorMessage") or f"status {status}"
                del pending[gid]
                if args.retry_429 and RATE_LIMIT.search(error):
                    retry_later(job, f"Aria2: {error}")
                else:
                    fail(job, f"Aria2: {error}")
                continue
            if args.aria2_timeout and time.time() - job.started_at > args.aria2_timeout:
                fail(job, f"Aria2: timed out after {args.aria2_timeout}s")
                del pending[gid]
                continue
            now = time.time()
            if now - job.last_notice >= 10:
                completed = int(status_info.get("completedLength") or 0)
                speed = int(status_info.get("downloadSpeed") or 0)
                print(f"    aria2 [{job.number}]: {completed / 1048576:.1f}/"
                      f"{total_bytes / 1048576:.1f} MB ({speed / 1024:.0f} KB/s)",
                      flush=True)
                job.last_notice = now

        start_prepared()

        if (not stopped and index < len(queue)
                and len(prepared) < args.resolve_parallel):
            count = min(args.resolve_parallel - len(prepared),
                        batch_limit, len(queue) - index)
            batch = queue[index:index + count]
            index += count
            for number, row in batch:
                print(f"[{number}/{total}] {field(row, 'title')[:60]}",
                      flush=True)
            try:
                outcomes, _fatal = resolve_entries(anna, batch, args.out)
            except Exception as error:
                # An unexpected resolver failure must not lose the queue.
                print(f"resolution failed ({error})", flush=True)
                for number, row in batch:
                    md5 = manifest_md5(row)
                    entry = state.get(md5) or {
                        "md5": md5, "title": field(row, "title"),
                        "when": datetime.now().isoformat(timespec="seconds"),
                    }
                    entry.update(status="unavailable",
                                 note=f"resolution failed: {error}")
                    state[md5] = entry
                    save_state(state_path, state)
                    result["failed"] += 1
            else:
                handle_outcomes(outcomes)
                start_prepared()

        if pending:
            time.sleep(2)
        elif retry_queue and not stopped:
            next_retry = min(job.retry_at for job in retry_queue)
            time.sleep(max(0.5, min(5.0, next_retry - time.time())))
        elif not stopped and rate_limited_until > time.time():
            time.sleep(max(0.5, min(5.0, rate_limited_until - time.time())))
        elif not stopped:
            time.sleep(args.pause)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", type=Path, default=None,
                        help=f"manifest file to read (default: {DEFAULT_CSV})")
    parser.add_argument("--wishlist", type=Path, default=None, metavar="PATH",
                        help="CSV/TSV/TXT list of titles, authors and ISBNs to resolve first")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help="destination directory (default: %(default)s)")
    parser.add_argument("--from", dest="start_from", type=int, default=1, metavar="N",
                        help="start from manifest row N (1 = first)")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help="download at most N files (0 = all)")
    parser.add_argument("--pause", type=float, default=3, metavar="SEC",
                        help="pause between books and wishlist searches")
    parser.add_argument("--server-attempts", type=int, default=3, metavar="N",
                        help="how many Slow Partner Servers to try on Anna's Archive")
    parser.add_argument("--verify-wait", type=int, default=300, metavar="SEC",
                        help="maximum time for CloakBrowser to get past DDoS-Guard")
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--anna-only", action="store_true",
                              help="use only Anna's Archive")
    source_group.add_argument("--libgen-only", action="store_true",
                              help="use only Libgen.li; missing books stay pending for a second pass")
    parser.add_argument("--links-only", action="store_true",
                        help="extract links without downloading")
    parser.add_argument("--retry", action="store_true",
                        help="retry books that already failed (and unresolved wishlist entries)")
    parser.add_argument("--retry-429", type=int, default=3, metavar="N",
                        help="retry a download that gets HTTP 429 (default 3; 0 = no retry)")
    parser.add_argument("--retry-429-wait", type=float, default=60, metavar="SEC",
                        help="initial 429 backoff, doubled at each retry (default 60)")
    parser.add_argument("--resolve-only", action="store_true",
                        help="resolve --wishlist and write the manifest without downloading")
    parser.add_argument("--refresh-search", action="store_true",
                        help="search again even if a wishlist entry is already cached")
    parser.add_argument("--flaresolverr", metavar="URL", default=None,
                        help="use FlareSolverr instead of CloakBrowser (e.g. http://127.0.0.1:8191)")
    parser.add_argument("--cloakbrowser", action="store_true",
                        help="use CloakBrowser (default); cannot be combined with --flaresolverr")
    parser.add_argument("--aria2", metavar="URL", default=None,
                        help="download with Aria2 over JSON-RPC (e.g. http://127.0.0.1:6800/jsonrpc)")
    parser.add_argument("--aria2-secret", default=None,
                        help="Aria2 RPC secret; defaults to ARIA2_RPC_SECRET or the .env file")
    parser.add_argument("--aria2-secret-file", type=Path,
                        default=env_path("ARIA2_SECRET_FILE", default_aria2_secret_file()),
                        help=".env file from which to read ARIA2_RPC_SECRET (default: %(default)s)")
    parser.add_argument("--aria2-dir", type=Path,
                        default=env_path("ARIA2_DIR", default_aria2_dir()),
                        help="host directory mapped to /downloads in the Aria2 container (default: %(default)s)")
    parser.add_argument("--aria2-container-dir",
                        default=os.environ.get("ARIA2_CONTAINER_DIR") or "/downloads",
                        help="download directory as seen by Aria2 inside the container")
    parser.add_argument("--aria2-timeout", type=int, default=7200, metavar="SEC",
                        help="overall timeout for an Aria2 download (0 = none)")
    parser.add_argument("--parallel", "--parallelo", dest="parallel",
                        type=int, default=3, metavar="N",
                        help="keep up to N Aria2 downloads in flight (default 3)")
    parser.add_argument("--resolve-parallel", type=int, default=None, metavar="N",
                        help="wait for up to N Anna's Archive countdowns at the same time "
                             "(default: same as --parallel)")
    parser.add_argument("--max-size-mb", type=int, default=0, metavar="MB",
                        help="skip files larger than N MB (0 = no limit)")
    args = parser.parse_args()

    if args.flaresolverr and args.cloakbrowser:
        parser.error("choose --flaresolverr or --cloakbrowser, not both")
    if args.start_from < 1 or args.limit < 0 or args.server_attempts < 1:
        parser.error("--from and --server-attempts must be positive, --limit non-negative")
    if args.parallel < 1:
        parser.error("--parallel must be positive")
    if args.resolve_parallel is None:
        args.resolve_parallel = args.parallel
    if args.resolve_parallel < 1:
        parser.error("--resolve-parallel must be positive")
    if args.max_size_mb < 0 or args.aria2_timeout < 0:
        parser.error("--max-size-mb and --aria2-timeout cannot be negative")
    if args.retry_429 < 0 or args.retry_429_wait < 0:
        parser.error("--retry-429 and --retry-429-wait cannot be negative")
    if args.retry_429 and args.retry_429_wait <= 0:
        parser.error("--retry-429-wait must be positive when --retry-429 is enabled")
    if args.pause < 0:
        parser.error("--pause cannot be negative")
    if args.resolve_only and not args.wishlist:
        parser.error("--resolve-only requires --wishlist")
    if args.refresh_search and not args.wishlist:
        parser.error("--refresh-search requires --wishlist")
    if args.wishlist and not args.wishlist.is_file():
        parser.error(f"wishlist not found: {args.wishlist}")

    global ARIA2, MAX_BYTES
    MAX_BYTES = args.max_size_mb * 1024 * 1024

    csv_path = args.csv or (None if args.wishlist else DEFAULT_CSV)
    if csv_path is not None and not csv_path.is_file():
        parser.error(f"manifest not found: {csv_path}")
    wishlist_entries = read_wishlist(args.wishlist) if args.wishlist else []
    if args.wishlist and not wishlist_entries:
        parser.error(f"no usable entries in wishlist: {args.wishlist}")

    try:
        args.out.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        parser.error(f"cannot create destination directory {args.out}: {error}")
    anna = Anna(args)
    wishlist_rows = []
    if args.wishlist:
        cache_path = args.out / RESOLVED_FILE
        cache = load_resolved(cache_path)
        print(f"Resolving {len(wishlist_entries)} wishlist entries...", flush=True)
        try:
            outcomes = resolve_wishlist(
                anna, wishlist_entries, cache, cache_path, args)
        except KeyboardInterrupt:
            print("\nInterrupted during wishlist resolution: "
                  "resolved entries are cached, run again to continue.")
            return
        (resolved_path, unresolved_path,
         resolved_count, unresolved_count) = write_wishlist_reports(args.out, outcomes)
        wishlist_rows = wishlist_manifest_rows(outcomes)
        print(f"Wishlist: {resolved_count} resolved, {unresolved_count} unresolved.")
        print(f"Manifest: {resolved_path}")
        if unresolved_count:
            print(f"Unresolved: {unresolved_path}")
        if args.resolve_only:
            return

    rows = []
    if csv_path is not None:
        rows.extend(read_manifest(csv_path))
    rows.extend(wishlist_rows)
    if not rows:
        if args.wishlist:
            print("Nothing to download: no wishlist entry was resolved.")
        else:
            print("Nothing to do: the manifest is empty.")
        return

    state_path = args.out / STATE_FILE
    state = load_state(state_path)

    def is_pending(row):
        md5 = manifest_md5(row)
        entry = state.get(md5, {})
        if args.retry:
            return entry.get("status") not in {"ok", "link"}
        if entry.get("status") == "link":
            return False
        if entry.get("status") == "ok":
            return not (args.out / entry.get("file", "")).is_file()
        # "limit" is temporary (it resets daily): retry it.
        return entry.get("status") != "unavailable"

    queue = []
    seen = set()
    for number, row in enumerate(rows[args.start_from - 1:], args.start_from):
        if not is_pending(row):
            continue
        md5 = manifest_md5(row)
        if md5 in seen:
            continue
        seen.add(md5)
        queue.append((number, row))
    if args.limit:
        queue = queue[:args.limit]
    if not queue:
        print("Nothing to do: every book is already downloaded.")
        return

    if args.aria2:
        secret = (args.aria2_secret or os.environ.get("ARIA2_RPC_SECRET")
                  or aria2_secret_from_file(args.aria2_secret_file))
        if not secret:
            parser.error("--aria2 requires --aria2-secret, ARIA2_RPC_SECRET or a .env file")
        aria2_url = args.aria2.rstrip("/")
        if not aria2_url.endswith("/jsonrpc"):
            aria2_url += "/jsonrpc"
        aria2_dir = args.aria2_dir.expanduser().resolve()
        aria2_dir.mkdir(parents=True, exist_ok=True)
        ARIA2 = {
            "url": aria2_url,
            "secret": secret,
            "host_dir": aria2_dir,
            "container_dir": args.aria2_container_dir,
            "timeout": args.aria2_timeout,
        }
        try:
            version = aria2_call("aria2.getVersion")
        except NotAvailable as error:
            parser.error(str(error))
        print(f"Aria2: version {version.get('version')} at {aria2_url}", flush=True)
        print(f"Aria2: up to {args.parallel} downloads in parallel", flush=True)
        if not (anna.fs or args.libgen_only):
            print(f"Anna's Archive: up to {args.resolve_parallel} countdowns "
                  f"in parallel", flush=True)
        try:
            options = aria2_call("aria2.getGlobalOption") or {}
            maximum = int(options.get("max-concurrent-downloads") or 0)
            if maximum and args.parallel > maximum:
                print(f"Aria2: max-concurrent-downloads={maximum}; "
                      f"extra downloads will wait in Aria2's queue.", flush=True)
        except (NotAvailable, ValueError):
            pass

    print(f"{len(queue)} books queued out of {len(rows)} rows. Destination: {args.out}")
    result = {"ok": 0, "links": 0, "failed": 0, "bytes": 0,
              "missing_libgen": 0}
    try:
        if ARIA2 and not args.links_only:
            try:
                run_aria2_pipeline(anna, queue, rows, args, state,
                                   state_path, result)
            except NotAvailable as error:
                print(f"\nAria2: {error}. Downloads already started remain in "
                      f"Aria2; run the script again when it is available.",
                      flush=True)
        else:
            for number, row in queue:
                md5 = manifest_md5(row)
                title = field(row, "title")[:60]
                print(f"[{number}/{len(rows)}] {title}", end=" ... ", flush=True)
                entry = {"md5": md5, "title": field(row, "title"),
                         "when": datetime.now().isoformat(timespec="seconds")}
                try:
                    if not MD5.match(md5):
                        raise NotAvailable(f"invalid md5: {md5!r}")
                    destination, url, size, source, md5_ok = download_book(
                        anna, row, md5, args.out)
                    if not size:
                        entry.update(status="link", link=url, source=source)
                        print(f"link ({source}) {url}")
                        result["links"] += 1
                    else:
                        entry.update(status="ok", file=destination.name, bytes=size,
                                     link=url, source=source, md5_verified=md5_ok)
                        if md5_ok:
                            print(f"ok ({size / 1_048_576:.1f} MB, md5 verified, {source})")
                        else:
                            print(f"ok ({size / 1_048_576:.1f} MB, {source} copy "
                                  f"without md5, format validated)")
                        result["ok"] += 1
                        result["bytes"] += size
                except NotInLibgen:
                    entry["status"] = "missing_libgen"
                    state[md5] = entry
                    save_state(state_path, state)
                    print("not on libgen, left for the second pass")
                    result["missing_libgen"] += 1
                    continue
                except LimitReached:
                    entry.update(status="limit")
                    state[md5] = entry
                    save_state(state_path, state)
                    print("download limit reached: stopping.")
                    print("Run the script again later: it will resume from here.")
                    break
                except Blocked as error:
                    entry.update(status="blocked", note=str(error))
                    state[md5] = entry
                    save_state(state_path, state)
                    print(f"blocked ({error}): stopping.")
                    print("Complete the browser check, then run the script again.")
                    break
                except NotAvailable as error:
                    entry.update(status="unavailable", note=str(error))
                    print(f"not downloaded ({error})")
                    result["failed"] += 1
                state[md5] = entry
                save_state(state_path, state)
                time.sleep(args.pause)
    except KeyboardInterrupt:
        if ARIA2 and not args.links_only:
            stop_aria2_downloads()
        print("\nInterrupted: state saved, run the script again to continue.")
    finally:
        anna.close()

    print(f"Done: {result['ok']} downloaded ({result['bytes'] / 1_048_576:.1f} MB), "
          f"{result['links']} links extracted, "
          f"{result['missing_libgen']} pending after libgen, "
          f"{result['failed']} unavailable. State: {state_path}")


if __name__ == "__main__":
    main()
