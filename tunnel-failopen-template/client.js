#!/usr/bin/env node
/**
 * QW Pages tunnel client.
 *
 * The Pages runtime cannot do full duplex on a single HTTP request: the edge
 * buffers the whole request body before the origin sees it, and cuts a single
 * response at ~60s. The tunnel is therefore split into two channels:
 *
 *   local -> target : POST /t/write?sid=..   (short request, raw body)
 *   target -> local : GET  /t/stream?sid=..   (long poll, streamed bytes)
 *
 * Both requests are pinned to the same FC instance by the edge's affinity
 * cookie, so the TCP socket held in server memory survives across requests.
 *
 * Modes:
 *   forward : expose a local port that is relayed to a remote host:port
 *   agent   : reverse tunnel. Serves a local HTTP service, and/or proxies
 *             arbitrary URLs under /s/<name>/p/<base64url(target)>
 *
 * Note on browser proxying: the edge rejects the standard proxy request line
 * (`GET http://host/ HTTP/1.1`) with 403 X-Tengine-Error: non-existent
 * domain, and rejects CONNECT with 405. A browser configured with this page
 * as its proxy therefore cannot load https:// pages at all. The /p/ path form
 * below is the working alternative: the browser talks to the Pages URL
 * directly, and the agent performs the fetch, so the egress IP is the agent's
 * machine rather than the FC runtime's mainland-China address.
 */
const net = require("node:net");
const http = require("node:http");
const crypto = require("node:crypto");
const { once } = require("node:events");

const DEFAULT_BASE = process.env.TUNNEL_BASE || "https://your-relay.example.com";

const args = process.argv.slice(2);
const mode = args[0];
const opt = {};
for (let i = 1; i < args.length; i++) {
  if (args[i].startsWith("--")) {
    const key = args[i].slice(2);
    const next = args[i + 1];
    if (next && !next.startsWith("--")) {
      opt[key] = next;
      i++;
    } else {
      opt[key] = true;
    }
  }
}

const BASE = opt.base || DEFAULT_BASE;

// Shared relay key (authed relays require it on every /t/* call).
const KEY = opt.key || process.env.TUNNEL_KEY || "";

/* ------------------------------------------------------------------ */
/* cookie jar: keeps every request on the same edge node / FC instance */
/* ------------------------------------------------------------------ */

const cookies = new Map();

function remember(res) {
  const list = res.headers.getSetCookie ? res.headers.getSetCookie() : [];
  for (const c of list) {
    const kv = c.split(";")[0];
    const i = kv.indexOf("=");
    if (i > 0) cookies.set(kv.slice(0, i).trim(), kv.slice(i + 1).trim());
  }
}

function cookieHeader() {
  return [...cookies].map(([k, v]) => `${k}=${v}`).join("; ");
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers);
  const ck = cookieHeader();
  if (ck) headers.cookie = ck;
  if (KEY && path.startsWith("/t/")) headers["x-tunnel-key"] = KEY;
  const res = await fetch(BASE + path, Object.assign({}, opts, { headers }));
  remember(res);
  return res;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * Optional Host header rewrite.
 * The tunnel is a byte pipe, so the client's own Host header (127.0.0.1:1080)
 * would otherwise reach the target and most HTTP servers reject it.
 * Only applied to a first chunk that is clearly an HTTP request.
 */
const HTTP_METHODS = /^(GET|POST|HEAD|PUT|DELETE|OPTIONS|PATCH|TRACE) /;

function rewriteHost(buf, host) {
  const s = buf.toString("latin1");
  if (!HTTP_METHODS.test(s)) return buf;
  const i = s.search(/\r\nHost:[^\r\n]*/i);
  if (i < 0) return buf;
  const j = s.indexOf("\r\n", i);
  return Buffer.concat([
    Buffer.from(s.slice(0, i), "latin1"),
    Buffer.from("\r\nHost: " + host, "latin1"),
    Buffer.from(s.slice(j), "latin1"),
  ]);
}

/* ------------------------------------------------------------------ */
/* forward mode                                                        */
/* ------------------------------------------------------------------ */

async function openSession(target, first) {
  // rev >= 26 relays accept the head of the stream as the POST body, which
  // removes one full round trip per new connection (TLS ClientHello included).
  const merged = first && first.length && relayRev >= 26;
  const res = await api(
    `/t/open?target=${encodeURIComponent(target)}`,
    merged ? { method: "POST", body: first } : {},
  );
  const text = await res.text();
  let j;
  try {
    j = JSON.parse(text);
  } catch (e) {
    // The platform swaps any origin 5xx body for its own HTML error page, so a
    // failed connect (e.g. the target is unreachable from the FC runtime) shows
    // up as this page instead of the relay's JSON.
    throw new Error(
      `relay returned an HTML error page (HTTP ${res.status}); ` +
        `the target is probably unreachable from the relay: ${target}`,
    );
  }
  if (!j.sid) throw new Error("open failed: " + JSON.stringify(j));
  return { sid: j.sid, merged };
}

