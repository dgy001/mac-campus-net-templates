#!/usr/bin/env python3
import copy
import datetime
import http.client
import json
import logging
import logging.handlers
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse

WORK = pathlib.Path(__file__).resolve().parent
CLASH_SOURCE = pathlib.Path.home() / 'Library/Application Support/io.github.clash-verge-rev.clash-verge-rev'
CONFIG_FILE = WORK / 'config.json'
RELAYS_FILE = WORK / 'relays.json'
LOG_DIR = WORK / 'logs'
QWT = WORK / 'client.js'

CLASH_SOCK = pathlib.Path('/var/run/clash-verge-service/users/%d/verge-mihomo.sock' % os.getuid())
BACKUP_SOCK = WORK / 'backup-mihomo.sock'
MODE_FILE = WORK / 'mode'
STATE_FILE = WORK / 'state.json'
EVENTS_FILE = LOG_DIR / 'events.jsonl'

PREFIX = 'QW auto / '
BACKUP_PROXY = 'QW standby (local)'
RELAY_PROXY = 'QW relay (local)'

DEFAULT_CONFIG = {
    'backup_profile': 'auto',
    'preferred_node_patterns': ['SG', 'JP', 'HK', 'TW'],
    'max_backup_nodes': 4,
    'vpn_service_name': 'Campus VPN',
    'poll_interval': 15,
    'backup_health_interval': 60,
    'mixed_port': 3131,
    'relay_port': 3132,
    'clash_mixed_port': 7897,
    'node_bin': '',
    'mihomo_bin': '/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo',
    'campus_dns': ['10.0.0.53', '10.0.0.54'],
    'blocked_relay_ip_prefixes': ['27.222.20.'],
}

YAML_PROFILES_EXPR = (
    'd=YAML.safe_load(File.read(ARGV[0]),aliases:true); '
    'puts JSON.generate({"current"=>d["current"],"items"=>(d["items"]||[]).map{|i| '
    '{"uid"=>i["uid"],"type"=>i["type"],"name"=>i["name"],"file"=>i["file"]}}})'
)
YAML_PROXIES_EXPR = (
    'd=YAML.safe_load(File.read(ARGV[0]),aliases:true); '
    'puts JSON.generate({"proxies"=>d["proxies"]})'
)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def find_node_bin(configured=''):
    candidates = []
    if configured:
        candidates.append(configured)
    which_node = shutil.which('node')
    if which_node:
        candidates.append(which_node)
    candidates.extend([
        str(pathlib.Path.home() / '.local/bin/node'),
        '/opt/homebrew/bin/node',
        '/usr/local/bin/node',
    ])
    for path in candidates:
        if path and pathlib.Path(path).is_file() and os.access(path, os.X_OK):
            return str(path)
    raise RuntimeError('Node.js (>=18) binary not found; set node_bin in config.json')


def find_mihomo_bin(configured=''):
    candidates = []
    if configured:
        candidates.append(configured)
    candidates.append('/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo')
    which_m = shutil.which('verge-mihomo')
    if which_m:
        candidates.append(which_m)
    for path in candidates:
        if path and pathlib.Path(path).is_file() and os.access(path, os.X_OK):
            return str(path)
    raise RuntimeError('verge-mihomo binary not found; set mihomo_bin in config.json')


