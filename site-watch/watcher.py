#!/usr/bin/env python3
"""Site Watch: finds new pages and images on a manufacturer's site, in every country.

Sites (choose with --site): samsung (www.samsung.com), google-store (store.google.com)
and apple (www.apple.com and its online store).

Each run:
  1. Finds the site's country sitemaps (from robots.txt).
  2. Walks every country's sitemap tree and records each page with its lastmod.
     Pages not seen before are new; pages whose lastmod moved are updated;
     pages that dropped out of a sitemap that was read in full are removed.
  3. Opens each country's home page, the new and updated pages, and a slice of
     pages never opened before, and collects every picture and video from the
     site's image hosts on them. A picture is reported as new only when it turns
     up on a page that is itself new, or one opened on an earlier run. Pictures on
     pages opened for the first time are added quietly, so the backlog doesn't
     swamp the report.
  4. Writes the findings as JSON and Markdown, and posts a summary to a
     Discord or Slack webhook if WATCH_WEBHOOK is set.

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

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36 SiteWatch/1.0"
)

SAMSUNG_IMAGE_HOSTS = ("images.samsung.com", "image-us.samsung.com")
SAMSUNG_IMAGE_RE = re.compile(
    r"(?:https?:)?//(?:images|image-us)\.samsung\.com/[^\s\"'<>()\\,]+?"
    r"\.(?:jpe?g|png|webp|gif|avif|svg|mp4|webm)",
    re.IGNORECASE,
)
# Scene7 paths without a file extension: /is/image/samsung/p6pim/uk/sm-s938bzkdeub/gallery/...
SAMSUNG_SCENE7_RE = re.compile(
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
    "gb": "United Kingdom", "pr": "Puerto Rico", "default": "No country",
    # Apple's codes
    "befr": "Belgium (French)", "benl": "Belgium (Dutch)", "chde": "Switzerland (German)",
    "chfr": "Switzerland (French)", "lae": "Latin America (English)", "la": "Latin America", "us-es": "US (Spanish)",
    "xf": "Canada (French)", "hk-zh": "Hong Kong (Chinese)", "th-en": "Thailand (English)", "sa-ar": "Saudi Arabia (Arabic)",
    "ae-ar": "UAE (Arabic)", "bh": "Bahrain", "bh-ar": "Bahrain (Arabic)", "eg-ar": "Egypt (Arabic)", "jo": "Jordan",
    "jo-ar": "Jordan (Arabic)", "kw": "Kuwait", "kw-ar": "Kuwait (Arabic)", "om": "Oman", "om-ar": "Oman (Arabic)",
    "qa": "Qatar", "qa-ar": "Qatar (Arabic)", "am": "Armenia", "bw": "Botswana", "cf": "Central African Republic",
    "ci": "Côte d'Ivoire", "cm": "Cameroon", "gn": "Guinea", "gq": "Equatorial Guinea", "gw": "Guinea-Bissau",
    "ke": "Kenya", "kg": "Kyrgyzstan", "kr": "South Korea", "kz": "Kazakhstan", "li": "Liechtenstein", "lu": "Luxembourg",
    "ma": "Morocco", "md": "Moldova", "me": "Montenegro", "mg": "Madagascar", "ml": "Mali", "mo": "Macao", "mt": "Malta",
    "mu": "Mauritius", "mz": "Mozambique", "ne": "Niger", "ng": "Nigeria", "sn": "Senegal", "tj": "Tajikistan",
    "tm": "Turkmenistan", "tn": "Tunisia", "ug": "Uganda", "uz": "Uzbekistan",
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
    missing_count INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 0,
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
    return url[len(SITE.base):] if url.startswith(SITE.base + "/") else url


def full(key: str) -> str:
    return SITE.base + key if key.startswith("/") else key


def open_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    # Columns added after the first state files were made: missing_count (removals need
    # confirming) and pending (a new page whose images haven't been checked yet).
    for column in ("missing_count", "pending"):
        try:
            db.execute(f"ALTER TABLE pages ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
    return db


# ---------------------------------------------------------------- sitemaps --

LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.IGNORECASE)
URL_BLOCK_RE = re.compile(r"<url>(.*?)</url>", re.IGNORECASE | re.DOTALL)
SITEMAP_BLOCK_RE = re.compile(r"<sitemap>(.*?)</sitemap>", re.IGNORECASE | re.DOTALL)
LASTMOD_RE = re.compile(r"<lastmod>\s*([^<\s]+)", re.IGNORECASE)


def unescape(url: str) -> str:
    return url.replace("&amp;", "&").strip()


def first_segment(url: str, default: str) -> str:
    path = urllib.parse.urlsplit(url).path.strip("/")
    return path.split("/", 1)[0] if path else default


def samsung_section(url: str) -> str:
    rest = urllib.parse.urlsplit(url).path.strip("/").split("/")[1:]
    first = rest[0] if rest else ""
    if first in ("support", "business", "aboutsamsung", "offer", "offers", "explore", "news", "multistore"):
        return first
    return "consumer"


IMAGE_BLOCK_RE = re.compile(r"<image:image>(.*?)</image:image>", re.IGNORECASE | re.DOTALL)
IMAGE_LOC_RE = re.compile(r"<image:loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.IGNORECASE)
IMAGE_CAPTION_RE = re.compile(r"<image:(?:caption|title)>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</image:", re.IGNORECASE | re.DOTALL)
VIDEO_BLOCK_RE = re.compile(r"<video:video>(.*?)</video:video>", re.IGNORECASE | re.DOTALL)
VIDEO_LOC_RE = re.compile(
    r"<video:(?:content_loc|player_loc|thumbnail_loc)[^>]*>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.IGNORECASE
)
VIDEO_TITLE_RE = re.compile(r"<video:title>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</video:title>", re.IGNORECASE | re.DOTALL)


def xml_text(value: str) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&#39;", "'"), ("&amp;", "&")):
        value = value.replace(entity, char)
    return value[:300]


def sitemap_media(block: str) -> list[tuple[str, str]]:
    """The pictures and videos an image or video sitemap lists for one page, with their captions."""
    media = []
    for image in IMAGE_BLOCK_RE.findall(block):
        m = IMAGE_LOC_RE.search(image)
        if m:
            caption = IMAGE_CAPTION_RE.search(image)
            media.append((unescape(m.group(1)), xml_text(caption.group(1)) if caption else ""))
    for video in VIDEO_BLOCK_RE.findall(block):
        m = VIDEO_LOC_RE.search(video)  # the film itself, else its player, else its poster
        if m:
            title = VIDEO_TITLE_RE.search(video)
            media.append((unescape(m.group(1)), xml_text(title.group(1)) if title else ""))
    return media


def parse_urlset(text: str) -> tuple[dict[str, str | None], dict[str, list[tuple[str, str]]]]:
    """A sitemap's pages (url -> lastmod) and, for image and video sitemaps, their media."""
    found: dict[str, str | None] = {}
    media: dict[str, list[tuple[str, str]]] = {}
    for block in URL_BLOCK_RE.findall(text):
        m = LOC_RE.search(block)
        if not m:
            continue
        url = unescape(m.group(1))
        lm = LASTMOD_RE.search(block)
        found.setdefault(url, lm.group(1) if lm else None)
        if "<image:" in block or "<video:" in block:
            media.setdefault(url, []).extend(sitemap_media(block))
    return found, media


