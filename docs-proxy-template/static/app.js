const form = document.querySelector("#open");
const address = document.querySelector("#address");
const result = document.querySelector("#result");
const reader = document.querySelector("#reader");
const statusLine = document.querySelector("#status");
const download = document.querySelector("#download");
let active;
let currentUrl = "";

async function requestDocument(url, format, signal) {
  const response = await fetch("/api/proxy", {
    method: "POST", credentials: "same-origin", cache: "no-store", signal,
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({url, format})
  });
  if (response.status === 401) {
    location.assign("/api/auth/login");
    throw new Error("正在前往云谷登录…");
  }
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.message || "读取失败，请稍后重试。");
  }
  return response;
}

async function openDocument(url, anchor) {
  if (active) active.abort();
  const controller = new AbortController();
  active = controller;
  address.value = url;
  statusLine.textContent = "正在通过代理读取文档…";
  result.hidden = true;
  currentUrl = "";
  try {
    const response = await requestDocument(url, "reader", controller.signal);
    const {content} = await response.json();
    if (active !== controller) return;
    currentUrl = content.url;
    address.value = currentUrl;
    reader.innerHTML = content.html;
    document.querySelector("#source").textContent = new URL(currentUrl).hostname + " · " + Math.ceil(content.bytes / 1024) + " KiB";
    result.hidden = false;
    statusLine.textContent = "";
    reader.focus({preventScroll:true});
    const position = anchor && document.getElementById(anchor);
    (position || result).scrollIntoView({block:"start"});
  } catch (error) {
    if (active === controller && !controller.signal.aborted) statusLine.textContent = error.message;
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  openDocument(address.value.trim());
});
document.querySelectorAll("[data-example]").forEach(button => {
  button.addEventListener("click", () => openDocument(button.dataset.example));
});
reader.addEventListener("click", event => {
  const link = event.target.closest("a[data-doc]");
  if (!link) return;
  event.preventDefault();
  openDocument(link.dataset.doc, link.dataset.anchor);
});
download.addEventListener("click", async () => {
  if (!currentUrl || download.disabled) return;
  const target = currentUrl;
  download.disabled = true;
  try {
    const response = await requestDocument(target, "source");
    const url = URL.createObjectURL(await response.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = new URL(target).pathname.split("/").filter(Boolean).pop().replace(/\.html?$/, "") + ".html.txt";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (error) {
    statusLine.textContent = error.message;
  } finally {
    download.disabled = false;
  }
});
