#!/bin/bash
# 一键启动 QW Pages 隧道：agent + 隧道专用 Chrome（插件自动装好）+ 隧道页
#
#   bash start-tunnel.sh                        # 打开 agent 的公网 URL（本地服务）
#   bash start-tunnel.sh https://example.com/   # 在隧道里打开某个网址
#
# 为什么是"专用 Chrome"：
#   Chrome 137+ 移除了 --load-extension，也不允许在默认 profile 上开调试端口，
#   所以命令行无法给日常 Chrome 装 unpacked 扩展。唯一能自动装的方式是 CDP 的
#   Extensions.loadUnpacked，它要求一个非默认 profile。
#   这个专用实例用独立 profile，和你日常浏览互不干扰（登录态也各自独立）。
#
# 想让日常 Chrome 也常驻插件：在 chrome://extensions 点一次
# 「加载已解压的扩展程序」选 extension/ 目录即可，之后与本脚本无关。
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RELAY="${TUNNEL_RELAY:-https://your-relay.example.com}"
NAME="${TUNNEL_NAME:-mysvc}"
SECRET="${TUNNEL_SECRET:-}"
if [ -z "$SECRET" ]; then
  echo "请先设置一个自己的密钥： export TUNNEL_SECRET=<随机字符串>" >&2
  exit 2
fi
PORT="${TUNNEL_PORT:-8080}"
DEBUG_PORT="${TUNNEL_DEBUG_PORT:-9777}"
PROFILE="${TUNNEL_PROFILE:-$HOME/Library/Application Support/QWTunnel-Chrome}"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
EXT="$HERE/extension"

say() { printf '\033[1;32m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die() { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

# ---- 1. agent ----
if pgrep -f "client.js agent --name $NAME" > /dev/null; then
  say "[1/4] agent 已在运行"
else
  ( cd "$HERE" && nohup node client.js agent --name "$NAME" --secret "$SECRET" --host 127.0.0.1 --port "$PORT" > "$HERE/agent.log" 2>&1 & disown ) 2>/dev/null
  sleep 5
  pgrep -f "client.js agent --name $NAME" > /dev/null \
    && say "[1/4] agent 已启动" \
    || die "[1/4] agent 启动失败，看 $HERE/agent.log"
fi
grep -v "NODE_TLS\|trace-warnings" "$HERE/agent.log" | tail -3

# ---- 2. 专用 Chrome ----
if curl -sS -m 2 "http://127.0.0.1:$DEBUG_PORT/json/version" > /dev/null 2>&1; then
  say "[2/4] 隧道专用 Chrome 已在运行"
else
  mkdir -p "$PROFILE"
  nohup "$CHROME" \
    --user-data-dir="$PROFILE" \
    --enable-unsafe-extension-debugging \
    --remote-debugging-port="$DEBUG_PORT" \
    --no-first-run \
    --no-default-browser-check \
    about:blank > /tmp/chrome-tunnel.log 2>&1 &
  for i in $(seq 1 30); do
    curl -sS -m 2 "http://127.0.0.1:$DEBUG_PORT/json/version" > /dev/null 2>&1 && break
    sleep 1
  done
  curl -sS -m 2 "http://127.0.0.1:$DEBUG_PORT/json/version" > /dev/null 2>&1 \
    && say "[2/4] 隧道专用 Chrome 已启动" \
    || die "[2/4] Chrome 启动失败，看 /tmp/chrome-tunnel.log"
fi

# ---- 3. 装插件 ----
if node "$HERE/test/install-extension.js" "$EXT" --port="$DEBUG_PORT" > /tmp/tunnel_install.log 2>&1; then
  say "[3/4] 插件已装好"
else
  if grep -q "existing id:" /tmp/tunnel_install.log; then
    say "[3/4] 插件已装好（之前装过）"
  else
    warn "[3/4] 插件安装异常："
    cat /tmp/tunnel_install.log
  fi
fi
sed 's/^/      /' /tmp/tunnel_install.log | head -3

# ---- 4. 打开隧道页 ----
if [ $# -ge 1 ]; then
  URL=$(cd "$HERE" && node client.js link --url "$1" --name "$NAME" --secret "$SECRET")
else
  URL="$RELAY/s/$NAME/$SECRET/"
fi
open -a "Google Chrome" "$URL"
say "[4/4] 已打开: $URL"
echo
echo "  插件配置（点工具栏图标填一次即可）："
echo "    中继地址    $RELAY"
echo "    agent 名称  $NAME"
echo "    secret      $SECRET"
echo
echo "  这个 Chrome 的 profile 在 ${PROFILE}（与日常浏览独立）"
