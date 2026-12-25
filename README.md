# BlogScraper

Scrapes paginated story chapters from lit.com-style sites and assembles them into a readable EPUB.

---

## Requirements

- Python 3.10+

Install Python dependencies:

```bash
pip install -r requirements.txt
```

---

## Usage

There are two ways to run the scraper: a local web GUI (recommended — no need to remember command syntax), or the CLI directly.

### GUI (recommended)

Start the local server:

```bash
python3 app.py
```

Then open **http://127.0.0.1:5000** in your browser. Paste a chapter or series URL, optionally add an author name, and click **Start Scrape**. Console output streams live, and finished EPUBs show up in the Library list below with a Download link.

The GUI just runs `scraper.py` as a subprocess and streams its output — it doesn't change how scraping works, only how you trigger it. Only one scrape runs at a time. Stop the server with `Ctrl+C` in the terminal when you're done.

### CLI

```bash
python scraper.py <chapter-1-url-or-series-url> [author]
```

**Examples:**

```bash
# Scrape from chapter 1, no author
python scraper.py https://www.lit.com/s/my-only-talent-ch-1

# Scrape with author name (appears in EPUB metadata)
python scraper.py https://www.lit.com/s/my-only-talent-ch-1 "Jane Author"

# Start mid-story at chapter 12
python scraper.py https://www.lit.com/s/my-only-talent-ch-12 "Jane Author"

# Scrape an entire series from its series index page
python scraper.py https://www.lit.com/series/se/457284057
```

A single-chapter URL must match the pattern `https://hostname/s/story-slug-ch-N`. The scraper walks forward from chapter N until it hits a 404. A series URL (`https://hostname/series/se/<id>`) pulls every chapter listed on the series page instead.

---

### Saved pages (for sites that block scripts)

Some sites put a bot challenge in front of their pages, and the scraper stops with an error when it meets one. Save the pages from your own browser instead:

```bash
mkdir -p ~/Downloads/my-story
python scraper.py --folder ~/Downloads/my-story "Jane Author"
```

1. Open each page of the story and press Cmd+S. In Chrome, choose **Webpage, Complete**, which records the page's address in the file.
2. Save it into the folder. The scraper lists what it has and which pages are missing.
3. Press Enter to build the EPUB.

Use one folder per story. The scraper works out chapter and page order from the address inside each file. If it can't, rename the file like `ch-01-p2.html`. It can't detect chapters missing from the end of a story.

| Option | Effect |
|---|---|
| `--now` | Builds immediately instead of watching |
| `--allow-gaps` | Builds even when pages are missing |

---

### Capture as you read (Chrome extension)

The extension in `extension/` saves each Literotica story page you open, so you don't need Cmd+S. You turn the pages. It never opens pages, clicks links, or touches a bot challenge.

**Install once:** open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked**, and pick the `extension/` folder. The extension runs only in the Chrome profile where you load it.

1. Open a story page and click **Turn on** in the panel at the bottom right, or click the toolbar icon. Capture starts off, and turns off again when Chrome restarts.
2. Read through the story. A panel confirms each save and lists any page you skipped.
3. Build the EPUB:

```bash
python scraper.py --folder ~/Downloads/story-pages/<story> "Jane Author"
```

Turn off **Ask where to save each file before downloading** in Chrome's download settings, or Chrome may prompt for every page.

### Internet Archive

```bash
python scraper.py --archive https://www.lit.com/s/my-only-talent-ch-01 "Jane Author"
```

Builds the EPUB from the newest Internet Archive captures of each page. It takes a chapter URL, not a series URL. It keeps each page in `saved-pages/<story>/`, so a rerun resumes where it left off. It stops if a page is missing: save that page into the same folder from your browser and build with `--folder`, or add `--allow-gaps` to build with the gap marked in the text. Chapters missing from the end can't be detected, and captures may predate the author's latest edits.

---

## Output

An EPUB file is written to the repo root:

```
my-only-talent.epub
```

If you used the GUI, it's listed under Library with a Download link. Either way, upload the `.epub` directly to your Kindle via the Send to Kindle web uploader, the Kindle app, or USB transfer.

---

## Configuration

Open `scraper.py` and edit the constants at the top:

| Constant | Default | Purpose |
|---|---|---|
| `REQUEST_DELAY` | `0.75` | Seconds between requests |
| `REQUEST_TIMEOUT` | `15` | Seconds before a request times out |
| `MAX_PAGES_PER_CHAPTER` | `50` | Safety ceiling on pages per chapter |
| `CONTENT_SELECTORS` | See below | CSS selectors for story text |

### Adapting to a new site

The scraper tries each selector in `CONTENT_SELECTORS` in order and uses the first match. If the output looks wrong (missing text or nav garbage included), inspect the target site's HTML, find the CSS selector for the story text block, and add it first in the list:

```python
CONTENT_SELECTORS = [
    ".your-new-selector",   # add your site-specific selector first
    "div[itemprop='articleBody']",
    # ... existing selectors
]
```

---

## Notes

- **Polite scraping:** 0.75-second delay between every request by default.
- **End detection:** The scraper stops automatically when a chapter URL returns 404. Any other failure (a block, a timeout) stops the run with an error and writes no EPUB.
- **Multi-page chapters:** Pages within a chapter (`?page=2`, `?page=3`, etc.) are fetched and joined with a horizontal rule.
- **Story title:** Derived from the `<h1>` of chapter 1, falling back to the URL slug.
