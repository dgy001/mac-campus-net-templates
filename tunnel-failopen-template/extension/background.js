/**
 * QW Pages Tunnel - service worker.
 *
 * Registers the content script for the configured tunnel origin only, so the
 * extension never touches unrelated sites.
 *
 * The manifest already ships a static content script for the default relay.
 * This one is only needed when the user points the extension at a different
 * relay, so registration must be idempotent: update our own entry if it
 * exists, never unregister (that would drop the static one too), and never
 * race two registrations onto the same id.
 */
const DEFAULTS = {
  base: "https://your-relay.example.com",
  name: "",
  secret: "",
};

const SCRIPT_ID = "campus-tunnel";

async function registerOnce() {
  const cfg = await chrome.storage.sync.get(DEFAULTS);
  if (!cfg.base) return;
  const script = {
    id: SCRIPT_ID,
    matches: [cfg.base.replace(/\/$/, "") + "/s/*"],
    js: ["content.js"],
    runAt: "document_start",
    allFrames: true,
    // MAIN world: the page's own fetch/XHR must be the ones we replace.
    // An isolated-world script cannot patch the page's globals.
    world: "MAIN",
  };
  try {
    const existing = await chrome.scripting.getRegisteredContentScripts();
    if (existing.some((r) => r.id === SCRIPT_ID)) {
      await chrome.scripting.updateContentScripts([script]);
    } else {
      await chrome.scripting.registerContentScripts([script]);
    }
  } catch (e) {
    console.error("[tunnel] content script registration failed", e && e.message);
  }
}

// serialise: concurrent callers must not register the same id twice
let chain = Promise.resolve();
function syncContentScript() {
  chain = chain.then(registerOnce, registerOnce);
  return chain;
}

chrome.runtime.onInstalled.addListener(syncContentScript);
chrome.runtime.onStartup.addListener(syncContentScript);
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "sync") syncContentScript();
});
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === "sync") {
    syncContentScript().then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});

// The worker may not be woken for onInstalled in every launch path, and a
// freshly registered content script only affects tabs opened afterwards.
// Registering at start-up keeps it working.
syncContentScript();