def walk_sitemap(fetcher: Fetcher, root: str, pages: dict, seen: set, read_ok: set, depth: int = 0,
                 media: dict | None = None, expected: dict | None = None, reads: int = 1) -> bool:
    """Collects url -> (lastmod, sitemap) into pages, each sitemap file read in full
    into read_ok, and, for image and video sitemaps, url -> [(media url, caption)] into
    media. Returns False if any part failed.

    Some servers hand out an older copy of a sitemap now and then (Apple's alternate between
    two). With expected (sitemap url -> the pages it listed before), a sitemap that comes
    back without some of them is read again, up to 3 more times, and the copies combined.
    reads > 1 reads every sitemap that many times (for a baseline)."""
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
            ok = walk_sitemap(fetcher, child, pages, seen, read_ok, depth + 1, media, expected, reads) and ok
        return ok
    found, found_media = parse_urlset(text)
    want = expected.get(root) if expected else None
    extra = reads - 1
    if want is not None and not want <= found.keys():
        extra = max(extra, 3)
    first = len(found)
    for _ in range(extra):
        if want is not None and want <= found.keys() and reads <= 1:
            break
        again = fetcher.get(root)
        if again is None:
            break
        more, more_media = parse_urlset(again)
        for url, lm in more.items():
            found.setdefault(url, lm)
        for url, items in more_media.items():
            found_media.setdefault(url, []).extend(items)
    if len(found) != first:
        log(f"  {root} differs between reads: {first} then {len(found)} pages combined")
    for url, lm in found.items():
        # A page listed in several sitemaps (Apple lists pages again in its image sitemaps)
        # keeps the first one, so it is always counted against the same file.
        if url not in pages:
            pages[url] = (lm, root)
    if media is not None:
        for url, items in found_media.items():
            media.setdefault(url, []).extend(items)
    read_ok.add(root)
    return ok


