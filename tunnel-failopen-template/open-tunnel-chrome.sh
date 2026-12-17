#!/bin/bash
# 一键打开“只走隧道”的独立 Chrome：网络出口 = QW tunnel 中继（阿里云 FC），
# 默认搜索引擎 = Bing，启动页 = bing.com。
#
# 特点：独立 profile，不碰系统 PAC / 不动你日常 Chrome 的登录态和设置。
#
#   bash open-tunnel-chrome.sh           # 正常启动
#   DRY=1 bash open-tunnel-chrome.sh     # 只打印命令，不启动
#
# 依赖：outputs/campus-tunnel/client.js（proxy 模式，默认 127.0.0.1:3128）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE="$HOME/Library/Application Support/QW-Tunnel-Chrome"
PORT="${TUNNEL_PROXY_PORT:-3128}"
PROXY="http://127.0.0.1:${PORT}"
BYPASS="127.0.0.1;localhost;*.local;10.*;192.168.*;172.16.*;169.254.*"
LOG="${TMPDIR:-/tmp}/qw-tunnel-chrome.log"
START_URL="https://www.bing.com/"

say()  { printf '%s\n' "$*"; }
alert() {
  say "!! $1"
  [ -z "${DRY:-}" ] && osascript -e "display alert \"隧道 Chrome\" message \"$1\"" >/dev/null 2>&1
}
run() { if [ -n "${DRY:-}" ]; then echo "  [dry] $*"; else "$@"; fi }

[ -x "$CHROME" ] || { alert "没找到 Google Chrome（/Applications/Google Chrome.app）"; exit 1; }

# ---- 1. 代理没起就先起 ----
# 端口在听 + 能走通一个请求：只看端口不够（进程可能卡死），只看 200 又太严（站点可能 3xx/4xx）
proxy_ok() {
  nc -z 127.0.0.1 "$PORT" >/dev/null 2>&1 || return 1
  local code
  code="$(curl -s -x "$PROXY" -o /dev/null -m 20 -w '%{http_code}' https://example.com/ 2>/dev/null)"
  [ -n "$code" ] && [ "$code" != "000" ]
}

if [ -z "${DRY:-}" ] && ! proxy_ok; then
  say "代理未响应，启动 client.js proxy ..."
  ( cd "$HERE" && nohup node client.js proxy --listen "127.0.0.1:${PORT}" \
      --bypass-file "$HERE/bypass.list" --bypass-fallback "10.0.0.22:3128,10.0.0.24:3128" \
      > "${TMPDIR:-/tmp}/qw-tunnel-proxy.log" 2>&1 & ) >/dev/null 2>&1
  for _ in $(seq 1 12); do sleep 1; proxy_ok && break; done
  proxy_ok || alert "隧道代理起不来（127.0.0.1:${PORT}）。先手动跑：bash start-proxy.sh，看日志 ${TMPDIR:-/tmp}/qw-tunnel-proxy.log"
fi

# ---- 2. 首次运行：把 Bing 写成默认搜索引擎 ----
seed_search() {
  local prefs="$PROFILE/Default/Preferences"
  [ -f "$prefs" ] && grep -q 'Bing' "$prefs" 2>/dev/null && return 0
  mkdir -p "$PROFILE/Default"
  python3 - "$prefs" <<'PY' || true
import json, sys, os
path = sys.argv[1]
try:
    d = json.load(open(path)) if os.path.exists(path) else {}
except Exception:
    d = {}
tmpl = {
    "auto_keyword": True,
    "date_created": "13300000000000000",
    "favicon_url": "https://www.bing.com/favicon.ico",
    "id": "2",
    "input_encodings": ["UTF-8"],
    "keyword": "bing.com",
    "last_modified": "13300000000000000",
    "last_visited": "13300000000000000",
    "name": "Bing",
    "prepopulate_id": 3,
    "search_terms_replacement_key": "{searchTerms}",
    "search_url": "https://www.bing.com/search?q={searchTerms}",
    "suggestions_url": "https://www.bing.com/osjson.aspx?query={searchTerms}",
    "url": "https://www.bing.com/search?q={searchTerms}",
}
# management_origin + synced_guid 不能省：缺了这两个字段 Chrome 启动时会把整块丢掉
d.setdefault("default_search_provider_data", {})
d["default_search_provider_data"]["template_url_data"] = tmpl
d["default_search_provider_data"]["management_origin"] = ""
d["default_search_provider_data"].setdefault(
    "synced_guid", "8f2b1c44-93a1-4e5f-9c1d-2a7b6d0e3f51"
)
d["default_search_provider"] = {
    "enabled": True,
    "name": "Bing",
    "keyword": "bing.com",
    "search_url": "https://www.bing.com/search?q={searchTerms}",
}
d["homepage"] = "https://www.bing.com/"
d["homepage_is_newtabpage"] = False
json.dump(d, open(path, "w"), ensure_ascii=False)
PY
  say "已尝试预置 Bing 作为默认搜索引擎"
}
[ -z "${DRY:-}" ] && seed_search

# ---- 3. 启动 ----
# --disable-quic：隧道不支持 UDP，QUIC 一律回落到 TCP
HINT="$PROFILE/.qw-search-engine-hint-shown"
EXTRA=()
if [ ! -f "$HINT" ]; then
  EXTRA=("chrome://settings/searchEngines")
  [ -z "${DRY:-}" ] && touch "$HINT"
fi

CMD=("$CHROME"
  --user-data-dir="$PROFILE"
  --proxy-server="$PROXY"
  --proxy-bypass-list="$BYPASS"
  --disable-quic
  --no-first-run
  --no-default-browser-check
  --disable-sync
  --disable-background-networking   # 少打一堆走不了隧道的 Google 后台请求
  "$START_URL" ${EXTRA[@]+"${EXTRA[@]}"})

say "启动：$PROFILE"
say "代理：${PROXY}（出口 = 隧道中继）"
if [ -n "${DRY:-}" ]; then printf '  [dry] %q ' "${CMD[@]}"; echo; exit 0; fi

"${CMD[@]}" >>"$LOG" 2>&1 &
disown 2>/dev/null || true
sleep 2

if pgrep -f "user-data-dir=$PROFILE" >/dev/null 2>&1; then
  say "已打开：bing.com（首次会多开一页搜索引擎设置，把 Bing 选成默认一次即可）"
else
  alert "Chrome 没起来，看日志：$LOG"
  exit 1
fi