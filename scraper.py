#!/usr/bin/env python3
"""
Story scraper: paginated chapter/page site → EPUB

Usage:
    python scraper.py https://www.lit.com/s/my-only-talent-ch-1
    python scraper.py https://www.lit.com/s/my-only-talent-ch-1 "Author Name"
    python scraper.py --folder ~/Downloads/my-story "Author Name"

    python scraper.py --archive https://www.lit.com/s/my-only-talent-ch-1 "Author Name"

--archive reads Internet Archive captures instead of the live site.

--folder watches a folder of pages you saved from your own browser and builds
the EPUB when you press Enter. Add --now to build immediately, and
--allow-gaps to build even when pages are missing.

Requirements:
    pip install requests beautifulsoup4 ebooklib
"""

from __future__ import annotations

import argparse
import re
import select
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag
from ebooklib import epub

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REQUEST_DELAY = 0.75        # seconds between requests — be polite
REQUEST_TIMEOUT = 15        # seconds before giving up on a request
MAX_PAGES_PER_CHAPTER = 50  # safety ceiling — prevents runaway loops

FOLDER_POLL_SECONDS = 2     # how often --folder looks for newly saved pages

ARCHIVE_WORKERS = 3         # chapters fetched at once; the Archive throttles heavier use
ARCHIVE_TIMEOUT = 45        # captures load far more slowly than live pages
ARCHIVE_ATTEMPTS = 4        # the Archive often fails briefly, then recovers
ARCHIVE_SAVE_DIR = Path("saved-pages")  # captures are kept here so a rerun can resume
ARCHIVE_LOOKUP_URL = "https://archive.org/wayback/available"
ARCHIVE_REPLAY_URL = "https://web.archive.org/web"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# Content extraction
# ---------------------------------------------------------------------------
# IMPORTANT: Inspect the target site's HTML and update this list.
# Right-click → Inspect the story text block, find a unique CSS selector,
# and put it first in this list. The scraper tries each in order.

CONTENT_SELECTORS = [
    "div[itemprop='articleBody']", # semantic — works on Literotica and many others
    ".aa_ht",
    ".story-text",
    "#story",
    "div.b-story-body",
    ".panel.article",
    "article",
]

# Site controls that sit inside the story block
CLUTTER_SELECTOR = "a[href], button, script, style, .b-pager, .clearfix, [class*='report_block']"

# Everything else a site puts on its tags is for its own layout. A leftover
# "max-height" makes e-readers draw the following text on top of this text.
KEPT_ATTRIBUTES = {"style", "src", "alt", "colspan", "rowspan", "lang", "dir"}
KEPT_STYLES = {"text-align", "font-style", "font-weight", "text-decoration"}

TITLE_SELECTORS = [
    "h1.headline",
    "h1",
    ".title",
    "title",
]

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

class FetchError(Exception):
    """A page could not be fetched for any reason other than a 404."""


def get_page(url: str, session: requests.Session) -> requests.Response | None:
    """
    Fetch a URL. Returns None on 404 only, because callers read None as "end
    of story". Anything else raises, so a block or timeout partway through
    cannot produce a truncated EPUB that looks complete.
    """
    try:
        response = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        if response.status_code == 404:
            return None
        if response.headers.get("cf-mitigated") == "challenge":
            raise FetchError(
                f"{url} is behind a Cloudflare bot challenge.\n"
                "Save the pages from your browser and use --folder instead."
            )
        response.raise_for_status()
        return response
    except requests.exceptions.RequestException as e:
        raise FetchError(f"Request failed for {url}: {e}") from e


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def strip_site_layout(root: Tag) -> None:
    """Remove the site's layout attributes, keeping the author's formatting."""
    for tag in [root, *root.find_all(True)]:
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in KEPT_ATTRIBUTES}
        declarations = [d.strip() for d in tag.attrs.pop("style", "").split(";")]
        kept = [d for d in declarations if d.split(":")[0].strip().lower() in KEPT_STYLES]
        if kept:
            tag["style"] = "; ".join(kept)


