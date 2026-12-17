#!/usr/bin/env node
/**
 * Hardened half-duplex tunnel client (proxy & probe modes).
 *
 * Features:
 *   - Multi-relay pool (--relays-file / TUNNEL_RELAYS_FILE) or single relay (--base / TUNNEL_BASE)
 *   - Shared key auth via `x-tunnel-key` (--key / TUNNEL_KEY)
 *   - Campus DNS resolution first (TUNNEL_CAMPUS_DNS), then public DNS (TUNNEL_PUBLIC_DNS),
 *     filtering blocked CDN prefixes (TUNNEL_BLOCKED_PREFIXES) while preserving TLS SNI
 *   - HTTP 429 (30m) and HTTP 403 (10m) cooldown circuit breaker with single-hop failover
 *   - Request timeouts, timestamped logs, and clean stream error handling
 */
const dns = require("node:dns");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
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
const DEFAULT_KEY = opt.key || process.env.TUNNEL_KEY || "";

function splitCsv(val, fallback) {
  const raw = String(val || "").trim();
  if (!raw) return fallback.slice();
  return raw.split(",").map((s) => s.trim()).filter(Boolean);
}

const CAMPUS_DNS = splitCsv(opt["campus-dns"] || process.env.TUNNEL_CAMPUS_DNS, ["10.0.0.53", "10.0.0.54"]);
const PUBLIC_DNS = splitCsv(opt["public-dns"] || process.env.TUNNEL_PUBLIC_DNS, ["223.5.5.5", "119.29.29.29"]);
const BLOCKED_PREFIXES = splitCsv(
  opt["blocked-prefixes"] || process.env.TUNNEL_BLOCKED_PREFIXES,
  ["27.222.20."],
);

