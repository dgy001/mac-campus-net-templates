/**
 * End to end test of the browser extension, driving real Chrome over CDP.
 *   node cdp_test.js <extension-dir> <tunnel-url>
 */
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const EXT_DIR = process.argv[2];
const TUNNEL_URL = process.argv[3];
const PORT = 9400 + Math.floor(Math.random() * 400);

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    this.handlers = new Map();
    this.sessionHandlers = new Map();
  }
  static async connect(url) {
    const ws = new WebSocket(url);
    await new Promise((res, rej) => {
      ws.onopen = res;
      ws.onerror = (e) => rej(new Error("ws error " + url));
    });
    const c = new CDP(ws);
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && c.pending.has(msg.id)) {
        const p = c.pending.get(msg.id);
        c.pending.delete(msg.id);
        if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
        else p.resolve(msg.result);
      } else if (msg.method) {
        (c.handlers.get(msg.method) || []).forEach((h) => h(msg.params, msg.sessionId));
      }
    };
    return c;
  }
  send(method, params = {}, sessionId) {
    const id = ++this.id;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify(payload));
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error("CDP timeout: " + method));
        }
      }, 30000);
    });
  }
  on(method, fn) {
    if (!this.handlers.has(method)) this.handlers.set(method, []);
    this.handlers.get(method).push(fn);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "chrome-tunnel-"));
  const chrome = spawn(
    CHROME,
    [
      "--headless=new",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      // Chrome 137+ removed the --load-extension switch; CDP Extensions domain
      // is the supported way to load an unpacked extension.
      "--enable-unsafe-extension-debugging",
      "--disable-features=DisableLoadExtensionCommandLineSwitch",
      // the system PAC only allows a few roots; talk to the tunnel directly
      "--no-proxy-server",
      "--user-data-dir=" + profile,
      "--remote-debugging-port=" + PORT,
      "about:blank",
    ],
    { stdio: ["ignore", "pipe", "pipe"] },
  );
  chrome.stderr.on("data", (d) => {
    const s = d.toString();
    if (/ERROR|FATAL/.test(s) && !/DevTools listening/.test(s)) process.stderr.write("[chrome] " + s);
  });

  let version = null;
  for (let i = 0; i < 40; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/json/version`);
      version = await r.json();
      break;
    } catch (e) {
      await sleep(500);
    }
  }
  if (!version) {
    chrome.kill();
    throw new Error("chrome did not expose the debugging port");
  }
  console.log("chrome:", version["Browser"]);

  const cdp = await CDP.connect(version.webSocketDebuggerUrl);

  // Chrome 137+ ignores --load-extension; load it over CDP instead.
  let extId = null;
  try {
    const r = await cdp.send("Extensions.loadUnpacked", { path: EXT_DIR });
    extId = r.id;
    console.log("Extensions.loadUnpacked ->", r.id);
  } catch (e) {
    console.log("Extensions.loadUnpacked failed:", e.message);
  }
  if (!extId) {
    for (let i = 0; i < 30 && !extId; i++) {
      const { targetInfos } = await cdp.send("Target.getTargets");
      const sw = targetInfos.find((t) => t.type === "service_worker" && t.url.includes("/background.js"));
      if (sw) extId = sw.url.split("/")[2];
      else await sleep(500);
    }
  }
  if (!extId) {
    const { targetInfos } = await cdp.send("Target.getTargets");
    console.log("targets:", targetInfos.map((t) => t.type + " " + t.url).join("\n         "));
    chrome.kill();
    throw new Error("extension did not load");
  }
  console.log("extension id:", extId);

  // diagnostics: is the service worker running, and did it register the script?
  await sleep(2000);
  const { targetInfos } = await cdp.send("Target.getTargets");
  console.log("  targets:", targetInfos.map((t) => t.type + " " + t.url).join("\n           "));
  const swTarget = targetInfos.find((t) => t.type === "service_worker" && t.url.includes(extId));
  if (swTarget) {
    const { sessionId: sw } = await cdp.send("Target.attachToTarget", { targetId: swTarget.targetId, flatten: true });
    await cdp.send("Runtime.enable", {}, sw);
    try {
      const r = await cdp.send("Runtime.evaluate", {
        expression: `(async () => JSON.stringify({
          manifest: chrome.runtime.getManifest().name,
          scripts: await chrome.scripting.getRegisteredContentScripts(),
          storage: await chrome.storage.sync.get(null)
        }))()`,
        awaitPromise: true,
        returnByValue: true,
      }, sw);
      console.log("  service worker state:", r.result.value);
    } catch (e) {
      console.log("  service worker query failed:", e.message);
    }
  } else {
    console.log("  service worker for this extension: NOT RUNNING");
  }

  const evalIn = async (session, expr) => {
    const r = await cdp.send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true }, session);
    if (r.exceptionDetails) throw new Error("eval failed: " + JSON.stringify(r.exceptionDetails.exception));
    return r.result.value;
  };

  const waitFor = async (session, expr, tries = 40) => {
    for (let i = 0; i < tries; i++) {
      const v = await evalIn(session, `(() => { try { return ${expr}; } catch (e) { return null; } })()`);
      if (v) return v;
      await sleep(300);
    }
    return null;
  };

  // ---------- A. content script on a tunnel page ----------
  console.log("\n=== A. content script (隧道页) ===");
  const { targetId: directId } = await cdp.send("Target.createTarget", { url: TUNNEL_URL });
  const { sessionId: direct } = await cdp.send("Target.attachToTarget", { targetId: directId, flatten: true });
  await cdp.send("Runtime.enable", {}, direct);
  await cdp.send("Page.enable", {}, direct);
  await cdp.send("Log.enable", {}, direct).catch(() => {});
  cdp.on("Runtime.exceptionThrown", (p, sid) => {
    if (sid === direct) console.log("  [page exception]", JSON.stringify(p).slice(0, 400));
  });
  cdp.on("Log.entryAdded", (p, sid) => {
    if (sid === direct) console.log("  [page log]", p.entry && (p.entry.level + " " + p.entry.text).slice(0, 300));
  });

  let outA = "";
  for (let i = 0; i < 50; i++) {
    outA = await evalIn(direct, `(document.getElementById("out")||{}).textContent || ""`);
    if (outA && outA !== "PENDING") break;
    await sleep(400);
  }
  let patchedA = await evalIn(direct, `!!window.__TUNNEL_PATCHED__`);
  const metaA = await evalIn(direct, `JSON.stringify(window.__TUNNEL__||null)`);
  const fetchA = await evalIn(direct, `!!(window.fetch && window.fetch.__tunnelPatched)`);
  // decisive check: did the runtime fetch/XHR actually go through the tunnel path?
  const resA = await evalIn(direct, `JSON.stringify(performance.getEntriesByType("resource").map(e=>e.name).filter(n=>n.indexOf("/p/")>=0||n.indexOf("/demo/api")>=0))`);
  console.log("  content script patched :", patchedA);
  console.log("  fetch patched          :", fetchA);
  console.log("  window.__TUNNEL__      :", metaA);
  console.log("  page output            :", outA);
  console.log("  resource requests      :", resA);

  // ---------- B. popup ----------
  console.log("\n=== B. popup ===");
  const { targetId: popupId } = await cdp.send("Target.createTarget", { url: `chrome-extension://${extId}/popup.html` });
  const { sessionId: popup } = await cdp.send("Target.attachToTarget", { targetId: popupId, flatten: true });
  await cdp.send("Runtime.enable", {}, popup);
  await cdp.send("Page.enable", {}, popup);

  const ready = await waitFor(popup, `document.readyState === "complete" && !!document.getElementById("base")`);
  console.log("  popup ready:", !!ready);
  if (!ready) {
    const html = await evalIn(popup, `(document.body && document.body.innerText || "").slice(0, 200)`);
    console.log("  popup body:", JSON.stringify(html));
  }

  const cfg = JSON.parse(process.env.TUNNEL_CFG || "{}");
  if (ready) {
    await evalIn(popup, `(() => {
      const set = (id, v) => { const el = document.getElementById(id); el.value = v; };
      set("base", ${JSON.stringify(cfg.base || "")});
      set("name", ${JSON.stringify(cfg.name || "")});
      set("secret", ${JSON.stringify(cfg.secret || "")});
      set("url", ${JSON.stringify(TUNNEL_URL)});
      document.getElementById("open").click();
      return true;
    })()`);
    await sleep(1500);
    const status = await evalIn(popup, `document.getElementById("status").textContent`);
    console.log("  popup status:", status);
  }

  // ---------- C. the tab the popup opened ----------
  console.log("\n=== C. popup 开出的标签页 ===");
  let pageTarget = null;
  for (let i = 0; i < 30 && !pageTarget; i++) {
    const { targetInfos } = await cdp.send("Target.getTargets");
    pageTarget = targetInfos.find((t) => t.type === "page" && t.url.includes("/s/") && t.targetId !== directId);
    if (!pageTarget) await sleep(500);
  }
  console.log("  tab opened by popup:", pageTarget ? pageTarget.url : "(none)");
  if (pageTarget) {
    const { sessionId: page } = await cdp.send("Target.attachToTarget", { targetId: pageTarget.targetId, flatten: true });
    await cdp.send("Runtime.enable", {}, page);
    let outC = "";
    for (let i = 0; i < 40; i++) {
      outC = await evalIn(page, `(document.getElementById("out")||{}).textContent || ""`);
      if (outC && outC !== "PENDING") break;
      await sleep(400);
    }
    const patchedC = await evalIn(page, `!!window.__TUNNEL_PATCHED__`);
    console.log("  content script patched :", patchedC);
    console.log("  page output            :", outC);
    if (patchedC) {
      outA = outC;
      patchedA = patchedC;
    }  }

  chrome.kill();
  await sleep(500);

  const ok =
    patchedA && fetchA && /FETCH_OK/.test(outA) && /XHR_OK/.test(outA) &&
    /\/p\//.test(resA || "") && !!pageTarget;
  console.log(ok ? "\nRESULT: PASS" : "\nRESULT: FAIL");
  process.exit(ok ? 0 : 1);
}

main().catch((e) => {
  console.error("ERROR:", e.message);
  process.exit(1);
});
