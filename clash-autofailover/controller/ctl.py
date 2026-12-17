#!/usr/bin/env python3
import argparse
import datetime
import http.client
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse

WORK = pathlib.Path(__file__).resolve().parent
CONFIG_FILE = WORK / 'config.json'
RELAYS_FILE = WORK / 'relays.json'
LOG_DIR = WORK / 'logs'
BACKUP_SOCK = WORK / 'backup-mihomo.sock'
CLASH_SOCK = pathlib.Path('/var/run/clash-verge-service/users/%d/verge-mihomo.sock' % os.getuid())
RUNTIME_CFG = pathlib.Path('/Library/Application Support/clash-verge-service/users/%d/runtime/config.yaml' % os.getuid())
MODE_FILE = WORK / 'mode'
STATE_FILE = WORK / 'state.json'
EVENTS_FILE = LOG_DIR / 'events.jsonl'
PREFIX = 'QW auto / '


def load_config():
    cfg = {
        'vpn_service_name': 'Campus VPN',
        'mixed_port': 3131,
        'relay_port': 3132,
        'clash_mixed_port': 7897,
        'campus_dns': ['10.0.0.53', '10.0.0.54'],
        'blocked_relay_ip_prefixes': ['27.222.20.'],
    }
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout=5):
        super().__init__('localhost', timeout=timeout)
        self.socket_path = str(socket_path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def unix_request(sock_path, method, path, body=None, timeout=4):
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


def unix_get(sock_path, path, timeout=4):
    return unix_request(sock_path, 'GET', path, timeout=timeout)


def read_yungu_vpn_status(service_name='Campus VPN'):
    info = {'status': 'unknown', 'interface': None, 'last_change': None, 'ne_status': None}
    try:
        res = subprocess.run(
            ['/usr/sbin/scutil', '--nc', 'status', service_name],
            capture_output=True,
            text=True,
            timeout=2,
        )
        lines = res.stdout.splitlines()
        if lines:
            info['status'] = lines[0].strip()
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith('StartMessage'):
                break
            m = re.match(r'^(InterfaceName|LastStatusChangeTime|NEStatus)\s*:\s*(.+)$', stripped)
            if m:
                k, v = m.group(1), m.group(2).strip()
                if k == 'InterfaceName':
                    info['interface'] = v
                elif k == 'LastStatusChangeTime':
                    info['last_change'] = v
                elif k == 'NEStatus':
                    info['ne_status'] = v
    except Exception as exc:
        info['error'] = str(exc)
    return info


def read_override_mode():
    if MODE_FILE.exists():
        val = MODE_FILE.read_text(encoding='utf-8').strip().lower()
        if val in ('auto', 'backup', 'primary'):
            return val
    return 'auto'


def tail_lines(path, count=5):
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        return lines[-count:]
    except Exception as exc:
        return ['<error reading %s: %s>' % (path, exc)]


def listening_ports(cfg):
    ports_spec = '3128,%d,%d,%d' % (
        int(cfg.get('mixed_port') or 3131),
        int(cfg.get('relay_port') or 3132),
        int(cfg.get('clash_mixed_port') or 7897),
    )
    out = {}
    try:
        res = subprocess.run(
            ['lsof', '-nP', '-iTCP:' + ports_spec, '-sTCP:LISTEN'],
            capture_output=True,
            text=True,
            timeout=3,
        )
        for line in res.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 9:
                out[parts[8]] = '%s (pid %s)' % (parts[0], parts[1])
    except Exception as exc:
        out['error'] = str(exc)
    return out


def read_relays_summary():
    if not RELAYS_FILE.exists():
        return []
    try:
        items = json.loads(RELAYS_FILE.read_text(encoding='utf-8'))
        return [
            {'name': x.get('name'), 'url': x.get('url'), 'has_key': bool(x.get('key'))}
            for x in items if isinstance(x, dict)
        ]
    except Exception as exc:
        return [{'error': str(exc)}]


def get_clash_qw_snapshot():
    data, err = unix_get(CLASH_SOCK, '/proxies', timeout=4)
    if err or not isinstance(data, dict):
        return None, err
    proxies = data.get('proxies') or {}
    groups = {}
    for name, info in sorted(proxies.items()):
        if name.startswith(PREFIX):
            groups[name] = {'type': info.get('type'), 'now': info.get('now')}
    return groups, None


def get_backup_standby_snapshot():
    data, err = unix_get(BACKUP_SOCK, '/proxies', timeout=3)
    if err or not isinstance(data, dict):
        return None, err
    proxies = data.get('proxies') or {}
    standby = proxies.get('QW standby') or {}
    nodes = {}
    for n in (standby.get('all') or []):
        p = proxies.get(n) or {}
        hist = p.get('history') or []
        last = hist[-1] if hist else {}
        nodes[n] = {'alive': p.get('alive'), 'delay': last.get('delay'), 'time': last.get('time')}
    return {'now': standby.get('now'), 'alive': standby.get('alive'), 'nodes': nodes}, None


def cmd_status(_args):
    cfg = load_config()
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        except Exception as exc:
            state = {'error': str(exc)}

    print('=== Service & Ports ===')
    print('  mode override :', read_override_mode())
    print('  backup profile:', state.get('backup_profile'))
    print('  pids          :', state.get('pids'))
    ports = listening_ports(cfg)
    print('  ports         :', ports)
    if any(':3128' in k for k in ports):
        print('  WARNING       : stray listener on :3128 detected!')
    print('  relays        :', read_relays_summary())
    print('  state updated :', state.get('updated_at'))

    print('\n=== %s ===' % cfg.get('vpn_service_name', 'Campus VPN'))
    print(' ', read_yungu_vpn_status(str(cfg.get('vpn_service_name') or 'Campus VPN')))

    print('\n=== Controller State & Probes ===')
    print('  proxy_state   :', state.get('proxy_state'), '(effective:', state.get('effective_proxy_state'), ')')
    print('  cn_state      :', state.get('cn_state'), '(effective:', state.get('effective_cn_state'), ')')
    print('  streaks       :', state.get('streaks'))
    print('  probes        :', json.dumps(state.get('probes'), ensure_ascii=False))

    print('\n=== Live Clash QW auto Groups ===')
    groups, cerr = get_clash_qw_snapshot()
    if cerr:
        print('  error:', cerr)
    else:
        types = sorted(set(v['type'] for v in groups.values()))
        print('  count:', len(groups), 'types:', types)
        for name, info in list(groups.items())[:25]:
            print('   %-30s %-9s -> %s' % (name, info['type'], info['now']))
        if len(groups) > 25:
            print('   ... (%d more)' % (len(groups) - 25))

    print('\n=== Backup Mihomo (QW standby) ===')
    bs, berr = get_backup_standby_snapshot()
    if berr:
        print('  error:', berr)
    else:
        print('  now:', bs.get('now'), 'alive:', bs.get('alive'))
        for n, nd in (bs.get('nodes') or {}).items():
            print('   %-10s alive=%s delay=%s time=%s' % (n, nd.get('alive'), nd.get('delay'), nd.get('time')))

    print('\n=== Recent Log Tails (last 5 lines) ===')
    for label, p in [
        ('events.jsonl', EVENTS_FILE),
        ('client.log', LOG_DIR / 'client.log'),
        ('backup-mihomo.log', LOG_DIR / 'backup-mihomo.log'),
        ('controller.log', LOG_DIR / 'controller.log'),
    ]:
        print('--- %s ---' % label)
        lines = tail_lines(p, 5)
        if not lines:
            print('  (empty)')
        for ln in lines:
            print(' ', ln)


def cmd_mode(args):
    target = args.target
    if target == 'auto':
        if MODE_FILE.exists():
            MODE_FILE.unlink()
    else:
        MODE_FILE.write_text(target + '\n', encoding='utf-8')

    prev_mtime = STATE_FILE.stat().st_mtime if STATE_FILE.exists() else 0.0
    deadline = time.time() + 20.0
    print('Requested mode=%s; waiting for controller cycle...' % target)
    while time.time() < deadline:
        if STATE_FILE.exists() and STATE_FILE.stat().st_mtime > prev_mtime:
            try:
                st = json.loads(STATE_FILE.read_text(encoding='utf-8'))
                if st.get('mode') == target:
                    print('Applied mode=%s at %s' % (st.get('mode'), st.get('updated_at')))
                    print('  proxy_state=%s effective=%s' % (st.get('proxy_state'), st.get('effective_proxy_state')))
                    print('  cn_state=%s effective=%s' % (st.get('cn_state'), st.get('effective_cn_state')))
                    print('  clash_selector_count=%s clash_fallback_count=%s' % (
                        st.get('clash_selector_count'), st.get('clash_fallback_count')
                    ))
                    sample = dict(list((st.get('clash_groups') or {}).items())[:8])
                    print('  sample clash_groups:', sample)
                    return
            except Exception:
                pass
        time.sleep(0.5)
    print('Timed out after 20s waiting for controller state update (is local.qwtunnel.backup running?)', file=sys.stderr)
    sys.exit(1)


def curl_via_clash(url, clash_port):
    t0 = time.time()
    res = subprocess.run(
        [
            'curl', '-x', 'http://127.0.0.1:%d' % clash_port,
            '-sS', '-o', '/dev/null',
            '-w', '%{http_code}\t%{time_total}\t%{remote_ip}',
            '--max-time', '12',
            url,
        ],
        capture_output=True,
        text=True,
    )
    elapsed = round(time.time() - t0, 3)
    out = res.stdout.strip().split('\t')
    return {
        'url': url,
        'rc': res.returncode,
        'http_code': out[0] if len(out) > 0 and out[0] else None,
        'time_total': out[1] if len(out) > 1 else elapsed,
        'remote_ip': out[2] if len(out) > 2 else None,
        'error': res.stderr.strip() if res.stderr else None,
    }


def cmd_capture(args):
    cfg = load_config()
    clash_port = int(cfg.get('clash_mixed_port') or 7897)
    ts = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
    yungu = read_yungu_vpn_status(str(cfg.get('vpn_service_name') or 'Campus VPN'))
    groups_before, cerr = get_clash_qw_snapshot()
    r_ext = curl_via_clash(args.url, clash_port)
    r_cn = curl_via_clash(args.cn_url, clash_port) if args.cn_url else None
    conns_data, conn_err = unix_get(CLASH_SOCK, '/connections', timeout=4)
    conns = []
    if isinstance(conns_data, dict):
        for c in (conns_data.get('connections') or [])[:15]:
            m = c.get('metadata') or {}
            conns.append({
                'target': '%s:%s' % (m.get('host') or m.get('destinationIP') or '', m.get('destinationPort') or ''),
                'rule': c.get('rule'),
                'chains': c.get('chains'),
            })
    backup_snap, berr = get_backup_standby_snapshot()
    record = {
        'ts': ts,
        'kind': 'capture',
        'note': args.note,
        'mode': read_override_mode(),
        'yungu_vpn': yungu,
        'probe_external': r_ext,
        'probe_cn': r_cn,
        'clash_groups_error': cerr,
        'clash_groups': {k: v['now'] for k, v in (groups_before or {}).items()},
        'clash_group_types': sorted(set(v['type'] for v in (groups_before or {}).values())),
        'connections_error': conn_err,
        'active_connections': conns,
        'backup_standby_error': berr,
        'backup_standby': backup_snap,
        'recent_client_log': tail_lines(LOG_DIR / 'client.log', 5),
    }
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(EVENTS_FILE, 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')

    print('=== 4-Way Capture (%s) ===' % ts)
    print('  note          :', args.note)
    print('  yungu_vpn     :', yungu)
    print('  probe_external:', r_ext)
    if r_cn:
        print('  probe_cn      :', r_cn)
    print('  group_types   :', record['clash_group_types'])
    print('  sample groups :', dict(list(record['clash_groups'].items())[:8]))
    print('  backup_now    :', (backup_snap or {}).get('now'), 'err=', berr)
    print('  connections   :', len(conns))
    for c in conns[:8]:
        print('   ', c)
    print('  client.log    :')
    for ln in record['recent_client_log']:
        print('   ', ln)
    print('Saved to', EVENTS_FILE)


def cmd_flush(_args):
    _, err = unix_request(CLASH_SOCK, 'DELETE', '/connections', timeout=4)
    if err:
        print('Failed to flush Clash connections:', err, file=sys.stderr)
        sys.exit(1)
    print('Flushed all active Clash connections.')


def detect_utun_conflicts():
    conflicts = []
    try:
        res = subprocess.run(['netstat', '-rn', '-f', 'inet'], capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[3].startswith('utun'):
                dst = parts[0]
                if dst in ('1', '1.0.0.0/8'):
                    conflicts.append(('1.0.0.0/8', parts[3]))
    except Exception:
        pass
    return conflicts


def cmd_doctor(_args):
    cfg = load_config()
    clash_port = int(cfg.get('clash_mixed_port') or 7897)
    issues = 0
    print('=== QWTunnelBackup Doctor ===')

    # 1. Ports & processes
    ports = listening_ports(cfg)
    p_backup = any(':%d' % int(cfg.get('mixed_port') or 3131) in k for k in ports)
    p_relay = any(':%d' % int(cfg.get('relay_port') or 3132) in k for k in ports)
    p_3128 = any(':3128' in k for k in ports)
    print('[%s] Backup ports listening (3131=%s, 3132=%s)' % ('OK' if (p_backup and p_relay) else 'FAIL', p_backup, p_relay))
    if not (p_backup and p_relay):
        issues += 1
    if p_3128:
        print('[WARN] Stray listener on :3128 (legacy qwtunnel daemon may conflict!)')
        issues += 1
    else:
        print('[OK] No conflicting :3128 listener')

    # 2. System Proxy
    sc = subprocess.run(['scutil', '--proxy'], capture_output=True, text=True, timeout=2).stdout
    http_on = bool(re.search(r'HTTPEnable\s*:\s*1', sc))
    http_port_ok = bool(re.search(r'HTTPPort\s*:\s*%d\b' % clash_port, sc))
    if http_on and http_port_ok:
        print('[OK] macOS System Proxy points to 127.0.0.1:%d' % clash_port)
    else:
        print('[WARN] macOS System Proxy is NOT enabled on port %d -> enable "System Proxy" in Clash Verge' % clash_port)
        issues += 1

    # 3. Clash Verge Script.js groups
    groups, cerr = get_clash_qw_snapshot()
    if cerr:
        print('[FAIL] Cannot reach Clash Verge socket (%s): %s' % (CLASH_SOCK, cerr))
        issues += 1
    else:
        types = sorted(set(v['type'] for v in groups.values()))
        if groups and types == ['Selector']:
            print('[OK] Clash Verge has %d QW auto Selector groups' % len(groups))
        else:
            print('[WARN] Clash Verge groups=%d types=%s -> reload your profile in Clash Verge to apply Script.js' % (len(groups), types))
            issues += 1

    # 4. Clash TUN vs utun conflict
    cfgs, cfg_err = unix_get(CLASH_SOCK, '/configs', timeout=3)
    if not cfg_err and isinstance(cfgs, dict):
        tun_en = (cfgs.get('tun') or {}).get('enable')
        conflicts = detect_utun_conflicts()
        if tun_en:
            print('[OK] Clash TUN is enabled')
        elif conflicts:
            print('[INFO] Clash TUN is disabled and %s owns %s (run `ctl.py tun-fix` if non-proxy apps need access)' % (conflicts[0][1], conflicts[0][0]))
        else:
            print('[INFO] Clash TUN is disabled (proxy-aware apps use System Proxy :%d)' % clash_port)

    # 5. Relays & Campus DNS
    relays = read_relays_summary()
    if not relays:
        print('[FAIL] relays.json missing or empty at %s' % RELAYS_FILE)
        issues += 1
    else:
        campus_dns = (cfg.get('campus_dns') or ['10.0.0.53'])[0]
        blocked = cfg.get('blocked_relay_ip_prefixes') or ['27.222.20.']
        for r in relays:
            url = r.get('url') or ''
            host = urllib.parse.urlparse(url).hostname or ''
            if 'your-relay' in host or not host:
                print('[WARN] Relay %s still has placeholder URL (%s)' % (r.get('name'), url))
                issues += 1
                continue
            dig = subprocess.run(['dig', '+short', '+time=2', '@' + campus_dns, host], capture_output=True, text=True)
            ips = [ln.strip() for ln in dig.stdout.splitlines() if re.match(r'^\d+\.\d+\.\d+\.\d+$', ln.strip())]
            good_ips = [ip for ip in ips if not any(ip.startswith(p) for p in blocked)]
            if good_ips:
                print('[OK] Relay %s (%s) key=%s campus-dns(%s)->%s' % (r.get('name'), host, r.get('has_key'), campus_dns, good_ips[0]))
            else:
                print('[WARN] Relay %s (%s) key=%s campus-dns(%s) returned %s' % (r.get('name'), host, r.get('has_key'), campus_dns, ips or 'empty'))

    print('Summary: %d issue(s) found' % issues)


def cmd_tun_fix(args):
    conflicts = detect_utun_conflicts()
    cidrs = sorted(set(c[0] for c in conflicts)) or ['1.0.0.0/8']
    cidr_yaml = '[' + ', '.join(cidrs) + ']'
    sed_pattern = cidr_yaml.replace('/', '\\/')

    print('Detected conflicting VPN utun routes:', conflicts or 'none (defaulting to 1.0.0.0/8)')
    print('Runtime config:', RUNTIME_CFG)
    cmd1 = "sudo sed -i '' 's/route-exclude-address: \\[\\]/route-exclude-address: %s/' '%s'" % (sed_pattern, RUNTIME_CFG)
    cmd2 = "sudo pkill -f 'clash-verge-service/cores'"
    print('\nCommands to enable Clash TUN alongside Campus VPN:')
    print(' ', cmd1)
    print(' ', cmd2)

    if args.apply:
        if not RUNTIME_CFG.exists():
            print('Runtime config not found (requires sudo/running Clash Verge):', RUNTIME_CFG, file=sys.stderr)
            sys.exit(1)
        print('\nApplying via sudo (password may be required)...')
        subprocess.run(['sudo', 'sed', '-i', '', 's/route-exclude-address: \\[\\]/route-exclude-address: %s/' % sed_pattern, str(RUNTIME_CFG)], check=True)
        subprocess.run(['sudo', 'pkill', '-f', 'clash-verge-service/cores'], check=False)
        print('Waiting 25s for clash-verge-service to respawn verge-mihomo...')
        time.sleep(25)
        cfgs, err = unix_get(CLASH_SOCK, '/configs', timeout=4)
        tun_en = (cfgs or {}).get('tun', {}).get('enable') if not err else None
        print('Clash TUN enable =', tun_en, 'err =', err)


def cmd_logs(args):
    mapping = {
        'controller': LOG_DIR / 'controller.log',
        'client': LOG_DIR / 'client.log',
        'backup': LOG_DIR / 'backup-mihomo.log',
        'events': EVENTS_FILE,
    }
    path = mapping[args.which]
    lines = tail_lines(path, args.lines)
    if not lines:
        print('(empty or missing: %s)' % path)
        return
    for ln in lines:
        print(ln)


def main():
    parser = argparse.ArgumentParser(description='QWTunnelBackup diagnostics & route controller')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status', help='Show 4-way status summary').set_defaults(func=cmd_status)

    p_mode = sub.add_parser('mode', help='Set override mode (auto|backup|primary)')
    p_mode.add_argument('target', choices=['auto', 'backup', 'primary'])
    p_mode.set_defaults(func=cmd_mode)

    p_cap = sub.add_parser('capture', help='Run 4-way acceptance capture via Clash mixed-port')
    p_cap.add_argument('--url', default='https://www.google.com')
    p_cap.add_argument('--cn-url', default='https://www.baidu.com')
    p_cap.add_argument('--note', default='')
    p_cap.set_defaults(func=cmd_capture)

    sub.add_parser('flush', help='Close all active Clash connections').set_defaults(func=cmd_flush)
    sub.add_parser('doctor', help='Run comprehensive health & configuration checks').set_defaults(func=cmd_doctor)

    p_tun = sub.add_parser('tun-fix', help='Print or apply TUN route-exclude-address workaround for Campus VPN')
    p_tun.add_argument('--apply', action='store_true', help='Execute sudo commands to patch runtime config and restart core')
    p_tun.set_defaults(func=cmd_tun_fix)

    p_logs = sub.add_parser('logs', help='Tail logs')
    p_logs.add_argument('which', nargs='?', default='controller', choices=['controller', 'client', 'backup', 'events'])
    p_logs.add_argument('lines', nargs='?', type=int, default=30)
    p_logs.set_defaults(func=cmd_logs)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