def extract_content(soup: BeautifulSoup) -> str:
    """Try each selector in order; return inner HTML of first match."""
    for selector in CONTENT_SELECTORS:
        el = soup.select_one(selector)
        if el:
            # Strip any nav / button elements embedded inside the content block
            for tag in el.select(CLUTTER_SELECTOR):
                tag.decompose()
            strip_site_layout(el)
            return str(el)
    # Fallback: grab all <p> tags (better than nothing)
    paras = soup.find_all("p")
    if paras:
        for p in paras:
            strip_site_layout(p)
        return "\n".join(str(p) for p in paras)
    print("  ⚠  Could not find content block — check CONTENT_SELECTORS above.")
    return "<p>[Content not found — update CONTENT_SELECTORS]</p>"


def extract_title(soup: BeautifulSoup, fallback: str = "") -> str:
    for selector in TITLE_SELECTORS:
        el = soup.select_one(selector)
        if el:
            text = el.get_text(strip=True)
            if text:
                return text
    return fallback


# ---------------------------------------------------------------------------
# Series detection
# ---------------------------------------------------------------------------

def _chapter_sort_key(url: str) -> int:
    """
    Extract chapter number for sorting series URLs.
    Prefers the number after '-ch-' (e.g. 'story-ch-03-1' → 3)
    over a bare trailing number (e.g. 'story-3' → 3).
    """
    m = re.search(r"-ch-(\d+)", url)
    if m:
        return int(m.group(1))
    m = re.search(r"-(\d+)/?$", url.rstrip("/"))
    return int(m.group(1)) if m else 0


def _scrape_series_page(series_url: str, origin: str, session: requests.Session) -> list[str] | None:
    """Fetch a series index page and return all chapter URLs found on it."""
    resp = get_page(series_url, session)
    if resp is None:
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    seen: set[str] = set()
    urls: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/s/"):
            href = origin + href
        if (
            "/s/" in href
            and "comments" not in href
            and "dialog" not in href
            and href not in seen
        ):
            seen.add(href)
            urls.append(href)
    return urls or None


def get_series_urls(story_url: str, session: requests.Session) -> list[str] | None:
    """
    If the story belongs to a Literotica series, return all chapter URLs
    sorted by chapter number. Returns None if no series link is found.
    Accepts either a chapter URL or a /series/se/XXXXXX URL directly.
    """
    origin = re.match(r"https?://[^/]+", story_url).group(0)

    # Direct series URL — skip the story-page lookup
    if re.search(r"/series/se/\d+", story_url):
        series_href = story_url
    else:
        resp = get_page(story_url, session)
        if resp is None:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        series_href = None
        for a in soup.find_all("a", href=True):
            if re.search(r"/series/se/\d+", a["href"]):
                series_href = a["href"]
                break
        if not series_href:
            return None
        if not series_href.startswith("http"):
            series_href = origin + series_href

    print(f"    Series : {series_href}")
    time.sleep(REQUEST_DELAY)
    urls = _scrape_series_page(series_href, origin, session)
    if not urls:
        return None

    return sorted(urls, key=_chapter_sort_key)


# ---------------------------------------------------------------------------
# Scraping logic
# ---------------------------------------------------------------------------

def scrape_chapter_from_url(
    chapter_url: str,
    chapter_num: int,
    session: requests.Session,
) -> tuple[str, str] | None:
    """
    Scrape all pages of one chapter given its full URL.
    Returns (chapter_title, combined_html) or None if the chapter 404s.
    """
    response = get_page(chapter_url, session)
    if response is None:
        return None

    soup = BeautifulSoup(response.text, "html.parser")
    chapter_title = extract_title(soup, fallback=f"Chapter {chapter_num}")
    content_blocks = [extract_content(soup)]
    print(f"    Page 1 ✓")

    for page_num in range(2, MAX_PAGES_PER_CHAPTER + 1):
        time.sleep(REQUEST_DELAY)
        page_url = f"{chapter_url}?page={page_num}"
        resp = get_page(page_url, session)
        if resp is None:
            break
        page_soup = BeautifulSoup(resp.text, "html.parser")
        content_blocks.append(extract_content(page_soup))
        print(f"    Page {page_num} ✓")

    combined = "\n<hr/>\n".join(content_blocks)
    return chapter_title, combined


