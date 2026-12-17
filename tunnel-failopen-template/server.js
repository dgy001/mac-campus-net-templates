/**
 * QW Pages tunnel server.
 *
 * Runs on Alibaba Cloud Function Compute (Node.js, port 8081).
 *
 * The platform gateway imposes two hard limits that shape this design:
 *   1. A request body is fully buffered by the gateway before the origin sees it,
 *      so one HTTP request can never be full duplex.
 *   2. A single response is cut at roughly 60s.
 * Therefore the tunnel is split into two independent half duplex channels:
 *      client -> target : POST /t/write?sid=..      (short request, raw body)
 *      target -> client : GET  /t/stream?sid=..&sec=.. (long poll, streamed)
 *
 * Both channels must land on the same FC instance. The edge pins a client to
 * one instance, so sessions held in process memory survive across requests.
 */
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");

const PORT = Number(process.env.PORT || 8081);
const HOST = process.env.HOST || "0.0.0.0";
const INSTANCE = os.hostname();

/** TCP sessions (forward tunnel): sid -> socket state. */
const sessions = new Map();
/** Registered agents (reverse tunnel): name -> agent slot. */
const agents = new Map();

const stats = { opens: 0, writes: 0, streams: 0, inboundServed: 0 };

function json(res, obj, code = 200) {
  res.writeHead(code, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  });
  res.end(JSON.stringify(obj, null, 2));
}

function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => resolve(Buffer.concat(chunks)));
    req.on("error", () => resolve(Buffer.concat(chunks)));
  });
}

function splitTarget(target) {
  const idx = target.lastIndexOf(":");
  return { host: target.slice(0, idx), port: Number(target.slice(idx + 1) || 80) };
}

/* ------------------------------------------------------------------ */
/* forward tunnel: a persistent TCP socket to an arbitrary target      */
/* ------------------------------------------------------------------ */

function openSocket(target) {
  const { host, port } = splitTarget(target);
  const sid = "s" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const sock = net.connect({ host, port });
  sock.setNoDelay(true);
  const st = {
    sid, sock, host, port,
    buf: Buffer.alloc(0),
    bytes: 0,
    closed: false,
    error: null,
    connected: false,
    openedAt: Date.now(),
  };
  sock.on("data", (d) => {
    st.buf = Buffer.concat([st.buf, d]);
    st.bytes += d.length;
  });
  sock.on("error", (e) => {
    st.error = String((e && e.message) || e);
  });
  sock.on("close", () => {
    st.closed = true;
  });
  return st;
}

async function waitConnected(st, timeoutMs = 8000) {
  await new Promise((resolve) => {
    const t = setTimeout(resolve, timeoutMs);
    st.sock.once("connect", () => {
      st.connected = true;
      clearTimeout(t);
      resolve();
    });
    st.sock.once("error", () => {
      clearTimeout(t);
      resolve();
    });
  });
  return st.connected;
}

/* ------------------------------------------------------------------ */
/* reverse tunnel: an inbound HTTP request queued for a remote agent     */
/* ------------------------------------------------------------------ */

function createAgent(name, key) {
  const slot = {
    name,
    key: key || "",
    pending: [],          // queued inbound requests
    waiting: [],          // resolvers waiting for a request
    inflight: new Map(),  // id -> inbound request awaiting an agent response
    lastSeen: Date.now(),
  };
  agents.set(name, slot);
  return slot;
}

function deliver(slot, item) {
  if (slot.waiting.length) {
    const resolve = slot.waiting.shift();
    resolve(item);
  } else {
    slot.pending.push(item);
    if (slot.pending.length > 32) slot.pending.shift();
  }
}