/**
 * Relay one local byte stream to `target` through the two tunnel channels.
 * forward mode pins one target; proxy mode derives the target per connection.
 */
let relayRev = 0;

async function detectRelay() {
  try {
    const r = await api("/t/info");
    const j = await r.json();
    relayRev = Number(j.rev || 0);
  } catch (e) {
    relayRev = 0;
  }
}

async function relay(local, target, o = {}) {
  local.on("error", () => {});
  let done = false;
  let firstChunkDone = false;
  let pending = [];
  let pendingLen = 0;
  let wantFin = false;
  let inflight = false;
  let opened = false;

  // With a rev>=26 relay the first record can travel inside /t/open, so wait a
  // few milliseconds for it instead of paying a separate /t/write round trip.
  let first = o.initial || null;
  if (o.grabFirst && !first && relayRev >= 26) {
    first = await new Promise((resolve) => {
      const on = (d) => {
        clearTimeout(timer);
        local.off("data", on);
        local.pause();
        resolve(d);
      };
      const timer = setTimeout(() => {
        local.off("data", on);
        resolve(null);
      }, 12);
      local.on("data", on);
    });
  }

  const flush = async () => {
    if (!opened || done || inflight) return;
    if (!pending.length && !wantFin) return;
    inflight = true;
    const chunk = pending.length ? Buffer.concat(pending) : Buffer.alloc(0);
    const fin = wantFin;
    pending = [];
    pendingLen = 0;
    wantFin = false;
    try {
      const res = await api(`/t/write?sid=${sid}${fin ? "&fin=1" : ""}`, {
        method: "POST",
        body: chunk,
        headers: { "content-type": "application/octet-stream" },
      });
      if (res.status === 404) {
        // session lost (instance recycled) -> open a new one and keep going
        sid = (await openSession(target)).sid;
      }
      await res.arrayBuffer();
    } catch (e) {
      await sleep(500);
    } finally {
      inflight = false;
      if (!done && (pending.length || wantFin)) flush();
    }
  };

  const push = (d) => {
    if (!firstChunkDone) {
      firstChunkDone = true;
      if (o.rewriteHost) d = rewriteHost(d, target);
    }
    pending.push(d);
    pendingLen += d.length;
    if (opened) flush(); // no artificial delay: send as soon as the link is idle
  };

  local.on("data", (d) => {
    if (!done) push(d);
  });
  local.on("end", () => {
    wantFin = true;
    if (opened) flush();
  });
  local.on("close", () => {
    done = true;
  });

  let sid;
  let merged = false;
  try {
    const s0 = await openSession(target, first);
    sid = s0.sid;
    merged = s0.merged;
  } catch (e) {
    console.error(`[tunnel] open ${target} failed:`, e.message);
    local.end();
    return;
  }
  if (first && first.length && !merged) push(first);
  opened = true;
  if (first) local.resume();
  console.log(`[tunnel] session ${sid} -> ${target}${o.label ? "  (" + o.label + ")" : ""}${merged ? " [merged]" : ""}`);
  flush();

  // reader channel: re-issue the stream window until the target closes
  while (!done) {
    try {
      const res = await api(`/t/stream?sid=${sid}&sec=50`);
      if (res.status === 404) {
        sid = (await openSession(target)).sid;
        continue;
      }
      for await (const chunk of res.body) {
        if (done) break;
        const buf = Buffer.from(chunk);
        if (!local.write(buf)) await once(local, "drain");
      }
      if (done) break;
      const pr = await api(`/t/poll?sid=${sid}&wait=0`);
      const pj = await pr.json();
      if (pj.closed) break;
    } catch (e) {
      await sleep(1000);
    }
  }
  done = true;
  local.end();
}

async function forwardMode() {
  const target = opt.target;
  const listenHost = opt.listen ? String(opt.listen).split(":")[0] : "127.0.0.1";
  const listenPort = Number(opt.listen ? String(opt.listen).split(":")[1] : 1080);
  if (!target) {
    console.error("usage: node client.js forward --target host:port --listen 127.0.0.1:1080");
    process.exit(1);
  }

  const server = net.createServer((local) => {
    relay(local, target, { rewriteHost: opt["no-rewrite-host"] !== true });
  });

  await detectRelay();
  server.listen(listenPort, listenHost, () => {
    console.log(`[tunnel] listening on ${listenHost}:${listenPort} -> ${target} via ${BASE}`);
  });
}