def scrape_chapter(
    base_url: str,
    chapter_num: int,
    session: requests.Session,
    ch_width: int = 1,
) -> tuple[str, str] | None:
    """
    Scrape one chapter by constructing its URL from base + chapter number.
    Returns (chapter_title, combined_html) or None if the chapter 404s.
    ch_width controls zero-padding: 2 → "ch-01", 1 → "ch-1".
    """
    chapter_url = f"{base_url}-ch-{str(chapter_num).zfill(ch_width)}"
    return scrape_chapter_from_url(chapter_url, chapter_num, session)


# ---------------------------------------------------------------------------
# Saved-page folder
# ---------------------------------------------------------------------------

@dataclass
class SavedPage:
    source: str         # filename or URL, for messages
    slug: str | None    # None when the filename supplied the position
    chapter: int
    page: int
    last_page: int      # highest page number this file links to
    title: str
    content: str


def _split_story_url(url: str) -> tuple[str, int, int] | None:
    """Return (story_slug, chapter, page) for a /s/ URL, or None."""
    parts = urlsplit(url)
    match = re.search(r"/s/([^/]+)/?$", parts.path)
    if not match:
        return None
    raw_slug = match.group(1)
    slug = re.sub(r"-ch-\d+.*$", "", raw_slug)
    if slug == raw_slug:
        slug = re.sub(r"-\d+$", "", raw_slug)
    # First chapters are often published without a number
    chapter = _chapter_sort_key(parts.path) or 1
    raw_page = parse_qs(parts.query).get("page", ["1"])[0]
    return slug, chapter, int(raw_page) if raw_page.isdigit() else 1


def _saved_page_url(html: str, soup: BeautifulSoup) -> str | None:
    """Find the address a saved page came from."""
    # Chrome's comment keeps ?page=N, which canonical links may drop
    match = re.search(r"<!-- saved from url=\(\d+\)(\S+) -->", html)
    if match and _split_story_url(match.group(1)):
        return match.group(1)
    for selector, attr in (("link[rel='canonical']", "href"), ("meta[property='og:url']", "content")):
        el = soup.select_one(selector)
        if el and _split_story_url(el.get(attr, "")):
            return el[attr]
    return None


def read_saved_page(path: Path) -> SavedPage:
    """Parse one saved HTML file. Raises ValueError if it is unusable."""
    html = path.read_text(encoding="utf-8", errors="replace")
    return parse_story_page(html, path.name, path.stem)


def parse_story_page(html: str, source: str, stem: str = "", url: str | None = None) -> SavedPage:
    """Parse one story page. Pass url when the page's address is already known."""
    soup = BeautifulSoup(html, "html.parser")
    # No <p> fallback here: it would accept a saved bot-challenge page as story text
    if not any(soup.select_one(selector) for selector in CONTENT_SELECTORS):
        raise ValueError("no story text found")

    url = url or _saved_page_url(html, soup)
    position = _split_story_url(url) if url else None

    # A name like ch-02-p3.html overrides the URL, for pages that lack one
    named = re.fullmatch(r"ch-?(\d+)-p-?(\d+)", stem, re.IGNORECASE)
    if named:
        slug, chapter, page = None, int(named.group(1)), int(named.group(2))
    elif position:
        slug, chapter, page = position
    else:
        raise ValueError("cannot tell which page this is; rename it like ch-01-p2.html")

    last_page = page
    if position:
        for a in soup.find_all("a", href=True):
            linked = _split_story_url(urljoin(url, a["href"]))
            if linked and linked[:2] == position[:2]:
                last_page = max(last_page, linked[2])

    # Read the title and links first: extract_content removes tags
    title = extract_title(soup, fallback=f"Chapter {chapter}")
    return SavedPage(source, slug, chapter, page, last_page, title, extract_content(soup))