def setup_logger(name, path, fmt):
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handler = logging.handlers.RotatingFileHandler(
        str(path), maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8'
    )
    if fmt:
        handler.setFormatter(logging.Formatter(fmt, datefmt='%Y-%m-%d %H:%M:%S'))
    else:
        handler.setFormatter(logging.Formatter('%(message)s'))
    logger.addHandler(handler)
    return logger


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout=5):
        super().__init__('localhost', timeout=timeout)
        self.socket_path = str(socket_path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def unix_request(sock_path, method, path, body=None, timeout=5):
    conn = None
    try:
        if not pathlib.Path(sock_path).exists():
            return None, 'socket missing'
        conn = UnixHTTPConnection(sock_path, timeout=timeout)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode('utf-8', errors='replace')
        if resp.status >= 400:
            return None, 'HTTP %d: %s' % (resp.status, raw[:200])
        if not raw.strip():
            return {}, None
        return json.loads(raw), None
    except Exception as exc:
        return None, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def probe_delay(sock_path, proxy_name, url, timeout_ms=4000):
    encoded = urllib.parse.quote(proxy_name, safe='')
    q_url = urllib.parse.quote(url, safe='')
    path = '/proxies/%s/delay?url=%s&timeout=%d&expected=204' % (encoded, q_url, timeout_ms)
    http_timeout = max(2.0, timeout_ms / 1000.0 + 2.0)
    data, err = unix_request(sock_path, 'GET', path, timeout=http_timeout)
    if err or not isinstance(data, dict) or 'delay' not in data:
        return False, None, err or 'no delay'
    return True, data.get('delay'), None


def parse_scutil_nc_status(stdout_text):
    """Parse safe VPN status metadata, stopping strictly before StartMessage."""
    info = {
        'status': 'unknown',
        'interface': None,
        'last_change': None,
        'ne_status': None,
    }
    lines = str(stdout_text or '').splitlines()
    if lines:
        info['status'] = lines[0].strip()
    for line in lines[1:]:
        stripped = line.strip()
        if stripped.startswith('StartMessage'):
            break
        m = re.match(r'^(InterfaceName|LastStatusChangeTime|NEStatus)\s*:\s*(.+)$', stripped)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if key == 'InterfaceName':
                info['interface'] = val
            elif key == 'LastStatusChangeTime':
                info['last_change'] = val
            elif key == 'NEStatus':
                info['ne_status'] = val
    return info


def read_yungu_vpn_status(service_name='Campus VPN'):
    try:
        res = subprocess.run(
            ['/usr/sbin/scutil', '--nc', 'status', service_name],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return parse_scutil_nc_status(res.stdout)
    except Exception as exc:
        return {
            'status': 'unknown',
            'interface': None,
            'last_change': None,
            'ne_status': None,
            'error': str(exc),
        }


def read_override_mode():
    try:
        if MODE_FILE.exists():
            val = MODE_FILE.read_text(encoding='utf-8').strip().lower()
            if val in ('auto', 'backup', 'primary'):
                return val
    except Exception:
        pass
    return 'auto'


def read_yaml_proxies(path):
    res = subprocess.run(
        ['/usr/bin/ruby', '-ryaml', '-rjson', '-e', YAML_PROXIES_EXPR, str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout).get('proxies') or []


def resolve_backup_profile_path(cfg, clash_dir=CLASH_SOURCE):
    profiles_yaml = clash_dir / 'profiles.yaml'
    profiles_dir = clash_dir / 'profiles'
    if not profiles_yaml.exists():
        raise RuntimeError('Clash Verge profiles.yaml not found at %s' % profiles_yaml)

    res = subprocess.run(
        ['/usr/bin/ruby', '-ryaml', '-rjson', '-e', YAML_PROFILES_EXPR, str(profiles_yaml)],
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(res.stdout)
    items = meta.get('items') or []
    current_uid = meta.get('current')
    wanted = str(cfg.get('backup_profile') or 'auto').strip()

    candidates = []
    if wanted and wanted.lower() != 'auto':
        direct = pathlib.Path(wanted)
        if direct.is_file():
            return direct
        if (profiles_dir / wanted).is_file():
            return profiles_dir / wanted
        for item in items:
            if wanted in (item.get('uid'), item.get('file'), item.get('name')):
                f = item.get('file')
                if f and (profiles_dir / f).is_file():
                    candidates.append(profiles_dir / f)
    else:
        ordered = []
        for item in items:
            if item.get('uid') == current_uid:
                ordered.append(item)
        for item in items:
            if item.get('uid') != current_uid and item.get('type') in ('remote', 'local'):
                ordered.append(item)
        for item in ordered:
            f = item.get('file')
            if f and (profiles_dir / f).is_file():
                candidates.append(profiles_dir / f)

    for path in candidates:
        try:
            proxies = read_yaml_proxies(path)
            usable = [
                n for n in proxies
                if isinstance(n, dict) and n.get('type') in ('trojan', 'vmess', 'ss')
                and n.get('server') and n.get('port')
            ]
            if usable:
                return path
        except Exception:
            continue
    raise RuntimeError('No usable Clash profile with trojan/vmess/ss nodes found')


def select_backup_nodes(proxies_list, preferred_patterns=None, max_nodes=4):
    usable = [
        n for n in (proxies_list or [])
        if isinstance(n, dict) and n.get('type') in ('trojan', 'vmess', 'ss')
        and n.get('server') and n.get('port')
    ]
    patterns = [str(p).lower() for p in (preferred_patterns or ['SG', 'JP', 'HK', 'TW'])]
    chosen = []
    chosen_ids = set()

    for pat in patterns:
        if len(chosen) >= max_nodes:
            break
        for n in usable:
            if id(n) in chosen_ids:
                continue
            if pat in str(n.get('name') or '').lower():
                chosen.append(n)
                chosen_ids.add(id(n))
                break

    for n in usable:
        if len(chosen) >= max_nodes:
            break
        if id(n) not in chosen_ids:
            chosen.append(n)
            chosen_ids.add(id(n))

    nodes = []
    for n in chosen:
        item = copy.deepcopy(n)
        item['name'] = 'QW node %d' % (len(nodes) + 1)
        item['dialer-proxy'] = 'QW transport'
        nodes.append(item)
    return nodes


def build_backup_config(runtime_dir, cfg):
    profile_path = resolve_backup_profile_path(cfg)
    raw_proxies = read_yaml_proxies(profile_path)
    nodes = select_backup_nodes(
        raw_proxies,
        preferred_patterns=cfg.get('preferred_node_patterns'),
        max_nodes=int(cfg.get('max_backup_nodes') or 4),
    )
    if not nodes:
        raise RuntimeError('No usable backup nodes found in %s' % profile_path.name)

    relay_port = int(cfg.get('relay_port') or 3132)
    mixed_port = int(cfg.get('mixed_port') or 3131)

    config = {
        'mixed-port': mixed_port,
        'allow-lan': False,
        'mode': 'rule',
        'log-level': 'info',
        'external-controller-unix': str(BACKUP_SOCK),
        'dns': {'enable': False},
        'proxies': [{'name': 'QW transport', 'type': 'http', 'server': '127.0.0.1', 'port': relay_port}] + nodes,
        'proxy-groups': [{
            'name': 'QW standby',
            'type': 'fallback',
            'proxies': [n['name'] for n in nodes],
            'url': 'https://www.gstatic.com/generate_204',
            'expected-status': '204',
            'interval': 300,
            'timeout': 8000,
            'lazy': True,
        }],
        'rules': ['MATCH,QW standby'],
    }
    cfg_path = pathlib.Path(runtime_dir) / 'config.json'
    with os.fdopen(os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
        json.dump(config, f)
    return cfg_path, profile_path.name, [n['name'] for n in nodes]


def cleanup_stale_artifacts():
    for entry in WORK.glob('runtime-*'):
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
    if BACKUP_SOCK.exists():
        try:
            BACKUP_SOCK.unlink()
        except Exception:
            pass


def rotate_jsonl_if_needed(path, max_bytes=5 * 1024 * 1024, backups=3):
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        for idx in range(backups - 1, 0, -1):
            src = pathlib.Path('%s.%d' % (path, idx))
            dst = pathlib.Path('%s.%d' % (path, idx + 1))
            if src.exists():
                os.replace(src, dst)
        os.replace(path, pathlib.Path('%s.1' % path))
    except Exception:
        pass


def append_event(event_obj):
    rotate_jsonl_if_needed(EVENTS_FILE)
    line = json.dumps(event_obj, ensure_ascii=False)
    with open(EVENTS_FILE, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def write_state_atomic(state_obj):
    tmp_path = WORK / 'state.json.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(state_obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_FILE)


def stream_pipe(proc, logger, label, ctrl_logger):
    try:
        if proc.stdout is None:
            return
        for line in iter(proc.stdout.readline, ''):
            text = line.rstrip('\r\n')
            if text:
                logger.info(text)
    except Exception as exc:
        ctrl_logger.warning('%s log reader ended: %s', label, exc)


class BackupSupervisor:
    def __init__(self):
        WORK.mkdir(parents=True, exist_ok=True)
        os.chmod(WORK, 0o700)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(LOG_DIR, 0o700)

        self.cfg = load_config()
        self.node_bin = find_node_bin(self.cfg.get('node_bin', ''))
        self.mihomo_bin = find_mihomo_bin(self.cfg.get('mihomo_bin', ''))

        self.ctrl_log = setup_logger('ctrl', LOG_DIR / 'controller.log', '%(asctime)s [%(levelname)s] %(message)s')
        self.client_log = setup_logger('client', LOG_DIR / 'client.log', None)
        self.mihomo_log = setup_logger('mihomo', LOG_DIR / 'backup-mihomo.log', None)

        self.running = True
        self.runtime_dir = None
        self.cfg_path = None
        self.profile_name = ''
        self.node_names = []
        self.client_proc = None
        self.mihomo_proc = None

        self.proxy_state = 'PRIMARY'
        self.cn_state = 'PRIMARY'
        self.proxy_fail_streak = 0
        self.proxy_ok_streak = 0
        self.cn_fail_streak = 0
        self.cn_ok_streak = 0
        self.standby_fail_streak = 0
        self.last_standby_probe_ts = 0.0
        self.last_relay_probe_ts = 0.0
        self.standby_ok = None
        self.relay_ok = None
        self.last_fallback_warn_ts = 0.0
        self.last_yungu_sig = None

    def start_client(self):
        env = os.environ.copy()
        if RELAYS_FILE.exists():
            env['TUNNEL_RELAYS_FILE'] = str(RELAYS_FILE)
        campus_dns = self.cfg.get('campus_dns') or ['10.0.0.53', '10.0.0.54']
        blocked = self.cfg.get('blocked_relay_ip_prefixes') or ['27.222.20.']
        env['TUNNEL_CAMPUS_DNS'] = ','.join(str(x) for x in campus_dns)
        env['TUNNEL_BLOCKED_PREFIXES'] = ','.join(str(x) for x in blocked)

        relay_port = int(self.cfg.get('relay_port') or 3132)
        proc = subprocess.Popen(
            [self.node_bin, str(QWT), 'proxy', '--listen', '127.0.0.1:%d' % relay_port],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors='replace',
        )
        threading.Thread(
            target=stream_pipe,
            args=(proc, self.client_log, 'client.js', self.ctrl_log),
            daemon=True,
        ).start()
        self.ctrl_log.info('Started client.js pid=%d on 127.0.0.1:%d', proc.pid, relay_port)
        return proc

    def start_mihomo(self):
        if BACKUP_SOCK.exists():
            try:
                BACKUP_SOCK.unlink()
            except Exception:
                pass
        mixed_port = int(self.cfg.get('mixed_port') or 3131)
        proc = subprocess.Popen(
            [self.mihomo_bin, '-d', str(self.runtime_dir.name), '-f', str(self.cfg_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors='replace',
        )
        threading.Thread(
            target=stream_pipe,
            args=(proc, self.mihomo_log, 'backup-mihomo', self.ctrl_log),
            daemon=True,
        ).start()
        self.ctrl_log.info('Started backup verge-mihomo pid=%d on 127.0.0.1:%d', proc.pid, mixed_port)
        return proc

    def ensure_children(self):
        if self.client_proc is None or self.client_proc.poll() is not None:
            if self.client_proc is not None:
                self.ctrl_log.warning('client.js exited rc=%s; restarting in 3s', self.client_proc.returncode)
                time.sleep(3)
                if not self.running:
                    return
            self.client_proc = self.start_client()

        if self.mihomo_proc is None or self.mihomo_proc.poll() is not None:
            if self.mihomo_proc is not None:
                self.ctrl_log.warning('backup verge-mihomo exited rc=%s; restarting in 3s', self.mihomo_proc.returncode)
                time.sleep(3)
                if not self.running:
                    return
            self.mihomo_proc = self.start_mihomo()

    def terminate_children(self):
        for proc, name in [(self.mihomo_proc, 'backup-mihomo'), (self.client_proc, 'client.js')]:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        for proc, name in [(self.mihomo_proc, 'backup-mihomo'), (self.client_proc, 'client.js')]:
            if proc is not None and proc.poll() is None:
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                self.ctrl_log.info('Stopped %s', name)

    def fail_open_primary(self):
        data, err = unix_request(CLASH_SOCK, 'GET', '/proxies', timeout=3)
        if err or not isinstance(data, dict):
            return
        proxies = data.get('proxies') or {}
        switched = []
        for gname, g in proxies.items():
            if not gname.startswith(PREFIX) or g.get('type') != 'Selector':
                continue
            members = g.get('all') or []
            if not members:
                continue
            primary = members[0]
            if g.get('now') in (BACKUP_PROXY, RELAY_PROXY) and g.get('now') != primary:
                _, perr = unix_request(
                    CLASH_SOCK,
                    'PUT',
                    '/proxies/' + urllib.parse.quote(gname, safe=''),
                    body={'name': primary},
                    timeout=3,
                )
                if not perr:
                    switched.append(gname)
        if switched:
            self.ctrl_log.info('Fail-open on shutdown: restored %d groups to primary', len(switched))

    def classify_qw_groups(self, proxies_map):
        proxy_groups = []
        cn_groups = []
        fallback_groups = []
        for name, info in sorted(proxies_map.items()):
            if not name.startswith(PREFIX):
                continue
            gtype = info.get('type')
            members = info.get('all') or []
            if gtype == 'Fallback':
                fallback_groups.append(name)
                continue
            if gtype != 'Selector':
                continue
            if name == PREFIX + 'CN' or RELAY_PROXY in members:
                cn_groups.append(info)
            elif BACKUP_PROXY in members:
                proxy_groups.append(info)
        return proxy_groups, cn_groups, fallback_groups

    def pick_representative_primary(self, proxy_groups):
        if not proxy_groups:
            return None
        by_name = {g['name']: g for g in proxy_groups}
        for pref in (PREFIX + 'Final', PREFIX + 'Proxies'):
            if pref in by_name and (by_name[pref].get('all') or []):
                return by_name[pref]['all'][0]
        for g in proxy_groups:
            members = g.get('all') or []
            if members and members[0] not in (BACKUP_PROXY, RELAY_PROXY):
                return members[0]
        return None

    def close_switched_connections(self, switched_group_names):
        if not switched_group_names:
            return 0
        target_set = set(switched_group_names)
        data, err = unix_request(CLASH_SOCK, 'GET', '/connections', timeout=3)
        if err or not isinstance(data, dict):
            return 0
        closed = 0
        for conn in (data.get('connections') or []):
            cid = conn.get('id')
            chains = set(conn.get('chains') or [])
            if cid and (chains & target_set):
                _, derr = unix_request(
                    CLASH_SOCK, 'DELETE', '/connections/' + urllib.parse.quote(str(cid), safe=''), timeout=2
                )
                if not derr:
                    closed += 1
        return closed

    def flush_all_connections(self):
        _, err = unix_request(CLASH_SOCK, 'DELETE', '/connections', timeout=3)
        return err is None

    def apply_group_targets(self, proxy_groups, cn_groups, proxy_target, cn_target):
        switched = []
        errors = []
        saw_404 = False
        for g in proxy_groups:
            members = g.get('all') or []
            if not members:
                continue
            desired = proxy_target if proxy_target else members[0]
            if g.get('now') != desired:
                _, perr = unix_request(
                    CLASH_SOCK,
                    'PUT',
                    '/proxies/' + urllib.parse.quote(g['name'], safe=''),
                    body={'name': desired},
                    timeout=3,
                )
                if perr:
                    if 'HTTP 404' in perr:
                        saw_404 = True
                    errors.append({'group': g['name'], 'target': desired, 'error': perr})
                else:
                    switched.append({'group': g['name'], 'from': g.get('now'), 'to': desired})

        for g in cn_groups:
            members = g.get('all') or []
            if not members:
                continue
            desired = cn_target if cn_target else members[0]
            if g.get('now') != desired:
                _, perr = unix_request(
                    CLASH_SOCK,
                    'PUT',
                    '/proxies/' + urllib.parse.quote(g['name'], safe=''),
                    body={'name': desired},
                    timeout=3,
                )
                if perr:
                    if 'HTTP 404' in perr:
                        saw_404 = True
                    errors.append({'group': g['name'], 'target': desired, 'error': perr})
                else:
                    switched.append({'group': g['name'], 'from': g.get('now'), 'to': desired})
        return switched, errors, saw_404

    def get_backup_standby_status(self):
        data, err = unix_request(BACKUP_SOCK, 'GET', '/proxies', timeout=3)
        if err or not isinstance(data, dict):
            return {'error': err}
        standby = (data.get('proxies') or {}).get('QW standby') or {}
        return {
            'now': standby.get('now'),
            'alive': standby.get('alive'),
            'all': standby.get('all'),
        }

    def get_active_chains_sample(self, limit=8):
        data, err = unix_request(CLASH_SOCK, 'GET', '/connections', timeout=3)
        if err or not isinstance(data, dict):
            return []
        sample = []
        for conn in (data.get('connections') or [])[:limit]:
            meta = conn.get('metadata') or {}
            sample.append({
                'target': '%s:%s' % (meta.get('host') or meta.get('destinationIP') or '', meta.get('destinationPort') or ''),
                'rule': conn.get('rule'),
                'chains': conn.get('chains'),
            })
        return sample

    def step_cycle(self):
        now_ts = time.time()
        mode = read_override_mode()
        backup_health_interval = float(self.cfg.get('backup_health_interval') or 60)
        yungu = read_yungu_vpn_status(str(self.cfg.get('vpn_service_name') or 'Campus VPN'))
        yungu_sig = (yungu.get('status'), yungu.get('interface'), yungu.get('last_change'))
        yungu_changed = self.last_yungu_sig is not None and yungu_sig != self.last_yungu_sig
        if yungu_changed:
            self.ctrl_log.info('VPN state changed: %s -> %s', self.last_yungu_sig, yungu_sig)
        self.last_yungu_sig = yungu_sig

        proxies_resp, clash_err = unix_request(CLASH_SOCK, 'GET', '/proxies', timeout=4)
        proxies_map = (proxies_resp or {}).get('proxies') or {}
        proxy_groups, cn_groups, fallback_groups = self.classify_qw_groups(proxies_map)

        if fallback_groups and (now_ts - self.last_fallback_warn_ts >= 3600):
            self.ctrl_log.warning(
                'Clash Verge still has %d Fallback groups (old Script.js loaded). Reload profile in Clash Verge to activate Selector switching.',
                len(fallback_groups),
            )
            self.last_fallback_warn_ts = now_ts

        rep_primary = self.pick_representative_primary(proxy_groups)
        probes = {}

        if clash_err:
            probes['clash_error'] = clash_err
            primary_ok = True
            direct_cn_ok = True
        else:
            if rep_primary:
                ok1, d1, e1 = probe_delay(CLASH_SOCK, rep_primary, 'https://www.gstatic.com/generate_204', 4000)
                probes['primary_gstatic'] = {'target': rep_primary, 'ok': ok1, 'delay': d1, 'error': e1}
                if ok1:
                    primary_ok = True
                else:
                    ok2, d2, e2 = probe_delay(CLASH_SOCK, rep_primary, 'https://cp.cloudflare.com/generate_204', 4000)
                    probes['primary_cloudflare'] = {'target': rep_primary, 'ok': ok2, 'delay': d2, 'error': e2}
                    primary_ok = ok2
            else:
                primary_ok = True
                probes['primary_note'] = 'no Selector QW auto proxy group'

            cn1_ok, cn1_d, cn1_e = probe_delay(
                CLASH_SOCK, 'DIRECT', 'https://connectivitycheck.platform.hicloud.com/generate_204', 4000
            )
            cn2_ok, cn2_d, cn2_e = probe_delay(
                CLASH_SOCK, 'DIRECT', 'http://connect.rom.miui.com/generate_204', 4000
            )
            probes['direct_hicloud'] = {'ok': cn1_ok, 'delay': cn1_d, 'error': cn1_e}
            probes['direct_miui'] = {'ok': cn2_ok, 'delay': cn2_d, 'error': cn2_e}
            direct_cn_ok = (int(cn1_ok) + int(cn2_ok)) >= 2

        prev_proxy_state = self.proxy_state
        prev_cn_state = self.cn_state

        if mode == 'backup':
            self.proxy_state = 'BACKUP'
            self.cn_state = 'BACKUP'
            self.proxy_fail_streak = 0
            self.proxy_ok_streak = 0
            self.cn_fail_streak = 0
            self.cn_ok_streak = 0
        elif mode == 'primary':
            self.proxy_state = 'PRIMARY'
            self.cn_state = 'PRIMARY'
            self.proxy_fail_streak = 0
            self.proxy_ok_streak = 0
            self.cn_fail_streak = 0
            self.cn_ok_streak = 0
        else:
            if not primary_ok:
                self.proxy_fail_streak += 1
                self.proxy_ok_streak = 0
                if self.proxy_fail_streak >= 2 or (self.proxy_fail_streak >= 1 and not direct_cn_ok):
                    self.proxy_state = 'BACKUP'
            else:
                self.proxy_ok_streak += 1
                self.proxy_fail_streak = 0
                if self.proxy_state == 'BACKUP' and self.proxy_ok_streak >= 2:
                    self.proxy_state = 'PRIMARY'

            if not direct_cn_ok:
                self.cn_fail_streak += 1
                self.cn_ok_streak = 0
                if self.cn_fail_streak >= 2:
                    self.cn_state = 'BACKUP'
            else:
                self.cn_ok_streak += 1
                self.cn_fail_streak = 0
                if self.cn_state == 'BACKUP' and self.cn_ok_streak >= 2:
                    self.cn_state = 'PRIMARY'

        effective_proxy_state = self.proxy_state
        effective_cn_state = self.cn_state
        proxy_backup_target = BACKUP_PROXY if self.proxy_state == 'BACKUP' else None
        cn_backup_target = None

        if not clash_err and (self.proxy_state == 'BACKUP' or self.cn_state == 'BACKUP'):
            if (
                (prev_proxy_state != 'BACKUP')
                or (now_ts - self.last_standby_probe_ts >= backup_health_interval)
                or self.standby_ok is None
            ):
                sb_ok, sb_d, sb_e = probe_delay(CLASH_SOCK, BACKUP_PROXY, 'https://www.gstatic.com/generate_204', 7000)
                self.standby_ok = sb_ok
                self.last_standby_probe_ts = now_ts
                probes['backup_standby'] = {'ok': sb_ok, 'delay': sb_d, 'error': sb_e}
                if sb_ok:
                    self.standby_fail_streak = 0
                else:
                    self.standby_fail_streak += 1

            if self.proxy_state == 'BACKUP' and not self.standby_ok:
                rl_ok, rl_d, rl_e = probe_delay(
                    CLASH_SOCK, RELAY_PROXY, 'https://connectivitycheck.platform.hicloud.com/generate_204', 5000
                )
                self.relay_ok = rl_ok
                self.last_relay_probe_ts = now_ts
                probes['backup_relay_fallback'] = {'ok': rl_ok, 'delay': rl_d, 'error': rl_e}

                if rl_ok:
                    effective_proxy_state = 'BACKUP'
                    proxy_backup_target = RELAY_PROXY
                    probes['degraded_proxy'] = 'QW standby failed; holding BACKUP via QW relay'
                    self.ctrl_log.warning('QW standby probe failed; holding BACKUP via QW relay')
                elif self.standby_fail_streak < 2:
                    effective_proxy_state = 'BACKUP'
                    proxy_backup_target = BACKUP_PROXY
                    probes['degraded_proxy'] = 'QW standby transient failure (streak=1); holding BACKUP'
                else:
                    effective_proxy_state = 'PRIMARY'
                    proxy_backup_target = None
                    probes['degraded_proxy'] = 'Both QW standby and QW relay unreachable; failing open to PRIMARY'
                    self.ctrl_log.warning('DEGRADED: Both QW standby and QW relay unreachable; failing open to PRIMARY')

        if not clash_err and self.cn_state == 'BACKUP':
            if (
                (prev_cn_state != 'BACKUP')
                or (now_ts - self.last_relay_probe_ts >= backup_health_interval)
                or self.relay_ok is None
            ):
                rl_ok, rl_d, rl_e = probe_delay(
                    CLASH_SOCK, RELAY_PROXY, 'https://connectivitycheck.platform.hicloud.com/generate_204', 5000
                )
                self.relay_ok = rl_ok
                self.last_relay_probe_ts = now_ts
                probes['backup_relay'] = {'ok': rl_ok, 'delay': rl_d, 'error': rl_e}

            if self.relay_ok:
                cn_backup_target = RELAY_PROXY
            elif self.standby_ok:
                cn_backup_target = BACKUP_PROXY
            else:
                effective_cn_state = 'PRIMARY'
                probes['degraded_cn'] = 'Both QW relay and QW standby unreachable; keeping DIRECT'
                self.ctrl_log.warning('DEGRADED: CN backup paths unreachable; keeping DIRECT')

        switched_groups = []
        switch_errors = []
        if not clash_err:
            desired_proxy_arg = proxy_backup_target if effective_proxy_state == 'BACKUP' else None
            desired_cn_arg = cn_backup_target if effective_cn_state == 'BACKUP' else None
            switched_groups, switch_errors, saw_404 = self.apply_group_targets(
                proxy_groups, cn_groups, desired_proxy_arg, desired_cn_arg
            )
            if saw_404:
                refetch, rerr = unix_request(CLASH_SOCK, 'GET', '/proxies', timeout=4)
                if not rerr and isinstance(refetch, dict):
                    proxies_map = refetch.get('proxies') or {}
                    proxy_groups, cn_groups, fallback_groups = self.classify_qw_groups(proxies_map)
                    sw2, err2, _ = self.apply_group_targets(
                        proxy_groups, cn_groups, desired_proxy_arg, desired_cn_arg
                    )
                    switched_groups.extend(sw2)
                    switch_errors = err2

        closed_conns = 0
        if switched_groups:
            closed_conns = self.close_switched_connections([s['group'] for s in switched_groups])
            self.ctrl_log.info(
                'Switched %d groups (proxy=%s cn=%s), closed %d stalled connections',
                len(switched_groups), effective_proxy_state, effective_cn_state, closed_conns,
            )

        if yungu_changed and not clash_err and (effective_proxy_state == 'BACKUP' or not primary_ok or not direct_cn_ok):
            if self.flush_all_connections():
                self.ctrl_log.info('Flushed all Clash connections after VPN reconnect')

        backup_standby = self.get_backup_standby_status()
        state_changed = (prev_proxy_state != self.proxy_state) or (prev_cn_state != self.cn_state)

        clash_group_snapshot = {g['name']: g.get('now') for g in (proxy_groups + cn_groups)}
        if fallback_groups and not clash_group_snapshot:
            for name in fallback_groups:
                clash_group_snapshot[name] = (proxies_map.get(name) or {}).get('now')

        state_obj = {
            'updated_at': now_iso(),
            'pids': {
                'controller': os.getpid(),
                'client': self.client_proc.pid if self.client_proc else None,
                'backup_mihomo': self.mihomo_proc.pid if self.mihomo_proc else None,
            },
            'backup_profile': self.profile_name,
            'mode': mode,
            'yungu_vpn': yungu,
            'proxy_state': self.proxy_state,
            'effective_proxy_state': effective_proxy_state,
            'cn_state': self.cn_state,
            'effective_cn_state': effective_cn_state,
            'streaks': {
                'proxy_fail': self.proxy_fail_streak,
                'proxy_ok': self.proxy_ok_streak,
                'cn_fail': self.cn_fail_streak,
                'cn_ok': self.cn_ok_streak,
                'standby_fail': self.standby_fail_streak,
            },
            'probes': probes,
            'clash_selector_count': len(proxy_groups) + len(cn_groups),
            'clash_fallback_count': len(fallback_groups),
            'clash_groups': clash_group_snapshot,
            'backup_standby': backup_standby,
        }
        write_state_atomic(state_obj)

        if state_changed or switched_groups or switch_errors or yungu_changed or clash_err:
            event_obj = {
                'ts': now_iso(),
                'kind': 'state_change' if state_changed else ('switch' if switched_groups else ('error' if (switch_errors or clash_err) else 'yungu_change')),
                'mode': mode,
                'yungu_vpn': yungu,
                'proxy_state': effective_proxy_state,
                'cn_state': effective_cn_state,
                'probes': probes,
                'switched_groups': switched_groups,
                'switch_errors': switch_errors,
                'closed_connections': closed_conns,
                'clash_groups': clash_group_snapshot,
                'backup_standby_now': backup_standby.get('now'),
                'active_chains_sample': self.get_active_chains_sample(),
            }
            append_event(event_obj)

    def run(self):
        cleanup_stale_artifacts()
        self.runtime_dir = tempfile.TemporaryDirectory(prefix='runtime-', dir=WORK)
        os.chmod(self.runtime_dir.name, 0o700)
        self.cfg_path, self.profile_name, self.node_names = build_backup_config(self.runtime_dir.name, self.cfg)
        self.ctrl_log.info(
            'Built backup config from %s with %d nodes: %s',
            self.profile_name, len(self.node_names), self.node_names,
        )

        def handle_signal(signum, _frame):
            self.ctrl_log.info('Received signal %d; shutting down gracefully', signum)
            self.running = False

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        poll_interval = float(self.cfg.get('poll_interval') or 15)
        try:
            self.ensure_children()
            time.sleep(2.0)
            while self.running:
                self.ensure_children()
                try:
                    self.step_cycle()
                except Exception as exc:
                    self.ctrl_log.exception('Monitor cycle error: %s', exc)
                deadline = time.time() + poll_interval
                while self.running and time.time() < deadline:
                    if (self.client_proc and self.client_proc.poll() is not None) or (
                        self.mihomo_proc and self.mihomo_proc.poll() is not None
                    ):
                        break
                    time.sleep(0.5)
        finally:
            self.fail_open_primary()
            self.terminate_children()
            if BACKUP_SOCK.exists():
                try:
                    BACKUP_SOCK.unlink()
                except Exception:
                    pass
            if self.runtime_dir is not None:
                try:
                    self.runtime_dir.cleanup()
                except Exception:
                    pass
            self.ctrl_log.info('Controller exited cleanly')


if __name__ == '__main__':
    BackupSupervisor().run()