/* ------------------------------------------------------------------ */
/* proxy mode: a local HTTP proxy whose egress is the relay's network   */
/* ------------------------------------------------------------------ */

/* --- bypass: hosts that must NOT go through the tunnel ---------------- *
 * The campus network reaches its own services (campus.example.edu, qwenwork.*,
 * dingtalk.com, aliyun ...) directly, and some of them are intranet-only.
 * Sending them to the relay would break them, so they are dialled from this
 * machine instead. Two layers do this: the PAC handed to the system keeps
 * those hosts out of the proxy entirely, and this list catches clients that
 * ignore PAC (or an app that was pointed at the proxy by hand).
 */
const fs = require("node:fs");

const bypassSuffixes = [];
const bypassFallbacks = []; // campus squid, used when a direct dial fails

function loadBypassFile(path) {
  if (!path) return;
  let text;
  try {
    text = fs.readFileSync(path, "utf8");
  } catch (e) {
    console.error(`[bypass] cannot read ${path}: ${e.message}`);
    return;
  }
  for (const raw of text.split(/\r?\n/)) {
    let line = raw.split("#")[0].trim().toLowerCase();
    if (!line) continue;
    if (line.startsWith("*.")) line = line.slice(2);
    if (line.startsWith(".")) line = line.slice(1);
    line = line.replace(/\/+$/, "");
    if (line) bypassSuffixes.push(line);
  }
  console.log(`[bypass] ${bypassSuffixes.length} suffixes from ${path}`);
}

function addBypassFallbacks(spec) {
  for (const item of String(spec || "").split(",")) {
    const t = item.trim();
    if (!t) continue;
    const i = t.lastIndexOf(":");
    if (i <= 0) continue;
    bypassFallbacks.push({ host: t.slice(0, i), port: Number(t.slice(i + 1)) });
  }
  if (bypassFallbacks.length) {
    console.log(`[bypass] fallback egress: ${bypassFallbacks.map((f) => f.host + ":" + f.port).join(", ")}`);
  }
}

function splitHostPort(s) {
  const m = /^\[([^\]]+)\]:(\d+)$/.exec(s);
  if (m) return { host: m[1], port: Number(m[2]) };
  const i = s.lastIndexOf(":");
  if (i < 0) return { host: s, port: 80 };
  return { host: s.slice(0, i), port: Number(s.slice(i + 1)) };
}

/** Loopback / RFC1918 / link-local / single-label intranet names. */
function isPrivateHost(h) {
  if (!h) return false;
  if (h === "localhost" || h === "::1") return true;
  if (/\.(local|lan|home|internal|intranet)$/.test(h)) return true;
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h);
  if (m) {
    const a = +m[1];
    const b = +m[2];
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 169 && b === 254) return true;
    return false;
  }
  if (h.indexOf(":") >= 0) return true; // any other IPv6 literal
  if (h.indexOf(".") < 0) return true; // single-label name
  return false;
}

/** null = tunnel it, else the reason it is dialled directly. */
function bypassReason(host) {
  const h = String(host || "").toLowerCase().replace(/\.$/, "");
  if (!h) return null;
  if (isPrivateHost(h)) return "private";
  for (const s of bypassSuffixes) {
    if (h === s || h.endsWith("." + s)) return "campus";
  }
  return null;
}

function dial(host, port, timeoutMs) {
  return new Promise((resolve, reject) => {
    const sock = net.connect({ host, port });
    const timer = setTimeout(() => {
      sock.destroy();
      reject(new Error("connect timeout"));
    }, timeoutMs);
    sock.once("connect", () => {
      clearTimeout(timer);
      resolve(sock);
    });
    sock.once("error", (e) => {
      clearTimeout(timer);
      reject(e);
    });
  });
}

/** Splice a client socket to an upstream socket, both directions. */
function splice(local, upstream, initial) {
  const end = (a, b) => () => {
    try {
      b.destroy();
    } catch (e) {}
  };
  local.on("error", end(local, upstream));
  upstream.on("error", end(upstream, local));
  local.on("close", end(local, upstream));
  upstream.on("close", end(upstream, local));
  local.pipe(upstream);
  upstream.pipe(local);
  if (initial && initial.length) upstream.write(initial);
}

