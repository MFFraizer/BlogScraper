// Shared by the page script and the service worker. The URL rules mirror
// _split_story_url in scraper.py, so both agree on chapter and page numbers.

function parseStoryUrl(url) {
  const { pathname, searchParams } = new URL(url);
  const match = pathname.match(/\/s\/([^/]+)\/?$/);
  if (!match) return null;
  const rawSlug = match[1];
  let slug = rawSlug.replace(/-ch-\d+.*$/, "");
  if (slug === rawSlug) slug = rawSlug.replace(/-\d+$/, "");
  const number = rawSlug.match(/-ch-(\d+)/) || rawSlug.match(/-(\d+)$/);
  const rawPage = searchParams.get("page") || "1";
  return {
    // The slug becomes a folder name, so keep only safe characters
    slug: slug.replace(/[^A-Za-z0-9_-]/g, "-"),
    // First chapters are often published without a number
    chapter: (number && Number(number[1])) || 1,
    page: /^\d+$/.test(rawPage) ? Number(rawPage) : 1,
  };
}

function savedFileName({ slug, chapter, page }) {
  return `story-pages/${slug}/ch-${String(chapter).padStart(2, "0")}-p${page}.html`;
}

// progress maps chapter number to { pages: [captured page numbers], lastPage }.
// Only pages before the furthest one captured count as skipped.
function findSkipped(progress) {
  const chapters = Object.keys(progress).map(Number).sort((a, b) => a - b);
  const skipped = [];
  const furthest = chapters[chapters.length - 1];
  for (let chapter = chapters[0]; chapter <= furthest; chapter++) {
    const entry = progress[chapter];
    if (!entry) {
      skipped.push(`ch ${chapter}`);
      continue;
    }
    const end = chapter === furthest ? Math.max(...entry.pages) : entry.lastPage;
    for (let page = 1; page <= end; page++) {
      if (!entry.pages.includes(page)) skipped.push(`ch ${chapter} p${page}`);
    }
  }
  return skipped;
}

if (typeof module !== "undefined") module.exports = { parseStoryUrl, savedFileName, findSkipped };
