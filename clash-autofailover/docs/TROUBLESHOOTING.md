# Troubleshooting Playbook

Run diagnostics first to pinpoint which layer failed:
```bash
python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" doctor
python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" status
```

---

## 1. Browsers spin or say "You're offline", even though `curl -x http://127.0.0.1:7897` works
**Cause**: Clash Verge's **System Proxy** is turned off (`scutil --proxy` has no `HTTPEnable : 1` / `HTTPPort : 7897`).
**Fix**:
- Open Clash Verge Rev → enable **System Proxy** (and enable **Auto Launch** + **System Proxy** in Settings).
- Verify `scutil --proxy` shows `HTTPProxy : 127.0.0.1` and `HTTPPort : 7897`.

## 2. Non-proxy CLI / gRPC apps (e.g. Antigravity, Go binaries) fail even when browsers work
**Cause**: Those apps ignore macOS System Proxy and require **TUN mode**, but Clash TUN silently fails to start alongside `Campus VPN` (`utun4`) due to an overlapping route:
`Start TUN listening error: configure tun interface: add route: 1.0.0.0/8: file exists`
(Visible in `/Library/Application Support/clash-verge-service/users/<uid>/logs/service_latest.log`, while the GUI still shows "TUN Enabled".)
**Fix**:
```bash
python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" tun-fix --apply
```
Verify TUN is actually active:
```bash
curl -m 20 --noproxy '*' -s -o /dev/null -w 'tun: %{http_code}\n' https://www.gstatic.com/generate_204
```
Note: Clash Verge GUI overwrites the service runtime `config.yaml` on reboot/restart; re-run `ctl.py tun-fix --apply` after rebooting if TUN drops back to disabled.

## 3. Requests hang indefinitely right after `Campus VPN` reconnects
**Cause**: When `Campus VPN` drops and reconnects during restricted hours, existing sockets held by Clash or Chrome become silent half-open dead sockets.
**Fix**:
- `run.py` automatically flushes Clash connections on VPN reconnect during `BACKUP` mode.
- You can manually flush anytime with:
  ```bash
  python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" flush
  ```
- In Chrome, visit `chrome://net-internals/#sockets` and click **Flush socket pools**.

## 4. `client.log` shows `fetch failed` or TLS timeout to `*.relay.example.com`
**Cause**: External DNS servers such as `114.114.114.114` can resolve `*.relay.example.com` to a CDN node (e.g. `203.0.113.*`) whose TLS handshake is blocked during campus-only windows.
**Fix**:
- `client.js` automatically queries campus DHCP DNS (`10.0.0.53`, `10.0.0.54`) and `223.5.5.5` first, and skips `203.0.113.*`.
- Verify with `ctl.py doctor` or `ctl.py logs client 30` that `resolved <host> -> 113.215.230.x (via campus-dns)` appears.

## 5. `client.log` shows `HTTP 429 quota exhausted`
**Cause**: The relay's monthly QW Pages request/bandwidth quota is exhausted (common on shared relays or if a legacy `qwtunnel` daemon on `:3128` was running in parallel).
**Fix**:
- Ensure no stray `:3128` listener is running (`ctl.py doctor` checks this).
- Deploy your own relay ([DEPLOY-RELAY.md](DEPLOY-RELAY.md)) and put it first in `~/Library/Application Support/QWTunnelBackup/relays.json`, then restart:
  ```bash
  launchctl kickstart -k "gui/$(id -u)/local.qwtunnel.backup"
  ```

## 6. `curl -x http://127.0.0.1:3131 https://www.google.com` fails, or `QW node 1..4` show `alive=False delay=0`
**Cause**: Backup `verge-mihomo` on `3131` runs with `dns: {enable: false}` by design (to avoid fake-IP loops). Sending raw domain requests directly to `3131` fails DNS lookup—and is a false negative.
**Fix**: Always test end-to-end traffic through Clash Verge's mixed port **`127.0.0.1:7897`**, not `3131`:
```bash
curl -x http://127.0.0.1:7897 -m 25 -sv https://www.gstatic.com/generate_204 -o /dev/null 2>&1 | grep -E '^(<|>|\*|{|})'
```

## 7. Clash groups still show `Fallback` instead of `Selector`
**Cause**: Clash Verge has not reloaded `profiles/Script.js` yet.
**Fix**: Open Clash Verge Rev → **Profiles** → click your active profile (or **Global Extend Script** → Save), wait 15 seconds, and check `ctl.py status`.

## 8. Cold-boot timing
After macOS reboots, Clash Verge service takes ~20–30 s to start the core and `local.qwtunnel.backup` starts shortly after. Early subscription-update `tls handshake eof` errors during the first minute are harmless; wait ~1–2 minutes and check `ctl.py status`.
