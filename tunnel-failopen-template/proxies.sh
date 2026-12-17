#!/bin/bash
# 本机几个「千问办公」相关代理端点的统一管理台。
#
#   bash proxies.sh                     # 表格：端口 / 类型 / 进程 / 归属 / 健康
#   bash proxies.sh health              # 只做健康检查
#   bash proxies.sh up|down|restart X   # X = tunnel | pac-tunnel | pac-campus
#   bash proxies.sh logs X              # 看该端点的日志尾巴
#   bash proxies.sh test X              # 用该端点跑一个真实请求
#   bash proxies.sh json                # 机器可读（表格 → JSON 行）
#
# 端点归属：
#   tunnel      127.0.0.1:3128   QW 隧道 HTTP 代理（qwt_global.py 托管，出口=中继）
#   pac-tunnel  127.0.0.1:8893   QW 隧道 PAC（org.fred.campus-tunnel.proxy）
#   pac-campus  127.0.0.1:8892   云谷分流 PAC（org.example.campus.proxy.localpac，只读服务，不再改系统设置）
#   clash       127.0.0.1:7897   Clash Verge / mihomo mixed 端口（第三方，只观察不启停）
#   clash-api   127.0.0.1:33331  Clash Verge REST API（第三方，只观察）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-/usr/bin/python3}"
U="$(id -u)"
CURL=/usr/bin/curl
HOST=127.0.0.1

# name|port|kind|launchd label|log
ENDPOINTS=(
  "tunnel|3128|proxy|org.fred.campus-tunnel.proxy|$HOME/Library/Logs/QWTunnelProxy.client.log"
  "pac-tunnel|8893|pac|org.fred.campus-tunnel.proxy|$HOME/Library/Logs/QWTunnelProxy.log"
  "pac-campus|8892|pac|org.example.campus.proxy.localpac|$HOME/Library/Logs/CampusProxy.localpac.log"
  "clash|7897|proxy|(Clash Verge)|"
  "clash-api|33331|api|(Clash Verge)|"
)

pid_of() { /usr/sbin/lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1; }
cmd_of() { [ -n "${1:-}" ] && /bin/ps -o command= -p "$1" 2>/dev/null; }
port_open() { /usr/bin/nc -z -G 1 "$HOST" "$1" >/dev/null 2>&1; }

# 0=健康 1=能连但不通 2=没在听
health_of() {
  case "$1" in
    proxy)
      local code
      code=$("$CURL" -s -o /dev/null -m 12 -x "http://$HOST:$2" -w '%{http_code}' https://www.bilibili.com/ 2>/dev/null)
      [ -z "$code" ] && code=000
      if [ "$code" != "000" ]; then echo "0|bilibili $code"; else echo "1|出网失败(000)"; fi
      ;;
    pac)
      local path body
      case "$2" in 8893) path=/tunnel.pac ;; 8892) path=/student-split.pac ;; *) path=/ ;; esac
      body=$("$CURL" -s -m 4 "http://$HOST:$2$path" 2>/dev/null)
      if printf '%s' "$body" | grep -q "FindProxyForURL"; then
        echo "0|PAC 正常（${#body} 字节）"
      else
        echo "2|取不到 PAC"
      fi
      ;;
    api)
      local code
      code=$("$CURL" -s -o /dev/null -m 3 -w '%{http_code}' "http://$HOST:$2/version" 2>/dev/null)
      [ -z "$code" ] && code=000
      case "$code" in
        000) echo "2|无响应" ;;
        200) echo "0|API 正常" ;;
        *)   echo "1|API 可达（HTTP ${code}，需 secret）" ;;
      esac
      ;;
  esac
}

label_loaded() { /bin/launchctl print "gui/$U/$1" >/dev/null 2>&1; }
plist_of() { echo "$HOME/Library/LaunchAgents/$1.plist"; }
label_state() {
  local label="$1"
  case "$label" in "(Clash Verge)") echo "第三方"; return ;; esac
  if /bin/launchctl print "gui/$U/$label" >/dev/null 2>&1; then echo "LaunchAgent"; else echo "未加载"; fi
}

row() {
  local name port kind label log
  IFS='|' read -r name port kind label log <<< "$1"
  local pid state h
  pid="$(pid_of "$port")"
  state="$(label_state "$label")"
  if [ -z "$pid" ]; then
    h="2|未监听（端口 ${port}）"
  else
    h="$(health_of "$kind" "$port")"
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$name" "$port" "${pid:-—}" "$state" "${h%%|*}" "${h#*|}"
}

print_table() {
  echo "端点        端口    PID      归属          健康  详情"
  echo "----------  -----  --------  ------------  ----  --------------------------------"
  local code
  for spec in "${ENDPOINTS[@]}"; do
    local line name port pid state hc hd
    line="$(row "$spec")"
    IFS=$'\t' read -r name port pid state hc hd <<< "$line"
    case "$hc" in
      0) hc="✅" ;; 1) hc="⚠️" ;; 2) hc="❌" ;; *) hc="?" ;;
    esac
    printf '%-11s %-6s %-9s %-13s %-5s %s\n' "$name" "$port" "$pid" "$state" "$hc" "$hd"
  done
  echo
  local url en
  url=$(/usr/sbin/networksetup -getautoproxyurl "Wi-Fi" 2>/dev/null | awk -F': ' '/^URL:/{print $2}')
  en=$(/usr/sbin/networksetup -getautoproxyurl "Wi-Fi" 2>/dev/null | awk -F': ' '/^Enabled:/{print $2}')
  printf '系统自动代理(Wi-Fi): %s  Enabled=%s\n' "${url:-（无）}" "${en:-?}"
}

