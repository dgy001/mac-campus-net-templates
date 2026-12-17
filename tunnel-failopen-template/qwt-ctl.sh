#!/bin/bash
# QW 隧道全局代理 —— 快捷入口（给 .app / 双击 / 终端用）
#
#   bash qwt-ctl.sh             # 现在判定一次，并给出摘要（app 用这个）
#   bash qwt-ctl.sh status      # 完整状态
#   bash qwt-ctl.sh on|off|auto # 手动强制开 / 强制关 / 交回自动
#   bash qwt-ctl.sh install     # 装 LaunchAgent（常驻、开机自启）
#   bash qwt-ctl.sh uninstall   # 卸掉并还原系统代理
#   bash qwt-ctl.sh pac --check # 校验收到的 PAC 分流是否符合预期
#   bash qwt-ctl.sh log         # 看日志尾巴
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-/usr/bin/python3}"
CMD="${1:-summary}"
shift || true

case "$CMD" in
  summary|now|"")
    "$PY" "$HERE/qwt_global.py" once >/dev/null 2>&1
    "$PY" "$HERE/qwt_global.py" summary
    ;;
  status)    "$PY" "$HERE/qwt_global.py" status "$@" ;;
  on|off|auto|install|uninstall) "$PY" "$HERE/qwt_global.py" "$CMD" "$@" ;;
  pac|log)   "$PY" "$HERE/qwt_global.py" "$CMD" "$@" ;;
  *)
    echo "用法: bash qwt-ctl.sh [summary|status|on|off|auto|install|uninstall|pac|log]"
    exit 2
    ;;
esac