function ts() {
  const d = new Date();
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`
  );
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function isIpLiteral(host) {
  return /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(":");
}

function isBlockedIp(ip) {
  return BLOCKED_PREFIXES.some((prefix) => ip.startsWith(prefix));
}

function createAgent(isHttps) {
  return isHttps
    ? new https.Agent({ keepAlive: true, maxSockets: 32 })
    : new http.Agent({ keepAlive: true, maxSockets: 32 });
}

function makeRelay(entry, idx) {
  const rawUrl = String((entry && entry.url) || BASE).replace(/\/+$/, "");
  const u = new URL(rawUrl);
  const isHttps = u.protocol === "https:";
  return {
    name: String((entry && entry.name) || `relay-${idx + 1}`),
    url: rawUrl,
    isHttps,
    hostname: u.hostname,
    port: Number(u.port) || (isHttps ? 443 : 80),
    basePath: u.pathname === "/" ? "" : u.pathname.replace(/\/+$/, ""),
    key: String((entry && entry.key) || ""),
    cookies: new Map(),
    rev: 0,
    lastDetectAt: 0,
    cooldownUntil: 0,
    cooldownReason: "",
    resolvedIp: isIpLiteral(u.hostname) ? u.hostname : null,
    resolvedAt: isIpLiteral(u.hostname) ? Date.now() : 0,
    resolvingPromise: null,
    agent: createAgent(isHttps),
  };
}

function loadRelays() {
  const file = opt["relays-file"] || process.env.TUNNEL_RELAYS_FILE;
  if (file && !opt.base) {
    try {
      const list = JSON.parse(fs.readFileSync(file, "utf8"));
      if (Array.isArray(list) && list.length) {
        return list.filter((e) => e && e.url).map((e, i) => makeRelay(e, i));
      }
    } catch (e) {
      console.error(`${ts()} [tunnel] failed to read relays file ${file}: ${e.message}`);
    }
  }
  return [makeRelay({ name: "default", url: BASE, key: DEFAULT_KEY }, 0)];
}

const relays = loadRelays();

function activeRelay() {
  const now = Date.now();
  const ready = relays.find((r) => r.cooldownUntil <= now);
  if (ready) return ready;
  return relays.slice().sort((a, b) => a.cooldownUntil - b.cooldownUntil)[0];
}

function markRelayCooldown(r, ms, reason) {
  const already = r.cooldownUntil > Date.now();
  r.cooldownUntil = Date.now() + ms;
  r.cooldownReason = reason;
  if (!isIpLiteral(r.hostname)) {
    r.resolvedIp = null;
    r.resolvedAt = 0;
  }
  try {
    r.agent.destroy();
  } catch (e) {}
  r.agent = createAgent(r.isHttps);
  if (!already) {
    console.error(`${ts()} [tunnel] relay ${r.name} (${r.hostname}) cooldown ${Math.round(ms / 1000)}s: ${reason}`);
  }
}

function remember(r, headers) {
  const raw = headers && headers["set-cookie"];
  const list = Array.isArray(raw) ? raw : raw ? [raw] : [];
  for (const c of list) {
    const kv = String(c).split(";")[0];
    const i = kv.indexOf("=");
    if (i > 0) r.cookies.set(kv.slice(0, i).trim(), kv.slice(i + 1).trim());
  }
}

function cookieHeader(r) {
  return [...r.cookies].map(([k, v]) => `${k}=${v}`).join("; ");
}

function resolveWithServers(hostname, servers, timeoutMs) {
  if (!servers.length) return Promise.resolve([]);
  return new Promise((resolve) => {
    try {
      const resolver = new dns.Resolver({ timeout: timeoutMs, tries: 1 });
      resolver.setServers(servers);
      resolver.resolve4(hostname, (err, addrs) => {
        if (err || !Array.isArray(addrs) || !addrs.length) resolve([]);
        else resolve(addrs);
      });
    } catch (e) {
      resolve([]);
    }
  });
}

async function resolveRelayIp(r) {
  if (isIpLiteral(r.hostname)) return r.hostname;
  if (r.resolvedIp && Date.now() - r.resolvedAt < 300000) return r.resolvedIp;
  if (r.resolvingPromise) return r.resolvingPromise;
  r.resolvingPromise = (async () => {
    let ip = null;
    let source = "";
    const campusAddrs = await resolveWithServers(r.hostname, CAMPUS_DNS, 1000);
    const campusGood = campusAddrs.find((a) => !isBlockedIp(a));
    if (campusGood) {
      ip = campusGood;
      source = "campus-dns";
    } else {
      const pubAddrs = await resolveWithServers(r.hostname, PUBLIC_DNS, 1500);
      const pubGood = pubAddrs.find((a) => !isBlockedIp(a));
      if (pubGood) {
        ip = pubGood;
        source = "public-dns";
      } else if (campusAddrs[0]) {
        ip = campusAddrs[0];
        source = "campus-dns-any";
      } else if (pubAddrs[0]) {
        ip = pubAddrs[0];
        source = "public-dns-any";
      } else {
        const res = await dns.promises.lookup(r.hostname, { family: 4 });
        ip = res.address;
        source = "system-dns";
      }
    }
    r.resolvedIp = ip;
    r.resolvedAt = Date.now();
    console.log(`${ts()} [tunnel] resolved ${r.hostname} -> ${ip} (via ${source})`);
    return ip;
  })();
  try {
    return await r.resolvingPromise;
  } finally {
    r.resolvingPromise = null;
  }
}

async function relayFetch(r, path, opts = {}) {
  const { timeoutMs = 15000, method = "GET", body = null } = opts;
  const ip = await resolveRelayIp(r);
  const headers = Object.assign({}, opts.headers);
  const ck = cookieHeader(r);
  if (ck) headers.cookie = ck;
  if (r.key && path.startsWith("/t/")) headers["x-tunnel-key"] = r.key;
  const payload = body == null ? null : Buffer.isBuffer(body) ? body : Buffer.from(String(body));
  if (payload !== null && headers["content-length"] === undefined) {
    headers["content-length"] = payload.length;
  }

  const transport = r.isHttps ? https : http;
  const reqOpts = {
    hostname: r.hostname,
    port: r.port,
    path: r.basePath + path,
    method,
    headers,
    agent: r.agent,
    lookup: (_h, lopts, cb) => {
      const fam = ip.includes(":") ? 6 : 4;
      if (lopts && lopts.all) cb(null, [{ address: ip, family: fam }]);
      else cb(null, ip, fam);
    },
  };
  if (r.isHttps) reqOpts.servername = r.hostname;

  return new Promise((resolve, reject) => {
    let settled = false;
    const req = transport.request(reqOpts, (res) => {
      remember(r, res.headers);
      if (res.statusCode === 429) {
        markRelayCooldown(r, 30 * 60 * 1000, "HTTP 429 quota exhausted");
      } else if (res.statusCode === 403 && path.startsWith("/t/")) {
        markRelayCooldown(r, 10 * 60 * 1000, "HTTP 403 unauthorized");
      }
      let bodyPromise = null;
      const readAll = () => {
        if (!bodyPromise) {
          bodyPromise = new Promise((resResolve, resReject) => {
            const bufs = [];
            res.on("data", (c) => bufs.push(c));
            res.on("end", () => resResolve(Buffer.concat(bufs)));
            res.on("error", resReject);
          });
        }
        return bodyPromise;
      };
      settled = true;
      resolve({
        status: res.statusCode,
        headers: res.headers,
        body: res,
        text: async () => (await readAll()).toString("utf8"),
        json: async () => JSON.parse((await readAll()).toString("utf8")),
        arrayBuffer: async () => {
          const b = await readAll();
          return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength);
        },
      });
    });
    if (timeoutMs > 0) {
      req.setTimeout(timeoutMs, () => {
        req.destroy(new Error(`request timeout (${timeoutMs}ms)`));
      });
    }
    req.on("error", (err) => {
      if (!isIpLiteral(r.hostname)) {
        r.resolvedIp = null;
        r.resolvedAt = 0;
      }
      if (!settled) {
        settled = true;
        reject(err);
      }
    });
    if (payload !== null && payload.length) req.write(payload);
    req.end();
  });
}

async function api(path, opts = {}, relayObj = null) {
  return relayFetch(relayObj || activeRelay(), path, opts);
}

/* ------------------------------------------------------------------ */
/* forward / proxy tunnel                                             */
/* ------------------------------------------------------------------ */

async function openSession(target, first, r = activeRelay()) {
  const merged = first && first.length && r.rev >= 26;
  const res = await api(
    `/t/open?target=${encodeURIComponent(target)}`,
    merged ? { method: "POST", body: first } : {},
    r,
  );
  const text = await res.text();
  if (res.status === 429 || res.status === 403) {
    const err = new Error(`relay ${r.name} HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  let j;
  try {
    j = JSON.parse(text);
  } catch (e) {
    const err = new Error(
      `relay returned an HTML error page (HTTP ${res.status}); ` +
        `the target is probably unreachable from the relay: ${target}`,
    );
    err.status = res.status;
    throw err;
  }
  if (!j.sid) throw new Error("open failed: " + JSON.stringify(j));
  return { sid: j.sid, merged };
}

