import hmac
import json
import re
import secrets
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, Response, jsonify, redirect, render_template, request
import requests
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from relay import COLLECTIONS, Failure, read_document, reader_view

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8192
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_for=0, x_host=0)
LOGIN = "https://login.campus.example.edu"
OWNER = ("1", "3002")
config_file = Path(__file__).with_name("app.config.json")
config = json.loads(config_file.read_text()) if config_file.is_file() else {}
tracker = (f"{config['platform']}/applications/analytics/tracker.js?"
           + urlencode({"app_id": config["app_id"]})) if config.get("app_id") else None


def identity(session_id, ticket=None):
    def valid(value):
        return isinstance(value, str) and re.fullmatch(r"[^\s;,\x00-\x1f\x7f]{1,4096}", value)
    if not valid(session_id):
        raise Failure(401, "请先登录云谷。")
    if ticket is not None and not valid(ticket):
        raise Failure(400, "登录票据已失效，请重新登录。")
    payload = {"sessionId": session_id}
    if ticket is not None:
        payload["ticket"] = ticket
    try:
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(LOGIN + "/userAuth", json=payload, timeout=(3, 7), allow_redirects=False)
            if response.status_code in (401, 403):
                raise Failure(401, "云谷会话已过期，请重新登录。")
            if response.status_code != 200:
                raise Failure(503, "云谷登录服务暂不可用。")
            data = response.json()
    except (requests.RequestException, ValueError):
        raise Failure(503, "无法验证云谷身份，请稍后重试。") from None
    if not isinstance(data, dict) or type(data.get("status")) is not bool:
        raise Failure(503, "云谷登录服务响应异常。")
    if not data["status"] or data.get("unauthorized") is True:
        raise Failure(401, "云谷会话已过期，请重新登录。")
    if data.get("code", 1001) != 1001:
        raise Failure(503, "云谷登录服务响应异常。")
    person = data.get("content") or {}
    details = person.get("userInfo") or {}
    uid = person.get("userId") or person.get("currentUserId") or details.get("userId") or details.get("id")
    if (str(person.get("schoolId")), str(uid)) != OWNER:
        raise Failure(403, "当前云谷账号无权使用此应用。")
    return person.get("userName") or person.get("name") or details.get("name") or "已登录"


@app.context_processor
def layout_context():
    return {"tracker": tracker}


@app.after_request
def private_response(response):
    response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                             "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                             "Content-Security-Policy": "default-src 'self'; script-src 'self' https://ai.campus.example.edu; style-src 'self'; connect-src 'self' https://ai.campus.example.edu; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"})
    return response


@app.errorhandler(Failure)
def failure(error):
    if request.path.startswith("/api/") and request.path not in ("/api/auth/login", "/api/auth/callback"):
        return jsonify(success=False, message=error.message), error.status
    return render_template("login.html", message=error.message), error.status


@app.errorhandler(HTTPException)
def http_error(error):
    if request.path.startswith("/api/"):
        return jsonify(success=False, message=error.name), error.code
    return error


@app.get("/api/health")
def health():
    return jsonify(status="ok")


@app.get("/")
def home():
    try:
        name = identity(request.cookies.get("SESSION"))
    except Failure as error:
        if error.status == 401:
            return redirect("/api/auth/login", 303)
        raise
    return render_template("home.html", name=name, examples=[v[1] for v in COLLECTIONS.values()])


def flow_cookie():
    return "__Host-proxy_login_flow" if request.is_secure else "proxy_login_flow"


@app.get("/api/auth/login")
def login():
    state = secrets.token_urlsafe(32)
    callback = request.host_url.rstrip("/") + "/api/auth/callback?" + urlencode({"state": state})
    response = redirect(LOGIN + "/cas/login?" + urlencode({"service": callback, "hostSchoolId": OWNER[0]}), 303)
    response.set_cookie(flow_cookie(), f"{int(time.time())}.{state}", max_age=600, path="/",
                        secure=request.is_secure, httponly=True, samesite="Lax")
    return response


@app.get("/api/auth/callback")
def callback():
    cookie = request.cookies.get(flow_cookie(), "")
    stamp, _, expected = cookie.partition(".")
    states = request.args.getlist("state")
    tickets = request.args.getlist("ticket")
    session = request.cookies.get("SESSION")
    try:
        if (not stamp.isascii() or not stamp.isdigit() or len(stamp) > 12 or not 0 <= time.time() - int(stamp) <= 600
                or len(states) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", states[0])
                or not hmac.compare_digest(expected.encode(), states[0].encode())
                or len(tickets) > 1 or (not session and not tickets)):
            raise Failure(400, "登录回调已失效，请重新登录。")
        candidate = session or str(uuid.uuid4())
        identity(candidate, tickets[0] if tickets else None)
        response = redirect("/", 303)
        if not session:
            response.set_cookie("SESSION", candidate, secure=request.is_secure, httponly=True, samesite="Lax", path="/")
    except Failure as err:
        response = app.make_response(failure(err))
    response.delete_cookie(flow_cookie(), path="/", secure=request.is_secure, httponly=True, samesite="Lax")
    return response


@app.post("/api/proxy")
def proxy():
    identity(request.cookies.get("SESSION"))
    if request.headers.get("Origin") != request.host_url.rstrip("/"):
        raise Failure(403, "请求来源不匹配。")
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("format", "reader") not in ("reader", "source"):
        raise Failure(400, "请求格式无效。")
    address, body = read_document(data.get("url"))
    if data.get("format") == "source":
        return Response(body, mimetype="application/octet-stream", headers={
            "Content-Disposition": 'attachment; filename="document.html.txt"'})
    return jsonify(success=True, content=reader_view(address, body))
