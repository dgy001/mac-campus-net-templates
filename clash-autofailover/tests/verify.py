#!/usr/bin/env python3
import http.server
import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent


def find_node():
    for cand in [
        os.environ.get('NODE_BIN', ''),
        str(pathlib.Path.home() / '.local/bin/node'),
        '/opt/homebrew/bin/node',
        '/usr/local/bin/node',
    ]:
        if cand and pathlib.Path(cand).is_file():
            return cand
    return 'node'


NODE = find_node()


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def test_syntax():
    print('[1/6] Syntax checks...')
    for js_rel in ['relay/server.js', 'client/client.js', 'clash/Script.js']:
        subprocess.run([NODE, '--check', str(ROOT / js_rel)], check=True)
    for py_rel in ['controller/run.py', 'controller/ctl.py', 'tests/verify.py']:
        subprocess.run([sys.executable, '-m', 'py_compile', str(ROOT / py_rel)], check=True)
    for sh_rel in ['install.sh', 'uninstall.sh']:
        subprocess.run(['bash', '-n', str(ROOT / sh_rel)], check=True)
    print('  PASS: all JS, Python, and Bash syntax checks passed')


def test_clash_script():
    print('[2/6] Testing clash/Script.js...')
    sample_cfg = {
        'proxies': [{'name': 'Node-SG', 'type': 'socks5', 'server': '127.0.0.1', 'port': 1080}],
        'proxy-groups': [
            {'name': 'Proxies', 'type': 'select', 'proxies': ['Node-SG']},
            {'name': 'Google', 'type': 'select', 'proxies': ['Proxies']},
            {'name': 'Bilibili', 'type': 'select', 'proxies': ['DIRECT', 'Node-SG']},
            {'name': 'AdBlock', 'type': 'select', 'proxies': ['REJECT', 'DIRECT']},
        ],
        'dns': {
            'enable': True,
            'enhanced-mode': 'fake-ip',
            'fake-ip-filter': ['*.lan'],
            'nameserver': ['223.5.5.5'],
        },
        'rules': [
            'DOMAIN-SUFFIX,google.com,Google',
            'DOMAIN-SUFFIX,bilibili.com,Bilibili',
            'DOMAIN-SUFFIX,doubleclick.net,AdBlock',
            'GEOIP,CN,DIRECT',
            'MATCH,Proxies',
        ],
    }
    js_test = """
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const cfg = JSON.parse(process.argv[2]);
const ctx = { console };
vm.runInNewContext(code, ctx);
const out1 = ctx.main(JSON.parse(JSON.stringify(cfg)));
const out2 = ctx.main(JSON.parse(JSON.stringify(out1)));
console.log(JSON.stringify(out2));
"""
    res = subprocess.run(
        [NODE, '-e', js_test, str(ROOT / 'clash/Script.js'), json.dumps(sample_cfg)],
        capture_output=True,
        text=True,
        check=True,
    )
    out2 = json.loads(res.stdout)
    by_name = {g['name']: g for g in out2['proxy-groups']}
    assert by_name['QW auto / Google']['type'] == 'select'
    assert by_name['QW auto / Google']['proxies'] == ['Google', 'QW standby (local)']
    assert by_name['QW auto / Bilibili']['proxies'] == ['Bilibili', 'QW relay (local)', 'QW standby (local)']
    assert by_name['QW auto / CN']['proxies'] == ['DIRECT', 'QW relay (local)', 'QW standby (local)']
    assert 'QW auto / AdBlock' not in by_name
    assert 'DOMAIN-SUFFIX,relay.example.com,DIRECT' in out2['rules']
    assert 'GEOIP,CN,QW auto / CN' in out2['rules']
    assert '*.relay.example.com' in out2['dns']['fake-ip-filter']
    assert isinstance(out2['dns']['nameserver-policy']['+.relay.example.com'], list)
    mihomo = pathlib.Path('/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo')
    if mihomo.is_file():
        clash_dir = pathlib.Path.home() / 'Library/Application Support/io.github.clash-verge-rev.clash-verge-rev'
        if (clash_dir / 'Country.mmdb').exists() or (clash_dir / 'geoip.metadb').exists():
            fd, tmp_cfg = tempfile.mkstemp(suffix='.json')
            os.close(fd)
            try:
                pathlib.Path(tmp_cfg).write_text(res.stdout, encoding='utf-8')
                t_res = subprocess.run(
                    [str(mihomo), '-t', '-d', str(clash_dir), '-f', tmp_cfg],
                    capture_output=True,
                    text=True,
                )
                assert t_res.returncode == 0, t_res.stdout + t_res.stderr
                print('  PASS: Script.js assertions + verge-mihomo -t passed')
                return
            finally:
                if os.path.exists(tmp_cfg):
                    os.unlink(tmp_cfg)
    print('  PASS: Script.js unit assertions passed')


class PingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'PONG_THROUGH_TUNNEL'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class Always429Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(429)
        self.end_headers()
        self.wfile.write(b'quota exceeded')

    def do_POST(self):
        self.do_GET()

    def log_message(self, *_args):
        pass


def http_status(url, method='GET', headers=None):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=4) as resp:
            return resp.status, resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', errors='replace')


def test_relay_and_client_loopback():
    print('[3/6] Testing relay/server.js + client/client.js end-to-end loopback + 429 failover...')
    target_port = free_port()
    relay_port = free_port()
    dead_429_port = free_port()
    client_port = free_port()
    secret = 'verify-secret-key-999'

    target_srv = http.server.ThreadingHTTPServer(('127.0.0.1', target_port), PingHandler)
    dead_srv = http.server.ThreadingHTTPServer(('127.0.0.1', dead_429_port), Always429Handler)
    threading.Thread(target=target_srv.serve_forever, daemon=True).start()
    threading.Thread(target=dead_srv.serve_forever, daemon=True).start()

    relay_env = os.environ.copy()
    relay_env['HOST'] = '127.0.0.1'
    relay_env['PORT'] = str(relay_port)
    relay_env['TUNNEL_KEY'] = secret
    relay_proc = subprocess.Popen(
        [NODE, str(ROOT / 'relay/server.js')],
        env=relay_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    fd, tmp_relays = tempfile.mkstemp(suffix='.json')
    os.close(fd)
    client_proc = None
    try:
        for _ in range(25):
            try:
                code, body = http_status('http://127.0.0.1:%d/t/info' % relay_port)
                if code == 200:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise AssertionError('relay/server.js failed to start')

        info = json.loads(body)
        assert info['ok'] is True and info['rev'] == 26 and info['authConfigured'] is True

        c_nokey, _ = http_status('http://127.0.0.1:%d/t/open?target=127.0.0.1:%d' % (relay_port, target_port), method='POST')
        assert c_nokey == 403, 'expected 403 without key, got %s' % c_nokey

        c_badkey, _ = http_status(
            'http://127.0.0.1:%d/t/open?target=127.0.0.1:%d' % (relay_port, target_port),
            method='POST',
            headers={'x-tunnel-key': 'wrong-key'},
        )
        assert c_badkey == 403, 'expected 403 with wrong key, got %s' % c_badkey

        relays_cfg = [
            {'name': 'mock-429', 'url': 'http://127.0.0.1:%d' % dead_429_port, 'key': secret},
            {'name': 'local-auth', 'url': 'http://127.0.0.1:%d' % relay_port, 'key': secret},
        ]
        pathlib.Path(tmp_relays).write_text(json.dumps(relays_cfg), encoding='utf-8')

        client_proc = subprocess.Popen(
            [
                NODE, str(ROOT / 'client/client.js'),
                'proxy', '--listen', '127.0.0.1:%d' % client_port,
                '--relays-file', tmp_relays,
                '--no-bypass',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        time.sleep(1.5)

        c_res = subprocess.run(
            ['curl', '-x', 'http://127.0.0.1:%d' % client_port, '-sS', '--max-time', '8',
             'http://127.0.0.1:%d/ping' % target_port],
            capture_output=True,
            text=True,
            check=True,
        )
        assert c_res.stdout == 'PONG_THROUGH_TUNNEL', 'unexpected tunnel response: %r' % c_res.stdout
        print('  PASS: auth 403, rev=26 tunnel, and 429 multi-relay failover all passed')
    finally:
        if client_proc is not None:
            client_proc.terminate()
            client_proc.wait(timeout=4)
        relay_proc.terminate()
        relay_proc.wait(timeout=4)
        target_srv.shutdown()
        dead_srv.shutdown()
        if os.path.exists(tmp_relays):
            os.unlink(tmp_relays)


def test_controller_helpers():
    print('[4/6] Testing controller/run.py helpers...')
    spec = importlib.util.spec_from_file_location('run_mod', str(ROOT / 'controller/run.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake_scutil = """Connected
Extended Status <dictionary> {
  IPv4 : <dictionary> {
    InterfaceName : utun4
  }
  LastStatusChangeTime : 12/10/2026 08:10:58
  NEStatus : 3
  StartMessage : <dictionary> {
    SessionOptions : <dictionary> {
      configuration : [Interface]
PrivateKey = FAKE_PRIVATE_KEY_NEVER_READ
    }
  }
}
"""
    parsed = mod.parse_scutil_nc_status(fake_scutil)
    assert parsed['status'] == 'Connected'
    assert parsed['interface'] == 'utun4'
    assert parsed['last_change'] == '12/10/2026 08:10:58'
    assert parsed['ne_status'] == '3'
    assert 'FAKE_PRIVATE_KEY' not in json.dumps(parsed)

    sample_nodes = [
        {'name': 'HK Node 1', 'type': 'trojan', 'server': 'hk1.example.com', 'port': 443},
        {'name': 'HK Node 2', 'type': 'trojan', 'server': 'hk2.example.com', 'port': 443},
        {'name': 'SG Node 1', 'type': 'trojan', 'server': 'sg1.example.com', 'port': 443},
        {'name': 'JP Node 1', 'type': 'trojan', 'server': 'jp1.example.com', 'port': 443},
        {'name': 'TW Node 1', 'type': 'trojan', 'server': 'tw1.example.com', 'port': 443},
    ]
    selected = mod.select_backup_nodes(sample_nodes, ['SG', 'JP', 'HK', 'TW'], max_nodes=4)
    assert len(selected) == 4
    assert [n['server'] for n in selected] == [
        'sg1.example.com', 'jp1.example.com', 'hk1.example.com', 'tw1.example.com'
    ]
    assert all(n['dialer-proxy'] == 'QW transport' for n in selected)
    print('  PASS: scutil secret-stripping and multi-region node selection passed')


def test_install_dry_run():
    print('[5/6] Testing install.sh & uninstall.sh --dry-run...')
    subprocess.run(['bash', str(ROOT / 'install.sh'), '--dry-run'], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['bash', str(ROOT / 'uninstall.sh'), '--dry-run'], check=True, stdout=subprocess.DEVNULL)
    print('  PASS: dry-run installers passed')


def test_secret_scan():
    print('[6/6] Scanning project for personal paths, keys, or secrets...')
    forbidden = [
        'int' + 'dgy',
        'RKUCwX' + 'd2HAFV',
        'RW0uvD' + '1Q5QhY',
        'Rt8Dvu' + 'HQhKeA',
        'ewm4' + 'dec8',
        'c48r' + '6u5q',
        'cb2dae' + '1153',
        'node' + 'con.uk',
        'sntp' + '.me',
        'aws-' + 'agent.org',
    ]
    hits = []
    for p in ROOT.rglob('*'):
        if not p.is_file() or '__pycache__' in p.parts:
            continue
        txt = p.read_text(encoding='utf-8', errors='ignore')
        for needle in forbidden:
            if needle in txt:
                hits.append((str(p.relative_to(ROOT)), needle))
    assert not hits, 'Forbidden personal data found: %s' % hits
    print('  PASS: zero personal paths, tokens, or secrets found')


if __name__ == '__main__':
    test_syntax()
    test_clash_script()
    test_relay_and_client_loopback()
    test_controller_helpers()
    test_install_dry_run()
    test_secret_scan()
    print('\nALL VERIFICATION CHECKS PASSED!')
