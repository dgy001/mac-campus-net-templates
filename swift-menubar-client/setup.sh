#!/bin/bash
set -e
D="$HOME/Library/Application Support/QWCampusHelper"
L="$HOME/Library/LaunchAgents"
PY=$(command -v python3)
mkdir -p "$D" "$L"

cat > "$D/front.py" <<'PYEOF'
import asyncio, os, time

LISTEN = ("127.0.0.1", 3140)
CN = ("127.0.0.1", 3133)
OS = ("127.0.0.1", 3131)
PROBE = "www.gstatic.com:443"
CN_SUFFIX = ("baidu.com","qq.com","weixin.qq.com","taobao.com","tmall.com","jd.com",
 "bilibili.com","biliapi.com","hdslb.com","zhihu.com","163.com","126.com","sina.com.cn",
 "weibo.com","sohu.com","youku.com","iqiyi.com","douyin.com","aliyun.com","aliyuncs.com",
 "alibaba.com","mmstat.com","bdstatic.com","campus.example.edu","relay.example.com")
alive = {CN: True, OS: True}
LOG = os.path.expanduser("~/Library/Application Support/QWCampusHelper/front.log")

def log(m):
    try:
        with open(LOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), m))
    except OSError:
        pass

def is_cn(h):
    h = h.lower().split(":")[0]
    return any(h == s or h.endswith("." + s) for s in CN_SUFFIX)

async def pipe(r, w):
    try:
        while True:
            d = await r.read(65536)
            if not d: break
            w.write(d); await w.drain()
    except Exception: pass
    finally:
        try: w.close()
        except Exception: pass

async def read_head(r, limit=16384):
    b = b""
    while b"\r\n\r\n" not in b and len(b) < limit:
        c = await r.read(2048)
        if not c: break
        b += c
    return b

async def probe(up):
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(up[0], up[1]), timeout=4)
        w.write(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (PROBE, PROBE)).encode())
        await w.drain()
        head = await asyncio.wait_for(r.read(64), timeout=8)
        w.close()
        ok = b" 200" in head
    except Exception:
        ok = False
    if alive.get(up) != ok:
        log("upstream %d -> %s" % (up[1], "UP" if ok else "DOWN"))
    alive[up] = ok

async def prober():
    while True:
        await asyncio.gather(probe(CN), probe(OS))
        await asyncio.sleep(20)

async def open_up(up, head):
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(up[0], up[1]), timeout=6)
        w.write(head); await w.drain()
        return r, w
    except Exception:
        return None

async def handle(cr, cw):
    try:
        head = await read_head(cr)
        if not head: return
        line = head.split(b"\r\n")[0].decode("latin1", "ignore").split(" ")
        if len(line) < 2: return
        method, target = line[0], line[1]
        host = target.split(":")[0] if method == "CONNECT" else target.split("//")[-1].split("/")[0].split(":")[0]
        p, b = (CN, OS) if is_cn(host) else (OS, CN)
        order = [p, b] if alive.get(p, True) else [b, p]
        pair = None
        for up in order:
            pair = await open_up(up, head)
            if pair: break
        if not pair:
            cw.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"); await cw.drain(); return
        r, w = pair
        if method == "CONNECT":
            resp = await asyncio.wait_for(r.read(256), timeout=12)
            if b" 200" not in resp:
                w.close(); log("refused " + host)
                cw.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"); await cw.drain(); return
            cw.write(b"HTTP/1.1 200 Connection Established\r\n\r\n"); await cw.drain()
        await asyncio.gather(pipe(cr, w), pipe(r, cw))
    except Exception as e:
        log("err %s" % e)
    finally:
        try: cw.close()
        except Exception: pass

async def main():
    s = await asyncio.start_server(handle, LISTEN[0], LISTEN[1], backlog=256)
    log("front listening 3140")
    asyncio.create_task(prober())
    async with s:
        await s.serve_forever()

asyncio.run(main())
PYEOF

cat > "$D/supervisor.py" <<'PYEOF'
import os, socket, subprocess, time

WATCH = [
    (3133, "local.qwcampus.helper"),
    (3131, "local.qwtunnel.backup"),
    (3140, "local.qw.front"),
]
FAILS = {p: 0 for p, _ in WATCH}
LOG = os.path.expanduser("~/Library/Application Support/QWCampusHelper/supervisor.log")

def log(m):
    try:
        with open(LOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), m))
    except OSError:
        pass

def port_ok(p):
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect(("127.0.0.1", p))
        return True
    except OSError:
        return False
    finally:
        s.close()

def kick(label):
    subprocess.run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), label)],
                   timeout=15, capture_output=True)
    log("kickstart %s" % label)

log("supervisor start")
while True:
    for p, label in WATCH:
        if port_ok(p):
            if FAILS[p]:
                log("port %d recovered" % p)
            FAILS[p] = 0
        else:
            FAILS[p] += 1
            log("port %d down (%d)" % (p, FAILS[p]))
            if FAILS[p] >= 2:
                kick(label)
                FAILS[p] = 0
    time.sleep(15)
PYEOF

mkplist() {
cat > "$L/$1.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$1</string>
<key>ProgramArguments</key><array><string>$PY</string><string>$2</string></array>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>$3</string>
<key>StandardErrorPath</key><string>$3</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$L/$1.plist"
}

mkplist local.qw.front "$D/front.py" "$D/front.out"
mkplist local.qw.supervisor "$D/supervisor.py" "$D/supervisor.out"

launchctl bootout "gui/$(id -u)/local.qw.watchdog" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/local.qw.recycle" 2>/dev/null || true

osascript -e 'do shell script "networksetup -setwebproxy Wi-Fi 127.0.0.1 3140; networksetup -setsecurewebproxy Wi-Fi 127.0.0.1 3140; networksetup -setwebproxystate Wi-Fi on; networksetup -setsecurewebproxystate Wi-Fi on" with administrator privileges' >/dev/null
launchctl setenv HTTP_PROXY http://127.0.0.1:3140
launchctl setenv HTTPS_PROXY http://127.0.0.1:3140
launchctl setenv ALL_PROXY http://127.0.0.1:3140

sleep 4
echo
echo "端口状态："
for p in 3133 3131 3140; do
  if lsof -nP -iTCP:$p -sTCP:LISTEN >/dev/null 2>&1; then echo "  $p 在听"; else echo "  $p 没人听"; fi
done
echo "系统代理：$(scutil --proxy | grep HTTPPort)"
echo
echo "连通性："
for h in https://www.baidu.com https://accounts.google.com/ https://www.youtube.com/; do
  printf "  %s " "$h"
  curl -x http://127.0.0.1:3140 -m 15 -s -o /dev/null -w '%{http_code} %{time_total}s\n' "$h"
done
echo
echo "完成。"
