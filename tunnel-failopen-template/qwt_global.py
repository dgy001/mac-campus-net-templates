#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
qwt-global — 把 QW Pages 隧道当成「全局代理」，按网络环境自动开关。

判定（两个条件同时成立才开）
----------------------------
1. 连着云谷高中 Wi-Fi（默认 campus-wifi）
   - 能读到 SSID：精确匹配；
   - 读不到（macOS 14+ 的 TCC 会把 SSID 抹成 <redacted>）：退化为
     「本机 IP 落在校园网段」+「缓存扫描记录里出现过该 SSID」。
2. Campus VPN 没有在提供开放互联网
   - 直接探测几个非阿里系站点（bilibili / baidu / deepseek），全部不通
     → 视为校园网受限，隧道接管。

开关动作
--------
开：拉起 `node client.js proxy`（带 bypass 清单）→ 起本机 PAC 服务 →
    把系统的「自动代理配置」指向它。PAC 里：
      - 私网 / localhost / 单标签内网名        → DIRECT
      - bypass.list（campus.example.edu / qwenwork.* /
        dingtalk.com / 阿里系 ...）           → DIRECT  （校园网自己能到，不走隧道）
      - 其余                                   → PROXY 127.0.0.1:3128（走隧道）
关：把系统自动代理配置还原成接管前的样子（本机记录的 baseline）。
    离开校园网时只关闭、不还原，避免把校园 PAC 带回家里。

用法
----
    python3 qwt_global.py daemon          # 常驻（launchd 调用）
    python3 qwt_global.py once [-v] [--dry-run]
    python3 qwt_global.py status [--detailed]
    python3 qwt_global.py on | off | auto # 手动覆盖（auto 交回自动判定）
    python3 qwt_global.py install | uninstall
    python3 qwt_global.py pac [--check]   # 打印 / 校验 PAC
    python3 qwt_global.py log [-n 40]

