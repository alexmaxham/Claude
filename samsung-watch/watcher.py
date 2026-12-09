#!/usr/bin/env python3
"""Samsung Watch: finds new pages and images on samsung.com in every country.

Each run:
  1. Reads https://www.samsung.com/robots.txt for the list of country sitemaps.
  2. Walks every country's sitemap tree and records each page with its lastmod.
     Pages not seen before are new; pages whose lastmod moved are changed;
     pages that dropped out of a sitemap that was read in full are removed.
  3. Opens each country's home page, the new and changed pages, and a slice of
     pages never opened before, and collects every images.samsung.com picture
     on them. A picture is reported as new only when it turns up on a page that
     is itself new, or one opened on an earlier run. Pictures on pages opened for
     the first time are added quietly, so the backlog doesn't swamp the report.
  4. Writes the findings as JSON and Markdown, and posts a summary to a
     Discord or Slack webhook if SAMSUNG_WATCH_WEBHOOK is set.

The first run only builds the baseline and reports nothing.
Standard library only: python3 watcher.py --help
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

BASE = "https://www.samsung.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36 SamsungWatch/1.0"
)

IMAGE_HOSTS = ("images.samsung.com", "image-us.samsung.com")
IMAGE_RE = re.compile(
    r"(?:https?:)?//(?:images|image-us)\.samsung\.com/[^\s\"'<>()\\,]+?"
    r"\.(?:jpe?g|png|webp|gif|avif|svg|mp4|webm)",
    re.IGNORECASE,
)
# Scene7 paths without a file extension: /is/image/samsung/p6pim/uk/sm-s938bzkdeub/gallery/...
SCENE7_RE = re.compile(
    r"(?:https?:)?//images\.samsung\.com/is/image/samsung/[A-Za-z0-9_\-./%]+",
    re.IGNORECASE,
)

COUNTRY_NAMES = {
    "ae": "UAE", "ae_ar": "UAE (Arabic)", "africa_en": "Africa (English)", "africa_fr": "Africa (French)",
    "africa_pt": "Africa (Portuguese)", "al": "Albania", "ar": "Argentina", "at": "Austria", "au": "Australia",
    "az": "Azerbaijan", "ba": "Bosnia", "bd": "Bangladesh", "be": "Belgium", "be_fr": "Belgium (French)",
    "bg": "Bulgaria", "br": "Brazil", "ca": "Canada", "ca_fr": "Canada (French)", "ch": "Switzerland",
    "ch_fr": "Switzerland (French)", "cl": "Chile", "cn": "China", "co": "Colombia", "cz": "Czechia",
    "de": "Germany", "dk": "Denmark", "ee": "Estonia", "eg": "Egypt", "es": "Spain", "fi": "Finland",
    "fr": "France", "ge": "Georgia", "global": "Global", "gr": "Greece", "hk": "Hong Kong",
    "hk_en": "Hong Kong (English)", "hr": "Croatia", "hu": "Hungary", "id": "Indonesia", "ie": "Ireland",
    "il": "Israel", "in": "India", "iq_ar": "Iraq (Arabic)", "iq_ku": "Iraq (Kurdish)", "iran": "Iran",
    "it": "Italy", "jp": "Japan", "kz_kz": "Kazakhstan (Kazakh)", "kz_ru": "Kazakhstan (Russian)",
    "latin": "Latin America", "latin_en": "Caribbean", "levant": "Levant", "levant_ar": "Levant (Arabic)",
    "lb": "Lebanon", "lt": "Lithuania", "lv": "Latvia", "mk": "North Macedonia", "mm": "Myanmar",
    "mn": "Mongolia", "mx": "Mexico", "my": "Malaysia", "n_africa": "North Africa", "nl": "Netherlands",
    "no": "Norway", "nz": "New Zealand", "pe": "Peru", "ph": "Philippines", "pk": "Pakistan", "pl": "Poland",
    "ps": "Palestine", "pt": "Portugal", "py": "Paraguay", "ro": "Romania", "rs": "Serbia", "ru": "Russia",
    "sa": "Saudi Arabia", "sa_en": "Saudi Arabia (English)", "se": "Sweden", "sec": "Korea", "sg": "Singapore",
    "si": "Slovenia", "sk": "Slovakia", "th": "Thailand", "tr": "Turkey", "tw": "Taiwan", "ua": "Ukraine",
    "uk": "United Kingdom", "us": "United States", "uy": "Uruguay", "uz_ru": "Uzbekistan (Russian)",
    "uz_uz": "Uzbekistan (Uzbek)", "vn": "Vietnam", "za": "South Africa",
}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def log(*parts) -> None:
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


# ---------------------------------------------------------------- fetching --


class Fetcher:
    """Polite HTTP client: a few requests at a time, retries with backoff."""

    def __init__(self, workers: int, delay: float):
        self.sem = threading.Semaphore(workers)
        self.delay = delay
        self.requests = 0
        self.bytes = 0
        self.failures = 0
        self.last_status: dict[str, int] = {}
        self.lock = threading.Lock()

    def get(self, url: str, tries: int = 4, timeout: int = 90) -> str | None:
        for attempt in range(tries):
            with self.sem:
                try:
                    req = urllib.request.Request(
                        url,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Accept-Encoding": "gzip, deflate",
                            "Accept": "text/html,application/xml;q=0.9,*/*;q=0.8",
                            # Korea's site turns away requests with Accept but no Accept-Language.
                            "Accept-Language": "en-US,en;q=0.9",
                        },
                    )
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        raw = resp.read()
                        enc = (resp.headers.get("Content-Encoding") or "").lower()
                    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
                        raw = gzip.decompress(raw)
                    elif enc == "deflate":
                        raw = zlib.decompress(raw)
                    with self.lock:
                        self.requests += 1
                        self.bytes += len(raw)
                    if self.delay:
                        time.sleep(self.delay)
                    return raw.decode("utf-8", "replace")
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410, 403):
                        with self.lock:
                            self.failures += 1
                            self.last_status[url] = e.code
                        return None
                    err = f"HTTP {e.code}"
                except Exception as e:  # timeouts, resets
                    err = type(e).__name__
            wait = (2 ** attempt) * 3 + random.random() * 2
            log(f"  retry {attempt + 1}/{tries} in {wait:.0f}s: {url} ({err})")
            time.sleep(wait)
        with self.lock:
            self.failures += 1
        return None


# ------------------------------------------------------------------ robots --


class Robots:
    """Just enough of robots.txt (with * and $) for the User-agent: * group."""

    def __init__(self, text: str):
        self.rules: list[tuple[bool, re.Pattern, int]] = []
        self.sitemaps: list[str] = []
        in_star = False
        prev_was_agent = False
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "sitemap":
                self.sitemaps.append(value)
                continue
            if key == "user-agent":
                if not prev_was_agent:
                    in_star = False
                if value == "*":
                    in_star = True
                prev_was_agent = True
                continue
            prev_was_agent = False
            if in_star and key in ("allow", "disallow") and value:
                pattern = re.escape(value).replace(r"\*", ".*")
                if pattern.endswith(r"\$"):
                    pattern = pattern[:-2] + "$"
                self.rules.append((key == "allow", re.compile(pattern), len(value)))

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        best = None
        for allow, rx, length in self.rules:
            if rx.match(path) and (best is None or length > best[1] or (length == best[1] and allow)):
                best = (allow, length)
        return True if best is None else best[0]


# -------------------------------------------------------------------- state --

# Pages are stored by path ("/uk/smartphones/...") when they're on www.samsung.com, to keep
# the file small: there are about 3 million of them. Runs are referred to by their id.
SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    country TEXT NOT NULL,
    url TEXT NOT NULL,
    section TEXT NOT NULL,
    lastmod TEXT,
    sitemap INTEGER,
    first_run INTEGER NOT NULL,
    last_seen_run INTEGER NOT NULL,
    removed_run INTEGER,
    scanned_run INTEGER,
    PRIMARY KEY (country, url)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sitemaps (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS images (
    url TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    first_run INTEGER NOT NULL,
    first_page TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    baseline INTEGER NOT NULL DEFAULT 0,
    summary TEXT
);
"""


