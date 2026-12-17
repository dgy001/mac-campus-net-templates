# Deploying Your Own Authenticated Relay

Never share a single public relay across many users—shared relays quickly hit `HTTP 429` monthly quotas or rate-limit cooldowns. Deploying your own private relay takes ~5 minutes.

## 1. Requirements
- An account that can create a **QW Pages / Dynamic Web App (Node.js)** (or any Node.js >= 18 server reachable from campus).
- The single file `relay/server.js` from this repository (zero third-party dependencies).
- A strong random `TUNNEL_KEY` secret:
  ```bash
  openssl rand -hex 16
  ```

## 2. Deploy `relay/server.js`
1. Create a new **Dynamic Web App (Node.js)** in the QW Pages console.
2. Upload `relay/server.js` as the entry script (the platform injects `PORT`; `server.js` reads `process.env.PORT || 8081`).
3. In the app's **Environment Variables**, add:
   - `TUNNEL_KEY` = `<your-generated-hex-key>`
4. Deploy and copy your assigned URL, e.g. `https://<random-id>.relay.example.com`.

> **Important:** `relay/server.js` will return `HTTP 503` if `TUNNEL_KEY` is not set, preventing accidental open-proxy deployment.

## 3. Verify the Deployed Relay

```bash
BASE="https://<your-id>.relay.example.com"
KEY="<your-TUNNEL_KEY>"

# 1) Health check (public metadata only; authConfigured should be true)
curl -s "$BASE/t/info"

# 2) Without key -> MUST return HTTP 403
curl -s -o /dev/null -w "no_key=%{http_code}\n" -X POST "$BASE/t/open?target=www.baidu.com:80"

# 3) With key -> open session, write HTTP GET, and stream response
SID=$(curl -s -X POST "$BASE/t/open?target=www.baidu.com:80" \
  -H "x-tunnel-key: $KEY" | python3 -c 'import sys,json; print(json.load(sys.stdin)["sid"])')
echo "sid=$SID"

curl -s -X POST "$BASE/t/write?sid=$SID&fin=1" \
  -H "x-tunnel-key: $KEY" \
  --data-binary $'GET / HTTP/1.1\r\nHost: www.baidu.com\r\nConnection: close\r\n\r\n'

curl -s "$BASE/t/stream?sid=$SID&sec=10" -H "x-tunnel-key: $KEY" | head -n 10
```

## 4. Connect Multiple Relays (Optional)

Edit `~/Library/Application Support/QWTunnelBackup/relays.json` (`chmod 600`) to list multiple relays in priority order. If the first relay hits `HTTP 429` (quota exhausted) or `HTTP 403`, `client.js` puts it in cooldown and automatically fails over to the next relay:

```json
[
  {
    "name": "my-primary-relay",
    "url": "https://<primary-id>.relay.example.com",
    "key": "<primary-key>"
  },
  {
    "name": "my-backup-relay",
    "url": "https://<backup-id>.relay.example.com",
    "key": "<backup-key>"
  }
]
```

Restart the service after editing `relays.json`:
```bash
launchctl kickstart -k "gui/$(id -u)/local.qwtunnel.backup"
```

## 5. Known Relay Limits
- **Egress IP is in mainland China (Alibaba Cloud)**: Google, YouTube, Meta, and X cannot be reached *directly* through `QW relay (local)` (port `3132`). That is why external sites are routed through `QW standby (local)` (port `3131` → your Trojan/VMess/SS node → overseas exit), while `QW relay (local)` handles domestic CN sites.
- **Quota & Burst Sensitivity**: Avoid running multiple `fallback` Clash groups that probe the relay every minute; `clash/Script.js` uses `select` groups specifically to keep idle relay usage at zero.