配置：~/Library/Application Support/QWTunnelProxy/config.json
日志：~/Library/Logs/QWTunnelProxy.log
"""

import argparse
import binascii
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import plistlib
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
APP_DIR = HOME / "Library" / "Application Support" / "QWTunnelProxy"
LOG_DIR = HOME / "Library" / "Logs"
CONFIG_PATH = APP_DIR / "config.json"
STATE_PATH = APP_DIR / "state.json"
OVERRIDE_PATH = APP_DIR / "override"   # 手动覆盖：on / off，独立文件，守护改不到
LOCK_PATH = APP_DIR / "sync.lock"
CLIENT_PID = APP_DIR / "client.pid"
LOG_PATH = LOG_DIR / "QWTunnelProxy.log"
CLIENT_LOG = LOG_DIR / "QWTunnelProxy.client.log"
LABEL = "org.qwtunnel.proxy"
# 早期版本用过这个 label，装/卸时顺手摘掉，避免两个守护抢系统 PAC
LEGACY_LABELS = ("org.fred.campus-tunnel.proxy",)
AGENT_PATH = HOME / "Library" / "LaunchAgents" / (LABEL + ".plist")

NETWORKSETUP = "/usr/sbin/networksetup"
SCUTIL = "/usr/sbin/scutil"
LAUNCHCTL = "/bin/launchctl"
CURL = "/usr/bin/curl"

# 脚本所在目录 = 项目目录（client.js / bypass.list 都在这里）
PROJECT = Path(__file__).resolve().parent
VERSION = "1.0.0"

DEFAULT_CONFIG = {
    # 目标 Wi-Fi SSID（大小写不敏感，可填多个）
    "ssid": ["campus-wifi", "campus-wifi-5g"],
    # 判定模式：auto = SSID 优先、读不到时用校园网段；ssid = 只看 SSID；ip = 只看网段
    "match_mode": "auto",
    # 校园网段（net/mask），用于 SSID 读不到时的兜底判定
    "campus_networks": [
        ["10.10.0.0", "255.255.224.0"],
        ["10.20.0.0", "255.255.240.0"],
        ["10.30.0.0", "255.255.240.0"],
    ],
    # 「Campus VPN 是否在提供开放互联网」的探测目标：都不通才算受限
    "probe_urls": [
        "https://www.bilibili.com/",
        "https://www.baidu.com/",
        "https://chat.deepseek.com/",
    ],
    # 单个探测的超时（秒）
    "probe_timeout": 5,
    # 至少这么多个探测目标通了，才算「Campus VPN 在提供开放互联网」。
    # 校园网 ACL 偶尔会放行个别站点（实测 bilibili 200 而 baidu/deepseek 全 000），
    # 单点成功就把隧道关掉会造成「明明没网却说你网好了」。
    "probe_min_ok": 2,
    # 轮询间隔（秒）
    "interval": 15,
    # 连续多少次判定「该关」才真的关（防抖）
    "leave_after": 2,
    # 隧道客户端
    "tunnel": {
        "listen": "127.0.0.1:3128",
        "relay": "https://your-relay.example.com",
        "bypass_file": "bypass.list",
        # 直连失败时改走校内 squid（也是校园 PAC 用的那两个）
        "bypass_fallback": "10.0.0.22:3128,10.0.0.24:3128",
        # node 可执行文件；留空自动找
        "node": "",
        # 开起来后的自检目标（走代理必须能出网，否则别把系统代理指过去）
        "selftest_url": "https://www.bilibili.com/",
        # 自检目标列表：任一 200 即认为隧道通（bilibili 偶尔会被限流）
        "selftest_urls": ["https://www.bilibili.com/", "https://www.baidu.com/"],
        # 关掉后是否结束 node 进程（默认保留，切回来是即时的）
        "stop_when_idle": False,
    },
    # 本机 PAC 服务
    "pac": {"listen": "127.0.0.1:8893", "path": "/tunnel.pac"},
    # 退出时是否把校园 PAC（student.pac / student-split.pac）还原回去。
    # 现在由本工具独占系统 PAC，8892 那个同步守护已停用，所以默认「不还原，只关闭」。
    "restore_campus_pac": False,
    # 系统里原本可能就是校园 PAC；离开校园网时不要把它带回来
    "campus_pac_urls": [
        "https://pep.campus.example.edu/proxy/student.pac",
        "http://pep.campus.example.edu/proxy/student.pac",
        "http://127.0.0.1:8892/student-split.pac",
    ],
    # 系统已启用别人的 PAC 时是否接管（本工具的存在意义就是接管，默认 true）
    "overwrite_other_pac": True,
}

BAD_SSID = {"", "(null)", "nil", "none", "<redacted>", "0x00", "error"}

SKIP_STRINGS = {
    "$archiver", "$class", "$classes", "$classname", "$null", "$objects", "$top",
    "$version", "NS.data", "NS.keys", "NS.objects", "NSArray", "NSData",
    "NSDictionary", "NSKeyedArchiver", "NSMutableArray", "NSMutableData",
    "NSMutableDictionary", "NSObject", "root", "SSID", "BSSID", "SSID_STR",
}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def run(argv, stdin_text=None, timeout=15, env=None):
    try:
        p = subprocess.run(
            argv,
            input=stdin_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=timeout,
            env=env,
        )
        return (p.stdout or "").strip(), p.returncode
    except Exception as exc:                                   # noqa: BLE001
        return "%s: %s" % (type(exc).__name__, exc), -1


def clean_env():
    """探测用的干净环境：不吃 shell 里的 *_proxy，避免自己绕自己。"""
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    env["PATH"] = env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return env


def ensure_dirs():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (HOME / "Library" / "LaunchAgents").mkdir(parents=True, exist_ok=True)


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(user, dict):
            for k, v in user.items():
                if k == "tunnel" and isinstance(v, dict):
                    cfg["tunnel"].update(v)
                elif k == "pac" and isinstance(v, dict):
                    cfg["pac"].update(v)
                elif k in DEFAULT_CONFIG:
                    cfg[k] = v
    except Exception:                                          # noqa: BLE001
        pass
    return cfg


def read_override():
    try:
        v = OVERRIDE_PATH.read_text(encoding="utf-8").strip().lower()
        return v if v in ("on", "off") else None
    except Exception:                                          # noqa: BLE001
        return None


def write_override(mode):
    ensure_dirs()
    if mode in ("on", "off"):
        OVERRIDE_PATH.write_text(mode + "\n", encoding="utf-8")
    else:
        try:
            OVERRIDE_PATH.unlink()
        except FileNotFoundError:
            pass


def load_state():
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:                                          # noqa: BLE001
        data = {}
    data["override"] = read_override()   # 以独立文件为准，避免被守护的写回覆盖
    return data


def save_state(state):
    ensure_dirs()
    payload = {k: v for k, v in state.items() if k != "override"}
    tmp = STATE_PATH.with_name("state.json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(STATE_PATH))


def get_logger():
    ensure_dirs()
    lg = logging.getLogger("qwt_global")
    if lg.handlers:
        return lg
    lg.setLevel(logging.INFO)
    h = RotatingFileHandler(str(LOG_PATH), maxBytes=512 * 1024, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    lg.addHandler(h)
    return lg


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# 网络环境识别
# --------------------------------------------------------------------------

def resolve_wifi():
    """返回 (服务名, 设备名)。"""
    out, _ = run([NETWORKSETUP, "-listnetworkserviceorder"])
    pairs = re.findall(
        r"^\(\d+\)\s+(.+?)\s*$\s*^\(Hardware Port:\s*(.+?),\s*Device:\s*([^)]*)\)",
        out, re.M,
    )
    for service, port, device in pairs:
        if port.strip() in ("Wi-Fi", "AirPort") and device.strip():
            return service.strip().lstrip("*").strip(), device.strip()
    names, _ = run([NETWORKSETUP, "-listallnetworkservices"])
    for line in names.splitlines()[1:]:
        name = line.strip()
        if not name or name.startswith("*"):
            continue
        if name.lower() in ("wi-fi", "wifi", "airport", "无线局域网"):
            return name, "en0"
    return ("Wi-Fi", "en0")


def wifi_ipv4(device):
    out, _ = run([SCUTIL], stdin_text="show State:/Network/Interface/%s/IPv4\n" % device)
    m = re.search(r"^\s*Addresses\s*:\s*<array>\s*\{\s*0\s*:\s*([0-9.]+)", out, re.M)
    if m:
        return m.group(1)
    out, _ = run(["/usr/sbin/ipconfig", "getifaddr", device])
    return out if re.match(r"^\d+\.\d+\.\d+\.\d+$", out) else None


def _strings_from_plist(obj, acc):
    if isinstance(obj, dict):
        for k, v in obj.items():
            _strings_from_plist(v, acc)
            _strings_from_plist(k, acc)
    elif isinstance(obj, list):
        for v in obj:
            _strings_from_plist(v, acc)
    elif isinstance(obj, bytes):
        try:
            _strings_from_plist(obj.decode("utf-8", "ignore"), acc)
        except Exception:                                      # noqa: BLE001
            pass
    elif isinstance(obj, str):
        acc.append(obj)


def ssid_from_scan_cache(device):
    """
    macOS 26 会把 SSID_STR 抹成空、ssid 抹成 0x00，但同一个字典里的
    CachedScanRecord（一份 NSKeyedArchiver plist）里还留着明文网络名。
    这不是 TCC 保护的字段，所以读得到。
    """
    out, _ = run([SCUTIL], stdin_text="show State:/Network/Interface/%s/AirPort\n" % device)
    m = re.search(r"^\s*CachedScanRecord\s*:\s*<data>\s*0x([0-9a-fA-F]+)", out, re.M)
    if not m:
        return []
    hexs = m.group(1)
    if len(hexs) % 2:
        hexs = hexs[:-1]
    try:
        blob = binascii.unhexlify(hexs)
        plist = plistlib.loads(blob)
    except Exception:                                          # noqa: BLE001
        return []
    raw = []
    _strings_from_plist(plist, raw)
    names = []
    for s in raw:
        if s in SKIP_STRINGS or len(s) < 2 or len(s) > 32:
            continue
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._\-]{1,31}", s):
            continue
        if re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", s):   # MAC
            continue
        if re.fullmatch(r"[A-Z0-9_]{4,32}", s):                     # 全大写常量
            continue
        if re.fullmatch(r"[0-9A-Fa-f\-]{20,}", s):                  # UUID
            continue
        names.append(s)
    # 扫描记录里混着一堆 802.11 IE 字段名（AGE / OCV / CN ...）。
    # 真 SSID 通常带小写字母或分隔符，把它们排到前面。
    def rank(s):
        return (0 if any(c.islower() for c in s) else 1,
                0 if ("-" in s or "_" in s or " " in s) else 1,
                -len(s))

    dedup = []
    for s in names:
        if s not in dedup:
            dedup.append(s)
    return sorted(dedup, key=rank)


def read_ssid(device):
    """返回 (候选 SSID 列表, 来源)。第一个候选最可信。"""
    out, _ = run([SCUTIL], stdin_text="show State:/Network/Interface/%s/AirPort\n" % device)
    m = re.search(r"^\s*SSID_STR\s*:[ \t]*([^\n]*)$", out, re.M)
    if m:
        val = m.group(1).strip()
        if val and val.lower() not in BAD_SSID and "not associated" not in val.lower():
            return [val], "scutil"

    cached = ssid_from_scan_cache(device)
    if cached:
        return cached, "scan-cache"

    out, _ = run([NETWORKSETUP, "-getairportnetwork", device])
    m = re.search(r"Current Wi-Fi Network:[ \t]*([^\n]+)$", out, re.M)
    if m:
        val = m.group(1).strip()
        if val and val.lower() not in BAD_SSID:
            return [val], "networksetup"

    return [], "redacted"


def _in_network(ip, net, mask):
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network("%s/%s" % (net, mask), strict=False)
    except Exception:                                          # noqa: BLE001
        return False


def in_campus_network(ip, cfg):
    if not ip:
        return False
    for net, mask in cfg.get("campus_networks", []):
        if _in_network(ip, net, mask):
            return True
    return False


def ssid_matches(candidates, cfg):
    wanted = [s.lower() for s in (cfg.get("ssid") or []) if s]
    for cand in candidates:
        if cand.strip().lower() in wanted:
            return cand
    return None


def decide_campus(cfg, candidates, ip):
    mode = cfg.get("match_mode", "auto")
    hit = ssid_matches(candidates, cfg)
    on_campus_ip = in_campus_network(ip, cfg)
    readable = bool(candidates)

    if mode == "ssid":
        return bool(hit), "SSID=%s（严格模式）" % (hit or (candidates[0] if candidates else "不可读"))
    if mode == "ip":
        return on_campus_ip, "IP=%s %s" % (ip or "无", "属校园网段" if on_campus_ip else "不在校园网段")
    # auto
    if hit and on_campus_ip:
        return True, "SSID=%s + 校园网段 %s" % (hit, ip)
    if hit:
        return True, "SSID=%s" % hit
    if readable and not hit:
        return False, "SSID=%s（不是目标校园网）" % candidates[0]
    if on_campus_ip:
        return True, "SSID 不可读，但 IP=%s 落在校园网段" % ip
    return False, "SSID 不可读，IP=%s 不在校园网段" % (ip or "无")


def probe_open_internet(cfg):
    """
    Campus VPN 是否真的给了开放互联网：任一探测目标 HTTP 可通即可。

    三个目标并行探测 —— 串行时「全都不通」要等 3 个超时，轮询会明显变钝。
    """
    timeout = int(cfg.get("probe_timeout", 5))
    results = {}

    def probe(url):
        out, _ = run(
            [CURL, "-s", "-o", "/dev/null", "--noproxy", "*", "-m", str(timeout),
             "-w", "%{http_code}", url],
            timeout=timeout + 5, env=clean_env(),
        )
        results[url] = out.strip().splitlines()[-1] if out.strip() else "000"

    threads = [threading.Thread(target=probe, args=(u,), daemon=True)
               for u in cfg.get("probe_urls", [])]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 6)

    urls = cfg.get("probe_urls", [])
    detail, ok = [], 0
    for url in urls:
        code = results.get(url, "000")
        detail.append("%s=%s" % (urllib.parse.urlsplit(url).hostname, code))
        if code not in ("000", ""):
            ok += 1
    need = max(1, int(cfg.get("probe_min_ok", 2)))
    open_net = ok >= need
    verdict = ("开放互联网可用" if open_net else "无开放互联网（%d/%d 通，需 ≥%d）"
               % (ok, len(urls), need))
    return open_net, "%s（%s）" % (verdict, "; ".join(detail))


# --------------------------------------------------------------------------
# 隧道客户端（node client.js proxy）
# --------------------------------------------------------------------------

def node_bin(cfg):
    explicit = (cfg.get("tunnel", {}) or {}).get("node") or ""
    if explicit and Path(explicit).exists():
        return explicit
    found = shutil.which("node")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node",
                 str(HOME / ".local/node/bin/node"), "/usr/bin/node"):
        if Path(cand).exists():
            return cand
    return "node"


def bypass_path(cfg):
    p = Path(cfg["tunnel"].get("bypass_file", "bypass.list"))
    return p if p.is_absolute() else (PROJECT / p)


def client_argv(cfg):
    t = cfg["tunnel"]
    argv = [node_bin(cfg), "client.js", "proxy", "--listen", t.get("listen", "127.0.0.1:3128")]
    bp = bypass_path(cfg)
    if bp.exists():
        argv += ["--bypass-file", str(bp)]
    if t.get("bypass_fallback"):
        argv += ["--bypass-fallback", t["bypass_fallback"]]
    return argv


def client_env(cfg):
    env = clean_env()
    env["TUNNEL_BASE"] = cfg["tunnel"].get("relay", "")
    if cfg["tunnel"].get("key"):
        env["TUNNEL_KEY"] = cfg["tunnel"]["key"]
    return env


def find_client(cfg):
    """按命令行找已经在跑的代理进程（不看 pid 文件，进程可能被别人拉起）。"""
    out, _ = run(["/bin/ps", "-axo", "pid=,command="])
    # 不用 argv[0] 做前缀匹配：进程可能是 `node client.js ...`，
    # 也可能是 `~/.local/node/bin/node client.js ...`，两者都要认。
    needle = "client.js proxy --listen %s" % cfg["tunnel"].get("listen", "127.0.0.1:3128")
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, cmd = line.partition(" ")
        if needle in cmd:
            try:
                return int(pid), cmd
            except ValueError:
                continue
    return None, None


def client_alive(cfg):
    pid, _ = find_client(cfg)
    return pid


def client_selftest(cfg):
    listen = cfg["tunnel"].get("listen", "127.0.0.1:3128")
    urls = cfg["tunnel"].get("selftest_urls") or [cfg["tunnel"].get("selftest_url",
                                                                  "https://www.bilibili.com/")]
    last = "000"
    for url in urls:
        code, _ = run(
            [CURL, "-s", "-o", "/dev/null", "-x", "http://" + listen, "-m", "25",
             "-w", "%{http_code}", url],
            timeout=32, env=clean_env(),
        )
        code = code.strip().splitlines()[-1] if code.strip() else "000"
        last = "%s -> %s" % (url, code)
        if code not in ("000", ""):
            return True, last
    return False, last


def start_client(cfg, logger=None):
    t = cfg["tunnel"]
    listen = t.get("listen", "127.0.0.1:3128")
    port = int(listen.rsplit(":", 1)[1])
    host = listen.rsplit(":", 1)[0]
    s = socket.socket()
    try:
        s.settimeout(0.8)
        if s.connect_ex((host, port)) == 0:
            # 端口有人在听但不是我们要的进程：不要硬抢
            return None, "端口 %s 已被其它进程占用" % listen
    finally:
        s.close()

    ensure_dirs()
    argv = client_argv(cfg)
    log = open(str(CLIENT_LOG), "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            argv, cwd=str(PROJECT), env=client_env(cfg),
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:                                   # noqa: BLE001
        return None, "启动失败：%s" % exc
    CLIENT_PID.write_text(str(proc.pid), encoding="utf-8")
    if logger:
        logger.info("隧道客户端已启动 pid=%s：%s", proc.pid, " ".join(argv))
    return proc.pid, "已启动 pid=%s" % proc.pid


def stop_client(logger=None):
    out, _ = run(["/bin/ps", "-axo", "pid=,command="])
    killed = []
    for line in out.splitlines():
        line = line.strip()
        if "client.js proxy" not in line:
            continue
        pid, _, cmd = line.partition(" ")
        if "qwenwork" in cmd or "client.js proxy" in cmd:
            try:
                os.kill(int(pid), signal.SIGTERM)
                killed.append(pid)
            except Exception:                                  # noqa: BLE001
                pass
    if killed and logger:
        logger.info("已结束隧道客户端：%s", ",".join(killed))
    return killed


def restart_client(cfg, logger=None):
    """进程还在但代理不通时用：杀掉重起，再自检一次。"""
    stop_client(logger)
    time.sleep(0.8)
    return ensure_client(cfg, logger)


def ensure_client(cfg, logger=None):
    """确保代理在跑、跑的是带 bypass 的那份、且真的能出网。返回 (ok, 说明)。"""
    pid, cmd = find_client(cfg)
    bp = bypass_path(cfg)
    if pid and bp.exists() and "--bypass-file" not in (cmd or ""):
        # 旧的无 bypass 实例（start-proxy.sh 起的）：换成当前配置
        if logger:
            logger.info("重启隧道客户端以加载 bypass 清单（pid=%s）", pid)
        stop_client(logger)
        time.sleep(0.8)
        pid = None
    if not pid:
        started, note = start_client(cfg, logger)
        if started is None and "占用" in note:
            return False, note
        for _ in range(12):
            time.sleep(1)
            if client_alive(cfg):
                break
    ok, detail = client_selftest(cfg)
    if not ok:
        # 冷启动偶发失败，再等一轮
        time.sleep(2)
        ok, detail = client_selftest(cfg)
    return ok, detail


# --------------------------------------------------------------------------
# PAC：本机服务 + 内容生成
# --------------------------------------------------------------------------

def bypass_suffixes(cfg):
    out = []
    path = bypass_path(cfg)
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:                                          # noqa: BLE001
        return out
    for raw in text.splitlines():
        line = raw.split("#")[0].strip().lower()
        if not line:
            continue
        if line.startswith("*."):
            line = line[2:]
        if line.startswith("."):
            line = line[1:]
        line = line.rstrip("/")
        if line and line not in out:
            out.append(line)
    return out


PAC_TEMPLATE = """\
// 由 qwtunnel 自动生成，请勿手工编辑。
// 分流原则：校园网自己能到的（bypass.list）直连，其余交给 QW 隧道。
// 生成时间：%(generated)s