def short(url: str) -> str:
    return url[len(BASE):] if url.startswith(BASE + "/") else url


def full(key: str) -> str:
    return BASE + key if key.startswith("/") else key


def open_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


# ---------------------------------------------------------------- sitemaps --

LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.IGNORECASE)
URL_BLOCK_RE = re.compile(r"<url>(.*?)</url>", re.IGNORECASE | re.DOTALL)
SITEMAP_BLOCK_RE = re.compile(r"<sitemap>(.*?)</sitemap>", re.IGNORECASE | re.DOTALL)
LASTMOD_RE = re.compile(r"<lastmod>\s*([^<\s]+)", re.IGNORECASE)


def unescape(url: str) -> str:
    return url.replace("&amp;", "&").strip()


def country_of(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.strip("/")
    return path.split("/", 1)[0] if path else "global"


def section_of(url: str, country: str) -> str:
    rest = urllib.parse.urlsplit(url).path.strip("/").split("/")[1:]
    first = rest[0] if rest else ""
    if first in ("support", "business", "aboutsamsung", "offer", "offers", "explore", "news", "multistore"):
        return first
    return "consumer"


def walk_sitemap(fetcher: Fetcher, root: str, pages: dict, seen: set, read_ok: set, depth: int = 0) -> bool:
    """Collects url -> (lastmod, sitemap) into pages, and each sitemap file read
    in full into read_ok. Returns False if any part failed."""
    if root in seen or depth > 5:
        return True
    seen.add(root)
    text = fetcher.get(root)
    if text is None:
        code = fetcher.last_status.get(root)
        if code in (404, 410) and depth > 0:
            # A child sitemap the index lists but that doesn't exist: nothing to read, nothing lost.
            log(f"  sitemap missing ({code}): {root}")
            return True
        log(f"  sitemap failed{f' ({code})' if code else ''}: {root}")
        return False
    ok = True
    if "<sitemapindex" in text[:2000].lower():
        children = []
        for block in SITEMAP_BLOCK_RE.findall(text):
            m = LOC_RE.search(block)
            if m:
                children.append(unescape(m.group(1)))
        for child in children:
            ok = walk_sitemap(fetcher, child, pages, seen, read_ok, depth + 1) and ok
        return ok
    for block in URL_BLOCK_RE.findall(text):
        m = LOC_RE.search(block)
        if not m:
            continue
        lm = LASTMOD_RE.search(block)
        pages[unescape(m.group(1))] = (lm.group(1) if lm else None, root)
    read_ok.add(root)
    return ok


# ------------------------------------------------------------------ images --


def normalise_image(url: str) -> str | None:
    url = url.replace("\\/", "/").replace("&amp;", "&")
    if url.startswith("//"):
        url = "https:" + url
    parts = urllib.parse.urlsplit(url)
    if parts.hostname not in IMAGE_HOSTS:
        return None
    path = urllib.parse.unquote(parts.path).rstrip("/")
    # Drop Scene7 size presets and query strings; keep the asset itself.
    path = re.sub(r"/(?:\$[^/]*\$)$", "", path)
    if path.count("/") < 4 or path.endswith("/is/image/samsung"):
        return None
    return f"https://{parts.hostname}{path}"


def extract_images(html: str) -> set[str]:
    html = html.replace("\\/", "/").replace("\\u002F", "/")
    found = set()
    for rx in (IMAGE_RE, SCENE7_RE):
        for raw in rx.findall(html):
            img = normalise_image(raw)
            if img:
                found.add(img)
    # A Scene7 match can stop at a folder ("…/galaxy-z-flip7") when the file name follows
    # in another form; drop anything that is only a folder of another match.
    folders = {u.rsplit("/", 1)[0] for u in found}
    return {u for u in found if u not in folders}


# --------------------------------------------------------------------- run --


def discover_countries(fetcher: Fetcher, only: list[str] | None) -> tuple[Robots, dict[str, list[str]]]:
    text = fetcher.get(f"{BASE}/robots.txt")
    if not text:
        raise SystemExit("Could not read robots.txt")
    robots = Robots(text)
    countries: dict[str, list[str]] = {}
    for sm in robots.sitemaps:
        if not sm.startswith(BASE) or urllib.parse.urlsplit(sm).path == "/sitemap.xml":
            continue
        countries.setdefault(country_of(sm), []).append(sm)
    if only:
        countries = {c: v for c, v in countries.items() if c in only}
    return robots, countries


def run(args) -> dict:
    started = now_iso()
    fetcher = Fetcher(args.workers, args.delay)
    db = open_db(args.db)
    db_lock = threading.Lock()
    baseline = db.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0 or args.baseline
    cur = db.execute("INSERT INTO runs(started_at, baseline) VALUES (?, ?)", (started, int(baseline)))
    run_id = cur.lastrowid
    db.commit()
    log(f"Run {run_id} {'(baseline: nothing will be reported)' if baseline else ''}")

    robots, countries = discover_countries(fetcher, args.countries)
    log(f"{len(countries)} country sitemaps: {', '.join(sorted(countries))}")

    new_pages, changed_pages, removed_pages = [], [], []
    to_scan: dict[str, list[tuple[int, str]]] = {}  # country -> [(priority, url)]
    country_stats = {}

    def do_country(country: str):
        pages: dict[str, tuple[str | None, str]] = {}
        seen: set[str] = set()
        read_ok: set[str] = set()
        ok = True
        for sm in countries[country]:
            ok = walk_sitemap(fetcher, sm, pages, seen, read_ok) and ok
        return country, pages, read_ok, ok

    with cf.ThreadPoolExecutor(max_workers=max(2, args.workers // 2)) as pool:
        for country, pages, read_ok, ok in pool.map(do_country, sorted(countries)):
            pages = {u: v for u, v in pages.items() if robots.allowed(u)}
            with db_lock:
                sitemap_ids = {}
                for sm in {sm for _, sm in pages.values()}:
                    db.execute("INSERT OR IGNORE INTO sitemaps(url) VALUES (?)", (sm,))
                    sitemap_ids[sm] = db.execute("SELECT id FROM sitemaps WHERE url = ?", (sm,)).fetchone()[0]
            read_ok_ids = {sitemap_ids[sm] for sm in read_ok if sm in sitemap_ids}
            known = {
                full(row[0]): (row[1], row[2], row[3], row[4])
                for row in db.execute(
                    "SELECT url, lastmod, removed_run, scanned_run, sitemap FROM pages WHERE country = ?", (country,)
                )
            }
            n_new = n_changed = 0
            scan = []
            home = f"{BASE}/{country}/"
            scan.append((0, home))
            rows_new, rows_update = [], []
            for url, (lastmod, sitemap_url) in pages.items():
                sitemap = sitemap_ids[sitemap_url]
                page_country = country
                section = section_of(url, country)
                old = known.get(url)
                support = section == "support"
                if old is None:
                    rows_new.append((page_country, short(url), section, lastmod, sitemap, run_id, run_id))
                    if not baseline:
                        n_new += 1
                        new_pages.append({"url": url, "country": page_country, "section": section, "lastmod": lastmod})
                        scan.append((3 if support else 1, url))
                    continue
                old_lastmod, removed_at, scanned_at, _ = old
                rows_update.append((lastmod, run_id, sitemap, country, short(url)))
                if removed_at and not baseline:
                    n_new += 1
                    new_pages.append({"url": url, "country": page_country, "section": section,
                                      "lastmod": lastmod, "returned": True})
                    scan.append((1, url))
                elif lastmod and old_lastmod and lastmod != old_lastmod and not baseline:
                    n_changed += 1
                    changed_pages.append({"url": url, "country": page_country, "section": section,
                                          "lastmod": lastmod, "previous": old_lastmod})
                    scan.append((4 if support else 2, url))
            with db_lock:
                db.executemany(
                    "INSERT OR IGNORE INTO pages(country, url, section, lastmod, sitemap, first_run, last_seen_run)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows_new,
                )
                db.executemany(
                    "UPDATE pages SET lastmod = ?, last_seen_run = ?, sitemap = ?, removed_run = NULL"
                    " WHERE country = ? AND url = ?",
                    rows_update,
                )
                n_removed = 0
                # A page is removed when the sitemap it was listed in was read in full this run and
                # no longer lists it. A sitemap that shrank by more than 30% is assumed to be a bad
                # copy, and a sitemap that couldn't be read says nothing.
                if not baseline:
                    before: dict[int, int] = {}
                    for old_lastmod, removed_at, _, sm in known.values():
                        if not removed_at and sm:
                            before[sm] = before.get(sm, 0) + 1
                    now: dict[int, int] = {}
                    for _, sm in pages.values():
                        now[sitemap_ids[sm]] = now.get(sitemap_ids[sm], 0) + 1
                    trusted = [sm for sm in read_ok_ids if now.get(sm, 0) >= 0.7 * before.get(sm, 0)]
                    for sm in sorted(set(before) & read_ok_ids - set(trusted)):
                        log(f"  sitemap {sm} shrank from {before[sm]} to {now.get(sm, 0)} pages; not counting removals")
                    for sm in trusted:
                        gone = db.execute(
                            "SELECT url, section FROM pages WHERE country = ? AND sitemap = ? AND last_seen_run < ?"
                            " AND removed_run IS NULL AND section != 'home'",
                            (country, sm, run_id),
                        ).fetchall()
                        if not gone:
                            continue
                        for url, section in gone:
                            removed_pages.append({"url": full(url), "country": country, "section": section})
                        n_removed += len(gone)
                        db.execute(
                            "UPDATE pages SET removed_run = ? WHERE country = ? AND sitemap = ? AND last_seen_run < ?"
                            " AND removed_run IS NULL AND section != 'home'",
                            (run_id, country, sm, run_id),
                        )
                db.commit()
            # Backfill: pages never opened, to grow the image baseline a little every run.
            # Consumer pages first; support pages are mostly manuals and spec sheets.
            backlog = db.execute(
                "SELECT url FROM pages WHERE country = ? AND scanned_run IS NULL AND removed_run IS NULL"
                " AND url LIKE '/%' ORDER BY (section = 'support'), url LIMIT ?",
                (country, args.backfill if not baseline else args.baseline_scan),
            ).fetchall()
            scan.extend((5, full(u)) for (u,) in backlog)
            to_scan[country] = scan
            country_stats[country] = {"pages": len(pages), "new": n_new, "changed": n_changed,
                                      "removed": n_removed, "complete": ok}
            log(f"{country:10} {len(pages):7} pages  +{n_new} new  ~{n_changed} changed  -{n_removed} removed"
                f"{'' if ok else '  (sitemap incomplete)'}")

    # ------------------------------------------------------------ images --
    targets: list[tuple[str, str]] = []
    for country, scan in to_scan.items():
        seen_urls = set()
        picked = []
        for prio, url in sorted(scan):
            if url in seen_urls or not url.startswith(BASE + "/") or not robots.allowed(url):
                continue
            seen_urls.add(url)
            picked.append((country, url))
            if len(picked) >= args.max_pages_per_country:
                break
        targets.extend(picked)
    if len(targets) > args.max_pages:
        targets = targets[: args.max_pages]
    new_urls = {p["url"] for p in new_pages}
    log(f"Opening {len(targets)} pages for images")

    new_images = []
    scanned = 0

    def do_page(target: tuple[str, str]):
        country, url = target
        html = fetcher.get(url, tries=2, timeout=60)
        return country, url, (extract_images(html) if html is not None else None)

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for country, url, images in pool.map(do_page, targets):
            if images is None:
                continue
            scanned += 1
            row = db.execute("SELECT scanned_run FROM pages WHERE country = ? AND url = ?",
                             (country, short(url))).fetchone()
            opened_before = bool(row and row[0])
            report = not baseline and (opened_before or url in new_urls)
            fresh = []
            for img in sorted(images):
                cur = db.execute(
                    "INSERT OR IGNORE INTO images(url, country, first_run, first_page) VALUES (?, ?, ?, ?)",
                    (img, country, run_id, url),
                )
                if cur.rowcount and report:
                    fresh.append(img)
            for img in fresh:
                new_images.append({"url": img, "country": country, "page": url})
            if row is not None:
                db.execute("UPDATE pages SET scanned_run = ? WHERE country = ? AND url = ?",
                           (run_id, country, short(url)))
            else:  # home pages aren't always in the sitemap
                db.execute(
                    "INSERT OR IGNORE INTO pages(country, url, section, first_run, last_seen_run, scanned_run)"
                    " VALUES (?, ?, 'home', ?, ?, ?)",
                    (country, short(url), run_id, run_id, run_id),
                )
            if scanned % 200 == 0:
                db.commit()
                log(f"  opened {scanned}/{len(targets)} pages, {len(new_images)} new images")
    db.commit()

    summary = {
        "run": run_id,
        "started_at": started,
        "finished_at": now_iso(),
        "baseline": baseline,
        "countries": len(countries),
        "pages_in_sitemaps": sum(s["pages"] for s in country_stats.values()),
        "pages_opened": scanned,
        "requests": fetcher.requests,
        "megabytes": round(fetcher.bytes / 1e6, 1),
        "failed_requests": fetcher.failures,
        "counts": {
            "new_pages": len(new_pages),
            "changed_pages": len(changed_pages),
            "removed_pages": len(removed_pages),
            "new_images": len(new_images),
        },
        "by_country": country_stats,
    }
    db.execute("UPDATE runs SET finished_at = ?, summary = ? WHERE id = ?",
               (summary["finished_at"], json.dumps(summary), run_id))
    db.commit()
    db.close()
    return {
        "summary": summary,
        "new_pages": sorted(new_pages, key=lambda p: (p["country"], p["url"])),
        "changed_pages": sorted(changed_pages, key=lambda p: (p["country"], p["url"])),
        "removed_pages": sorted(removed_pages, key=lambda p: (p["country"], p["url"])),
        "new_images": sorted(new_images, key=lambda p: (p["country"], p["url"])),
    }


# ----------------------------------------------------------------- reports --


def write_reports(result: dict, out_dir: str, keep_days: int) -> str:
    s = result["summary"]
    stamp = s["started_at"].replace(":", "").replace("+0000", "")[:15]  # 20261209T1956
    day = s["started_at"][:10]
    run_dir = os.path.join(out_dir, "runs", day)
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, f"{stamp}.json")
    with open(path, "w") as f:
        json.dump(result, f, indent=1)
    with open(os.path.join(out_dir, "latest.json"), "w") as f:
        json.dump(result, f, indent=1)
    md = markdown(result)
    with open(os.path.join(run_dir, f"{stamp}.md"), "w") as f:
        f.write(md)

    # index.json: the dashboard's list of runs, newest first, trimmed to keep_days.
    index_path = os.path.join(out_dir, "index.json")
    try:
        with open(index_path) as f:
            index = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        index = {"runs": []}
    entry = {k: s[k] for k in ("run", "started_at", "finished_at", "baseline", "countries",
                               "pages_in_sitemaps", "pages_opened", "counts")}
    entry["file"] = os.path.relpath(path, out_dir)
    index["runs"] = [entry] + [r for r in index["runs"] if r.get("file") != entry["file"]]
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=keep_days)).isoformat()
    index["runs"] = [r for r in index["runs"] if r["started_at"] >= cutoff]
    index["updated_at"] = s["finished_at"]
    index["country_names"] = COUNTRY_NAMES
    index["country_codes"] = sorted(s["by_country"])
    with open(index_path, "w") as f:
        json.dump(index, f, indent=1)
    return md