def scan_folder(folder: Path) -> tuple[dict[tuple[int, int], SavedPage], list[str], list[str]]:
    """
    Read every saved page in the folder.
    Returns (pages by (chapter, page), errors, gaps).
    """
    pages: dict[tuple[int, int], SavedPage] = {}
    errors: list[str] = []
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in (".html", ".htm") or not path.is_file():
            continue
        try:
            saved = read_saved_page(path)
        except (OSError, ValueError) as e:
            errors.append(f"{path.name}: {e}")
            continue
        key = (saved.chapter, saved.page)
        existing = pages.get(key)
        if existing is None:
            pages[key] = saved
        elif existing.content != saved.content:
            errors.append(
                f"{path.name} and {existing.source} both look like chapter "
                f"{key[0]} page {key[1]}; delete one or rename it like ch-01-p2.html"
            )

    slugs = sorted({p.slug for p in pages.values() if p.slug})
    if len(slugs) > 1:
        errors.append(f"folder mixes several stories: {', '.join(slugs)}")

    return pages, errors, find_gaps(pages)


def find_gaps(pages: dict[tuple[int, int], SavedPage]) -> list[str]:
    """List chapters and pages missing between the first and last ones held."""
    gaps: list[str] = []
    chapters = sorted({chapter for chapter, _ in pages})
    for chapter in range(chapters[0], chapters[-1] + 1) if chapters else ():
        in_chapter = [p for p in pages.values() if p.chapter == chapter]
        if not in_chapter:
            gaps.append(f"chapter {chapter}")
            continue
        for page in range(1, max(p.last_page for p in in_chapter) + 1):
            if (chapter, page) not in pages:
                gaps.append(f"chapter {chapter} page {page}")
    return gaps


def _print_folder_status(pages: dict, errors: list[str], gaps: list[str]) -> None:
    chapters = {chapter for chapter, _ in pages}
    print(f"  {len(pages)} page(s) across {len(chapters)} chapter(s)")
    if chapters and min(chapters) > 1:
        print(f"  Note: starts at chapter {min(chapters)}")
    for error in errors:
        print(f"  ⚠  {error}")
    for gap in gaps:
        print(f"  ⚠  Missing: {gap}")


def _folder_state(folder: Path) -> list[tuple[str, int, int]]:
    """Snapshot names, sizes and times so pages are parsed only after a change."""
    state = []
    for path in sorted(folder.iterdir()):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue  # browsers rename temporary files as a save finishes
        state.append((path.name, info.st_size, info.st_mtime_ns))
    return state


def _wait_for_enter(folder: Path) -> None:
    """Report on the folder as pages arrive, until the user presses Enter."""
    print(f"  Watching {folder}")
    print("  Save each page here, then press Enter to build.\n")
    previous = None
    while True:
        state = _folder_state(folder)
        if state != previous:
            _print_folder_status(*scan_folder(folder))
            previous = state
        ready, _, _ = select.select([sys.stdin], [], [], FOLDER_POLL_SECONDS)
        if ready:
            sys.stdin.readline()
            return


def run_folder(folder: Path, author: str, build_now: bool, allow_gaps: bool) -> None:
    if not folder.is_dir():
        sys.exit(f"Error: {folder} is not a folder.")
    if not build_now:
        _wait_for_enter(folder)

    pages, errors, gaps = scan_folder(folder)
    _print_folder_status(pages, errors, gaps)
    if not pages:
        sys.exit("Error: no usable story pages found. No EPUB written.")
    if errors:
        sys.exit("Error: fix or remove the files above. No EPUB written.")
    fallback_slug = re.sub(r"\W+", "-", folder.resolve().name.lower()).strip("-") or "story"
    save_pages(pages, gaps, allow_gaps, fallback_slug, author)