/** Read exactly one HTTP response head (for CONNECT through a proxy). */
function readHttpHead(sock, timeoutMs) {
  return new Promise((resolve, reject) => {
    let buf = Buffer.alloc(0);
    const timer = setTimeout(() => {
      cleanup();
      reject(new Error("proxy handshake timeout"));
    }, timeoutMs);
    const cleanup = () => {
      clearTimeout(timer);
      sock.removeListener("data", onData);
      sock.removeListener("error", onErr);
    };
    const onErr = (e) => {
      cleanup();
      reject(e);
    };
    const onData = (d) => {
      buf = Buffer.concat([buf, d]);
      const i = buf.indexOf("\r\n\r\n");
      if (i < 0) {
        if (buf.length > 16384) {
          cleanup();
          reject(new Error("proxy handshake too large"));
        }
        return;
      }
      cleanup();
      const head = buf.slice(0, i).toString("latin1");
      const rest = buf.slice(i + 4);
      const code = Number((head.match(/^HTTP\/\d\.\d (\d{3})/) || [])[1] || 0);
      sock.pause();
      resolve({ code, head, rest });
    };
    sock.on("data", onData);
    sock.on("error", onErr);
  });
}

/**
 * Dial a bypassed target from this machine. Falls back to the campus squid
 * (which the campus network normally uses for its own public services) when
 * the direct route is refused.
 *
 * Returns the socket plus how it was reached; the caller writes the request
 * head itself, because the two routes want different request forms
 * (origin-form for a direct dial, absolute-form for a proxy hop).
 */
async function dialBypass(target, mode) {
  const { host, port } = splitHostPort(target);
  try {
    return { sock: await dial(host, port, 1500), via: "direct" };
  } catch (e) {
    if (!bypassFallbacks.length) throw e;
  }
  for (const fb of bypassFallbacks) {
    let sock;
    try {
      sock = await dial(fb.host, fb.port, 1500);
    } catch (e) {
      continue;
    }
    try {
      if (mode === "connect") {
        sock.write(`CONNECT ${target} HTTP/1.1\r\nHost: ${target}\r\nProxy-Connection: keep-alive\r\n\r\n`);
        const res = await readHttpHead(sock, 3000);
        if (res.code !== 200) {
          sock.destroy();
          continue;
        }
        if (res.rest.length) sock.unshift(res.rest);
      }
      return { sock, via: `${fb.host}:${fb.port}` };
    } catch (e) {
      try {
        sock.destroy();
      } catch (e2) {}
    }
  }
  throw new Error(`no route to ${target} (direct + ${bypassFallbacks.length} fallback)`);
}

function absoluteTarget(u) {
  const port = u.port || (u.protocol === "https:" ? "443" : "80");
  return `${u.hostname}:${port}`;
}

/**
 * Rebuild the browser's absolute-form request. Default is origin-form plus a
 * correct Host, which is what a direct dial needs; `absolute` keeps the full
 * URL, which is what a proxy hop (campus squid) needs.
 */
function rebuildHead(req, u, absolute) {
  const target = absolute ? u.href : u.pathname + u.search;
  const lines = [`${req.method} ${target} HTTP/1.1`];
  const raw = req.rawHeaders;
  for (let i = 0; i < raw.length; i += 2) {
    const k = raw[i];
    const lower = k.toLowerCase();
    if (lower === "host" || lower === "connection" || lower === "proxy-connection") continue;
    lines.push(`${k}: ${raw[i + 1]}`);
  }
  lines.push(`Host: ${u.host}`);
  lines.push("Connection: close");
  return Buffer.from(lines.join("\r\n") + "\r\n\r\n", "latin1");
}

/**
 * Point a browser or curl at this port:
 *   https://host  -> CONNECT host:443, raw TLS bytes spliced through the tunnel
 *   http://host   -> absolute-form request rewritten to origin-form
 * The TCP connection to the destination is opened by the relay (Aliyun FC), so
 * the egress IP is the relay's, not this machine's.
 */