/* ------------------------------------------------------------------ */

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, "http://x");
  const p = url.pathname;

  if (p === "/favicon.ico") {
    res.writeHead(204);
    res.end();
    return;
  }

  /* ---------------- demo page (used to verify HTML resource rewriting) ---------------- */

  if (p === "/demo" || p === "/demo/") {
    const html = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>tunnel demo page</title>
<link rel="stylesheet" href="/demo/style.css">
<link rel="icon" href="/demo/pixel.gif">
</head>
<body>
<h1>tunnel demo</h1>
<img src="/demo/pixel.gif" width="8" height="8" alt="dot">
<p>relative: <a href="page2.html">page2</a></p>
<p>root-relative: <a href="/demo/page2.html">page2</a></p>
<p>absolute: <a href="https://www.baidu.com/">baidu</a></p>
<script src="app.js"></script>
</body>
</html>`;
    res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
    res.end(html);
    return;
  }

  if (p === "/demo/style.css") {
    res.writeHead(200, { "content-type": "text/css; charset=utf-8", "cache-control": "no-store" });
    res.end("body{font-family:system-ui}h1{color:#2b6}\n");
    return;
  }

  if (p === "/demo/app.js") {
    res.writeHead(200, { "content-type": "application/javascript; charset=utf-8", "cache-control": "no-store" });
    res.end('document.title="tunnel demo js loaded";console.log("demo js ok");\n');
    return;
  }

  if (p === "/demo/pixel.gif") {
    res.writeHead(200, { "content-type": "image/gif", "cache-control": "no-store" });
    res.end(Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64"));
    return;
  }

  if (p === "/demo/page2.html") {
    res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
    res.end("<!DOCTYPE html><title>page2</title><p>page2 body</p>\n");
    return;
  }

  if (p === "/demo/api") {
    res.writeHead(200, { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" });
    res.end(JSON.stringify({ ok: true, from: "demo-api", ts: Date.now() }));
    return;
  }

  // A page whose content only appears if fetch()/XHR was rewritten to the
  // tunnel. Used to verify the browser extension end to end.
  if (p === "/demo/fetch.html") {
    const html = `<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>fetch rewrite test</title></head>
<body>
<h1 id="out">PENDING</h1>
<script>
fetch("/demo/api")
  .then(r => r.text())
  .then(t => { document.getElementById("out").textContent = "FETCH_OK:" + t; })
  .catch(e => { document.getElementById("out").textContent = "FETCH_FAIL:" + e; });
var x = new XMLHttpRequest();
x.open("GET", "/demo/api");
x.onload = function () { document.getElementById("out").textContent += " | XHR_OK:" + x.responseText; };
x.onerror = function () { document.getElementById("out").textContent += " | XHR_FAIL"; };
x.send();
</script>
</body>
</html>`;
    res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
    res.end(html);
    return;
  }

  /* ---------------- service info ---------------- */

  if (p === "/" || p === "/t/info") {
    json(res, {
      ok: true,
      rev: 26,
      instance: INSTANCE,
      pid: process.pid,
      uptimeSec: Math.round(process.uptime()),
      forwardSessions: sessions.size,
      agents: [...agents.keys()],
      stats,
    });
    return;
  }

  /* ---------------- forward tunnel ---------------- */

  if (p === "/t/open") {
    const target = url.searchParams.get("target") || "";
    if (!target) {
      json(res, { error: "target required, e.g. ?target=host:port" }, 400);
      return;
    }
    const st = openSocket(target);
    const ok = await waitConnected(st);
    if (!ok) {
      json(res, { error: st.error || "connect failed", target }, 502);
      return;
    }
    // Optional: the first bytes of the stream may ride along as the body, which
    // saves a whole round trip per new connection (notably the TLS ClientHello).
    const first = await readBody(req);
    if (first.length) {
      try {
        st.sock.write(first);
        stats.writes++;
      } catch (e) {}
    }
    sessions.set(st.sid, st);
    stats.opens++;
    json(res, { sid: st.sid, host: st.host, port: st.port, instance: INSTANCE });
    return;
  }

  if (p === "/t/write") {
    const st = sessions.get(url.searchParams.get("sid"));
    if (!st) {
      json(res, { error: "unknown sid" }, 404);
      return;
    }
    const body = await readBody(req);
    if (body.length) {
      try {
        st.sock.write(body);
      } catch (e) {
        json(res, { error: String((e && e.message) || e) }, 500);
        return;
      }
      stats.writes++;
    }
    if (url.searchParams.get("fin") === "1") {
      try {
        st.sock.end(); // half close towards the target
      } catch (e) {}
    }
    json(res, { ok: true, written: body.length, pendingOut: st.buf.length, instance: INSTANCE });
    return;
  }

  if (p === "/t/stream") {
    const st = sessions.get(url.searchParams.get("sid"));
    if (!st) {
      json(res, { error: "unknown sid" }, 404);
      return;
    }
    // Stay well under the ~60s response ceiling; the client re-issues this window.
    const sec = Math.min(Number(url.searchParams.get("sec") || 50), 55);
    res.writeHead(200, {
      "content-type": "application/octet-stream",
      "cache-control": "no-store",
      "x-accel-buffering": "no", // required, otherwise the edge buffers the whole body
    });
    const t0 = Date.now();
    let written = 0;
    if (st.closed && st.buf.length === 0) {
      // target already gone, do not hold the window open
      res.end();
      stats.streams++;
      return;
    }
    const flush = () => {
      if (st.buf.length) {
        const b = st.buf;
        st.buf = Buffer.alloc(0);
        written += b.length;
        res.write(b);
      }
    };
    flush();
    const onData = () => flush();
    st.sock.on("data", onData);
    const timer = setInterval(flush, 80);
    const done = setTimeout(() => {
      clearInterval(timer);
      st.sock.off("data", onData);
      res.end();
    }, sec * 1000);
    st.sock.once("close", () => {
      clearInterval(timer);
      clearTimeout(done);
      if (!res.writableEnded) {
        res.end();
      }
    });
    res.on("close", () => {
      clearInterval(timer);
      clearTimeout(done);
    });
    stats.streams++;
    return;
  }

  if (p === "/t/poll") {
    const st = sessions.get(url.searchParams.get("sid"));
    if (!st) {
      json(res, { error: "unknown sid" }, 404);
      return;
    }
    const wait = Math.min(Number(url.searchParams.get("wait") || 0), 20000);
    if (wait > 0) await new Promise((r) => setTimeout(r, wait));
    const out = st.buf;
    st.buf = Buffer.alloc(0);
    json(res, {
      n: out.length,
      totalBytes: st.bytes,
      closed: st.closed,
      error: st.error,
      data: out.toString("base64"),
      instance: INSTANCE,
    });
    return;
  }

  if (p === "/t/close") {
    const st = sessions.get(url.searchParams.get("sid"));
    if (st) {
      try { st.sock.destroy(); } catch (e) {}
      sessions.delete(st.sid);
    }
    json(res, { ok: true });
    return;
  }

  /* ---------------- reverse tunnel ---------------- */

  if (p === "/t/register") {
    const name = url.searchParams.get("name") || "";
    const key = url.searchParams.get("k") || "";
    if (!name) {
      json(res, { error: "name required" }, 400);
      return;
    }
    const slot = createAgent(name, key);
    json(res, { ok: true, name, instance: INSTANCE, secured: !!key });
    return;
  }

  // Agent side: long poll for the next inbound request.
  if (p === "/t/pull") {
    const name = url.searchParams.get("name") || "";
    const key = url.searchParams.get("k") || "";
    let slot = agents.get(name);
    if (!slot) {
      slot = createAgent(name, key);
    }
    if (slot.key && key !== slot.key) {
      json(res, { error: "bad agent key" }, 403);
      return;
    }
    slot.lastSeen = Date.now();
    const wait = Math.min(Number(url.searchParams.get("wait") || 25), 25);
    const item = await new Promise((resolve) => {
      const onItem = (it) => {
        clearTimeout(timer);
        resolve(it);
      };
      const timer = setTimeout(() => {
        const idx = slot.waiting.indexOf(onItem);
        if (idx >= 0) slot.waiting.splice(idx, 1);
        resolve(null);
      }, wait * 1000);
      slot.waiting.push(onItem);
    });
    if (!item) {
      json(res, { ok: true, empty: true, instance: INSTANCE });
      return;
    }
    json(res, { ok: true, id: item.id, method: item.method, path: item.path, headers: item.headers, body: item.body.toString("base64") });
    return;
  }

  // Agent side: post the response back for a queued inbound request.
  if (p === "/t/respond") {
    const name = url.searchParams.get("name") || "";
    const id = url.searchParams.get("id");
    const slot = agents.get(name);
    if (!slot) {
      json(res, { error: "unknown agent" }, 404);
      return;
    }
    const body = await readBody(req);
    const item = slot.inflight.get(id);
    if (!item) {
      json(res, { error: "unknown request id" }, 404);
      return;
    }
    slot.inflight.delete(id);
    item._resolve({ payload: body });
    json(res, { ok: true, bytes: body.length });
    return;
  }
  // Public entry point: https://<page>/s/<agent>[/<key>]/<path...>
  if (p.startsWith("/s/")) {
    const rest = p.slice(3);
    const slash = rest.indexOf("/");
    const name = slash < 0 ? rest : rest.slice(0, slash);
    let subPath = slash < 0 ? "/" : rest.slice(slash);
    const slot = agents.get(name);
    if (!slot) {
      json(res, { error: `agent "${name}" is not registered` }, 404);
      return;
    }
    if (slot.key) {
      const keySeg = "/" + slot.key;
      if (!subPath.startsWith(keySeg)) {
        json(res, { error: "bad agent key" }, 403);
        return;
      }
      subPath = subPath.slice(keySeg.length) || "/";
    }
    const body = await readBody(req);
    const id = "r" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
    const headers = {};
    for (const k of ["content-type", "accept", "user-agent", "cookie", "authorization"]) {
      if (req.headers[k]) headers[k] = req.headers[k];
    }
    // media streams need range requests to reach the target untouched
    for (const k of ["range", "if-range", "if-none-match", "if-modified-since"]) {
      if (req.headers[k]) headers[k] = req.headers[k];
    }
    const item = { id, method: req.method, path: subPath + (url.search || ""), headers, body, resolved: null };
    item.resolved = new Promise((resolve) => {
      item._resolve = resolve;
    });
    slot.inflight.set(id, item);
    deliver(slot, item);
    const timeout = Math.min(Number(url.searchParams.get("timeout") || 50), 55);
    const done = await Promise.race([
      item.resolved,
      new Promise((r) => setTimeout(() => r({ timeout: true }), timeout * 1000)),
    ]);
    if (done.timeout) {
      json(res, { error: "agent did not answer in time", agent: name }, 504);
      return;
    }
    const raw = done.payload || Buffer.alloc(0);
    const sep = raw.indexOf("\r\n\r\n");
    const head = sep >= 0 ? raw.slice(0, sep).toString("latin1") : "HTTP/1.1 200 OK\r\n";
    const payload = sep >= 0 ? raw.slice(sep + 4) : raw;
    let status = 200;
    const headersOut = { "cache-control": "no-store" };
    head.split("\r\n").forEach((line, i) => {
      if (i === 0) {
        const m = line.match(/HTTP\/1\.[01] (\d{3})/);
        if (m) status = Number(m[1]);
        return;
      }
      const idx = line.indexOf(":");
      if (idx > 0) {
        const k = line.slice(0, idx).trim().toLowerCase();
        const v = line.slice(idx + 1).trim();
        if (k in headersOut) {
          headersOut[k] = [].concat(headersOut[k], v); // keep repeated headers (set-cookie)
        } else {
          headersOut[k] = v;
        }
      }
    });
    delete headersOut["content-length"];
    delete headersOut["transfer-encoding"];
    res.writeHead(status, headersOut);
    res.end(payload);
    stats.inboundServed++;
    return;
  }

  json(res, { ok: true, instance: INSTANCE, paths: ["/t/info", "/t/open", "/t/write", "/t/stream", "/t/poll", "/t/register", "/t/pull", "/t/respond", "/s/<agent>/<path>"] }, 404);
});

server.listen(PORT, HOST, () => console.log(`tunnel server on ${HOST}:${PORT} instance=${INSTANCE}`));
