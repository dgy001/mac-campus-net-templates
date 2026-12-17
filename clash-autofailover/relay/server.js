/**
 * Authenticated QW Pages / Node.js half-duplex TCP tunnel relay (rev 26).
 *
 * Designed for Alibaba Cloud Function Compute / QW Pages (single file, zero deps),
 * where gateways buffer full request bodies and cut responses at ~60s:
 *   POST /t/open?target=host:port   (optional first bytes in body for rev>=26)
 *   POST /t/write?sid=..[&fin=1]    (client -> target)
 *   GET  /t/stream?sid=..&sec=50    (target -> client long poll)
 *   GET  /t/poll?sid=..             (session status)
 *
 * Security:
 *   Requires TUNNEL_KEY env var. All /t/* endpoints except /t/info require
 *   matching `x-tunnel-key` header or `?rk=` query parameter.
 */
const crypto = require("node:crypto");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");

const PORT = Number(process.env.PORT || 8081);
const HOST = process.env.HOST || "0.0.0.0";
const INSTANCE = os.hostname();
const TUNNEL_KEY = String(process.env.TUNNEL_KEY || "");

const MAX_BUFFER_BYTES = 4 * 1024 * 1024;
const IDLE_TIMEOUT_MS = 120 * 1000;
const CLOSED_LINGER_MS = 15 * 1000;

/** Active TCP sessions: sid -> session state */
const sessions = new Map();
const stats = { opens: 0, writes: 0, streams: 0, rejected: 0 };

function json(res, obj, code = 200) {
  res.writeHead(code, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  });
  res.end(JSON.stringify(obj, null, 2));
}

function readBody(req, limitBytes = 2 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on("data", (c) => {
      total += c.length;
      if (total > limitBytes) {
        req.destroy();
        reject(new Error("request body too large"));
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks)));
    req.on("error", () => resolve(Buffer.concat(chunks)));
  });
}

function constantTimeEquals(a, b) {
  const ba = Buffer.from(String(a || ""), "utf8");
  const bb = Buffer.from(String(b || ""), "utf8");
  if (ba.length === 0 || ba.length !== bb.length) return false;
  return crypto.timingSafeEqual(ba, bb);
}

function checkAuth(req, url, res) {
  if (!TUNNEL_KEY) {
    stats.rejected++;
    json(res, { error: "TUNNEL_KEY not configured on relay" }, 503);
    return false;
  }
  const provided = req.headers["x-tunnel-key"] || url.searchParams.get("rk") || "";
  if (!constantTimeEquals(provided, TUNNEL_KEY)) {
    stats.rejected++;
    json(res, { error: "forbidden" }, 403);
    return false;
  }
  return true;
}

function parseTarget(target) {
  const raw = String(target || "").trim();
  const m = /^\[([^\]]+)\]:(\d+)$/.exec(raw);
  if (m) {
    const port = Number(m[2]);
    if (port >= 1 && port <= 65535) return { host: m[1], port };
    return null;
  }
  const idx = raw.lastIndexOf(":");
  if (idx <= 0) return null;
  const host = raw.slice(0, idx);
  const port = Number(raw.slice(idx + 1));
  if (!host || !Number.isInteger(port) || port < 1 || port > 65535) return null;
  return { host, port };
}

function openSocket(host, port) {
  const sid = "s" + Date.now().toString(36) + crypto.randomBytes(4).toString("hex");
  const sock = net.connect({ host, port });
  sock.setNoDelay(true);
  const now = Date.now();
  const st = {
    sid,
    sock,
    host,
    port,
    buf: Buffer.alloc(0),
    bytes: 0,
    closed: false,
    error: null,
    connected: false,
    openedAt: now,
    lastActivity: now,
    onDataNotify: null,
    onCloseNotify: null,
  };
  sock.on("data", (d) => {
    st.lastActivity = Date.now();
    st.buf = Buffer.concat([st.buf, d]);
    st.bytes += d.length;
    if (st.buf.length >= MAX_BUFFER_BYTES && !sock.isPaused()) {
      sock.pause();
    }
    if (st.onDataNotify) st.onDataNotify();
  });
  sock.on("error", (e) => {
    st.error = String((e && e.message) || e);
  });
  sock.on("close", () => {
    st.closed = true;
    st.lastActivity = Date.now();
    if (st.onCloseNotify) st.onCloseNotify();
  });
  return st;
}