var TUNNEL_PROXY = "%(tunnel_proxy)s";
var BYPASS = %(bypass_json)s;

var PRIVATE_NETS = [
%(private_nets)s
];

function qwtPrivate(host) {
    if (host === "localhost" || host === "::1") return true;
    if (/[.](local|lan|home|internal|intranet)$/.test(host)) return true;
    if (host.indexOf(".") < 0) return true;
    if (/^\\d+\\.\\d+\\.\\d+\\.\\d+$/.test(host)) {
        for (var i = 0; i < PRIVATE_NETS.length; i++) {
            if (isInNet(host, PRIVATE_NETS[i][0], PRIVATE_NETS[i][1])) return true;
        }
    }
    return false;
}

function qwtBypass(host) {
    for (var i = 0; i < BYPASS.length; i++) {
        var s = BYPASS[i];
        if (host === s) return true;
        var tail = "." + s;
        if (host.length > tail.length && host.substring(host.length - tail.length) === tail) return true;
    }
    return false;
}

function FindProxyForURL(url, host) {
    var h = String(host || "").toLowerCase();
    if (!h) return "DIRECT";
    if (h.charAt(h.length - 1) === ".") h = h.substring(0, h.length - 1);
    if (qwtPrivate(h)) return "DIRECT";
    if (qwtBypass(h)) return "DIRECT";
    return "PROXY " + TUNNEL_PROXY;
}
"""

PRIVATE_NETS_PAC = [
    ("10.0.0.0", "255.0.0.0"),
    ("127.0.0.0", "255.0.0.0"),
    ("169.254.0.0", "255.255.0.0"),
    ("172.16.0.0", "255.240.0.0"),
    ("192.168.0.0", "255.255.0.0"),
]


def pac_script(cfg):
    nets = "".join('    ["%s", "%s"],\n' % (net, mask) for net, mask in PRIVATE_NETS_PAC)
    return PAC_TEMPLATE % {
        "generated": now_str(),
        "tunnel_proxy": cfg["tunnel"].get("listen", "127.0.0.1:3128"),
        "bypass_json": json.dumps(bypass_suffixes(cfg), ensure_ascii=False),
        "private_nets": nets,
    }


class PacServer:
    def __init__(self, cfg, logger):
        self.cfg = cfg
        self.logger = logger
        host, port = cfg["pac"]["listen"].rsplit(":", 1)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):                              # noqa: N802
                body = pac_script(parent.cfg).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *a):                 # noqa: A003
                pass

        self.httpd = ThreadingHTTPServer((host, int(port)), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="pac", daemon=True)

    @property
    def url(self):
        return "http://%s%s" % (self.cfg["pac"]["listen"], self.cfg["pac"].get("path", "/tunnel.pac"))

    def start(self):
        self.thread.start()
        self.logger.info("PAC 服务已启动 %s", self.url)

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:                                      # noqa: BLE001
            pass

    def reachable(self):
        try:
            with urllib.request.urlopen(self.url, timeout=2) as r:
                return r.status == 200
        except Exception:                                      # noqa: BLE001
            return False


# --------------------------------------------------------------------------
# 系统代理读写
# --------------------------------------------------------------------------

def read_pac(service):
    out, _ = run([NETWORKSETUP, "-getautoproxyurl", service])
    url, enabled = None, False
    m = re.search(r"^\s*URL\s*:\s*([^\n]*)$", out, re.M)
    if m:
        raw = m.group(1).strip()
        url = None if raw in ("", "(null)") else raw
    m = re.search(r"^\s*Enabled\s*:\s*([^\n]*)$", out, re.M)
    if m:
        enabled = m.group(1).strip().lower() in ("yes", "on", "1", "true")
    return url, enabled


def set_pac(service, url):
    run([NETWORKSETUP, "-setautoproxyurl", service, url])


def set_pac_enabled(service, on):
    run([NETWORKSETUP, "-setautoproxystate", service, "on" if on else "off"])


def capture_baseline(service):
    url, enabled = read_pac(service)
    web, _ = run([NETWORKSETUP, "-getwebproxy", service])
    secure, _ = run([NETWORKSETUP, "-getsecurewebproxy", service])

    def parse(block):
        server = re.search(r"^\s*Server\s*:\s*([^\n]*)$", block, re.M)
        port = re.search(r"^\s*Port\s*:\s*([^\n]*)$", block, re.M)
        en = re.search(r"^\s*Enabled\s*:\s*([^\n]*)$", block, re.M)
        return {
            "server": (server.group(1).strip() if server else ""),
            "port": (port.group(1).strip() if port else ""),
            "enabled": bool(en and en.group(1).strip().lower() in ("yes", "on", "1", "true")),
        }

    return {"pac_url": url, "pac_enabled": enabled,
            "web": parse(web), "secure": parse(secure),
            "captured_at": now_str()}


def restore_baseline(service, baseline, logger, cfg=None):
    if not baseline:
        set_pac_enabled(service, False)
        logger.info("无 baseline，直接关闭自动代理")
        return
    url = baseline.get("pac_url")
    cfg = cfg or {}
    # 校园 PAC 由 org.example.campus.proxy.pac 维护，而它已被停用：
    # 还原成 8892 等于把「全部请求丢给 squid」，所以默认只关闭、不还原。
    if url and is_campus_pac(url, cfg) and not cfg.get("restore_campus_pac", False):
        set_pac_enabled(service, False)
        logger.info("接管前是校园 PAC（%s），按配置不还原，只关闭自动代理", url)
        return
    if url:
        set_pac(service, url)
    set_pac_enabled(service, bool(baseline.get("pac_enabled")))
    logger.info("已还原自动代理：URL=%s Enabled=%s", url or "(无)", baseline.get("pac_enabled"))


def is_campus_pac(url, cfg):
    if not url:
        return False
    return url in (cfg.get("campus_pac_urls") or [])


# --------------------------------------------------------------------------
# 一轮同步
# --------------------------------------------------------------------------

def decide(cfg, state, verbose=False):
    service, device = resolve_wifi()
    candidates, source = read_ssid(device)
    ip = wifi_ipv4(device)
    campus, campus_reason = decide_campus(cfg, candidates, ip)
    if campus:
        open_net, probe_reason = probe_open_internet(cfg)
    else:
        open_net, probe_reason = True, "不在校园网，跳过探测"

    want = campus and not open_net
    override = state.get("override")
    if override == "on":
        should, why = True, "手动覆盖：始终开启"
    elif override == "off":
        should, why = False, "手动覆盖：始终关闭"
    else:
        should, why = want, "%s；%s" % (campus_reason, probe_reason)

    matched = ssid_matches(candidates, cfg)
    return {
        "service": service, "device": device, "ssid_candidates": candidates,
        "ssid": matched or (candidates[0] if candidates else None),
        "ssid_source": source, "ip": ip, "campus": campus,
        "campus_reason": campus_reason, "open_internet": open_net,
        "probe_reason": probe_reason, "should": should, "reason": why,
    }


def release_proxy(state, service, campus, logger, why, cfg=None):
    """把系统代理还回去。campus=True 还原接管前设置，False 只关闭（别把校园 PAC 带到家里）。"""
    if campus:
        restore_baseline(service, state.get("baseline"), logger, cfg)
    else:
        set_pac_enabled(service, False)
        logger.info("已关闭自动代理（离开校园网，未还原校园 PAC）")
    state["active"] = False
    state["last_change"] = now_str()
    state["miss"] = 0
    state.pop("baseline", None)
    state.pop("fail", None)
    return why


def sync(cfg, dry_run=False, verbose=False, pac_server=None):
    logger = get_logger()
    state = load_state()
    d = decide(cfg, state, verbose)
    service = d["service"]
    pac_url = (pac_server.url if pac_server else
               "http://%s%s" % (cfg["pac"]["listen"], cfg["pac"].get("path", "/tunnel.pac")))
    cur_url, cur_on = read_pac(service)
    ours = cur_url == pac_url and cur_on

    state.update({
        "last_check": now_str(),
        "service": service,
        "device": d["device"],
        "ssid": d["ssid"],
        "ssid_candidates": d["ssid_candidates"],
        "ssid_source": d["ssid_source"],
        "ip": d["ip"],
        "campus": d["campus"],
        "campus_reason": d["campus_reason"],
        "open_internet": d["open_internet"],
        "probe_reason": d["probe_reason"],
        "should_enable": d["should"],
        "reason": d["reason"],
        "pac_url": cur_url,
        "pac_enabled": cur_on,
        "our_pac_url": pac_url,
    })

    action = "无变化"

    if d["should"]:
        state["miss"] = 0
        if ours:
            pid = client_alive(cfg)
            ok, detail = client_selftest(cfg) if pid else (False, "客户端未运行")
            if ok:
                state["fail"] = 0
                action = "保持开启"
            else:
                n = int(state.get("fail", 0)) + 1
                state["fail"] = n
                logger.warning("隧道自检异常（%s）：%d/2", detail, n)
                if n == 1 and not dry_run:
                    # 第一次先试着自愈：进程卡死 / relay 换实例都能这样救回来
                    ok2, detail2 = restart_client(cfg, logger)
                    if ok2:
                        state["fail"] = 0
                        action = "隧道客户端已重启（%s）" % detail2
                    else:
                        action = "保持开启（自检失败 1/2，重启也没通：%s）" % detail2
                elif n >= 2 and not dry_run:
                    logger.error("隧道连续不通，fail-open：把系统代理还回去")
                    action = release_proxy(state, service, d["campus"], logger,
                                           "隧道连续不通，已释放系统代理（fail-open）", cfg)
                else:
                    action = "保持开启（自检失败 %d/2）" % n
        elif dry_run:
            action = "开启（dry-run，未执行）"
        else:
            if not cfg.get("overwrite_other_pac", True) and cur_on and cur_url and cur_url != pac_url:
                action = "跳过：系统启用了其它 PAC"
            elif pac_server and not pac_server.reachable():
                action = "跳过：本机 PAC 服务不可达"
                logger.warning(action)
            else:
                ok, detail = ensure_client(cfg, logger)
                state["client"] = {"pid": client_alive(cfg), "selftest": detail, "ok": ok}
                if not ok:
                    action = "跳过：隧道不可用（%s）" % detail
                    logger.warning("判定要开，但隧道自检失败：%s", detail)
                else:
                    if not state.get("baseline"):
                        state["baseline"] = capture_baseline(service)
                        logger.info("已记录接管前的自动代理设置：%s",
                                    state["baseline"].get("pac_url"))
                    set_pac(service, pac_url)
                    set_pac_enabled(service, True)
                    url2, on2 = read_pac(service)
                    if url2 == pac_url and on2:
                        action = "已开启全局代理（PAC %s）" % pac_url
                        state["active"] = True
                        state["last_change"] = now_str()
                    else:
                        action = "开启失败（URL=%s Enabled=%s）" % (url2, on2)
                        logger.error(action)
    else:
        state["active"] = False
        if ours:
            n = int(state.get("miss", 0)) + 1
            # 手动覆盖时不防抖：用户点「关」就是现在关
            need = 1 if state.get("override") else max(1, int(cfg.get("leave_after", 2)))
            state["miss"] = n
            if n < need:
                action = "待关闭（%d/%d 次确认）" % (n, need)
            elif dry_run:
                action = "关闭（dry-run，未执行）"
            else:
                action = release_proxy(state, service, d["campus"], logger,
                                       "已关闭（还原接管前 PAC）" if d["campus"]
                                       else "已关闭（离开校园网，未还原校园 PAC）", cfg)
                if cfg["tunnel"].get("stop_when_idle"):
                    stop_client(logger)
        else:
            state["miss"] = 0
            if state.get("baseline"):
                # 已经不在我们手上，baseline 留着没意义
                state.pop("baseline", None)
            action = "保持关闭"
            if cfg["tunnel"].get("stop_when_idle") and client_alive(cfg):
                if not dry_run:
                    stop_client(logger)

    state["last_action"] = action
    save_state(state)

    if dry_run or verbose:
        print("网络服务   : %s (%s)" % (service, d["device"]))
        print("SSID       : %s [%s] 候选=%s" % (
            d["ssid"] or "不可读", d["ssid_source"], d["ssid_candidates"] or "-"))
        print("本机 IP    : %s" % (d["ip"] or "-"))
        print("校园网     : %s (%s)" % (d["campus"], d["campus_reason"]))
        print("开放互联网 : %s (%s)" % (d["open_internet"], d["probe_reason"]))
        print("应开启     : %s (%s)" % (d["should"], d["reason"]))
        print("系统 PAC   : %s Enabled=%s" % (cur_url or "(无)", cur_on))
        print("本轮动作   : %s" % action)
    if verbose and not dry_run:
        logger.info("%s | %s | 动作=%s", d["reason"], "应开" if d["should"] else "应关", action)
    return 0


def sync_locked(cfg, dry_run=False, verbose=False, pac_server=None, wait=0):
    """拿排他锁跑一轮。wait>0 时最多等这么多秒（手动命令用，别被守护的慢轮次挡住）。"""
    ensure_dirs()
    with open(str(LOCK_PATH), "w") as fh:
        deadline = time.time() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    if verbose or wait:
                        print("（同步正在进行，稍后再试）")
                    return 0
                time.sleep(0.3)
        return sync(cfg, dry_run=dry_run, verbose=verbose, pac_server=pac_server)


# --------------------------------------------------------------------------
# 常驻守护
# --------------------------------------------------------------------------

class Daemon:
    def __init__(self, cfg):
        self.cfg = cfg
        self.logger = get_logger()
        self.pac = None
        self.stop = False

    def install_signals(self):
        def on_term(signum, frame):
            self.logger.info("收到信号 %s，准备退出", signum)
            self.stop = True
            self.cleanup()

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, on_term)
            except Exception:                                  # noqa: BLE001
                pass

    def cleanup(self):
        """退出时把系统代理还回去，别留下指向已死 PAC 的配置。"""
        try:
            state = load_state()
            service, _ = resolve_wifi()
            url, on = read_pac(service)
            if self.pac and url == self.pac.url and on:
                if state.get("campus"):
                    restore_baseline(service, state.get("baseline"), self.logger, self.cfg)
                else:
                    set_pac_enabled(service, False)
                state["active"] = False
                state["last_action"] = "守护退出，已释放系统代理"
                save_state(state)
        except Exception as exc:                               # noqa: BLE001
            self.logger.error("退出清理失败：%s", exc)

    def run(self):
        self.install_signals()
        self.pac = PacServer(self.cfg, self.logger)
        try:
            self.pac.start()
        except Exception as exc:                               # noqa: BLE001
            self.logger.error("PAC 服务起不来：%s", exc)
            self.pac = None
            return 1
        interval = max(5, int(self.cfg.get("interval", 15)))
        self.logger.info("守护启动，间隔 %ss，PAC %s，隧道 %s",
                         interval, self.pac.url, self.cfg["tunnel"].get("listen"))
        while not self.stop:
            try:
                sync_locked(self.cfg, pac_server=self.pac)
            except Exception as exc:                           # noqa: BLE001
                self.logger.error("同步异常：%s", exc)
            for _ in range(interval * 2):
                if self.stop:
                    break
                time.sleep(0.5)
        return 0


# --------------------------------------------------------------------------
# LaunchAgent
# --------------------------------------------------------------------------

def plist_text():
    script = str(Path(__file__).resolve())
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>%s</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>%s</string>
        <string>daemon</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>LowPriorityIO</key>
    <true/>
    <key>StandardOutPath</key>
    <string>%s</string>
    <key>StandardErrorPath</key>
    <string>%s</string>
</dict>
</plist>
""" % (LABEL, xml_escape(script),
       xml_escape(str(LOG_DIR / "QWTunnelProxy.stdout.log")),
       xml_escape(str(LOG_DIR / "QWTunnelProxy.stderr.log")))