# ------------------------------------------------------------------ images --


def samsung_image(url: str) -> str | None:
    url = url.replace("\\/", "/").replace("&amp;", "&")
    if url.startswith("//"):
        url = "https:" + url
    parts = urllib.parse.urlsplit(url)
    if parts.hostname not in SAMSUNG_IMAGE_HOSTS:
        return None
    path = urllib.parse.unquote(parts.path).rstrip("/")
    # Drop Scene7 size presets and query strings; keep the asset itself.
    path = re.sub(r"/(?:\$[^/]*\$)$", "", path)
    if path.count("/") < 4 or path.endswith("/is/image/samsung"):
        return None
    return f"https://{parts.hostname}{path}"


def unescape_html(html: str) -> str:
    return html.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\x2F", "/")


def samsung_images(html: str) -> set[str]:
    html = unescape_html(html)
    found = set()
    for rx in (SAMSUNG_IMAGE_RE, SAMSUNG_SCENE7_RE):
        for raw in rx.findall(html):
            img = samsung_image(raw)
            if img:
                found.add(img)
    # A Scene7 match can stop at a folder ("…/galaxy-z-flip7") when the file name follows
    # in another form; drop anything that is only a folder of another match.
    folders = {u.rsplit("/", 1)[0] for u in found}
    return {u for u in found if u not in folders}


# Google Store: product pictures on lh3.googleusercontent.com (an id, then "=w800" style options),
# videos and some artwork on storage.googleapis.com/mannequin/blobs/<uuid>.<ext>.
GOOGLE_LH3_RE = re.compile(r"(?:https?:)?//lh3\.googleusercontent\.com/([A-Za-z0-9_-]{30,})")
GOOGLE_BLOB_RE = re.compile(
    r"(?:https?:)?//storage\.googleapis\.com/mannequin/blobs/([0-9a-f-]{36}\.[a-z0-9]{2,5})", re.IGNORECASE
)


def google_images(html: str) -> set[str]:
    html = unescape_html(html)
    found = {f"https://lh3.googleusercontent.com/{m}" for m in GOOGLE_LH3_RE.findall(html)}
    found |= {f"https://storage.googleapis.com/mannequin/blobs/{m}" for m in GOOGLE_BLOB_RE.findall(html)}
    return found


def google_section(url: str) -> str:
    parts = urllib.parse.urlsplit(url).path.strip("/").split("/")
    kind = parts[1] if len(parts) > 1 else ""
    return {"product": "product", "config": "product", "category": "category",
            "collection": "category", "magazine": "magazine"}.get(kind, "store" if not kind else "other")