def markdown(result: dict, limit: int = 300) -> str:
    s = result["summary"]
    c = s["counts"]
    lines = [f"# Samsung Watch, run {s['run']} ({s['started_at'][:16].replace('T', ' ')} UTC)", ""]
    if s["baseline"]:
        lines.append(f"Baseline run: recorded {s['pages_in_sitemaps']:,} pages in {s['countries']} countries. "
                     "New pages and images are reported from the next run.")
        return "\n".join(lines) + "\n"
    lines.append(f"{c['new_pages']} new pages, {c['new_images']} new images, {c['changed_pages']} changed pages "
                 f"and {c['removed_pages']} removed pages across {s['countries']} countries.")
    for title, key, fmt in (
        ("New pages", "new_pages", lambda p: f"- `{p['country']}` {p['url']}"),
        ("New images", "new_images", lambda p: f"- `{p['country']}` {p['url']} (on {p['page']})"),
        ("Removed pages", "removed_pages", lambda p: f"- `{p['country']}` {p['url']}"),
        ("Changed pages", "changed_pages", lambda p: f"- `{p['country']}` {p['url']}"),
    ):
        items = result[key]
        if not items:
            continue
        lines += ["", f"## {title} ({len(items)})", ""]
        lines += [fmt(p) for p in items[:limit]]
        if len(items) > limit:
            lines.append(f"- … and {len(items) - limit} more in the JSON file")
    return "\n".join(lines) + "\n"


