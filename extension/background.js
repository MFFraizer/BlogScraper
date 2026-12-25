importScripts("story.js");

const SITE_PATTERN = "https://www.literotica.com/*";
const DOWNLOAD_POLL_MS = 100;
const DOWNLOAD_TIMEOUT_MS = 15000;

// Session storage, so capture is off again after Chrome restarts
async function isEnabled() {
  return Boolean((await chrome.storage.session.get("enabled")).enabled);
}

async function showState(enabled) {
  await chrome.action.setBadgeText({ text: enabled ? "ON" : "" });
  await chrome.action.setTitle({
    title: enabled ? "Capture is on. Click to turn off." : "Capture is off. Click to turn on.",
  });
}

async function setEnabled(enabled) {
  await chrome.storage.session.set({ enabled });
  await showState(enabled);
  for (const tab of await chrome.tabs.query({ url: SITE_PATTERN })) {
    chrome.tabs.sendMessage(tab.id, { type: "state", enabled }).catch(() => attach(tab.id));
  }
}

// Chrome adds content scripts only when a page loads. The site changes pages
// without loading, so a tab open since before the install would never get them.
async function attach(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["story.js", "content.js"] });
  } catch (error) {
    console.error("Could not attach to an open tab", error);
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  for (const tab of await chrome.tabs.query({ url: SITE_PATTERN })) attach(tab.id);
});

chrome.action.onClicked.addListener(async () => setEnabled(!(await isEnabled())));

async function saveFile(filename, html) {
  // Service workers cannot create blob URLs, so the page travels as a data URL
  const url = `data:text/html;charset=utf-8,${encodeURIComponent(html)}`;
  const id = await chrome.downloads.download({
    url, filename, conflictAction: "overwrite", saveAs: false,
  });
  const deadline = Date.now() + DOWNLOAD_TIMEOUT_MS;
  while (Date.now() < deadline) {
    const [item] = await chrome.downloads.search({ id });
    if (item?.state === "complete") return;
    if (item?.state === "interrupted") throw new Error(`Save failed: ${item.error}`);
    await new Promise((resolve) => setTimeout(resolve, DOWNLOAD_POLL_MS));
  }
  throw new Error("Save did not finish");
}

async function capture({ url, html, lastPage }) {
  const story = parseStoryUrl(url);
  if (!story) throw new Error("Not a story page");
  await saveFile(savedFileName(story), html);

  const key = `progress:${story.slug}`;
  const progress = (await chrome.storage.session.get(key))[key] || {};
  const entry = progress[story.chapter] || { pages: [], lastPage: 1 };
  if (!entry.pages.includes(story.page)) entry.pages.push(story.page);
  entry.lastPage = Math.max(entry.lastPage, lastPage, story.page);
  progress[story.chapter] = entry;
  await chrome.storage.session.set({ [key]: progress });
  return { ...story, lastPage: entry.lastPage, skipped: findSkipped(progress) };
}

// One at a time, so two tabs cannot overwrite each other's progress
let queue = Promise.resolve();

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message.type === "isEnabled") {
    isEnabled().then((enabled) => sendResponse({ enabled }));
    return true;
  }
  if (message.type === "setEnabled") {
    setEnabled(message.enabled).then(() => sendResponse({}), (error) => {
      console.error(error);
      sendResponse({ error: error.message });
    });
    return true;
  }
  if (message.type === "capture") {
    queue = queue.then(async () => {
      try {
        if (!(await isEnabled())) return sendResponse({ disabled: true });
        sendResponse({ result: await capture(message) });
      } catch (error) {
        console.error(error);
        sendResponse({ error: error.message });
      }
    });
    return true;
  }
});