def agent_loaded():
    out, code = run([LAUNCHCTL, "print", "gui/%d/%s" % (os.getuid(), LABEL)])
    return code == 0 and LABEL in out


def retire_legacy_agents():
    """摘掉旧 label 的 LaunchAgent（升级路径）。"""
    domain = "gui/%d" % os.getuid()
    for legacy in LEGACY_LABELS:
        run([LAUNCHCTL, "bootout", "%s/%s" % (domain, legacy)])
        path = HOME / "Library" / "LaunchAgents" / (legacy + ".plist")
        try:
            path.unlink()
            print("已清理旧 LaunchAgent：%s" % path)
        except FileNotFoundError:
            pass


def do_install():
    retire_legacy_agents()
    ensure_dirs()
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
        print("已生成配置：%s" % CONFIG_PATH)
    else:
        print("保留已有配置：%s" % CONFIG_PATH)
    AGENT_PATH.write_text(plist_text(), encoding="utf-8")
    os.chmod(str(AGENT_PATH), 0o644)

    domain = "gui/%d" % os.getuid()
    run([LAUNCHCTL, "bootout", "%s/%s" % (domain, LABEL)])
    run([LAUNCHCTL, "bootstrap", domain, str(AGENT_PATH)])
    if not agent_loaded():
        run([LAUNCHCTL, "load", "-w", str(AGENT_PATH)])
    run([LAUNCHCTL, "enable", "%s/%s" % (domain, LABEL)])
    time.sleep(2)
    print("守护进程：%s" % ("已启动" if agent_loaded() else "未激活（重新登录后生效）"))
    print("plist   ：%s" % AGENT_PATH)
    print("日志    ：%s" % LOG_PATH)
    if agent_loaded():
        time.sleep(2)
        return do_status(argparse.Namespace(no_probe=False, detailed=False))
    return 0


