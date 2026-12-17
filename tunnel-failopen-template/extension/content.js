/**
 * QW Pages Tunnel - content script (MAIN world).
 *
 * The tunnel page URL is
 *     https://<relay>/s/<name>/<secret>/p/<base64url(original-url)>
 * so everything the script needs is derivable from location - no handshake
 * with the page and no race with the page's own scripts.
 *
 * What it does: the agent already rewrites the URLs that appear literally in
 * the HTML (img src, link href, form action, css url()). What it cannot touch
 * are the URLs the page builds at runtime - fetch(), XMLHttpRequest, elements
 * inserted later. Those are rewritten here.
 */

(function () {
  const PATCH_FLAG = "__TUNNEL_PATCHED__";
  if (window[PATCH_FLAG]) return;

  function decodeB64Url(s) {
    const pad = s.length % 4 ? "=".repeat(4 - (s.length % 4)) : "";
    const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/") + pad);
    const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
    return new TextDecoder().decode(bytes);
  }

  function encodeB64Url(str) {
    const bytes = new TextEncoder().encode(str);
    let bin = "";
    for (const b of bytes) bin += String.fromCharCode(b);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  /** Derive { prefix, base } from the tunnel URL. */
  function derive() {
    const m = location.pathname.match(/^\/s\/([^/]+)\/([^/]+)\/p\/([A-Za-z0-9_-]+)/);
    if (!m) return null;
    let base;
    try {
      base = decodeB64Url(m[3]);
    } catch (e) {
      return null;
    }
    if (!/^https?:\/\//i.test(base)) return null;
    return {
      prefix: location.pathname.slice(0, m[0].length - m[3].length),
      base,
    };
  }

  const tunnel = derive();
  if (!tunnel) return;

  function tunnelUrl(raw) {
    if (!raw) return raw;
    const s = String(raw).trim();
    if (!s || s.startsWith("#") || s.startsWith("data:") || s.startsWith("javascript:") || s.startsWith("blob:")) {
      return raw;
    }
    // Already a tunnel path (the server rewrote it): resolving it against the
    // original site would produce a bogus target like
    // https://login.campus.example.edu/s/<name>/<secret>/p/...
    if (s.startsWith(tunnel.prefix)) return raw;
    try {
      const abs = new URL(s, tunnel.base).href;
      if (!/^https?:\/\//i.test(abs)) return raw;
      return tunnel.prefix + encodeB64Url(abs);
    } catch (e) {
      return raw;
    }
  }

  // fetch()
  const origFetch = window.fetch;
  if (origFetch && !origFetch.__tunnelPatched) {
    const patched = function (input, init) {
      try {
        if (typeof input === "string") input = tunnelUrl(input);
        else if (input && typeof input.url === "string") input = new Request(tunnelUrl(input.url), input);
      } catch (e) {}
      return origFetch.call(this, input, init);
    };
    patched.__tunnelPatched = true;
    window.fetch = patched;
  }

  // XMLHttpRequest
  const origOpen = XMLHttpRequest.prototype.open;
  if (origOpen && !origOpen.__tunnelPatched) {
    const patchedOpen = function (method, url) {
      const args = Array.prototype.slice.call(arguments);
      try {
        args[1] = tunnelUrl(url);
      } catch (e) {}
      return origOpen.apply(this, args);
    };
    patchedOpen.__tunnelPatched = true;
    XMLHttpRequest.prototype.open = patchedOpen;
  }

  // elements inserted after load
  function fixElement(el) {
    if (!el || el.nodeType !== 1) return;
    const attrs = ["src", "href", "data-src", "poster"];
    for (const a of attrs) {
      if (el.hasAttribute(a)) {
        const v = el.getAttribute(a);
        const nv = tunnelUrl(v);
        if (nv !== v) el.setAttribute(a, nv);
      }
    }
    if (el.hasAttribute("srcset")) {
      const v = el.getAttribute("srcset");
      const nv = v
        .split(",")
        .map((p) => {
          const bits = p.trim().split(/\s+/);
          const u = tunnelUrl(bits[0]);
          return bits.length > 1 ? u + " " + bits.slice(1).join(" ") : u;
        })
        .join(", ");
      if (nv !== v) el.setAttribute("srcset", nv);
    }
    if (el.querySelectorAll) {
      for (const sub of el.querySelectorAll("[src],[href],[srcset],[data-src],[poster]")) fixElement(sub);
    }
  }

  function startObserver() {
    try {
      const obs = new MutationObserver((muts) => {
        for (const m of muts) for (const n of m.addedNodes) fixElement(n);
      });
      obs.observe(document.documentElement, { childList: true, subtree: true });
      window.__TUNNEL_OBSERVER__ = obs;
      if (document.body) fixElement(document.body);
    } catch (e) {}
  }

  if (document.documentElement) startObserver();
  else document.addEventListener("DOMContentLoaded", startObserver, { once: true });

  /* --- strip the platform's injected brand bar ------------------------------- *
   * The Pages edge injects a ~28KB script into every HTML response. It adds a
   * top bar, a floating button, a footer, a canonical link and og meta tags
   * that point back at the platform. It runs on DOMContentLoaded, so removing
   * the script tag at document_start keeps it from ever running.
   */
  const BRAND = /(__mr=|mulepage)/;

  function dropInjectedScript() {
    for (const s of document.querySelectorAll("script")) {
      if (BRAND.test(s.textContent || "")) s.remove();
    }
  }

  function dropInjectedDom() {
    for (const el of document.querySelectorAll(
      "#mulepage-bar,#mulepage-footer,.mulepage-float,.mulepage-brand-mark,[id^=mulepage-],[class*=mulepage]"
    )) {
      el.remove();
    }
    for (const m of document.querySelectorAll('link[rel="canonical"],meta[property="og:image"],meta[property="og:url"]')) {
      const v = m.getAttribute("content") || m.getAttribute("href") || "";
      if (m.getAttribute("rel") === "canonical" || v.indexOf("mule.page") >= 0) m.remove();
    }
  }

  dropInjectedScript();
  try {
    new MutationObserver(() => {
      dropInjectedScript();
      dropInjectedDom();
    }).observe(document, { childList: true, subtree: true });
  } catch (e) {}
  document.addEventListener("DOMContentLoaded", dropInjectedDom, { once: true });

  window.__TUNNEL__ = { base: tunnel.base, prefix: tunnel.prefix };
  window[PATCH_FLAG] = true;
})();