print_json() {
  for spec in "${ENDPOINTS[@]}"; do
    local name port kind label log pid hc hd
    IFS='|' read -r name port kind label log <<< "$spec"
    pid="$(pid_of "$port")"
    if [ -z "$pid" ]; then hc=2; hd="未监听"; else local h; h="$(health_of "$kind" "$port")"; hc="${h%%|*}"; hd="${h#*|}"; fi
    printf '{"name":"%s","port":%s,"pid":"%s","owner":"%s","health":%s,"detail":"%s"}\n' \
      "$name" "$port" "${pid:-}" "$(label_state "$label")" "$hc" "$hd"
  done
}

find_spec() {
  for spec in "${ENDPOINTS[@]}"; do
    case "${spec%%|*}" in "$1") echo "$spec"; return 0 ;; esac
  done
  return 1
}

cmd_up() {
  local label
  case "$1" in
    tunnel)      "$PY" "$HERE/qwt_global.py" start-client ;;
    pac-tunnel)
      label=org.fred.campus-tunnel.proxy
      if label_loaded "$label"; then
        /bin/launchctl kickstart -k "gui/$U/$label" && echo "已重启 pac-tunnel（含守护）"
      else
        /bin/launchctl bootstrap "gui/$U" "$(plist_of "$label")" 2>/dev/null \
          || /bin/launchctl load -w "$(plist_of "$label")"
        echo "已装载并启动 pac-tunnel"
      fi ;;
    pac-campus)  /bin/launchctl kickstart -k "gui/$U/org.example.campus.proxy.localpac" && echo "已重启 pac-campus（只提供 PAC，不改系统设置）" ;;
    clash|clash-api) echo "Clash Verge 属第三方，只观察不启停" ;;
    *) echo "未知端点：$1（可选 tunnel|pac-tunnel|pac-campus）"; return 2 ;;
  esac
}

cmd_down() {
  case "$1" in
    tunnel)      "$PY" "$HERE/qwt_global.py" stop-client ;;
    pac-tunnel)
      # 系统 PAC 正指着 8893，先关掉再停，否则浏览器会拿着死 PAC 干等
      /usr/sbin/networksetup -setautoproxystate "Wi-Fi" off
      /bin/launchctl bootout "gui/$U/org.fred.campus-tunnel.proxy" 2>/dev/null
      echo "已停止 pac-tunnel，并先把系统自动代理关闭（避免指向死 PAC）" ;;
    pac-campus)  /bin/launchctl bootout "gui/$U/org.example.campus.proxy.localpac" 2>/dev/null; echo "已停止 pac-campus" ;;
    clash|clash-api) echo "Clash Verge 属第三方，只观察不启停" ;;
    *) echo "未知端点：$1"; return 2 ;;
  esac
}

cmd_logs() {
  local spec log
  spec="$(find_spec "$1")" || { echo "未知端点：$1"; return 2; }
  IFS='|' read -r _ _ _ _ log <<< "$spec"
  [ -n "$log" ] && [ -f "$log" ] && tail -n "${2:-20}" "$log" || { echo "该端点没有日志文件"; return 1; }
}

cmd_test() {
  case "$1" in
    tunnel|clash)
      local port=3128; [ "$1" = clash ] && port=7897
      for u in https://www.bilibili.com/ https://www.baidu.com/; do
        printf '  %-26s ' "$u"; "$CURL" -s -o /dev/null -m 20 -x "http://$HOST:$port" -w '%{http_code} %{time_total}s\n' "$u"
      done ;;
    pac-tunnel) "$CURL" -s -m 5 "http://$HOST:8893/tunnel.pac" | head -6 ;;
    pac-campus) "$CURL" -s -m 5 "http://$HOST:8892/student-split.pac" | head -6 ;;
    *) echo "未知端点：$1"; return 2 ;;
  esac
}

case "${1:-list}" in
  list|"")   print_table ;;
  health)    print_table | grep -E '✅|⚠️|❌|系统' ;;
  json)      print_json ;;
  up|down|restart)
    [ $# -ge 2 ] || { echo "用法: bash proxies.sh ${1} <tunnel|pac-tunnel|pac-campus>"; exit 2; }
    case "$1" in
      up)      cmd_up "$2" ;;
      down)    cmd_down "$2" ;;
      restart) cmd_down "$2"; sleep 1; cmd_up "$2" ;;
    esac
    ;;
  logs)      cmd_logs "${2:?用法: bash proxies.sh logs <name> [行数]}" "${3:-20}" ;;
  test)      cmd_test "${2:?用法: bash proxies.sh test <name>}" ;;
  *)         echo "用法: bash proxies.sh [list|health|json|up X|down X|restart X|logs X|test X]" ;;
esac
