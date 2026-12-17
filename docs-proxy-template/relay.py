"""Read-only HTTPS forwarding to the documented upstream collections."""
import re
import time
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

COLLECTIONS = {
    "docs.python.org": ("/zh-cn/3/", "https://docs.python.org/zh-cn/3/tutorial/index.html"),
    "developer.mozilla.org": ("/zh-CN/docs/", "https://developer.mozilla.org/zh-CN/docs/Web/HTTP"),
}
MAX_BYTES = 3 * 1024 * 1024


class Failure(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


def target_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise Failure(400, "请输入受支持的 HTTPS 文档地址。")
    try:
        url = urlsplit(value)
    except ValueError:
        raise Failure(400, "地址格式无效。") from None
    scope = COLLECTIONS.get(url.netloc)
    if (url.scheme != "https" or not scope or not url.path.startswith(scope[0])
            or url.query or "%" in unquote(url.path) or "\\" in unquote(url.path)
            or any(part in {".", ".."} for part in unquote(url.path).split("/"))
            or re.search(r"%2f|%5c", url.path, re.I)):
        raise Failure(400, "支持 Python 3 中文文档与 MDN 中文文档，请使用不含查询参数的页面地址。")
    return urlunsplit((url.scheme, url.netloc, url.path, "", ""))


def read_document(value):
    address = target_url(value)
    deadline = time.monotonic() + 18
    with requests.Session() as client:
        # Nothing from the incoming request (including SESSION) goes upstream.
        client.trust_env = False
        try:
            for _ in range(4):
                if time.monotonic() >= deadline:
                    raise Failure(504, "目标站点响应超时。")
                client.cookies.clear()
                with client.get(address, headers={"Accept": "text/html", "User-Agent": "PersonalDocsProxy/1.0"},
                                allow_redirects=False, stream=True, timeout=(4, 6)) as upstream:
                    if upstream.is_redirect:
                        address = target_url(urljoin(address, upstream.headers["Location"]))
                        continue
                    if upstream.status_code != 200:
                        status = upstream.status_code if 400 <= upstream.status_code < 600 else 502
                        raise Failure(status, f"目标站点返回 HTTP {upstream.status_code}。")
                    if upstream.headers.get("Content-Type", "").split(";")[0].strip().lower() != "text/html":
                        raise Failure(415, "该资源不是 HTML 文档。")
                    body = bytearray()
                    for chunk in upstream.iter_content(32 * 1024):
                        if time.monotonic() >= deadline:
                            raise Failure(504, "目标站点响应超时。")
                        if len(body) + len(chunk) > MAX_BYTES:
                            raise Failure(413, "该文档超过 3 MiB。")
                        body.extend(chunk)
                    return address, bytes(body)
        except requests.Timeout:
            raise Failure(504, "目标站点响应超时。") from None
        except requests.RequestException:
            raise Failure(502, "未能连接目标站点，请稍后再试。") from None
    raise Failure(502, "目标站点重定向次数过多。")


def reader_view(address, body):
    doc = BeautifulSoup(body, "html.parser", from_encoding="utf-8")
    root = doc.select_one("main article, [role=main], main, article")
    if root is None:
        raise Failure(422, "没有找到文档正文，可下载源文件查看。")
    title = (root.find("h1") or doc.title)
    title = title.get_text(" ", strip=True).rstrip("¶") if title else "文档"
    for node in root.select("script, style, form, iframe, svg, nav, noscript, template, .headerlink, .visually-hidden"):
        node.decompose()
    safe = set("h1 h2 h3 h4 h5 h6 p ul ol li pre code em strong blockquote dl dt dd table tr th td thead tbody br hr a sub sup section div".split())
    # Build a new attribute set for every tag. Only inert formatting and validated links survive.
    for node in list(root.find_all(True)):
        name = node.name
        if name not in safe:
            node.unwrap()
            continue
        href = node.get("href") if name == "a" else None
        anchor = node.get("id")
        node.attrs = {}
        if isinstance(anchor, str) and len(anchor) <= 150:
            node["id"] = "doc-" + anchor
        if isinstance(href, str):
            link = urlsplit(urljoin(address, href))
            try:
                dest = target_url(link.geturl())
            except Failure:
                node.unwrap()
                continue
            node["href"] = "#doc-" + link.fragment if dest == address and link.fragment else dest
            if dest != address or not link.fragment:
                node["data-doc"] = dest
                if link.fragment:
                    node["data-anchor"] = "doc-" + link.fragment
    return {"url": address, "title": title, "html": root.decode_contents(), "bytes": len(body)}
