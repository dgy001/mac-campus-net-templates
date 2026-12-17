#!/bin/bash
# QW 隧道全局代理 —— 卸载
#
#   ./uninstall.sh            卸 LaunchAgent + 还原系统代理，保留配置与日志
#   ./uninstall.sh --purge    连配置/状态/日志一起删
set -euo pipefail

APP_DIR="$HOME/Library/Application Support/QWTunnelProxy"
DEST="$APP_DIR/app"
LA="$HOME/Library/LaunchAgents"
PY="${PYTHON:-/usr/bin/python3}"

PURGE=0
for a in "$@"; do
  case "$a" in
    --purge) PURGE=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "未知参数：$a" >&2; exit 2 ;;
  esac
done

echo "== 停止守护 =="
if [ -x "$DEST/qwt_global.py" ] || [ -f "$DEST/qwt_global.py" ]; then
  "$PY" "$DEST/qwt_global.py" uninstall || true
else
  launchctl bootout "gui/$(id -u)/org.qwtunnel.proxy" 2>/dev/null || true
  rm -f "$LA/org.qwtunnel.proxy.plist"
fi

# 旧 label 也摘一次，避免残留
launchctl bootout "gui/$(id -u)/org.fred.campus-tunnel.proxy" 2>/dev/null || true
rm -f "$LA/org.fred.campus-tunnel.proxy.plist"

echo "== 结束可能残留的进程 =="
for port in 3128 3127 8893; do
  pids="$(lsof -ti:"$port" 2>/dev/null || true)"
  if [ -n "$pids" ]; then
    echo "$pids" | xargs kill 2>/dev/null || true
    echo "  已结束占用 $port 的进程：$pids"
  fi
done

echo "== 系统代理 =="
SERVICE="$(networksetup -listallnetworkservices 2>/dev/null | sed -n '2,$p' | head -1)"
for s in "Wi-Fi" "$SERVICE"; do
  [ -n "$s" ] || continue
  url="$(networksetup -getautoproxyurl "$s" 2>/dev/null | awk -F': ' '/^URL/{print $2}')"
  case "$url" in
    *8893*|*qwtunnel*)
      networksetup -setautoproxystate "$s" off 2>/dev/null || true
      echo "  已关闭 $s 的自动代理（原 URL 文本保留，不影响使用）"
      ;;
  esac
done

if [ "$PURGE" = 1 ]; then
  echo "== 删除配置与日志 =="
  rm -rf "$APP_DIR"
  rm -f "$HOME/Library/Logs/QWTunnelProxy.log" \
        "$HOME/Library/Logs/QWTunnelProxy.client.log" \
        "$HOME/Library/Logs/QWTunnelProxy.stdout.log" \
        "$HOME/Library/Logs/QWTunnelProxy.stderr.log"
  echo "  已删除 $APP_DIR 与日志"
else
  echo "  配置与日志保留在 ${APP_DIR}（./uninstall.sh --purge 可一并删除）"
fi

echo
echo "完成。"