def do_uninstall():
    retire_legacy_agents()
    domain = "gui/%d" % os.getuid()
    run([LAUNCHCTL, "bootout", "%s/%s" % (domain, LABEL)])
    run([LAUNCHCTL, "unload", "-w", str(AGENT_PATH)])
    try:
        AGENT_PATH.unlink()
    except FileNotFoundError:
        pass
    state = load_state()
    service, _ = resolve_wifi()
    url, on = read_pac(service)
    pac_url = state.get("our_pac_url")
    if pac_url and url == pac_url and on:
        restore_baseline(service, state.get("baseline"), get_logger())
    stop_client(get_logger())
    print("已卸载守护，系统代理已还原。配置与日志保留在 %s" % APP_DIR)
    return 0


# --------------------------------------------------------------------------
# 状态 / PAC 校验 / 日志
# --------------------------------------------------------------------------

def do_status(args):
    cfg = load_config()
    state = load_state()
    service, device = resolve_wifi()
    pac_url = "http://%s%s" % (cfg["pac"]["listen"], cfg["pac"].get("path", "/tunnel.pac"))

    print("=== QW 隧道全局代理 ===")
    print("守护进程 : %s" % ("已启动" if agent_loaded() else
                             ("plist 已就位，当前会话未激活" if AGENT_PATH.exists() else "未安装")))
    print("判定 SSID: %s   模式: %s   间隔: %ss" % (
        ", ".join(cfg.get("ssid") or []), cfg.get("match_mode"), cfg.get("interval")))
    print("隧道代理 : %s（relay %s）" % (cfg["tunnel"].get("listen"), cfg["tunnel"].get("relay")))
    print("PAC 地址 : %s" % pac_url)
    _burl = (state.get("baseline") or {}).get("pac_url")
    if _burl and is_campus_pac(_burl, cfg) and not cfg.get("restore_campus_pac", False):
        _burl = "%s（校园 PAC，关闭时不还原）" % _burl
    print("接管前   : %s" % (_burl or "未记录"))
    print("")

    if not args.no_probe:
        d = decide(cfg, state)
        print("--- 实时判定 ---")
        print("SSID     : %s [%s]" % (d["ssid"] or "不可读", d["ssid_source"]))
        print("候选     : %s" % (", ".join(d["ssid_candidates"]) or "-"))
        print("本机 IP  : %s" % (d["ip"] or "-"))
        print("校园网   : %s（%s）" % (d["campus"], d["campus_reason"]))
        print("开放互联网: %s（%s）" % (d["open_internet"], d["probe_reason"]))
        print("应开启   : %s（%s）" % (d["should"], d["reason"]))
        print("")

    url, on = read_pac(service)
    owned = url == pac_url and on
    print("--- 系统自动代理 ---")
    print("服务     : %s (%s)" % (service, device))
    print("URL      : %s" % (url or "(未设置)"))
    print("Enabled  : %s" % ("Yes" if on else "No"))
    print("归属     : %s" % ("本工具" if owned else "其它 / 未设置"))
    print("")

    pid = client_alive(cfg)
    ok, detail = client_selftest(cfg) if pid else (False, "未运行")
    print("--- 隧道客户端 ---")
    print("进程     : %s" % (pid or "未运行"))
    print("自检     : %s（%s）" % ("通过" if ok else "失败", detail))
    print("bypass   : %s（%d 条）" % (bypass_path(cfg), len(bypass_suffixes(cfg))))
    print("")
    print("--- 上轮同步 ---")
    print("时间     : %s" % state.get("last_check", "尚无记录"))
    print("判定     : %s" % state.get("reason", "-"))
    print("动作     : %s" % state.get("last_action", "-"))
    print("最近切换 : %s" % state.get("last_change", "-"))
    if getattr(args, "detailed", False):
        print("")
        print("--- 诊断 ---")
        print("networksetup -getairportnetwork %s : %s" % (device, run([NETWORKSETUP, "-getairportnetwork", device])[0]))
        out, _ = run([SCUTIL], stdin_text="show State:/Network/Interface/%s/AirPort\n" % device)
        m = re.search(r"^\s*SSID_STR\s*:[ \t]*([^\n]*)$", out, re.M)
        print("scutil SSID_STR                    : %s" % (m.group(1).strip() if m else "(无字段)"))
        print("scutil --proxy                     : %s" % run([SCUTIL, "--proxy"])[0].replace("\n", " ")[:400])
        print("state.json                         : %s" % STATE_PATH)
    return 0