async function detectRelay(targetRelay = null) {
  const candidates = targetRelay ? [targetRelay] : relays;
  for (const r of candidates) {
    if (!targetRelay && r.cooldownUntil > Date.now()) continue;
    r.lastDetectAt = Date.now();
    try {
      const res = await api("/t/info", { timeoutMs: 8000 }, r);
      if (res.status === 429 || res.status === 403) {
        await res.arrayBuffer();
        continue;
      }
      const j = await res.json();
      r.rev = Number(j.rev || 0);
      console.log(`${ts()} [tunnel] relay ${r.name} (${r.hostname}) ok: rev=${r.rev} instance=${j.instance || "?"}`);
      if (!targetRelay) return r;
    } catch (e) {
      r.rev = 0;
      console.error(`${ts()} [tunnel] detectRelay ${r.name} failed: ${e.message}`);
    }
  }
  return activeRelay();
}

async function relay(local, target, o = {}) {
  local.on("error", () => {});
  let r = activeRelay();
  if (r.rev === 0 && Date.now() - r.lastDetectAt > 30000) {
    await detectRelay(r);
    const nextR = activeRelay();
    if (nextR !== r) {
      r = nextR;
      if (r.rev === 0 && Date.now() - r.lastDetectAt > 30000) await detectRelay(r);
    }
  }
  let done = false;
  let pending = [];
  let wantFin = false;
  let inflight = false;
  let opened = false;

  let first = o.initial || null;
  if (o.grabFirst && !first && r.rev >= 26) {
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
    wantFin = false;
    try {
      const res = await api(
        `/t/write?sid=${sid}${fin ? "&fin=1" : ""}`,
        {
          method: "POST",
          body: chunk,
          headers: { "content-type": "application/octet-stream" },
        },
        r,
      );
      if (res.status === 429 || res.status === 403) {
        await res.arrayBuffer();
        done = true;
        local.end();
        return;
      }
      if (res.status === 404) {
        sid = (await openSession(target, null, r)).sid;
      }
      await res.arrayBuffer();
    } catch (e) {
      console.error(`${ts()} [tunnel] write ${sid} (${target}) error: ${e.message}`);
      await sleep(500);
    } finally {
      inflight = false;
      if (!done && (pending.length || wantFin)) flush();
    }
  };

  const push = (d) => {
    pending.push(d);
    if (opened) flush();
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
    const s0 = await openSession(target, first, r);
    sid = s0.sid;
    merged = s0.merged;
  } catch (e) {
    const r2 = activeRelay();
    if (r2 !== r && r2.cooldownUntil <= Date.now()) {
      console.error(`${ts()} [tunnel] open ${target} on ${r.name} failed (${e.message}); trying ${r2.name}`);
      r = r2;
      if (r.rev === 0) await detectRelay(r);
      try {
        const s1 = await openSession(target, first, r);
        sid = s1.sid;
        merged = s1.merged;
      } catch (e2) {
        console.error(`${ts()} [tunnel] open ${target} failed:`, e2.message);
        local.end();
        return;
      }
    } else {
      console.error(`${ts()} [tunnel] open ${target} failed:`, e.message);
      local.end();
      return;
    }
  }
  if (first && first.length && !merged) push(first);
  opened = true;
  if (first) local.resume();
  console.log(`${ts()} [tunnel] session ${sid} via ${r.name} -> ${target}${o.label ? "  (" + o.label + ")" : ""}${merged ? " [merged]" : ""}`);
  flush();

  let streamErrs = 0;
  while (!done) {
    try {
      const res = await api(`/t/stream?sid=${sid}&sec=50`, { timeoutMs: 65000 }, r);
      if (res.status === 429 || res.status === 403) {
        await res.arrayBuffer();
        break;
      }
      if (res.status === 404) {
        sid = (await openSession(target, null, r)).sid;
        streamErrs = 0;
        continue;
      }
      for await (const chunk of res.body) {
        if (done) break;
        const buf = Buffer.from(chunk);
        if (!local.write(buf)) await once(local, "drain");
      }
      streamErrs = 0;
      if (done) break;
      const pr = await api(`/t/poll?sid=${sid}&wait=0`, { timeoutMs: 10000 }, r);
      const pj = await pr.json();
      if (pj.closed) break;
    } catch (e) {
      streamErrs++;
      console.error(`${ts()} [tunnel] stream ${sid} (${target}) error (${streamErrs}): ${e.message}`);
      if (streamErrs >= 3) break;
      await sleep(1000);
    }
  }
  done = true;
  local.end();
}