def save_pages(
    pages: dict[tuple[int, int], SavedPage],
    gaps: list[str],
    allow_gaps: bool,
    fallback_slug: str,
    author: str,
) -> None:
    """Join pages into chapters and write the EPUB."""
    if gaps and not allow_gaps:
        sys.exit("Error: pages are missing. Add them, or use --allow-gaps. No EPUB written.")
    ordered = [pages[key] for key in sorted(pages)]
    by_chapter: dict[int, list[str]] = {}
    for chapter in sorted({p.chapter for p in ordered}):
        last_page = max(p.last_page for p in ordered if p.chapter == chapter)
        by_chapter[chapter] = [
            pages[(chapter, page)].content
            if (chapter, page) in pages
            else f"<p><strong>[Missing: chapter {chapter} page {page}]</strong></p>"
            for page in range(1, last_page + 1)
        ]
    chapters = [(f"Chapter {n}", "\n<hr/>\n".join(blocks)) for n, blocks in by_chapter.items()]
    slug = next((p.slug for p in ordered if p.slug), None)
    save_epub(ordered[0].title, slug or fallback_slug, author, chapters)


# ---------------------------------------------------------------------------
# Internet Archive
# ---------------------------------------------------------------------------

def _archive_get(url: str, params: dict | None = None) -> requests.Response | None:
    """GET from the Archive with retries. Returns None on 404 only."""
    error: object = None
    for attempt in range(ARCHIVE_ATTEMPTS):
        if attempt:
            time.sleep(REQUEST_DELAY * 2 ** attempt)
        try:
            response = requests.get(url, params=params, timeout=ARCHIVE_TIMEOUT)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            error = e
    raise FetchError(f"The Internet Archive did not answer for {url}: {error}")


def fetch_archived_page(url: str, folder: Path) -> SavedPage | None:
    """
    Return the newest capture of a story page, or None if there is none.
    Captures are kept in folder under names that --folder also understands.
    """
    _, chapter, page = _split_story_url(url)
    path = folder / f"ch-{chapter:02d}-p{page}.html"
    if path.exists():
        return read_saved_page(path)

    # "id_" asks for the original HTML, without the Archive's toolbar or link rewriting
    now = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    timestamp = now
    lookup = _archive_get(ARCHIVE_LOOKUP_URL, {"url": url, "timestamp": now})
    if lookup is not None:
        try:
            closest = lookup.json().get("archived_snapshots", {}).get("closest")
        except ValueError as e:
            raise FetchError(f"Unreadable Internet Archive lookup for {url}") from e
        if closest and closest.get("status") == "200":
            timestamp = closest["timestamp"]
    # Request the capture even after an empty lookup: the lookup misses some pages
    response = _archive_get(f"{ARCHIVE_REPLAY_URL}/{timestamp}id_/{url}")
    if response is None:
        return None
    response.encoding = "utf-8"
    try:
        saved = parse_story_page(response.text, url, url=url)
    except ValueError as e:
        raise FetchError(f"The capture of {url} is unusable: {e}") from e
    # Record the address as Chrome does, so --folder can still spot missing pages.
    # Write then rename: an interrupted run must not leave half a page behind.
    partial = path.with_suffix(".part")
    partial.write_text(f"<!-- saved from url=({len(url):04d}){url} -->\n{response.text}", encoding="utf-8")
    partial.replace(path)
    return saved


def fetch_archived_chapter(chapter_url: str, folder: Path) -> list[SavedPage]:
    """Return every archived page of a chapter; empty if page 1 is missing."""
    first = fetch_archived_page(chapter_url, folder)
    if first is None:
        return []
    found = [first]
    last_page = first.last_page
    page = 2
    while page <= min(last_page, MAX_PAGES_PER_CHAPTER):
        time.sleep(REQUEST_DELAY)
        saved = fetch_archived_page(f"{chapter_url}?page={page}", folder)
        if saved:
            found.append(saved)
            last_page = max(last_page, saved.last_page)
        page += 1
    return found