def do_summary(cfg):
    """给弹窗用的紧凑摘要（≤8 行）。"""
    state = load_state()
    d = decide(cfg, state)
    service, _ = resolve_wifi()
    url, on = read_pac(service)
    pac_url = "http://%s%s" % (cfg["pac"]["listen"], cfg["pac"].get("path", "/tunnel.pac"))
    pid = client_alive(cfg)
    ok, _detail = client_selftest(cfg) if pid else (False, "未运行")
    owned = url == pac_url and on
    out = [
        "SSID：%s（%s）" % (d["ssid"] or "不可读", d["ssid_source"]),
        "本机 IP：%s" % (d["ip"] or "-"),
        "校园网：%s" % ("是" if d["campus"] else "否"),
        "开放互联网：%s" % ("有（Campus VPN 正常）" if d["open_internet"] else "无"),
        "结论：%s" % ("走隧道" if d["should"] else "直连（隧道关闭）"),
        "系统代理：%s" % ("隧道 PAC 已生效" if owned else ("其它 PAC：" + url if on and url else "未开启")),
        "隧道进程：%s" % (("在跑，自检%s" % ("通过" if ok else "失败")) if pid else "未运行"),
        "上轮动作：%s" % state.get("last_action", "-"),
    ]
    print("\n".join(out))
    return 0


