# Yungu Clash Auto-Failover (macOS)

Automatic campus-restriction failover for **Clash Verge Rev** on macOS.

When campus networking switches to restricted ("campus-only") mode and blocks direct connections to external sites and proxy servers, this tool automatically switches Clash Verge's rule groups onto a local tunnel backup—and automatically switches back to your fast primary nodes once open internet returns.

---

## Architecture

```text
Apps -> System Proxy (127.0.0.1:7897) or TUN -> Clash Verge Rev (verge-mihomo)
  └─ "QW auto / *" Selector groups (injected by clash/Script.js)
       ├─ PRIMARY            : Your normal Clash subscription nodes / DIRECT
       ├─ QW standby (local) : 127.0.0.1:3131 (backup mihomo -> dialer-proxy: QW transport)
       └─ QW relay (local)   : 127.0.0.1:3132 (direct half-duplex relay -> domestic CN sites)
            │
            ▼
       client.js (127.0.0.1:3132)
       - Resolves relay via campus DNS (10.0.0.53/33), skipping blocked CDN IPs
       - Sends `x-tunnel-key` auth + handles HTTP 429/403 cooldown failover
            │
            ▼ HTTPS (campus-reachable QW Pages / FC relay)
       relay/server.js  ──▶  Backup Trojan/VMess/SS server  ──▶  Open Internet
```

Why this design:
- **Zero idle relay traffic**: `Script.js` uses `select` groups driven by `controller/run.py` instead of Clash `fallback` probes, so the relay is never spammed when your primary internet is healthy.
- **Campus DNS protection**: `client.js` queries campus DHCP DNS (`10.0.0.53`, `10.0.0.54`) and AliDNS (`223.5.5.5`) first, avoiding blocked CDN edge IPs (such as `203.0.113.*`) returned by external resolvers like `114.114.114.114`.
- **Resilient failover**: Only fails open to `PRIMARY` if **both** `QW standby` and `QW relay` fail consecutively, and handles mid-cycle Clash profile switches and VPN reconnect socket cleanup automatically.

---

## Prerequisites

1. **macOS** with **Clash Verge Rev** installed (Service Mode recommended).
2. **Node.js >= 18** (`node --version` to verify; e.g. `brew install node` or official installer).
3. A **Clash subscription** whose server hostnames are publicly resolvable (e.g. multi-region nodes in SG/JP/HK/TW).
4. **Your own deployed relay** (5 minutes, free/low-cost on QW Pages — see [docs/DEPLOY-RELAY.md](docs/DEPLOY-RELAY.md)). Never share or reuse someone else's public demo relay for daily use.

---

## Quick Start (3 Steps)

### Step 1: Deploy Your Own Authenticated Relay
Follow [docs/DEPLOY-RELAY.md](docs/DEPLOY-RELAY.md) to deploy `relay/server.js` and set a strong `TUNNEL_KEY` environment variable. You will get:
- Relay URL: `https://<your-app>.relay.example.com`
- Key: `<your-TUNNEL_KEY>`

### Step 2: Run the Installer
```bash
git clone <repo-url> yungu-clash-autofailover
cd yungu-clash-autofailover
chmod +x install.sh uninstall.sh
./install.sh
```
Or non-interactively:
```bash
./install.sh \
  --relay-url "https://<your-app>.relay.example.com" \
  --relay-key "<your-TUNNEL_KEY>" \
  --backup-profile "auto" \
  --non-interactive
```

### Step 3: Activate in Clash Verge Rev
1. Open **Clash Verge Rev** → **Profiles** → click your active profile (or **Global Extend Script** → Save) so Clash Verge reloads `Script.js` and creates the `QW auto / *` `Selector` groups.
2. In **Settings**, enable **System Proxy** and **Auto Launch**.
3. Verify everything is healthy:
   ```bash
   python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" doctor
   python3 "$HOME/Library/Application Support/QWTunnelBackup/ctl.py" status
   ```

---

## Daily CLI Commands

All commands run via `ctl.py` installed in `~/Library/Application Support/QWTunnelBackup/ctl.py`:

| Command | Purpose |
|---|---|
| `python3 ".../ctl.py" status` | Full 4-way status: PIDs, ports, VPN state, probe results, Clash groups, backup nodes, and log tails |
| `python3 ".../ctl.py" doctor` | One-shot health check (System Proxy, `Selector` groups, TUN status, stray `:3128` conflict, campus DNS) |
| `python3 ".../ctl.py" mode backup` | Force all traffic onto the backup tunnel (great for dry-run testing) |
| `python3 ".../ctl.py" mode auto` | Return to automatic failover/recovery (default) |
| `python3 ".../ctl.py" mode primary` | Force primary Clash routes only |
| `python3 ".../ctl.py" capture --note "tag"` | Run an end-to-end `curl` check via `:7897` and log 4-way evidence to `logs/events.jsonl` |
| `python3 ".../ctl.py" flush` | Immediately close all active Clash connections (useful after VPN reconnect) |
| `python3 ".../ctl.py" tun-fix [--apply]` | Print or apply the `route-exclude-address` fix so Clash TUN coexists with `Campus VPN` |
| `python3 ".../ctl.py" logs [controller\|client\|backup\|events] [N]` | Tail the last `N` lines of any log |

---

## Security & Privacy Notes

- **Never run an unauthenticated relay**: `relay/server.js` refuses all `/t/*` tunnel requests unless `TUNNEL_KEY` is configured (`HTTP 503` if unset, `HTTP 403` on wrong key).
- **Keep `relays.json` and `config.json` private**: They are stored with `0600` permissions in `~/Library/Application Support/QWTunnelBackup/` and listed in `.gitignore`.
- **Never commit or share** Clash profile YAMLs, subscription URLs, or `TUNNEL_KEY`.

---

## Uninstall

```bash
./uninstall.sh          # Unloads LaunchAgent and keeps configs/logs
./uninstall.sh --purge  # Also deletes ~/Library/Application Support/QWTunnelBackup/
```

For common issues (VPN reconnect dead sockets, TUN `1.0.0.0/8: file exists`, System Proxy disabled, `HTTP 429` quota exhaustion), see [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).