def run_archive(start_url: str, author: str, allow_gaps: bool) -> None:
    try:
        base_url, slug, start_chapter, ch_width = parse_start_url(start_url)
    except ValueError as e:
        sys.exit(f"Error: {e}")
    folder = ARCHIVE_SAVE_DIR / slug
    folder.mkdir(parents=True, exist_ok=True)
    print(f"\n  Reading Internet Archive captures of {base_url}")
    print(f"  Keeping pages in {folder}\n")

    pages: dict[tuple[int, int], SavedPage] = {}
    batch_start = start_chapter
    with ThreadPoolExecutor(ARCHIVE_WORKERS) as pool:
        while True:
            numbers = range(batch_start, batch_start + ARCHIVE_WORKERS)
            urls = [f"{base_url}-ch-{str(n).zfill(ch_width)}" for n in numbers]
            found_any = False
            for number, found in zip(numbers, pool.map(lambda u: fetch_archived_chapter(u, folder), urls)):
                print(f"  Chapter {number}: {len(found) or 'no'} page(s)", flush=True)
                found_any = found_any or bool(found)
                pages.update({(p.chapter, p.page): p for p in found})
            # A whole batch must be missing, so one unarchived chapter is a gap, not the end
            if not found_any:
                break
            batch_start += ARCHIVE_WORKERS

    if not pages:
        sys.exit("Error: the Archive has no captures of this story. No EPUB written.")
    gaps = find_gaps(pages)
    if (start_chapter, 1) not in pages:
        gaps.insert(0, f"chapter {start_chapter}")
    _print_folder_status(pages, [], gaps)
    last = max(chapter for chapter, _ in pages)
    print(f"  Note: found nothing after chapter {last}. Later chapters may exist but not be archived.")
    if gaps and not allow_gaps:
        print(f"  Save the missing pages into {folder}, then run: python3 scraper.py --folder {folder}")
    save_pages(pages, gaps, allow_gaps, slug, author)


# ---------------------------------------------------------------------------
# EPUB builder
# ---------------------------------------------------------------------------

def build_epub(story_title: str, author: str, chapters: list[tuple[str, str]]) -> epub.EpubBook:
    book = epub.EpubBook()
    book.set_identifier(re.sub(r"\W+", "-", story_title.lower()))
    book.set_title(story_title)
    book.set_language("en")
    book.add_author(author)

    # Minimal CSS for readable typography on Kindle
    style = epub.EpubItem(
        uid="style",
        file_name="style.css",
        media_type="text/css",
        content="""
            body { font-family: Georgia, serif; line-height: 1.6; margin: 5%; }
            h1 { font-size: 1.4em; margin-bottom: 1em; }
            p { margin: 0 0 0.8em 0; text-indent: 1.5em; }
            hr { border: none; border-top: 1px solid #ccc; margin: 1.5em 0; }
        """,
    )
    book.add_item(style)

    epub_chapters = []
    for i, (ch_title, content) in enumerate(chapters, 1):
        c = epub.EpubHtml(
            title=ch_title,
            file_name=f"chapter_{i:03d}.xhtml",
            lang="en",
        )
        # ebooklib's parse_html_string requires bytes when an XML declaration is present
        c.content = (
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<!DOCTYPE html>'
            f'<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<head><title>{ch_title}</title>'
            f'<link rel="stylesheet" type="text/css" href="style.css"/>'
            f'</head><body>'
            f'<h1>{ch_title}</h1>'
            f'{content}'
            f'</body></html>'
        ).encode('utf-8')
        c.add_item(style)
        book.add_item(c)
        epub_chapters.append(c)

    book.toc = [(epub.Section(story_title), epub_chapters)]
    book.spine = ["nav"] + epub_chapters
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    return book


def save_epub(story_title: str, story_slug: str, author: str, chapters: list[tuple[str, str]]) -> None:
    print(f"\n✅  Collected {len(chapters)} chapter(s).")
    print("📦  Building EPUB…")
    epub_path = f"{story_slug}.epub"
    epub.write_epub(epub_path, build_epub(story_title, author, chapters))
    print(f"✅  Saved: {epub_path}")


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