def do_pac(args):
    cfg = load_config()
    script = pac_script(cfg)
    if not args.check:
        print(script)
        return 0
    tmp = APP_DIR / "pac_check.js"
    ensure_dirs()
    tmp.write_text(script + """
// --- 只在这个校验脚本里补齐 PAC 运行时自带的 JS 助手 ---
function __ip(host) {
  var s = String(host || "");
  if (!/^\\d+\\.\\d+\\.\\d+\\.\\d+$/.test(s)) return null;
  var p = s.split("."), n = 0;
  for (var i = 0; i < 4; i++) n = (n << 8) + (parseInt(p[i], 10) & 255);
  return n >>> 0;
}
function isInNet(host, pattern, mask) {
  var h = __ip(host), p = __ip(pattern), m = __ip(mask);
  if (h === null || p === null || m === null) return false;
  return ((h & m) >>> 0) === ((p & m) >>> 0);
}
function dnsDomainIs(host, domain) {
  return host.length >= domain.length && host.substring(host.length - domain.length) === domain;
}
function shExpMatch(str, shexp) {
  var re = "^" + String(shexp).replace(/[.+^${}()|[\\]\\\\]/g, "\\\\$&")
    .replace(/\\*/g, ".*").replace(/\\?/g, ".") + "$";
  return new RegExp(re).test(str);
}
function isPlainHostName(host) { return host.indexOf(".") === -1; }
function dnsResolve(host) { return host; }
function myIpAddress() { return "10.0.0.2"; }
function isResolvable() { return true; }

var hosts = %s;
for (var i = 0; i < hosts.length; i++) {
  var r;
  try { r = FindProxyForURL("https://" + hosts[i] + "/", hosts[i]); }
  catch (e) { r = "ERROR " + e.message; }
  console.log(hosts[i].padEnd(34) + " -> " + r);
}
""" % json.dumps(args.hosts or [
        "www.campus.example.edu", "task.campus.example.edu", "login.campus.example.edu", "docs.example.edu",
        "your-relay.example.com", "www.relay.example.net", "www.dingtalk.com",
        "pep.campus.example.edu", "10.0.5.23", "127.0.0.1", "localhost",
        "www.bilibili.com", "www.baidu.com", "github.com",
    ]), encoding="utf-8")
    out, code = run([node_bin(cfg), str(tmp)], timeout=20)
    print("PAC 校验（node 求值）：")
    print(out)
    try:
        tmp.unlink()
    except OSError:
        pass
    return 0 if code == 0 and "ERROR" not in out else 1