/* ------------------------------------------------------------------ */
/* proxy mode                                                         */
/* ------------------------------------------------------------------ */

const bypassSuffixes = [];
const bypassFallbacks = [];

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
}

function splitHostPort(s) {
  const m = /^\[([^\]]+)\]:(\d+)$/.exec(s);
  if (m) return { host: m[1], port: Number(m[2]) };
  const i = s.lastIndexOf(":");
  if (i < 0) return { host: s, port: 80 };
  return { host: s.slice(0, i), port: Number(s.slice(i + 1)) };
}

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
  if (h.indexOf(":") >= 0) return true;
  if (h.indexOf(".") < 0) return true;
  return false;
}

function bypassReason(host) {
  if (opt["no-bypass"]) return null;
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

function splice(local, upstream) {
  const end = (_a, b) => () => {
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
}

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

async function dialBypass(target, reqMode) {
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
      if (reqMode === "connect") {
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
  throw new Error(`no route to ${target}`);
}

function absoluteTarget(u) {
  const port = u.port || (u.protocol === "https:" ? "443" : "80");
  return `${u.hostname}:${port}`;
}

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

async function proxyMode() {
  const listenHost = opt.listen ? String(opt.listen).split(":")[0] : "127.0.0.1";
  const listenPort = Number(opt.listen ? String(opt.listen).split(":")[1] : 3132);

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
        (async () => {
          try {
            const { sock, via } = await dialBypass(absoluteTarget(u), "http");
            console.log(`${ts()} [bypass:${reason}] ${req.method} ${u.href} -> ${via}`);
            const head = rebuildHead(req, u, via !== "direct");
            sock.write(Buffer.concat([head, ...chunks]));
            splice(req.socket, sock);
          } catch (e) {
            console.error(`${ts()} [bypass:${reason}] ${u.href} failed: ${e.message}`);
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
      try {
        const out = await dialBypass(target, "connect");
        console.log(`${ts()} [bypass:${reason}] CONNECT ${target} -> ${out.via}`);
        sock.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        if (head && head.length) out.sock.write(head);
        splice(sock, out.sock);
      } catch (e) {
        console.error(`${ts()} [bypass:${reason}] CONNECT ${target} failed: ${e.message}`);
        try {
          sock.end("HTTP/1.1 502 Bad Gateway\r\n\r\n");
        } catch (e2) {}
      }
      return;
    }
    sock.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    relay(sock, target, {
      initial: head && head.length ? head : null,
      grabFirst: true,
      label: "CONNECT " + target,
    });
  });

  server.on("clientError", (_err, sock) => {
    try {
      sock.end("HTTP/1.1 400 Bad Request\r\n\r\n");
    } catch (e) {}
  });

  server.keepAliveTimeout = 0;
  await detectRelay();
  server.listen(listenPort, listenHost, () => {
    const summary = relays
      .map((r) => `${r.name}:${r.hostname}(rev=${r.rev || "?"},cd=${r.cooldownUntil > Date.now() ? "yes" : "no"})`)
      .join(", ");
    console.log(`${ts()} [tunnel] HTTP proxy on ${listenHost}:${listenPort} relays=[${summary}]`);
  });
}

async function probeMode() {
  const targets = args.slice(1).filter((a) => !a.startsWith("--"));
  if (!targets.length) {
    console.error("usage: node client.js probe host:port [host:port ...] [--base URL --key KEY]");
    process.exit(1);
  }
  await detectRelay();
  let bad = 0;
  for (const t of targets) {
    if (!/^\S+:\d+$/.test(t)) {
      console.log(`SKIP  ${t}`);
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
      const msg = String((e && e.message) || e).replace(/\s+/g, " ").slice(0, 120);
      console.log(`FAIL  ${t}  ${Date.now() - t0} ms  ${msg}`);
    }
  }
  process.exit(bad ? 1 : 0);
}

(async () => {
  if (mode === "probe") await probeMode();
  else if (mode === "proxy") await proxyMode();
  else {
    console.log(`Tunnel client (rev 26)
  proxy : node client.js proxy --listen 127.0.0.1:3132 [--relays-file relays.json]
  probe : node client.js probe host:port [host:port ...] [--base URL --key KEY]`);
  }
})();