def notify(result: dict, webhook: str, dashboard: str | None) -> None:
    s = result["summary"]
    c = s["counts"]
    if s["baseline"] or not (c["new_pages"] or c["new_images"]):
        return
    head = f"Samsung Watch: {c['new_pages']} new pages and {c['new_images']} new images"
    body = []
    consumer = [p for p in result["new_pages"] if p["section"] != "support"]
    support = [p for p in result["new_pages"] if p["section"] == "support"]
    for p in (consumer + support)[:15]:
        body.append(f"• [{p['country']}] {p['url']}")
    for p in result["new_images"][:10]:
        body.append(f"• [{p['country']}] {p['url']}")
    more = c["new_pages"] + c["new_images"] - len(body)
    if more > 0:
        body.append(f"…and {more} more")
    if dashboard:
        body.append(dashboard)
    text = head + "\n" + "\n".join(body)
    payload = {"content": text[:1990]} if "discord" in webhook else {"text": text}
    req = urllib.request.Request(webhook, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        urllib.request.urlopen(req, timeout=30).read()
        log("Webhook sent")
    except Exception as e:
        log(f"Webhook failed: {e}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="state/watch.db", help="SQLite state file (default: state/watch.db)")
    p.add_argument("--out", default="findings", help="Folder for the reports (default: findings)")
    p.add_argument("--countries", help="Comma-separated country codes to check, e.g. us,uk,de (default: all)")
    p.add_argument("--workers", type=int, default=8, help="Requests at a time (default: 8)")
    p.add_argument("--delay", type=float, default=0.1, help="Pause after each request, seconds (default: 0.1)")
    p.add_argument("--max-pages-per-country", type=int, default=250,
                   help="Most pages opened for images per country per run (default: 250)")
    p.add_argument("--max-pages", type=int, default=12000, help="Most pages opened per run (default: 12000)")
    p.add_argument("--backfill", type=int, default=40,
                   help="Pages never opened before to open per country per run (default: 40)")
    p.add_argument("--baseline-scan", type=int, default=150,
                   help="Pages per country opened on the baseline run (default: 150)")
    p.add_argument("--keep-days", type=int, default=30, help="Days of runs listed in index.json (default: 30)")
    p.add_argument("--baseline", action="store_true", help="Record everything without reporting it")
    p.add_argument("--every", type=float, help="Keep running, every N hours (e.g. 6). Default: run once.")
    args = p.parse_args(argv)
    args.countries = [c.strip() for c in args.countries.split(",")] if args.countries else None

    while True:
        t0 = time.time()
        result = run(args)
        md = write_reports(result, args.out, args.keep_days)
        print(md if len(md) < 4000 else md[:4000] + "\n…")
        webhook = os.environ.get("SAMSUNG_WATCH_WEBHOOK")
        if webhook:
            notify(result, webhook, os.environ.get("SAMSUNG_WATCH_DASHBOARD"))
        log(f"Done in {(time.time() - t0) / 60:.1f} min")
        if not args.every:
            return 0
        sleep_for = max(60, args.every * 3600 - (time.time() - t0))
        log(f"Next run in {sleep_for / 3600:.1f} h")
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