def parse_start_url(url: str) -> tuple[str, str, int, int]:
    """
    Returns (base_url_without_ch, story_slug, start_chapter, ch_width).
    ch_width is the zero-pad width of the chapter number in the URL.
    E.g. 'https://www.lit.com/s/my-story-ch-01'
      → ('https://www.lit.com/s/my-story', 'my-story', 1, 2)
    """
    match = re.match(r"^(https?://[^/]+/s/(.+?))-ch-(\d+)/?$", url.rstrip("/"))
    if not match:
        raise ValueError(
            "Could not parse URL.\n"
            "Expected: https://www.site.com/s/story-name-ch-1"
        )
    base = match.group(1)
    slug = match.group(2)
    raw_ch = match.group(3)
    start_ch = int(raw_ch)
    ch_width = len(raw_ch)  # e.g. "01" → 2, "1" → 1
    return base, slug, start_ch, ch_width


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("source", help="chapter or series URL, or a folder with --folder")
    parser.add_argument("author", nargs="?", default="Unknown Author")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--folder", action="store_true", help="read saved pages from a folder")
    mode.add_argument("--archive", action="store_true", help="read Internet Archive captures")
    parser.add_argument("--now", action="store_true", help="with --folder, build without watching")
    parser.add_argument("--allow-gaps", action="store_true", help="with --folder or --archive, build despite missing pages")
    args = parser.parse_args()

    if args.folder:
        run_folder(Path(args.source).expanduser(), args.author, args.now, args.allow_gaps)
        return
    try:
        if args.archive:
            run_archive(args.source.strip(), args.author, args.allow_gaps)
        else:
            scrape_url(args.source.strip(), args.author)
    except FetchError as e:
        sys.exit(f"\nError: {e}\nNo EPUB written.")


def scrape_url(start_url: str, author: str) -> None:
    is_series_url = bool(re.search(r"/series/se/\d+", start_url))

    if is_series_url:
        base_url = story_slug = None
        start_chapter = 1
        ch_width = 1
        story_title = "Unknown Story"
    else:
        try:
            base_url, story_slug, start_chapter, ch_width = parse_start_url(start_url)
        except ValueError as e:
            print(f"Error: {e}")
            sys.exit(1)
        story_title = story_slug.replace("-", " ").title()

    print(f"\n📖  {story_title}")
    if not is_series_url:
        print(f"    Base URL : {base_url}")
    print(f"    Starting : Chapter {start_chapter}\n")

    session = requests.Session()
    chapters: list[tuple[str, str]] = []

    print(f"  Checking for series…")
    series_urls = get_series_urls(start_url, session)

    if series_urls:
        print(f"  → Series found: {len(series_urls)} chapter(s)\n")
        # When entering via a series URL, derive slug and title from first chapter URL
        if is_series_url:
            first = series_urls[0]
            slug_match = re.search(r"/s/([^/?#]+)", first)
            if slug_match:
                raw_slug = slug_match.group(1)
                # Strip trailing version suffix and chapter suffix for the slug
                story_slug = re.sub(r"-ch-\d+.*$", "", raw_slug) or re.sub(r"-\d+$", "", raw_slug)
                story_title = story_slug.replace("-", " ").title()
                print(f"    Title    : {story_title}")
                print(f"    Slug     : {story_slug}\n")

        # Filter to only chapters at or after start_chapter
        start_key = _chapter_sort_key(start_url) if not is_series_url else 0
        series_urls = [u for u in series_urls if _chapter_sort_key(u) >= start_key]

        for i, chapter_url in enumerate(series_urls, start_chapter):
            print(f"  Chapter {i}…")
            time.sleep(REQUEST_DELAY)
            result = scrape_chapter_from_url(chapter_url, i, session)
            if result is None:
                print(f"  ⚠  Skipping chapter {i} (404).")
                continue
            ch_title, ch_content = result
            if i == start_chapter and ch_title != f"Chapter {i}":
                story_title = ch_title
            chapters.append((f"Chapter {i}", ch_content))
    else:
        print(f"  → No series found, using sequential URL pattern\n")
        ch = start_chapter
        while True:
            print(f"  Chapter {ch}…")
            time.sleep(REQUEST_DELAY)
            result = scrape_chapter(base_url, ch, session, ch_width)
            if result is None:
                print(f"  → Chapter {ch} returned 404 — end of story.\n")
                break
            ch_title, ch_content = result
            if ch == start_chapter and ch_title != f"Chapter {ch}":
                story_title = ch_title
            chapters.append((f"Chapter {ch}", ch_content))
            ch += 1

    if not chapters:
        print("No content scraped — check selectors and URL.")
        sys.exit(1)

    save_epub(story_title, story_slug, author, chapters)


if __name__ == "__main__":
    main()