async function proxyMode() {
  const listenHost = opt.listen ? String(opt.listen).split(":")[0] : "127.0.0.1";
  const listenPort = Number(opt.listen ? String(opt.listen).split(":")[1] : 3128);

  loadBypassFile(opt["bypass-file"] || process.env.TUNNEL_BYPASS_FILE);
  addBypassFallbacks(opt["bypass-fallback"] || process.env.TUNNEL_BYPASS_FALLBACK);

  const server = http.createServer((req, res) => {
    let u;
    try {
      u = new URL(req.url);
    } catch (e) {
      res.writeHead(400, { "content-type": "text/plain" });
      res.end("proxy mode expects an absolute URL\n");
      return;
    }
    if (u.protocol !== "http:" && u.protocol !== "https:") {
      res.writeHead(400, { "content-type": "text/plain" });
      res.end("only http/https\n");
      return;
    }
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const reason = bypassReason(u.hostname);
      if (reason) {
        // keep the campus network's own sites off the tunnel
        (async () => {
          try {
            const { sock, via } = await dialBypass(absoluteTarget(u), "http");
            console.log(`[bypass:${reason}] ${req.method} ${u.href} -> ${via}`);
            // direct dial needs origin-form, a proxy hop needs absolute-form
            const head = rebuildHead(req, u, via !== "direct");
            sock.write(Buffer.concat([head, ...chunks]));
            splice(req.socket, sock, null);
          } catch (e) {
            console.error(`[bypass:${reason}] ${u.href} failed: ${e.message}`);
            try {
              req.socket.end("HTTP/1.1 502 Bad Gateway\r\ncontent-type: text/plain\r\n\r\nbypass route failed\n");
            } catch (e2) {}
          }
        })();
        return;
      }
      const initial = Buffer.concat([rebuildHead(req, u), ...chunks]);
      relay(req.socket, absoluteTarget(u), { initial, label: `${req.method} ${u.href}` });
    });
  });

  server.on("connect", async (req, sock, head) => {
    const target = req.url || "";
    if (!/^\S+:\d+$/.test(target)) {
      sock.end("HTTP/1.1 400 Bad Request\r\n\r\n");
      return;
    }
    const { host } = splitHostPort(target);
    const reason = bypassReason(host);
    if (reason) {
      // dial first, then acknowledge: no false 200 when the direct route is dead
      try {
        const out = await dialBypass(target, "connect", null);
        console.log(`[bypass:${reason}] CONNECT ${target} -> ${out.via}`);
        sock.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        splice(sock, out.sock, head && head.length ? head : null);
      } catch (e) {
        console.error(`[bypass:${reason}] CONNECT ${target} failed: ${e.message}`);
        try {
          sock.end("HTTP/1.1 502 Bad Gateway\r\n\r\n");
        } catch (e2) {}
      }
      return;
    }
    // The browser waits for this before it starts the TLS handshake.
    sock.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    relay(sock, target, {
      initial: head && head.length ? head : null,
      grabFirst: true,
      label: "CONNECT " + target,
    });
  });

  server.on("clientError", (err, sock) => {
    try { sock.end("HTTP/1.1 400 Bad Request\r\n\r\n"); } catch (e) {}
  });

  server.keepAliveTimeout = 0;
  await detectRelay();
  server.listen(listenPort, listenHost, () => {
    console.log(`[tunnel] HTTP proxy on ${listenHost}:${listenPort} via ${BASE} (relay rev ${relayRev || "?"})`);
    console.log(`[tunnel]   curl -x http://${listenHost}:${listenPort} https://www.baidu.com/`);
  });
}

/* ------------------------------------------------------------------ */
/* agent mode (reverse tunnel)                                         */
/* ------------------------------------------------------------------ */

function callLocal(host, port, method, path, headers, body) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { host, port, method, path, headers: Object.assign({}, headers, { "content-length": body.length }) },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          let head = `HTTP/1.1 ${res.statusCode} ${res.statusMessage || ""}\r\n`;
          for (const [k, v] of Object.entries(res.headers)) {
            if (k === "transfer-encoding") continue;
            head += `${k}: ${Array.isArray(v) ? v.join(", ") : v}\r\n`;
          }
          head += "\r\n";
          resolve(Buffer.concat([Buffer.from(head, "latin1"), ...chunks]));
        });
      },
    );
    req.on("error", reject);
    if (body.length) req.write(body);
    req.end();
  });
}

/* --- proxy helpers --- */

const b64url = (s) => Buffer.from(s, "utf8").toString("base64url");
const unb64url = (s) => Buffer.from(s, "base64url").toString("utf8");

function proxyPrefix(name, secret) {
  return `/s/${encodeURIComponent(name)}/${encodeURIComponent(secret)}/p/`;
}

function hostHash(host) {
  return crypto.createHash("sha1").update(host).digest("hex").slice(0, 8);
}

/**
 * /p/<base64url(url)>[/rest][?query] -> absolute url, or null when not a proxy path.
 * The trailing segment is appended to the decoded url so an OpenAI-style client
 * can use `.../p/<base64url(base)>` as base_url and still get /v1/chat/completions.
 */
