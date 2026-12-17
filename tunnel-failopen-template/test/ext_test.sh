#!/bin/bash
# End to end test of the browser extension with real Chrome over CDP.
#
#   bash test/ext_test.sh
#
# Requires: the relay deployed, and an agent running (the script starts one).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
BASE="${TUNNEL_BASE:-https://your-relay.example.com}"
SECRET="${TUNNEL_SECRET:-testsecret9}"
NAME="${TUNNEL_NAME:-ext}"

pkill -f "chrome-tunnel-" 2>/dev/null
sleep 1

node --check "$ROOT/server.js" && node --check "$ROOT/client.js" \
  && node --check "$ROOT/extension/content.js" && node --check "$ROOT/extension/background.js" \
  && node --check "$ROOT/extension/popup.js" && node --check "$HERE/cdp_test.js" \
  && echo "SYNTAX OK"
node -e "JSON.parse(require('fs').readFileSync('$ROOT/extension/manifest.json','utf8'));console.log('MANIFEST JSON OK')"

# a tiny local service so the agent has something to serve
cat > /tmp/tunnel_test_service.js <<'JS'
const http = require("node:http");
http.createServer((req, res) => {
  res.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
  res.end("local service: " + req.url + "\n");
}).listen(9500, "127.0.0.1");
JS
node /tmp/tunnel_test_service.js & SVC=$!
sleep 1

node "$ROOT/client.js" agent --name "$NAME" --secret "$SECRET" --host 127.0.0.1 --port 9500 > /tmp/tunnel_test_agent.log 2>&1 & AG=$!
sleep 5
grep -v "NODE_TLS\|trace-warnings" /tmp/tunnel_test_agent.log

echo
echo "=== 1. 代理返回的 HTML 是否带隧道标记 ==="
LINK=$(node "$ROOT/client.js" link --url "$BASE/demo/fetch.html" --name "$NAME" --secret "$SECRET")
curl -sS -m 40 -o /tmp/tunnel_test_page.html -w "  HTTP=%{http_code} size=%{size_download}\n" "$LINK"
grep -o 'window.__TUNNEL__=[^<]*' /tmp/tunnel_test_page.html | head -1

echo
echo "=== 2. 真实 Chrome 加载扩展 ==="
TUNNEL_CFG="{\"base\":\"$BASE\",\"name\":\"$NAME\",\"secret\":\"$SECRET\"}" \
  node "$HERE/cdp_test.js" "$ROOT/extension" "$LINK"
RC=$?

echo
echo "=== 3. agent 日志（应看到被代理的 API 请求）==="
grep -v "NODE_TLS\|trace-warnings" /tmp/tunnel_test_agent.log | tail -8
kill $AG $SVC 2>/dev/null
echo "EXIT=$RC"
exit $RC
