#!/bin/bash
# 一键起本地 HTTP 代理：浏览器/curl 连 127.0.0.1:3128，
# TCP 连接由 relay（阿里云 FC）建立，所以出口不是本机。
#
#   bash start-proxy.sh                       # 起代理 + 自检
#   bash start-proxy.sh --chrome              # 顺带开一个独立 profile 的 Chrome
#
# 想换端口：TUNNEL_PROXY_PORT=8080 bash start-proxy.sh
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RELAY="${TUNNEL_RELAY:-https://your-relay.example.com}"
PORT="${TUNNEL_PROXY_PORT:-3128}"
LOG="${TMPDIR:-/tmp}/qw-tunnel-proxy.log"

say() { printf '\033[1;32m%s\033[0m\n' "$*"; }
die() { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

if pgrep -f "client.js proxy --listen 127.0.0.1:$PORT" > /dev/null; then
  say "代理已在 127.0.0.1:$PORT 运行"
else
  ( cd "$HERE" && TUNNEL_BASE="$RELAY" nohup node client.js proxy --listen "127.0.0.1:$PORT" \
      --bypass-file "$HERE/bypass.list" --bypass-fallback "10.0.0.22:3128,10.0.0.24:3128" \
      > "$LOG" 2>&1 & disown ) 2>/dev/null
  sleep 2
  pgrep -f "client.js proxy --listen 127.0.0.1:$PORT" > /dev/null \
    && say "代理已启动 127.0.0.1:${PORT}（relay ${RELAY}）" \
    || die "启动失败，日志：$LOG"
fi

code=$(curl -s -x "http://127.0.0.1:$PORT" -o /dev/null -m 30 -w '%{http_code}' https://example.com/ || echo 000)
say "自检 https://example.com/ → ${code}（直连是 000 超时）"

if [ "${1:-}" = "--chrome" ]; then
  open -na "Google Chrome" --args \
    --user-data-dir="${TMPDIR:-/tmp}/chrome-tunnel-proxy" \
    --proxy-server="http://127.0.0.1:$PORT" \
    --no-first-run --no-default-browser-check
  say "已开独立 profile 的 Chrome（代理已在里面生效，不动系统 PAC）"
fi

echo
echo "  curl   : curl -x http://127.0.0.1:$PORT https://example.com/"
echo "  浏览器 : open -na \"Google Chrome\" --args --user-data-dir=/tmp/chrome-tunnel-proxy --proxy-server=\"http://127.0.0.1:$PORT\""
echo "  停止   : pkill -f 'client.js proxy'"
