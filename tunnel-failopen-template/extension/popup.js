/**
 * QW Pages Tunnel - popup.
 */
const DEFAULTS = {
  base: "https://your-relay.example.com",
  name: "",
  secret: "",
};

const $ = (id) => document.getElementById(id);

function b64url(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function tunnelUrl(cfg, url) {
  const base = cfg.base.replace(/\/$/, "");
  return `${base}/s/${encodeURIComponent(cfg.name)}/${encodeURIComponent(cfg.secret)}/p/${b64url(url)}`;
}

async function load() {
  const cfg = await chrome.storage.sync.get(DEFAULTS);
  $("base").value = cfg.base || DEFAULTS.base;
  $("name").value = cfg.name || "";
  $("secret").value = cfg.secret || "";
  if (cfg.name && cfg.secret) {
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (tab && tab.url && /^https?:/i.test(tab.url)) $("url").value = tab.url;
    } catch (e) {}
  }
}

async function save() {
  const cfg = {
    base: $("base").value.trim() || DEFAULTS.base,
    name: $("name").value.trim(),
    secret: $("secret").value.trim(),
  };
  await chrome.storage.sync.set(cfg);
  try {
    await chrome.runtime.sendMessage({ type: "sync" });
  } catch (e) {}
  return cfg;
}

function say(msg, isError) {
  const el = $("status");
  el.textContent = msg;
  el.style.color = isError ? "#d33" : "";
}

async function openWith(url) {
  if (!url) return say("先填目标网址", true);
  if (!/^https?:\/\//i.test(url)) {
    if (/^[\w-]+(\.[\w-]+)+/.test(url)) url = "https://" + url;
    else return say("目标网址不合法", true);
  }
  const cfg = await save();
  if (!cfg.name || !cfg.secret) return say("要填 agent 名称和 secret", true);
  const full = tunnelUrl(cfg, url);
  await chrome.tabs.create({ url: full });
  say("已打开：" + full);
}

$("open").addEventListener("click", () => openWith($("url").value.trim()));
$("here").addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.url) {
    $("url").value = tab.url;
    openWith(tab.url);
  } else {
    say("拿不到当前标签页地址", true);
  }
});

load();
