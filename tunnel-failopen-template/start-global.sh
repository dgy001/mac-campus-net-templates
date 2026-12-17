#!/bin/bash
# 系统级代理开关 —— 已改由 qwt_global.py 统一管理（PAC 分流 + 自动开关）。
#
# 旧版本用 `networksetup -setwebproxy` 设手工代理 + bypass 例外列表，
# 现在改成：PAC 里把校园域名（campus.example.edu / qwenwork.* / dingtalk.com ...）判成 DIRECT，
# 其余走 127.0.0.1:3128 的隧道 —— 「本来校园网就能到的」完全不进隧道。
#
#   bash start-global.sh            # = status
#   bash start-global.sh on         # 手动强制开（直到 auto）
#   bash start-global.sh off        # 手动关，并还原接管前的 PAC
#   bash start-global.sh auto       # 交回自动判定
#   bash start-global.sh status     # 看当前判定 / PAC / 隧道
#
# 自动开关由 LaunchAgent `org.fred.campus-tunnel.proxy` 常驻执行：
#   bash qwt-ctl.sh install
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-/usr/bin/python3}"

case "${1:-status}" in
  on|off|auto|status|install|uninstall)
    exec "$PY" "$HERE/qwt_global.py" "$1" ;;
  *)
    echo "用法: bash start-global.sh [status|on|off|auto|install|uninstall]"
    echo "自动模式见：bash qwt-ctl.sh install"
    ;;
esac