function proxyTarget(path) {
  const m = path.match(/^\/p\/([A-Za-z0-9_-]+)(.*)$/);
  if (!m) return null;
  try {
    const base = unb64url(m[1]);
    if (!/^https?:\/\//i.test(base)) return null;
    const rest = m[2] || "";
    if (!rest || rest === "/") return base;
    const u = new URL(base);
    if (rest.startsWith("/") || rest.startsWith("?")) return base.replace(/\/+$/, "") + rest;
    return base + rest;
  } catch (e) {
    return null;
  }
}

/** Rewrite absolute/relative resource URLs in HTML so they stay inside the tunnel. */
function rewriteHtml(html, baseHref, prefix) {
  const base = new URL(baseHref); // WHATWG resolution already strips the last segment
  const enc = (u) => {
    if (!u) return u;
    const t = u.trim();
    if (!t || t.startsWith("#") || t.startsWith("data:") || t.startsWith("javascript:") || t.startsWith("blob:")) return u;
    try {
      const abs = new URL(t, base);
      if (abs.protocol !== "http:" && abs.protocol !== "https:") return u;
      return prefix + b64url(abs.href);
    } catch (e) {
      return u;
    }
  };
  let out = html;
  out = out.replace(/\b(href|src|action|poster|data-src|data-href)\s*=\s*"([^"]*)"/gi, (m, attr, val) => `${attr}="${enc(val)}"`);
  out = out.replace(/\b(srcset)\s*=\s*"([^"]*)"/gi, (m, attr, val) => {
    const parts = val.split(",").map((p) => {
      const bits = p.trim().split(/\s+/);
      const u = enc(bits[0]);
      return bits.length > 1 ? `${u} ${bits.slice(1).join(" ")}` : u;
    });
    return `${attr}="${parts.join(", ")}"`;
  });
  out = out.replace(/url\(\s*(['"]?)([^'")]+)\1\s*\)/gi, (m, q, u) => `url(${q}${enc(u)}${q})`);
  return out;
}

/** Cookies of different target sites must not collide under the Pages domain. */
function cookiePrefix(host) {
  return "p" + hostHash(host) + "_";
}

function unwrapCookies(cookieHeader, host) {
  if (!cookieHeader) return null;
  const prefix = cookiePrefix(host);
  const out = [];
  for (const part of cookieHeader.split(";")) {
    const t = part.trim();
    if (!t) continue;
    if (t.startsWith(prefix)) {
      out.push(t.slice(prefix.length));
    } else if (!/^p[0-9a-f]{8}_/.test(t)) {
      out.push(t); // not one of ours, keep as is
    }
  }
  return out.length ? out.join("; ") : null;
}

function rewriteSetCookie(raw, host) {
  const prefix = cookiePrefix(host);
  const parts = raw.split(";").map((p) => p.trim()).filter(Boolean);
  const name = parts.shift() || "";
  const eq = name.indexOf("=");
  const k = eq >= 0 ? name.slice(0, eq) : name;
  const v = eq >= 0 ? name.slice(eq + 1) : "";
  const keep = parts.filter((p) => {
    const lower = p.toLowerCase();
    if (lower.startsWith("domain=")) return false; // host-only under the Pages domain
    if (lower.startsWith("samesite=")) return false; // pages run on another origin
    return true;
  });
  return [`${prefix}${k}=${v}`, ...keep].join("; ");
}

/**
 * The Pages edge injects a ~28KB brand-bar script into every HTML response:
 * a top bar (#mulepage-bar), a floating button, a footer, plus canonical and
 * og meta tags pointing at the platform. It also lands in proxied pages, so
 * strip it before it reaches the client.
 */
function stripPagesBanner(html) {
  return html.replace(
    /<script>\s*var __mr='[^']*',\s*__md='[^']*';[\s\S]*?<\/script>/gi,
    "",
  );
}

/**
 * Expose the tunnel mapping to the page so a browser extension can rewrite
 * fetch()/XHR calls that the HTML rewrite cannot reach (they are built at
 * runtime from relative paths).
 */
function injectTunnelMeta(html, base, prefix) {
  const tag = `<script>window.__TUNNEL__=${JSON.stringify({ base, prefix })};</script>`;
  const head = html.search(/<head[^>]*>/i);
  if (head >= 0) {
    const j = html.indexOf(">", head);
    return html.slice(0, j + 1) + tag + html.slice(j + 1);
  }
  const htmlTag = html.toLowerCase().indexOf("<html");
  if (htmlTag >= 0) {
    const j = html.indexOf(">", htmlTag);
    return html.slice(0, j + 1) + tag + html.slice(j + 1);
  }
  return tag + html;
}

/**
 * HLS/DASH playlists carry relative segment URLs. They are not HTML, so the
 * HTML rewrite never sees them - without rewriting, every segment request
 * resolves against the relay host and 404s.
 */
function rewritePlaylist(text, baseHref, prefix) {
  const base = new URL(baseHref);
  const enc = (u) => {
    const t = String(u).trim();
    if (!t || t.startsWith("#") || t.startsWith("data:")) return u;
    try {
      const abs = new URL(t, base).href;
      if (!/^https?:\/\//i.test(abs)) return u;
      return prefix + b64url(abs);
    } catch (e) {
      return u;
    }
  };
  return text.split(/\r?\n/).map((line) => {
    const t = line.trim();
    if (!t) return line;
    if (t.startsWith("#")) {
      // EXT-X-KEY / EXT-X-MAP carry a URI="..." attribute
      return line.replace(/URI="([^"]*)"/gi, (m, u) => `URI="${enc(u)}"`);
    }
    return enc(t); // segment URI line
  }).join("\n");
}

/** Perform the actual upstream fetch and rebuild a raw HTTP response. */
async function proxyFetch(targetUrl, method, headers, body, prefix) {
  const u = new URL(targetUrl);
  const hash = hostHash(u.host);

  const outHeaders = {};
  for (const [k, v] of Object.entries(headers || {})) {
    const key = k.toLowerCase();
    if (["host", "cookie", "accept-encoding", "connection", "content-length", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest", "sec-fetch-user", "upgrade-insecure-requests", "origin", "referer"].includes(key)) continue;
    outHeaders[k] = v;
  }
  const ck = unwrapCookies((headers || {}).cookie, u.host);
  if (ck) outHeaders.cookie = ck;
  outHeaders["accept-encoding"] = "identity";

  const res = await fetch(u, {
    method: method || "GET",
    headers: outHeaders,
    body: body && body.length ? body : undefined,
    redirect: "manual",
    signal: AbortSignal.timeout(55000),
  });

  const raw = Buffer.from(await res.arrayBuffer());
  const ctype = res.headers.get("content-type") || "";
  let payload = raw;
  if (/text\/html/i.test(ctype)) {
    payload = Buffer.from(
      injectTunnelMeta(rewriteHtml(stripPagesBanner(raw.toString("utf8")), u.href, prefix), u.href, prefix),
      "utf8",
    );
  } else if (/mpegurl/i.test(ctype)) {
    payload = Buffer.from(rewritePlaylist(raw.toString("utf8"), u.href, prefix), "utf8");
  }

  let head = `HTTP/1.1 ${res.status} ${res.statusText || ""}\r\n`;
  const setCookies = res.headers.getSetCookie ? res.headers.getSetCookie() : [];
  res.headers.forEach((v, k) => {
    const key = k.toLowerCase();
    if (["set-cookie", "content-length", "content-encoding", "transfer-encoding", "connection"].includes(key)) return;
    if (key === "location") {
      try {
        head += `location: ${prefix + b64url(new URL(v, u).href)}\r\n`;
      } catch (e) {
        head += `location: ${v}\r\n`;
      }
      return;
    }
    head += `${k}: ${v}\r\n`;
  });
  for (const sc of setCookies) head += `set-cookie: ${rewriteSetCookie(sc, u.host)}\r\n`;
  head += `content-length: ${payload.length}\r\n`;
  head += "\r\n";
  return Buffer.concat([Buffer.from(head, "latin1"), payload]);
}

async function agentMode() {
  const name = opt.name || "default";
  const localHost = opt.host || "127.0.0.1";
  const localPort = Number(opt.port || 80);
  // The public URL is reachable by anyone who knows it, so it carries a secret
  // segment. Random by default; pin it with --secret to keep it across restarts.
  const secret = opt.secret || crypto.randomBytes(6).toString("hex");
  const prefix = proxyPrefix(name, secret);
  const publicPrefix = `/s/${encodeURIComponent(name)}/${encodeURIComponent(secret)}`;
  // The agent pulls one request at a time; a browser opening 6 parallel
  // connections would otherwise serialise everything. Run a few pullers.
  const workers = Math.max(1, Number(opt.concurrency || 4));

  const register = async () => {
    const res = await api(`/t/register?name=${encodeURIComponent(name)}&k=${encodeURIComponent(secret)}`, { method: "POST" });
    await res.arrayBuffer();
  };

  await register();
  console.log(`[agent] registered as "${name}", serving ${localHost}:${localPort}, pullers=${workers}`);
  console.log(`[agent] secret: ${secret}`);
  console.log(`[agent] public URL: ${BASE}${publicPrefix}/`);
  console.log(`[agent] proxy form: ${BASE}${publicPrefix}/p/<base64url(target-url)>`);

  const worker = async (id) => {
    for (;;) {
      try {
        const res = await api(`/t/pull?name=${encodeURIComponent(name)}&k=${encodeURIComponent(secret)}&wait=25`);
        const j = await res.json();
        if (!j.ok || j.empty) continue;
        const body = Buffer.from(j.body || "", "base64");
        const path = j.path || "/";
        const target = proxyTarget(path);
        let raw;
        if (target) {
          try {
            raw = await proxyFetch(target, j.method, j.headers, body, prefix);
            console.log(`[w${id}] proxy ${j.method} ${target} -> ${raw.length}B`);
          } catch (e) {
            // Answer right away instead of leaving the browser waiting for the
            // relay's own timeout - the usual cause is an unreachable target.
            const msg = (e && e.cause && (e.cause.code || e.cause.message)) || (e && e.message) || "fetch failed";
            console.log(`[w${id}] proxy FAILED ${target} -> ${msg}`);
            raw = Buffer.from(
              `HTTP/1.1 502 Bad Gateway\r\ncontent-type: text/plain; charset=utf-8\r\n\r\n` +
                `tunnel: upstream unreachable (${msg})\ntarget: ${target}\n`,
              "utf8",
            );
          }
        } else {
          raw = await callLocal(localHost, localPort, j.method || "GET", path, j.headers || {}, body);
          console.log(`[w${id}] served ${j.method} ${path} -> ${raw.length}B`);
        }
        const rr = await api(`/t/respond?name=${encodeURIComponent(name)}&k=${encodeURIComponent(secret)}&id=${j.id}`, {
          method: "POST",
          body: raw,
          headers: { "content-type": "application/octet-stream" },
        });
        await rr.arrayBuffer();
      } catch (e) {
        console.error(`[w${id}] error:`, e.message, e.cause ? `| cause: ${e.cause.message || e.cause.code}` : "");
        await sleep(2000);
        try {
          await register();
        } catch (e2) {}
      }
    }
  };

  for (let i = 0; i < workers; i++) worker(i);
}

/* ------------------------------------------------------------------ */

/**
 * probe: ask the relay whether it can open a TCP connection to each target.
 * The connection is made by the FC runtime, so the answer is "reachable from
 * the relay's network", not from this machine.
 */
async function probeMode() {
  const targets = args.slice(1).filter((a) => !a.startsWith("--"));
  if (!targets.length) {
    console.error("usage: node client.js probe host:port [host:port ...] [--base URL]");
    process.exit(1);
  }
  await detectRelay();
  let bad = 0;
  for (const t of targets) {
    if (!/^\S+:\d+$/.test(t)) {
      console.log(`SKIP  ${t}  （要 host:port）`);
      bad++;
      continue;
    }
    const t0 = Date.now();
    try {
      const { sid } = await openSession(t);
      const ms = Date.now() - t0;
      console.log(`OK    ${t}  ${ms} ms`);
      try {
        await api(`/t/write?sid=${sid}&fin=1`, { method: "POST", body: Buffer.alloc(0) });
      } catch (e) {}
    } catch (e) {
      bad++;
      const msg = String((e && e.message) || e).replace(/\s+/g, " ").slice(0, 100);
      console.log(`FAIL  ${t}  ${Date.now() - t0} ms  ${msg}`);
    }
  }
  process.exit(bad ? 1 : 0);
}

(async () => {
  if (mode === "probe") await probeMode();
  else if (mode === "proxy") await proxyMode();
  else if (mode === "forward") await forwardMode();
  else if (mode === "agent") await agentMode();
  else if (mode === "link") {
    // build a proxy URL for an arbitrary target
    const url = opt.url || opt.u;
    const name = opt.name || "web";
    const secret = opt.secret;
    if (!url) {
      console.error("usage: node client.js link --url https://example.com/ --name web --secret <agent-secret>");
      process.exit(1);
    }
    if (!secret) {
      console.error("--secret is required (it is the secret the agent printed at startup)");
      process.exit(1);
    }
    console.log(`${BASE}/s/${encodeURIComponent(name)}/${encodeURIComponent(secret)}/p/${b64url(url)}`);
  } else {
    console.log(`QW Pages tunnel client

  probe   : node client.js probe host:port [host:port ...]  (can the relay reach it?)
  proxy   : node client.js proxy --listen 127.0.0.1:3128   (HTTP proxy, egress = relay)
  forward : node client.js forward --target host:port --listen 127.0.0.1:1080
  agent   : node client.js agent --name mysvc --host 127.0.0.1 --port 8080
  link    : node client.js link --url https://example.com/ --name web

  --base overrides the relay endpoint (default ${DEFAULT_BASE})
  --key  shared relay key for authed relays (or env TUNNEL_KEY)`);
  }
})();