# Runs in a row a page must be missing from its sitemap before it is reported as removed.
CONFIRM_MISSING = 2
PENDING_TRIES = 3  # runs a new page may fail to load before its images are given up on


# ------------------------------------------------------------------- sites --


class Site:
    """Everything that differs between the sites watched."""

    def __init__(self, key, name, base, sections, images, home=None, country_of=None,
                 low_sections=(), sitemap_country=None, skip_countries=(), defaults=None, normalise_media=None,
                 recheck_sitemaps=False):
        self.key = key
        self.name = name
        self.base = base
        self.section_of = sections          # url -> section
        self.extract_images = images        # html -> set of image urls
        self.low_sections = tuple(low_sections)  # opened after everything else
        self.sitemap_country = sitemap_country   # sitemap url -> country, for one sitemap per country
        self.skip_countries = set(skip_countries)
        self.country_of = country_of or (lambda url: first_segment(url, "global"))
        self.home = home or (lambda country, pages: f"{base}/{country}/")
        self.defaults = defaults or {}
        # Read sitemaps that come back short again (and every sitemap 3 times on the first run).
        self.recheck_sitemaps = recheck_sitemaps
        # Images listed in image sitemaps: by default, without their query string.
        self.normalise_media = normalise_media or (lambda url: url.split("?", 1)[0].split("#", 1)[0] or None)

    def countries(self, fetcher: "Fetcher", robots: "Robots") -> dict[str, list[str]]:
        """country -> its sitemap urls."""
        out: dict[str, list[str]] = {}
        for sm in robots.sitemaps:
            if not sm.startswith(self.base):
                continue
            if self.sitemap_country:
                # Each robots sitemap is either an index of per-country sitemaps (Google, Apple's
                # site and shop) or a sitemap of its own (Apple's newsroom): map each to a country.
                text = fetcher.get(sm) or ""
                if "<sitemapindex" in text[:2000].lower():
                    children = [unescape(m.group(1)) for b in SITEMAP_BLOCK_RE.findall(text)
                                for m in [LOC_RE.search(b)] if m]
                else:
                    children = [sm]
                for child in children:
                    country = self.sitemap_country(child) if child.startswith(self.base + "/") else None
                    if country:
                        out.setdefault(country, []).append(child)
            elif urllib.parse.urlsplit(sm).path != "/sitemap.xml":
                out.setdefault(self.country_of(sm), []).append(sm)
        return {c: v for c, v in out.items() if c not in self.skip_countries}


def google_home(country: str, pages: dict) -> str:
    # The store's home page carries ?hl=; use the one in the sitemap.
    for url in pages:
        if urllib.parse.urlsplit(url).path.rstrip("/") == f"/{country}":
            return url
    return f"https://store.google.com/{country}/"


# Apple: pictures on www.apple.com/v/… (often written without the host) and on the store's
# image server, store.storeimages.cdn-apple.com/…/is/<name>?wid=….
APPLE_V_RE = re.compile(
    r"(?:https?://www\.apple\.com)?(/v/[A-Za-z0-9_\-./%]+?\.(?:jpe?g|png|webp|gif|svg|mp4|mov|m4v))", re.IGNORECASE
)
APPLE_STORE_RE = re.compile(
    r"(?:https?:)?//store\.storeimages\.cdn-apple\.com/[0-9]+/as-images\.apple\.com/is/[A-Za-z0-9_\-.%]+"
)
# Apple's shop sitemaps spell some country codes with a hyphen where the rest of the site doesn't.
APPLE_SHOP_CODES = {"be-fr": "befr", "be-nl": "benl", "ch-de": "chde", "ch-fr": "chfr", "sa-en": "sa"}


def apple_media(url: str) -> str | None:
    url = url.split("?", 1)[0].split("#", 1)[0]
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "securemetrics.apple.com":  # a tracking pixel, not a picture
        return None
    # The same picture is published as _small, _medium, _large and _2x copies: count it once,
    # as the _large copy, which is the one Apple's image sitemaps list.
    return re.sub(r"_(?:xsmall|small|medium|large|xlarge)(?:_2x)?(\.[a-z0-9]+)$", r"_large\1", url)


