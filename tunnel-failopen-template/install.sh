#!/bin/bash
# QW 隧道全局代理 —— 一键安装
#
#   ./install.sh            安装到 ~/Library/Application Support/QWTunnelProxy/app 并启动守护
#   ./install.sh --no-start 只铺文件，不装 LaunchAgent
#   ./install.sh --dry-run  只检查环境，不动任何东西
#
# 装完必改 config.json 里的 ssid / tunnel.relay / tunnel.bypass_fallback。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HOME/Library/Application Support/QWTunnelProxy"
DEST="$APP_DIR/app"
PY="${PYTHON:-/usr/bin/python3}"

NO_START=0
DRY=0
for a in "$@"; do
  case "$a" in
    --no-start) NO_START=1 ;;
    --dry-run)  DRY=1 ;;
    -h|--help)  sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "未知参数：$a" >&2; exit 2 ;;
  esac
done

ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
bad()  { printf '  \033[31m✗\033[0m %s\n' "$1"; }
info() { printf '    %s\n' "$1"; }

echo "== 环境检查 =="

if [ "$(uname -s)" != "Darwin" ]; then
  bad "只支持 macOS（依赖 networksetup / scutil / launchctl）"
  exit 1
fi
ok "macOS $(sw_vers -productVersion 2>/dev/null || echo '?')"

if [ -x /usr/bin/python3 ]; then
  ok "python3 $(/usr/bin/python3 -V 2>&1 | awk '{print $2}')"
else
  bad "找不到 /usr/bin/python3（安装 Xcode Command Line Tools：xcode-select --install）"
  exit 1
fi

NODE="$(command -v node || true)"
if [ -n "$NODE" ]; then
  ok "node $("$NODE" -v)（${NODE}）"
else
  bad "找不到 node —— 隧道客户端要用它，先装 Node.js（brew install node 或 nvm）"
  exit 1
fi

for f in qwt_global.py qwt-ctl.sh proxies.sh client.js fanout.js server.js bypass.list; do
  if [ -f "$HERE/$f" ]; then ok "$f"; else bad "缺少 ${f}（请在整个目录里运行 install.sh）"; exit 1; fi
done

if [ "$DRY" = 1 ]; then
  echo
  echo "== --dry-run：环境没问题，未做任何修改 =="
  info "将安装到：$DEST"
  info "配置文件：$APP_DIR/config.json"
  info "LaunchAgent：$HOME/Library/LaunchAgents/org.qwtunnel.proxy.plist"
  exit 0
fi

echo
echo "== 铺文件 =="
mkdir -p "$DEST" "$APP_DIR"
for f in qwt_global.py qwt-ctl.sh proxies.sh start-global.sh start-proxy.sh start-tunnel.sh \
         open-tunnel-chrome.sh make-app.sh client.js fanout.js server.js bypass.list \
         README.md LICENSE VERSION config.example.json; do
  [ -f "$HERE/$f" ] || continue
  cp -f "$HERE/$f" "$DEST/$f"
done
if [ -d "$HERE/docs" ]; then
  mkdir -p "$DEST/docs"
  cp -f "$HERE/docs/"*.md "$DEST/docs/" 2>/dev/null || true
fi
chmod +x "$DEST"/*.sh "$DEST"/qwt_global.py "$DEST"/client.js "$DEST"/fanout.js 2>/dev/null || true
ok "已铺到 $DEST"

# 首次安装才生成配置；已有配置原样保留（升级不覆盖用户改动）
if [ ! -f "$APP_DIR/config.json" ]; then
  cp -f "$DEST/config.example.json" "$APP_DIR/config.json"
  ok "已生成配置 $APP_DIR/config.json"
else
  info "保留已有配置 $APP_DIR/config.json"
fi

# 让配置里的 node 指向真实路径（默认值里是空 = 自动找，这里写死更稳，launchd 的 PATH 很窄）
"$PY" - "$APP_DIR/config.json" "$NODE" <<'PY'
import json, sys
path, node = sys.argv[1], sys.argv[2]
cfg = json.load(open(path, encoding="utf-8"))
t = cfg.setdefault("tunnel", {})
if not t.get("node"):
    t["node"] = node
json.dump(cfg, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
open(path, "a", encoding="utf-8").write("\n")
PY
ok "已把 node 路径写进配置"

echo
echo "== 安装 LaunchAgent =="
if [ "$NO_START" = 1 ]; then
  info "--no-start：跳过"
else
  # 旧版 label（本工具早期叫 org.fred.campus-tunnel.proxy）先摘掉，避免两个守护抢系统 PAC
  if launchctl print "gui/$(id -u)/org.fred.campus-tunnel.proxy" >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)/org.fred.campus-tunnel.proxy" >/dev/null 2>&1 || true
    info "已摘掉旧 label org.fred.campus-tunnel.proxy"
  fi
  /usr/bin/python3 "$DEST/qwt_global.py" install
fi

echo
echo "== 下一步 =="
cat <<EOF
  1) 改配置（必改三项）：
       $APP_DIR/config.json
         ssid                    -> 你的 Wi-Fi 名
         tunnel.relay            -> 你自己的中继地址（见 $DEST/docs/RELAY.md）
         tunnel.bypass_fallback  -> 校内 squid，没有就填空字符串
  2) 应用： bash "$DEST/qwt-ctl.sh" auto
  3) 看状态： bash "$DEST/qwt-ctl.sh" status
  4) 桌面开关： bash "$DEST/make-app.sh" --desktop
  5) 卸载：   bash "$HERE/uninstall.sh"
EOF