async function waitConnected(st, timeoutMs = 8000) {
  await new Promise((resolve) => {
    const t = setTimeout(resolve, timeoutMs);
    st.sock.once("connect", () => {
      st.connected = true;
      st.lastActivity = Date.now();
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

const reaper = setInterval(() => {
  const now = Date.now();
  for (const [sid, st] of sessions.entries()) {
    const idle = now - st.lastActivity;
    const staleClosed = st.closed && st.buf.length === 0 && idle > CLOSED_LINGER_MS;
    const staleIdle = idle > IDLE_TIMEOUT_MS;
    if (staleClosed || staleIdle) {
      try {
        st.sock.destroy();
      } catch (e) {}
      sessions.delete(sid);
    }
  }
}, 30000);
if (typeof reaper.unref === "function") reaper.unref();

const server = http.createServer(async (req, res) => {
  let url;
  try {
    url = new URL(req.url, "http://localhost");
  } catch (e) {
    json(res, { error: "bad url" }, 400);
    return;
  }
  const p = url.pathname;

  if (p === "/favicon.ico") {
    res.writeHead(204);
    res.end();
    return;
  }

  if (p === "/" || p === "/t/info") {
    json(res, {
      ok: true,
      rev: 26,
      instance: INSTANCE,
      pid: process.pid,
      uptimeSec: Math.round(process.uptime()),
      forwardSessions: sessions.size,
      authConfigured: Boolean(TUNNEL_KEY),
      stats,
    });
    return;
  }

  if (!p.startsWith("/t/")) {
    json(res, { error: "not found" }, 404);
    return;
  }

  if (!checkAuth(req, url, res)) return;

  if (p === "/t/open") {
    let body = Buffer.alloc(0);
    try {
      body = await readBody(req);
    } catch (e) {
      json(res, { error: e.message }, 413);
      return;
    }

    let targetStr = url.searchParams.get("target") || "";
    let first = body;
    if (!targetStr && body.length) {
      try {
        const parsed = JSON.parse(body.toString("utf8"));
        if (parsed && typeof parsed.target === "string") {
          targetStr = parsed.target;
          first = Buffer.alloc(0);
        }
      } catch (e) {}
    }

    const parsedTarget = parseTarget(targetStr);
    if (!parsedTarget) {
      json(res, { error: "valid target required, e.g. ?target=host:port" }, 400);
      return;
    }

    const st = openSocket(parsedTarget.host, parsedTarget.port);
    const ok = await waitConnected(st, 8000);
    if (!ok) {
      try {
        st.sock.destroy();
      } catch (e) {}
      json(res, { error: st.error || "connect failed" }, 502);
      return;
    }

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
    st.lastActivity = Date.now();
    let body = Buffer.alloc(0);
    try {
      body = await readBody(req);
    } catch (e) {
      json(res, { error: e.message }, 413);
      return;
    }
    if (body.length) {
      try {
        st.sock.write(body);
        stats.writes++;
      } catch (e) {
        json(res, { error: String((e && e.message) || e) }, 500);
        return;
      }
    }
    if (url.searchParams.get("fin") === "1") {
      try {
        st.sock.end();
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
    st.lastActivity = Date.now();
    const rawSec = Number(url.searchParams.get("sec") || 50);
    const sec = Math.max(1, Math.min(Number.isFinite(rawSec) ? rawSec : 50, 55));

    res.writeHead(200, {
      "content-type": "application/octet-stream",
      "cache-control": "no-store",
      "x-accel-buffering": "no",
    });

    if (st.closed && st.buf.length === 0) {
      res.end();
      stats.streams++;
      return;
    }

    let finished = false;
    const flush = () => {
      if (finished) return;
      if (st.buf.length) {
        const b = st.buf;
        st.buf = Buffer.alloc(0);
        st.lastActivity = Date.now();
        res.write(b);
        if (st.sock.isPaused()) st.sock.resume();
      }
    };

    const cleanup = () => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      if (st.onDataNotify === flush) st.onDataNotify = null;
      if (st.onCloseNotify === onClose) st.onCloseNotify = null;
      stats.streams++;
      try {
        res.end();
      } catch (e) {}
    };

    const onClose = () => {
      flush();
      cleanup();
    };

    const timer = setTimeout(cleanup, sec * 1000);
    st.onDataNotify = flush;
    st.onCloseNotify = onClose;
    req.on("close", cleanup);
    res.on("close", cleanup);

    flush();
    if (st.closed && st.buf.length === 0) cleanup();
    return;
  }

  if (p === "/t/poll") {
    const st = sessions.get(url.searchParams.get("sid"));
    if (!st) {
      json(res, { error: "unknown sid" }, 404);
      return;
    }
    st.lastActivity = Date.now();
    json(res, {
      ok: true,
      closed: st.closed && st.buf.length === 0,
      pending: st.buf.length,
      error: st.error,
    });
    return;
  }

  json(res, { error: "not found" }, 404);
});

server.listen(PORT, HOST, () => {
  console.log(`[relay] listening on ${HOST}:${PORT} (auth=${TUNNEL_KEY ? "enabled" : "DISABLED"})`);
});