def apple_images(html: str) -> set[str]:
    html = unescape_html(html)
    found = {apple_media("https://www.apple.com" + m) for m in APPLE_V_RE.findall(html)}
    found |= {apple_media(("https:" + m) if m.startswith("//") else m) for m in APPLE_STORE_RE.findall(html)}
    return {u for u in found if u}


def apple_section(url: str) -> str:
    parts = urllib.parse.urlsplit(url).path.strip("/").split("/")[:3]
    if "shop" in parts:
        return "refurbished" if "refurbished" in parts else "shop"
    if "newsroom" in parts:
        return "newsroom"
    return "site"


def apple_sitemap_country(url: str) -> str | None:
    path = urllib.parse.urlsplit(url).path
    m = re.fullmatch(r"/autopush/sitemap/(?:([a-z]{2,4}(?:-[a-z]{2,3})?)/)?sitemap(?:-image|-video)?\.xml", path)
    if m:
        return m.group(1) or "us"
    m = re.fullmatch(r"/(?:([a-z]{2,4}(?:-[a-z]{2,3})?)/)?shop/sitemap-index\.xml", path)
    if m:
        code = m.group(1) or "us"
        return APPLE_SHOP_CODES.get(code, code)
    if path == "/newsroom/sitemap.xml":
        return "us"
    return None  # Apple Retail store pages and Today at Apple sessions: not watched


def apple_home(country: str, pages: dict) -> str | None:
    home = "https://www.apple.com/" + ("" if country == "us" else f"{country}/")
    return home if home in pages else None


SITES = {
    "samsung": Site(
        key="samsung",
        name="Samsung Watch",
        base="https://www.samsung.com",
        sections=samsung_section,
        images=samsung_images,
        low_sections=("support",),
        defaults={"max_pages_per_country": 250, "backfill": 40, "baseline_scan": 150},
    ),
    "google-store": Site(
        key="google-store",
        name="Google Store Watch",
        base="https://store.google.com",
        sections=google_section,
        images=google_images,
        home=google_home,
        country_of=lambda url: first_segment(url, "default"),
        low_sections=("magazine",),
        sitemap_country=lambda url: (re.search(r"/sitemap_([a-z]{2,3}(?:_[a-z]+)?)\.xml$", url) or [None, None])[1],
        # sitemap_default lists the country-less addresses, which show whichever store
        # the visitor's location picks: the US one from GitHub's servers.
        skip_countries=("default",),
        # Product pages are about 5 MB each, so open fewer per run.
        defaults={"max_pages_per_country": 120, "backfill": 10, "baseline_scan": 40},
    ),
    "apple": Site(
        key="apple",
        name="Apple.com Watch",
        base="https://www.apple.com",
        sections=apple_section,
        images=apple_images,
        home=apple_home,
        low_sections=("refurbished", "shop"),
        sitemap_country=apple_sitemap_country,
        normalise_media=apple_media,
        # Apple's servers alternate between an older and a newer copy of some sitemaps.
        recheck_sitemaps=True,
        # Apple lists every picture and video in image and video sitemaps, with captions, so
        # pages are opened only when they are new: no backlog, nothing extra on the first run.
        defaults={"max_pages_per_country": 60, "backfill": 0, "baseline_scan": 0},
    ),
}
SITE: Site = SITES["samsung"]


# --------------------------------------------------------------------- run --


