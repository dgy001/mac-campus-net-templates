/**
 * 通过 CDP 把 unpacked 扩展装进当前 Chrome 实例（Chrome 137+ 的唯一可行路径）。
 *   node install-extension.js <extension-dir> [--port 9777] [--verify <url>]
 */
const fs = require("node:fs");

const EXT_DIR = process.argv[2];
const PORT = Number((process.argv.find((a) => a.startsWith("--port=")) || "--port=9777").split("=")[1]);
const VERIFY = (process.argv.find((a) => a.startsWith("--verify=")) || "").split("=").slice(1).join("=");

class CDP {
  constructor(ws) { this.ws = ws; this.id = 0; this.pending = new Map(); }
  static async connect(url) {
    const ws = new WebSocket(url);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("ws error")); });
    const c = new CDP(ws);
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id && c.pending.has(m.id)) {
        const p = c.pending.get(m.id); c.pending.delete(m.id);
        m.error ? p.reject(new Error(JSON.stringify(m.error))) : p.resolve(m.result);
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
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error("timeout " + method)); } }, 25000);
    });
  }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let version = null;
  for (let i = 0; i < 40 && !version; i++) {
    try {
      version = await (await fetch(`http://127.0.0.1:${PORT}/json/version`)).json();
    } catch (e) {
      await sleep(500);
    }
  }
  if (!version) throw new Error("devtools not reachable on port " + PORT);

  const cdp = await CDP.connect(version.webSocketDebuggerUrl);

  let extId = null;
  try {
    const r = await cdp.send("Extensions.loadUnpacked", { path: EXT_DIR });
    extId = r.id;
    console.log("installed:", extId);
  } catch (e) {
    // already loaded is fine
    console.log("loadUnpacked:", e.message);
    const { targetInfos } = await cdp.send("Target.getTargets");
    const sw = targetInfos.find((t) => t.type === "service_worker" && t.url.includes("/background.js"));
    if (sw) extId = sw.url.split("/")[2];
    console.log("existing id:", extId);
  }

  if (VERIFY && extId) {
    const { targetId } = await cdp.send("Target.createTarget", { url: VERIFY });
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
    await cdp.send("Runtime.enable", {}, sessionId);
    let patched = false;
    for (let i = 0; i < 30; i++) {
      const r = await cdp.send("Runtime.evaluate", {
        expression: `!!window.__TUNNEL_PATCHED__`,
        returnByValue: true,
      }, sessionId);
      patched = !!r.result.value;
      if (patched) break;
      await sleep(500);
    }
    console.log("content script injected:", patched);
    process.exit(patched ? 0 : 2);
  }
  process.exit(0);
})().catch((e) => {
  console.error("ERROR:", e.message);
  process.exit(1);
});