def do_log(args):
    if not LOG_PATH.exists():
        print("暂无日志：%s" % LOG_PATH)
        return 0
    lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.n:]:
        print(line)
    return 0


def do_manual(cfg, mode):
    if mode == "auto":
        write_override(None)
        print("已交回自动判定")
        return sync_locked(cfg, verbose=True, wait=20)
    write_override(mode)
    print("手动覆盖：%s（用 `auto` 取消）" % ("始终开启" if mode == "on" else "始终关闭"))
    return sync_locked(cfg, verbose=True, wait=20)


def main():
    ap = argparse.ArgumentParser(
        description="QW 隧道全局代理：校园网受限时自动接管系统代理",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version",
                    version="qwtunnel %s" % VERSION)
    sub = ap.add_subparsers(dest="cmd")

    p_daemon = sub.add_parser("daemon", help="常驻（launchd 调用）")

    p_once = sub.add_parser("once", help="跑一轮同步")
    p_once.add_argument("--dry-run", action="store_true")
    p_once.add_argument("-v", "--verbose", action="store_true")

    p_status = sub.add_parser("status", help="查看判定与代理状态")
    p_status.add_argument("--no-probe", action="store_true")
    p_status.add_argument("--detailed", action="store_true")

    sub.add_parser("summary", help="紧凑摘要（弹窗用）")

    p_pac = sub.add_parser("pac", help="打印 PAC；--check 用 node 求值校验")
    p_pac.add_argument("--check", action="store_true")
    p_pac.add_argument("--hosts", nargs="*", help="校验用的主机名列表")

    p_log = sub.add_parser("log", help="查看日志尾部")
    p_log.add_argument("-n", type=int, default=40)

    sub.add_parser("install", help="安装并启动 LaunchAgent")
    sub.add_parser("uninstall", help="卸载并把系统代理还原")
    sub.add_parser("on", help="手动强制开启（直到 auto）")
    sub.add_parser("off", help="手动强制关闭（直到 auto）")
    sub.add_parser("auto", help="取消手动覆盖，回到自动判定")
    sub.add_parser("stop-client", help="结束隧道客户端进程")
    sub.add_parser("start-client", help="直接拉起隧道客户端（不动系统代理）")

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 0

    cfg = load_config()
    if args.cmd == "daemon":
        return Daemon(cfg).run()
    if args.cmd == "once":
        return sync_locked(cfg, dry_run=args.dry_run, verbose=args.verbose)
    if args.cmd == "status":
        return do_status(args)
    if args.cmd == "summary":
        return do_summary(cfg)
    if args.cmd == "pac":
        return do_pac(args)
    if args.cmd == "log":
        return do_log(args)
    if args.cmd == "install":
        return do_install()
    if args.cmd == "uninstall":
        return do_uninstall()
    if args.cmd in ("on", "off", "auto"):
        return do_manual(cfg, args.cmd)
    if args.cmd == "stop-client":
        killed = stop_client(get_logger())
        print("已结束：%s" % " ".join(killed) if killed else "没有在跑的隧道客户端")
        return 0
    if args.cmd == "start-client":
        ok, detail = ensure_client(cfg, get_logger())
        print("%s %s pid=%s" % ("已就绪" if ok else "失败：", detail, client_alive(cfg)))
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
