#!/usr/bin/env node
/**
 * QW tunnel fan-out dispatcher.
 *
 * Sits in front of N `client.js proxy` instances and hands every new TCP
 * connection to the least-loaded one. Because it is a transparent byte pipe
 * (no HTTP parsing), it works for both CONNECT (https) and absolute-form
 * (http) proxy traffic, and it inherits bypass handling from the upstream
 * client instead of duplicating it.
 *
 * Read the README before using it: with ONE relay deployment this buys
 * nothing, because every client lands on the same FC instance and that
 * instance is capped at ~6-8 MB/s. The dispatcher only pays off once a
 * second relay (a second Pages app / subdomain => its own FC instance) is
 * available; then throughput scales per upstream.
 *
 * usage:
 *   node fanout.js --listen 127.0.0.1:3127 \
 *                  --upstream 127.0.0.1:3130,127.0.0.1:3131 \
 *                  [--check-ms 5000] [-v]
 */
const net = require("node:net");

const args = process.argv.slice(2);
const opt = { "check-ms": "5000" };
let verbose = false;
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  if (a === "-v" || a === "--verbose") { verbose = true; continue; }
  if (a.startsWith("--")) {
    const k = a.slice(2);
    const next = args[i + 1];
    if (next && !next.startsWith("--")) { opt[k] = next; i++; } else { opt[k] = true; }
  }
}
const log = (...a) => console.log(new Date().toISOString().slice(11, 19), ...a);
const vlog = (...a) => { if (verbose) log(...a); };

function splitHostPort(s, defPort) {
  const i = s.lastIndexOf(":");
  if (i < 0) return { host: s, port: defPort };
  return { host: s.slice(0, i), port: Number(s.slice(i + 1)) };
}

const listen = splitHostPort(opt.listen || "127.0.0.1:3127", 3127);
const ups = String(opt.upstream || "127.0.0.1:3128")
  .split(",").map((s) => s.trim()).filter(Boolean)
  .map((s, i) => {
    const { host, port } = splitHostPort(s, 3128);
    return { label: `${host}:${port}`, host, port, active: 0, total: 0, fails: 0, up: true, idx: i };
  });
if (!ups.length) { console.error("no upstream"); process.exit(2); }

const checkMs = Math.max(1000, Number(opt["check-ms"]) || 5000);
const maxPerUp = Number(opt["max-per-up"] || 0); // 0 = unlimited

/* ---------------- health ---------------- */

function probe(u) {
  const s = net.connect({ host: u.host, port: u.port });
  const done = (ok) => {
    if (u.up !== ok) log(`upstream ${u.label} ${ok ? "UP" : "DOWN"}`);
    u.up = ok;
    try { s.destroy(); } catch (e) {}
  };
  s.setTimeout(checkMs, () => done(false));
  s.once("connect", () => done(true));
  s.once("error", () => done(false));
}
for (const u of ups) probe(u);
setInterval(() => ups.forEach(probe), checkMs).unref();

/* ---------------- scheduling ---------------- */

function pick(exclude) {
  const pool = ups.filter((u) => u.up && !exclude.has(u.idx));
  if (!pool.length) return null;
  const open = maxPerUp ? pool.filter((u) => u.active < maxPerUp) : pool;
  const cands = open.length ? open : pool;
  // least active connections, then fewest lifetime failures, then round robin
  cands.sort((a, b) => (a.active - b.active) || (a.fails - b.fails) || (a.total - b.total));
  return cands[0];
}

/* ---------------- server ---------------- */

let served = 0;
const server = net.createServer({ allowHalfOpen: true }, (client) => {
  client.setNoDelay(true);
  client.on("error", () => {});

  const tried = new Set();

  const attempt = () => {
    const u = pick(tried);
    if (!u) {
      try { client.end("HTTP/1.1 502 Bad Gateway\r\ncontent-type: text/plain\r\n\r\nno healthy upstream\r\n"); } catch (e) {}
      return;
    }
    tried.add(u.idx);
    const up = net.connect({ host: u.host, port: u.port });
    up.setNoDelay(true);
    u.active++; u.total++; served++;
    let connected = false;

    // Only an upstream that never came up is retried. Once bytes flow the
    // failure belongs to the client: a second try would duplicate the request
    // (CONNECT is not idempotent), and the first attempt's socket close must
    // not tear down the client socket.
    const bail = (why) => {
      if (connected) return;
      connected = true;
      u.active--; u.fails++;
      up.removeAllListeners();
      try { up.destroy(); } catch (e) {}
      vlog(`upstream ${u.label} failed (${why}), trying next`);
      if (!client.destroyed) attempt();
    };

    up.once("error", (e) => bail(e.code || e.message));
    up.once("connect", () => {
      connected = true;
      up.on("error", (e) => vlog(`upstream ${u.label} mid-stream error: ${e.message}`));
      vlog(`conn #${served} -> ${u.label} (active ${u.active})`);
      client.pipe(up);
      up.pipe(client);
      up.on("close", () => {
        u.active = Math.max(0, u.active - 1);
        try { client.end(); } catch (e) {}
      });
    });
    client.on("close", () => { try { up.destroy(); } catch (e) {} });
  };

  attempt();
});

server.on("error", (e) => { console.error("listen failed:", e.message); process.exit(1); });
server.listen(listen.port, listen.host, () => {
  log(`fanout ${listen.host}:${listen.port} -> ${ups.map((u) => u.label).join(", ")}`);
});

/* status line every 60s so `tunnels.sh logs` shows the split */
setInterval(() => {
  log(`stats: connections=${served} ` +
    ups.map((u) => `${u.label}=${u.total}${u.up ? "" : "(down)"}`).join(" "));
}, 60000).unref();

const bye = () => {
  log("stopping");
  try { server.close(); } catch (e) {}
  process.exit(0);
};
process.on("SIGTERM", bye);
process.on("SIGINT", bye);
