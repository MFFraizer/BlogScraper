// Saves the story page the user has opened. It never opens pages, clicks
// links or touches a bot challenge: a page without story text is ignored.

const STORY_SELECTOR = "div[itemprop='articleBody']";
const CHECK_INTERVAL_MS = 500;   // the site can change page without reloading
const PANEL_ID = "blogscraper-capture";
const MAX_SKIPPED_SHOWN = 5;

let enabled = false;
let busy = false;
let handledUrl = null;    // address last captured, or last tried
let capturedText = null;

function pageUrl() {
  const url = new URL(location.href);
  url.hash = "";
  return url.href;
}

function lastLinkedPage(story) {
  let last = story.page;
  for (const link of document.querySelectorAll("a[href*='page=']")) {
    let linked = null;
    try {
      linked = parseStoryUrl(link.href);
    } catch {
      continue; // not a usable address
    }
    if (linked && linked.slug === story.slug && linked.chapter === story.chapter) {
      last = Math.max(last, linked.page);
    }
  }
  return last;
}

function pageHtml(url) {
  const copy = document.documentElement.cloneNode(true);
  copy.querySelectorAll(`script, #${PANEL_ID}`).forEach((el) => el.remove());
  // Same marker Chrome writes; scraper.py reads the address from it
  const marker = `<!-- saved from url=(${String(url.length).padStart(4, "0")})${url} -->`;
  return `<!DOCTYPE html>\n${marker}\n${copy.outerHTML}`;
}

function showPanel(text, warning = "") {
  let host = document.getElementById(PANEL_ID);
  if (!host) {
    host = document.createElement("div");
    host.id = PANEL_ID;
    host.attachShadow({ mode: "open" }).innerHTML = `
      <style>
        :host { --surface: #16181d; --text: #f2f4f7; --warning: #ffb84d; --space: 8px; }
        div {
          position: fixed; right: calc(var(--space) * 2); bottom: calc(var(--space) * 2);
          z-index: 2147483647; max-width: 320px; padding: var(--space) calc(var(--space) * 2);
          border-radius: 10px; background: var(--surface); color: var(--text);
          font: 14px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        }
        p { margin: 0; }
        #warning { color: var(--warning); }
      </style>
      <div role="status"><p id="text"></p><p id="warning"></p></div>`;
    document.body.append(host);
  }
  host.shadowRoot.getElementById("text").textContent = text;
  host.shadowRoot.getElementById("warning").textContent = warning;
}

function hidePanel() {
  document.getElementById(PANEL_ID)?.remove();
}

async function check() {
  if (!enabled || busy) return;
  const url = pageUrl();
  if (url === handledUrl) return;
  const story = parseStoryUrl(url);
  const body = document.querySelector(STORY_SELECTOR);
  if (!story || !body) return hidePanel();
  const text = body.textContent;
  // After an in-page navigation the address changes before the text does.
  // Waiting for new text avoids filing the old page under the new address.
  if (!text.trim() || text === capturedText) return;

  busy = true;
  try {
    const reply = await chrome.runtime.sendMessage({
      type: "capture", url, html: pageHtml(url), lastPage: lastLinkedPage(story),
    });
    if (reply.disabled) return;
    handledUrl = url;
    if (reply.error) return showPanel("Not saved", `${reply.error}. Reload to retry.`);
    capturedText = text;
    const { chapter, page, lastPage, skipped } = reply.result;
    const shown = skipped.slice(0, MAX_SKIPPED_SHOWN).join(", ");
    const more = skipped.length > MAX_SKIPPED_SHOWN ? ` and ${skipped.length - MAX_SKIPPED_SHOWN} more` : "";
    showPanel(`Saved: Ch ${chapter}, page ${page} of ${lastPage}`, shown && `Skipped: ${shown}${more}`);
  } catch (error) {
    // The extension was reloaded, which cuts this page off from it
    clearInterval(timer);
    showPanel("Not saved", "Reload this page to resume capture.");
    console.error(error);
  } finally {
    busy = false;
  }
}

function setEnabled(value) {
  enabled = value;
  handledUrl = capturedText = null;
  if (enabled) check();
  else hidePanel();
}

chrome.runtime.onMessage.addListener((message) => {
  if (message.type === "state") setEnabled(message.enabled);
});
const timer = setInterval(check, CHECK_INTERVAL_MS);
chrome.runtime.sendMessage({ type: "isEnabled" })
  .then((reply) => setEnabled(reply.enabled))
  .catch(console.error);
