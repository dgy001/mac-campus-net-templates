#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="$HOME/Library/Application Support/QWTunnelBackup"
CLASH_DIR="$HOME/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev"
PROFILES_DIR="$CLASH_DIR/profiles"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/local.qwtunnel.backup.plist"

RELAY_URL=""
RELAY_KEY=""
BACKUP_PROFILE=""
NON_INTERACTIVE=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --relay-url)
      RELAY_URL="${2:-}"
      shift 2
      ;;
    --relay-key)
      RELAY_KEY="${2:-}"
      shift 2
      ;;
    --backup-profile)
      BACKUP_PROFILE="${2:-}"
      shift 2
      ;;
    --non-interactive)
      NON_INTERACTIVE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [options]
  --relay-url URL         Your QW Pages relay URL (e.g. https://your-relay.example.com)
  --relay-key KEY         Shared TUNNEL_KEY configured on the relay
  --backup-profile NAME   Clash Verge profile name/uid/file for backup nodes (default: auto)
  --non-interactive       Do not prompt for missing values
  --dry-run               Validate prerequisites and show planned actions without modifying files
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

echo "=== Yungu Clash Auto-Failover Installer ==="

if [ "$(uname -s)" != "Darwin" ]; then
  echo "Error: macOS (Darwin) is required." >&2
  exit 1
fi

PYTHON_BIN="$(command -v /usr/bin/python3 || command -v python3 || true)"
if [ -z "${PYTHON_BIN}" ]; then
  echo "Error: python3 not found." >&2
  exit 1
fi

NODE_BIN=""
for cand in "$(command -v node || true)" "$HOME/.local/bin/node" "/opt/homebrew/bin/node" "/usr/local/bin/node"; do
  if [ -n "${cand}" ] && [ -x "${cand}" ]; then
    NODE_BIN="${cand}"
    break
  fi
done
if [ -z "${NODE_BIN}" ]; then
  echo "Error: Node.js (>= 18) not found. Install Node.js 18+ first." >&2
  exit 1
fi

NODE_MAJOR="$("${NODE_BIN}" -p 'process.versions.node.split(".")[0]')"
if [ "${NODE_MAJOR}" -lt 18 ]; then
  echo "Error: Node.js >= 18 required (found ${NODE_MAJOR} at ${NODE_BIN})." >&2
  exit 1
fi

MIHOMO_BIN="/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo"
if [ ! -x "${MIHOMO_BIN}" ]; then
  echo "Warning: Clash Verge core not found at ${MIHOMO_BIN}." >&2
  echo "Install Clash Verge Rev before running the backup controller." >&2
fi

echo "Prerequisites:"
echo "  Python : ${PYTHON_BIN}"
echo "  Node   : ${NODE_BIN} (v$("${NODE_BIN}" -v | sed 's/^v//'))"
echo "  Mihomo : ${MIHOMO_BIN}"
echo "  Target : ${INSTALL_DIR}"

if [ "${DRY_RUN}" -eq 1 ]; then
  echo ""
  echo "[dry-run] Would copy client.js, run.py, ctl.py into: ${INSTALL_DIR}"
  echo "[dry-run] Would initialize config.json & relays.json (chmod 600) if absent"
  echo "[dry-run] Would back up and replace: ${PROFILES_DIR}/Script.js"
  echo "[dry-run] Would unload legacy org.qwtunnel.proxy (if present)"
  echo "[dry-run] Would write and load LaunchAgent: ${PLIST_PATH}"
  exit 0
fi

if [ "${NON_INTERACTIVE}" -eq 0 ] && [ ! -f "${INSTALL_DIR}/relays.json" ]; then
  if [ -z "${RELAY_URL}" ]; then
    printf "Enter your relay URL (e.g. https://your-relay.example.com): "
    read -r RELAY_URL
  fi
  if [ -z "${RELAY_KEY}" ]; then
    printf "Enter your relay TUNNEL_KEY: "
    stty -echo 2>/dev/null || true
    read -r RELAY_KEY
    stty echo 2>/dev/null || true
    echo ""
  fi
fi

if [ "${NON_INTERACTIVE}" -eq 0 ] && [ -z "${BACKUP_PROFILE}" ] && [ -f "${CLASH_DIR}/profiles.yaml" ]; then
  echo "Available Clash Verge profiles:"
  /usr/bin/ruby -ryaml -e '
    d = YAML.safe_load(File.read(ARGV[0]), aliases: true)
    (d["items"] || []).each do |i|
      next unless ["remote", "local"].include?(i["type"])
      puts "  - #{i["name"] || i["file"]} (file=#{i["file"]})"
    end
  ' "${CLASH_DIR}/profiles.yaml" 2>/dev/null || true
  printf "Backup profile name/file (press Enter for 'auto'): "
  read -r BACKUP_PROFILE
fi
BACKUP_PROFILE="${BACKUP_PROFILE:-auto}"

mkdir -p "${INSTALL_DIR}" "${INSTALL_DIR}/logs" "${PLIST_DIR}" "${PROFILES_DIR}"
chmod 700 "${INSTALL_DIR}" "${INSTALL_DIR}/logs"

cp "${ROOT_DIR}/client/client.js" "${INSTALL_DIR}/client.js"
cp "${ROOT_DIR}/controller/run.py" "${INSTALL_DIR}/run.py"
cp "${ROOT_DIR}/controller/ctl.py" "${INSTALL_DIR}/ctl.py"
chmod 755 "${INSTALL_DIR}/client.js" "${INSTALL_DIR}/run.py" "${INSTALL_DIR}/ctl.py"

if [ ! -f "${INSTALL_DIR}/config.json" ] || [ "${BACKUP_PROFILE}" != "auto" ]; then
  "${PYTHON_BIN}" - "${ROOT_DIR}/config.example.json" "${INSTALL_DIR}/config.json" "${BACKUP_PROFILE}" "${NODE_BIN}" <<'PY'
import json, sys, pathlib
src, dst, profile, node_bin = sys.argv[1:5]
dst_p = pathlib.Path(dst)
data = json.loads(dst_p.read_text(encoding='utf-8')) if dst_p.exists() else json.loads(pathlib.Path(src).read_text(encoding='utf-8'))
if profile:
    data['backup_profile'] = profile
if node_bin and not data.get('node_bin'):
    data['node_bin'] = node_bin
dst_p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
PY
  chmod 600 "${INSTALL_DIR}/config.json"
fi

if [ -n "${RELAY_URL}" ] || [ ! -f "${INSTALL_DIR}/relays.json" ]; then
  "${PYTHON_BIN}" - "${ROOT_DIR}/relays.example.json" "${INSTALL_DIR}/relays.json" "${RELAY_URL}" "${RELAY_KEY}" <<'PY'
import json, sys, pathlib
src, dst, url, key = sys.argv[1:5]
dst_p = pathlib.Path(dst)
if url:
    data = [{'name': 'primary-relay', 'url': url.rstrip('/'), 'key': key}]
elif dst_p.exists():
    data = json.loads(dst_p.read_text(encoding='utf-8'))
else:
    data = json.loads(pathlib.Path(src).read_text(encoding='utf-8'))
dst_p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
PY
  chmod 600 "${INSTALL_DIR}/relays.json"
fi

if [ -f "${PROFILES_DIR}/Script.js" ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  cp "${PROFILES_DIR}/Script.js" "${PROFILES_DIR}/Script.js.bak.${STAMP}"
  echo "Backed up existing Script.js to Script.js.bak.${STAMP}"
fi
cp "${ROOT_DIR}/clash/Script.js" "${PROFILES_DIR}/Script.js"

# Stop conflicting legacy daemon if present
UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/org.qwtunnel.proxy" 2>/dev/null || true
if [ -f "${PLIST_DIR}/org.qwtunnel.proxy.plist" ]; then
  rm -f "${PLIST_DIR}/org.qwtunnel.proxy.plist"
fi
lsof -tiTCP:3128 -sTCP:LISTEN 2>/dev/null | xargs kill 2>/dev/null || true

"${PYTHON_BIN}" - "${ROOT_DIR}/templates/local.qwtunnel.backup.plist.tmpl" "${PLIST_PATH}" "${PYTHON_BIN}" "${INSTALL_DIR}" "${INSTALL_DIR}/launch.log" <<'PY'
import sys, pathlib
tmpl, dst, py, inst, logp = sys.argv[1:6]
txt = pathlib.Path(tmpl).read_text(encoding='utf-8')
txt = txt.replace('__PYTHON__', py).replace('__INSTALL_DIR__', inst).replace('__LOG_PATH__', logp)
pathlib.Path(dst).write_text(txt, encoding='utf-8')
PY

launchctl bootout "gui/${UID_NUM}/local.qwtunnel.backup" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
launchctl kickstart -k "gui/${UID_NUM}/local.qwtunnel.backup"
sleep 3

echo ""
echo "=== Running Doctor Check ==="
"${PYTHON_BIN}" "${INSTALL_DIR}/ctl.py" doctor || true

echo ""
echo "Installation complete!"
echo "Next steps in Clash Verge Rev:"
echo "  1. Open Clash Verge -> Profiles -> click your active profile (or Global Extend Script -> Save) to load Selector groups."
echo "  2. Enable 'System Proxy' and 'Auto Launch' in Clash Verge Settings."
echo "  3. Verify with: python3 \"${INSTALL_DIR}/ctl.py\" status"
