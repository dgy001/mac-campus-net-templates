#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="$HOME/Library/Application Support/QWTunnelBackup"
PROFILES_DIR="$HOME/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev/profiles"
PLIST_PATH="$HOME/Library/LaunchAgents/local.qwtunnel.backup.plist"

PURGE=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --purge)
      PURGE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./uninstall.sh [--purge] [--dry-run]
  --purge    Also remove ~/Library/Application Support/QWTunnelBackup/ (configs & logs)
  --dry-run  Print planned actions without changing anything
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

UID_NUM="$(id -u)"

if [ "${DRY_RUN}" -eq 1 ]; then
  echo "[dry-run] Would unload and remove: ${PLIST_PATH}"
  if [ "${PURGE}" -eq 1 ]; then
    echo "[dry-run] Would delete: ${INSTALL_DIR}"
  else
    echo "[dry-run] Would keep configs & logs in: ${INSTALL_DIR}"
  fi
  exit 0
fi

launchctl bootout "gui/${UID_NUM}/local.qwtunnel.backup" 2>/dev/null || true
rm -f "${PLIST_PATH}"

LATEST_BAK="$(ls -t "${PROFILES_DIR}"/Script.js.bak.* 2>/dev/null | head -n 1 || true)"
if [ -n "${LATEST_BAK}" ]; then
  cp "${LATEST_BAK}" "${PROFILES_DIR}/Script.js"
  echo "Restored Clash Global Extend Script from: ${LATEST_BAK}"
fi

if [ "${PURGE}" -eq 1 ]; then
  rm -rf "${INSTALL_DIR}"
  echo "Removed ${INSTALL_DIR}"
else
  echo "Kept configs and logs in ${INSTALL_DIR} (pass --purge to delete)."
fi

echo "Uninstalled local.qwtunnel.backup. Reload your profile in Clash Verge Rev if needed."