def discover_countries(fetcher: Fetcher, only: list[str] | None) -> tuple[Robots, dict[str, list[str]]]:
    text = fetcher.get(f"{SITE.base}/robots.txt")
    if not text:
        raise SystemExit("Could not read robots.txt")
    robots = Robots(text)
    countries = SITE.countries(fetcher, robots)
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

    new_pages, changed_pages, removed_pages, new_images = [], [], [], []
    to_scan: dict[str, list[tuple[int, str]]] = {}  # country -> [(priority, url)]
    country_stats = {}

    expected = None
    if SITE.recheck_sitemaps and not baseline:
        expected = {}
        for sm, url in db.execute(
            "SELECT s.url, p.url FROM pages p JOIN sitemaps s ON s.id = p.sitemap WHERE p.removed_run IS NULL"
        ):
            expected.setdefault(sm, set()).add(full(url))

    def do_country(country: str):
        pages: dict[str, tuple[str | None, str]] = {}
        seen: set[str] = set()
        read_ok: set[str] = set()
        media: dict[str, list[tuple[str, str]]] = {}
        ok = True
        for sm in countries[country]:
            ok = walk_sitemap(fetcher, sm, pages, seen, read_ok, media=media, expected=expected,
                              reads=3 if SITE.recheck_sitemaps and baseline else 1) and ok
        return country, pages, read_ok, ok, media

    with cf.ThreadPoolExecutor(max_workers=max(2, args.workers // 2)) as pool:
        for country, pages, read_ok, ok, media in pool.map(do_country, sorted(countries)):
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
            # A country seen for the first time (a new country site, or the first run) is
            # recorded quietly: everything in it would otherwise count as new.
            quiet = baseline or not known
            n_new = n_changed = 0
            scan = []
            home = SITE.home(country, pages)
            if home:
                scan.append((0, home))
            rows_new, rows_update, returned = [], [], []
            for url, (lastmod, sitemap_url) in pages.items():
                sitemap = sitemap_ids[sitemap_url]
                page_country = country
                section = SITE.section_of(url)
                old = known.get(url)
                support = section in SITE.low_sections
                if old is None:
                    rows_new.append((page_country, short(url), section, lastmod, sitemap, run_id, run_id,
                                     0 if quiet else 1))
                    if not quiet:
                        n_new += 1
                        new_pages.append({"url": url, "country": page_country, "section": section, "lastmod": lastmod})
                        scan.append((3 if support else 1, url))
                    continue
                old_lastmod, removed_at, scanned_at, _ = old
                rows_update.append((lastmod, run_id, sitemap, country, short(url)))
                if removed_at and not quiet:
                    n_new += 1
                    new_pages.append({"url": url, "country": page_country, "section": section,
                                      "lastmod": lastmod, "returned": True})
                    scan.append((1, url))
                    returned.append((country, short(url)))
                elif lastmod and old_lastmod and lastmod != old_lastmod and not quiet:
                    n_changed += 1
                    changed_pages.append({"url": url, "country": page_country, "section": section,
                                          "lastmod": lastmod, "previous": old_lastmod})
                    scan.append((4 if support else 2, url))
            with db_lock:
                db.executemany(
                    "INSERT OR IGNORE INTO pages(country, url, section, lastmod, sitemap, first_run, last_seen_run, pending)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows_new,
                )
                db.executemany(
                    "UPDATE pages SET lastmod = ?, last_seen_run = ?, sitemap = ?, removed_run = NULL, missing_count = 0"
                    " WHERE country = ? AND url = ?",
                    rows_update,
                )
                db.executemany("UPDATE pages SET pending = 1 WHERE country = ? AND url = ?", returned)
                n_removed = 0
                # A page is removed when the sitemap it was listed in was read in full and no
                # longer lists it, on two runs in a row. A sitemap that shrank by more than 30% is assumed to be a bad
                # copy, and a sitemap that couldn't be read says nothing.
                if not quiet:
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
                    # A page has to be missing on CONFIRM_MISSING runs in a row before it counts as
                    # removed, so one short copy of a sitemap can't report pages as removed.
                    for sm in trusted:
                        missing = "country = ? AND sitemap = ? AND last_seen_run < ? AND removed_run IS NULL AND section != 'home'"
                        db.execute(f"UPDATE pages SET missing_count = missing_count + 1 WHERE {missing}",
                                   (country, sm, run_id))
                        gone = db.execute(
                            f"SELECT url, section FROM pages WHERE {missing} AND missing_count >= ?",
                            (country, sm, run_id, CONFIRM_MISSING),
                        ).fetchall()
                        if not gone:
                            continue
                        for url, section in gone:
                            removed_pages.append({"url": full(url), "country": country, "section": section})
                        n_removed += len(gone)
                        db.execute(
                            f"UPDATE pages SET removed_run = ? WHERE {missing} AND missing_count >= ?",
                            (run_id, country, sm, run_id, CONFIRM_MISSING),
                        )
                db.commit()
            # Pictures and videos listed in image and video sitemaps (Apple): every one is listed
            # on every run, so anything not seen before is new.
            n_media = 0
            for url, items in media.items():
                if not robots.allowed(url):
                    continue
                for img, caption in items:
                    img = SITE.normalise_media(img)
                    if not img:
                        continue
                    cur = db.execute(
                        "INSERT OR IGNORE INTO images(url, country, first_run, first_page) VALUES (?, ?, ?, ?)",
                        (img, country, run_id, url),
                    )
                    if cur.rowcount and not quiet:
                        n_media += 1
                        item = {"url": img, "country": country, "page": url}
                        if caption:
                            item["caption"] = caption
                        new_images.append(item)
            db.commit()
            # New pages from earlier runs that didn't fit in the pages opened then (or failed to
            # load) come first, so every new page's images are checked within a run or two.
            # A page that fails to load on 3 runs is given up on.
            carried = db.execute(
                "SELECT url FROM pages WHERE country = ? AND pending BETWEEN 1 AND ? AND removed_run IS NULL"
                " AND first_run < ? AND url LIKE '/%'",
                (country, PENDING_TRIES, run_id),
            ).fetchall()
            scan.extend((1, full(u)) for (u,) in carried)
            # Backfill: pages never opened, to grow the image baseline a little every run.
            # Consumer pages first; support pages are mostly manuals and spec sheets.
            low = ",".join("?" * len(SITE.low_sections)) or "''"
            backlog = db.execute(
                "SELECT url FROM pages WHERE country = ? AND scanned_run IS NULL AND removed_run IS NULL"
                f" AND url LIKE '/%' ORDER BY (section IN ({low})), url LIMIT ?",
                (country, *SITE.low_sections, args.backfill if not quiet else args.baseline_scan),
            ).fetchall()
            scan.extend((5, full(u)) for (u,) in backlog)
            to_scan[country] = scan
            country_stats[country] = {"pages": len(pages), "new": n_new, "changed": n_changed,
                                      "removed": n_removed, "complete": ok}
            if media:
                country_stats[country]["sitemap_images"] = sum(len(v) for v in media.values())
                country_stats[country]["new_sitemap_images"] = n_media
            log(f"{country:10} {len(pages):7} pages  +{n_new} new  ~{n_changed} changed  -{n_removed} removed"
                + (f"  +{n_media} new images in sitemaps" if media else "")
                + ("" if ok else "  (sitemap incomplete)"))

    # ------------------------------------------------------------ images --
    ranked: list[tuple[int, str, str]] = []
    for country, scan in to_scan.items():
        seen_urls = set()
        picked = []
        for prio, url in sorted(scan):
            if url in seen_urls or not url.startswith(SITE.base + "/") or not robots.allowed(url):
                continue
            seen_urls.add(url)
            picked.append((prio, country, url))
            if len(picked) >= args.max_pages_per_country:
                break
        ranked.extend(picked)
    # Over the overall limit, drop backfill before new pages, whichever country they're in.
    ranked.sort(key=lambda t: t[0])
    targets = [(country, url) for _, country, url in ranked[: args.max_pages]]
    new_urls = {p["url"] for p in new_pages}
    log(f"Opening {len(targets)} pages for images")

    scanned = 0

    def do_page(target: tuple[str, str]):
        country, url = target
        html = fetcher.get(url, tries=2, timeout=60)
        return country, url, (SITE.extract_images(html) if html is not None else None)

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for country, url, images in pool.map(do_page, targets):
            row = db.execute("SELECT scanned_run, pending FROM pages WHERE country = ? AND url = ?",
                             (country, short(url))).fetchone()
            if images is None:
                if row and row[1]:  # try again next run, up to PENDING_TRIES times
                    db.execute("UPDATE pages SET pending = pending + 1 WHERE country = ? AND url = ?",
                               (country, short(url)))
                continue
            scanned += 1
            opened_before = bool(row and row[0])
            report = not baseline and (opened_before or url in new_urls or bool(row and row[1]))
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
                db.execute("UPDATE pages SET scanned_run = ?, pending = 0 WHERE country = ? AND url = ?",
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
        "site": SITE.key,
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
    index["site"] = SITE.key
    index["site_name"] = SITE.name
    index["country_names"] = COUNTRY_NAMES
    index["country_codes"] = sorted(s["by_country"])
    with open(index_path, "w") as f:
        json.dump(index, f, indent=1)
    return md


def markdown(result: dict, limit: int = 300) -> str:
    s = result["summary"]
    c = s["counts"]
    lines = [f"# {SITE.name}, run {s['run']} ({s['started_at'][:16].replace('T', ' ')} UTC)", ""]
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
    head = f"{SITE.name}: {c['new_pages']} new pages and {c['new_images']} new images"
    body = []
    consumer = [p for p in result["new_pages"] if p["section"] not in SITE.low_sections]
    support = [p for p in result["new_pages"] if p["section"] in SITE.low_sections]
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
    global SITE
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--site", choices=sorted(SITES), default="samsung", help="Site to watch (default: samsung)")
    p.add_argument("--db", help="SQLite state file (default: state/<site>.db)")
    p.add_argument("--out", help="Folder for the reports (default: findings/<site>)")
    p.add_argument("--countries", help="Comma-separated country codes to check, e.g. us,uk,de (default: all)")
    p.add_argument("--workers", type=int, default=8, help="Requests at a time (default: 8)")
    p.add_argument("--delay", type=float, default=0.1, help="Pause after each request, seconds (default: 0.1)")
    p.add_argument("--max-pages-per-country", type=int,
                   help="Most pages opened for images per country per run (default: 250 Samsung, 120 Google)")
    p.add_argument("--max-pages", type=int, default=12000, help="Most pages opened per run (default: 12000)")
    p.add_argument("--backfill", type=int,
                   help="Pages never opened before to open per country per run (default: 40 Samsung, 10 Google)")
    p.add_argument("--baseline-scan", type=int,
                   help="Pages per country opened on the baseline run (default: 150 Samsung, 40 Google)")
    p.add_argument("--keep-days", type=int, default=30, help="Days of runs listed in index.json (default: 30)")
    p.add_argument("--baseline", action="store_true", help="Record everything without reporting it")
    p.add_argument("--every", type=float, help="Keep running, every N hours (e.g. 6). Default: run once.")
    args = p.parse_args(argv)
    args.countries = [c.strip() for c in args.countries.split(",")] if args.countries else None
    SITE = SITES[args.site]
    for key, value in SITE.defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, value)
    args.db = args.db or f"state/{SITE.key}.db"
    args.out = args.out or f"findings/{SITE.key}"

    while True:
        t0 = time.time()
        result = run(args)
        md = write_reports(result, args.out, args.keep_days)
        print(md if len(md) < 4000 else md[:4000] + "\n…")
        webhook = os.environ.get("WATCH_WEBHOOK")
        if webhook:
            notify(result, webhook, os.environ.get("WATCH_DASHBOARD"))
        log(f"Done in {(time.time() - t0) / 60:.1f} min")
        if not args.every:
            return 0
        sleep_for = max(60, args.every * 3600 - (time.time() - t0))
        log(f"Next run in {sleep_for / 3600:.1f} h")
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
