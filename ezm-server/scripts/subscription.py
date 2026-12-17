#!/usr/bin/env python3
"""Serve an authenticated, dynamically rendered mihomo subscription over HTTPS."""
import fcntl
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
from event_log import event
from service import ROOT, SPECS, command, identity, owned, state_file, stop, user_config_access, write_state
from outbound import atomic_write
from ports import SUBSCRIPTION_PORT, load as load_ports

LIVE = ROOT / 'runtime/certs/config/live/ezm-node'
PROFILES = ('whitelist', 'blacklist')
RULES_URL = 'https://raw.githubusercontent.com/Loyalsoldier/clash-rules/release'


def token(create=False):
    path = ROOT / 'config/subscription.token'
    value = path.read_text().strip() if path.exists() else ''
    if not value and create:
        value = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, (value + '\n').encode(), 0o600)
        user_config_access(path, 0o600)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value):
        raise ValueError('subscription.token 为空或无效；请使用字母、数字、下划线或连字符')
    return value


def documents():
    docs = {}
    for protocol in SPECS:
        doc = json.loads((ROOT / 'runtime' / protocol / 'config.json').read_text())
        if doc['listeners'][0]['type'] != protocol:
            raise ValueError('节点协议不匹配')
        metadata = doc.setdefault('_ezm', {})
        if not metadata.get('server'):
            from configure import certificate_name
            metadata['server'] = certificate_name()
        metadata.setdefault('tls-name', metadata['server'])
        docs[protocol] = doc
    return docs


def server_address(docs):
    from configure import host
    addresses = {doc.get('_ezm', {}).get('server') for doc in docs.values()}
    if len(addresses) != 1 or not next(iter(addresses)):
        raise ValueError('节点服务器地址不一致或缺失')
    return host(addresses.pop())


def settings(create=False):
    port = load_ports(write_defaults=create)['subscription']
    docs = documents()
    address = server_address(docs)
    # A custom TLS name may differ from the node IP; HTTPS must use the
    # certificate identity, while listening still follows the server IP family.
    names = {doc['_ezm']['tls-name'] for doc in docs.values()}
    if len(names) != 1:
        raise ValueError('节点证书名称不一致')
    tls_name = names.pop()
    secret = token(create)
    listen = '::' if ':' in address else '0.0.0.0'
    fingerprint = hashlib.sha256(f'{listen}:{port}:{secret}'.encode())
    for name in ('subscription.py', 'configure.py'):
        fingerprint.update((Path(__file__).resolve().parent / name).read_bytes())
    signature = fingerprint.hexdigest()
    endpoint = '[' + tls_name + ']' if ':' in tls_name else tls_name
    authority = endpoint if port == 443 else f'{endpoint}:{port}'
    base = f'https://{authority}/{secret}'
    return {'port': port, 'listen': listen, 'token': secret, 'signature': signature,
            'urls': {profile: base + f'/{profile}.yaml' for profile in PROFILES}}


def proxy(protocol, doc):
    from configure import node_link
    listener = doc['listeners'][0]
    node = {'name': protocol, 'type': 'ss' if protocol == 'shadowsocks' else protocol,
            'server': doc['_ezm']['server'], 'port': listener['port'], 'udp': True}
    if protocol in ('vless', 'vmess'):
        user = listener['users'][0]
        node.update(uuid=user['uuid'], network='tcp', tls=True)
        if protocol == 'vmess':
            node.update(alterId=user.get('alterId', 0), cipher='auto')
        else:
            node['encryption'] = 'none'
            if listener.get('reality-config'):
                params = parse_qs(urlsplit(node_link(protocol, doc)).query)
                node.update(flow=user['flow'], servername=params['sni'][0],
                            **{'client-fingerprint': 'chrome', 'reality-opts': {
                                'public-key': params['pbk'][0], 'short-id': params['sid'][0]}})
            else:
                node['servername'] = doc['_ezm']['tls-name']
        if protocol == 'vmess':
            node['servername'] = doc['_ezm']['tls-name']
    elif protocol == 'shadowsocks':
        node.update(cipher=listener['cipher'], password=listener['password'])
    elif protocol == 'trojan':
        node.update(password=listener['users'][0]['password'], network='tcp')
    elif protocol == 'tuic':
        uid, password = next(iter(listener['users'].items()))
        node.update(uuid=uid, password=password, **{'congestion-controller': listener.get('congestion-controller', 'cubic')})
    else:
        node['password'] = next(iter(listener['users'].values()))
        if protocol == 'hysteria2':
            node.update(obfs=listener['obfs'], **{'obfs-password': listener['obfs-password']})
    if protocol not in ('vless', 'vmess', 'shadowsocks'):
        node['sni'] = doc['_ezm']['tls-name']
    if listener.get('alpn'):
        node['alpn'] = listener['alpn']
    return node


def client_config(docs, profile='whitelist'):
    if profile not in PROFILES:
        raise ValueError('未知订阅分流模式')
    nodes = [proxy(p, docs[p]) for p in SPECS]
    group = {'name': '节点选择', 'type': 'select', 'proxies': ['DIRECT', 'REJECT', *SPECS]}
    # Keep the upstream whitelist/blacklist rule order; only PROXY is renamed.
    sets = {'applications': 'classical', 'private': 'domain', 'reject': 'domain'}
    rules = ['RULE-SET,applications,DIRECT',
             'DOMAIN,clash.razord.top,DIRECT', 'DOMAIN,yacd.haishan.me,DIRECT',
             'RULE-SET,private,DIRECT', 'RULE-SET,reject,REJECT']
    local_dns = ['https://dns.alidns.com/dns-query', 'https://doh.pub/dns-query']
    proxy_dns = ['https://1.1.1.1/dns-query#节点选择', 'https://8.8.8.8/dns-query#节点选择']
    policy = {'rule-set:private': ['system']}
    if profile == 'whitelist':
        sets.update(icloud='domain', apple='domain', google='domain', proxy='domain',
                    direct='domain', lancidr='ipcidr', cncidr='ipcidr', telegramcidr='ipcidr')
        rules += ['RULE-SET,icloud,DIRECT', 'RULE-SET,apple,DIRECT',
                  'RULE-SET,google,节点选择', 'RULE-SET,proxy,节点选择',
                  'RULE-SET,direct,DIRECT', 'RULE-SET,lancidr,DIRECT',
                  'RULE-SET,cncidr,DIRECT', 'RULE-SET,telegramcidr,节点选择',
                  'GEOIP,LAN,DIRECT', 'GEOIP,CN,DIRECT', 'MATCH,节点选择']
        nameservers = proxy_dns
        for name in ('icloud', 'apple', 'direct'):
            policy['rule-set:' + name] = local_dns
    else:
        sets.update({'tld-not-cn': 'domain', 'gfw': 'domain', 'telegramcidr': 'ipcidr'})
        rules += ['RULE-SET,tld-not-cn,节点选择', 'RULE-SET,gfw,节点选择',
                  'RULE-SET,telegramcidr,节点选择', 'MATCH,DIRECT']
        nameservers = local_dns
        for name in ('tld-not-cn', 'gfw'):
            policy['rule-set:' + name] = proxy_dns
    providers = {name: {'type': 'http', 'behavior': behavior, 'format': 'yaml',
                       'url': f'{RULES_URL}/{name}.txt', 'path': f'./rulesets/{name}.yaml',
                       'interval': 86400, 'proxy': '节点选择'}
                 for name, behavior in sets.items()}
    return {'mixed-port': 10808, 'bind-address': '127.0.0.1', 'allow-lan': False,
            'mode': 'rule', 'log-level': 'warning', 'profile': {'store-selected': True},
            'dns': {'enable': True, 'enhanced-mode': 'redir-host',
                    'default-nameserver': ['223.5.5.5', '119.29.29.29'],
                    'proxy-server-nameserver': local_dns, 'direct-nameserver': local_dns,
                    'nameserver': nameservers, 'nameserver-policy': policy},
            'proxies': nodes, 'proxy-groups': [group], 'rule-providers': providers, 'rules': rules}


def render(docs, profile='whitelist'):
    # JSON flow values are valid YAML; no third-party YAML parser is needed.
    lines = []
    for key, value in client_config(docs, profile).items():
        if isinstance(value, list):
            lines.append(key + ':')
            lines += ['  - ' + json.dumps(item, ensure_ascii=False) for item in value]
        else:
            lines.append(key + ': ' + json.dumps(value, ensure_ascii=False))
    return ('\n'.join(lines) + '\n').encode()


def validate():
    docs = documents()
    # Check the exported client config with the bundled core, without listeners.
    with tempfile.TemporaryDirectory(dir=ROOT / 'runtime') as folder:
        # Offline GEOIP syntax validation uses a minimal CN protobuf database
        # containing 127.0.0.1/32, only inside this temporary directory.
        (Path(folder) / 'geoip.dat').write_bytes(bytes.fromhex('0a0e0a02434e12080a047f0000011020'))
        for profile in PROFILES:
            # Validate locally: server startup must not need client-side rule
            # downloads or a working connection back through its own nodes.
            for provider in client_config(docs, profile)['rule-providers'].values():
                cached = Path(folder) / provider['path']
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text('payload: []\n')
            path = Path(folder) / f'{profile}.yaml'
            path.write_bytes(b'geodata-mode: true\n' + render(docs, profile))
            result = subprocess.run([str(ROOT / 'bin/mihomo_1.19.33'), '-t', '-d', folder, '-f', str(path)],
                                    capture_output=True, timeout=15)
            if result.returncode:
                raise ValueError(f'{profile} 订阅客户端配置未通过 mihomo 校验')


def context():
    result = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    result.minimum_version = ssl.TLSVersion.TLSv1_2
    result.load_cert_chain(LIVE / 'fullchain.pem', LIVE / 'privkey.pem')
    return result


def check_port(port, listen):
    # Detect conflicts before rebuilding nodes, including a previous live port.
    for protocol in SPECS:
        try:
            doc = json.loads((ROOT / 'runtime' / protocol / 'config.json').read_text())
            if doc['listeners'][0]['port'] == port:
                raise ValueError('订阅端口与已部署节点端口冲突')
        except (OSError, json.JSONDecodeError, KeyError, TypeError, IndexError):
            continue
    pid = owned('subscription')
    if pid:
        saved = json.loads(state_file('subscription').read_text())
        if saved.get('port') == port and saved.get('listen') == listen:
            return
    family = socket.AF_INET6 if ':' in listen else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((listen, port))
        except OSError as error:
            raise ValueError(f'订阅 TCP 端口 {port} 不可用，请检查监听占用或绑定权限') from error


def preflight(options):
    check_port(options['port'], options['listen'])


def start():
    options = settings(create=True)
    validate()
    context()
    preflight(options)
    pid = owned('subscription')
    if pid:
        saved = json.loads(state_file('subscription').read_text())
        if saved.get('signature') == options['signature']:
            print('subscription: 已运行')
            return
        stop('subscription')
    home = ROOT / 'runtime/subscription'
    home.mkdir(parents=True, exist_ok=True)
    (ROOT / 'log').mkdir(parents=True, exist_ok=True)
    with (ROOT / 'log/subscription.log').open('ab') as log:
        child = subprocess.Popen(command('subscription'), cwd=ROOT, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True, umask=0o077)
    try:
        for _ in range(100):
            if child.poll() is not None:
                raise ValueError('订阅服务启动失败，请查看 log/subscription.log')
            if owned('subscription') == child.pid:
                print('subscription: 已启动')
                return
            time.sleep(.05)
        raise ValueError('订阅服务启动超时')
    except BaseException:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        raise


def status():
    try:
        pid = owned('subscription', report_permission=True)
        print(f'subscription: {"运行中" if pid else "未运行"}；端口 {SUBSCRIPTION_PORT}；TCP/HTTPS')
    except PermissionError:
        print('subscription: 无法确认状态（需 sudo 查看）')


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, options):
        self.options = options
        self.tls = context()
        self.tls_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(32)
        self.address_family = socket.AF_INET6 if ':' in options['listen'] else socket.AF_INET
        super().__init__((options['listen'], options['port']), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def finish_request(self, request, client_address):
        request.settimeout(10)
        # Certificate renewal holds this inode exclusively. Keep the previous
        # context during renewal; refresh only while a complete pair is stable.
        fd = os.open(ROOT, os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                with self.tls_lock:
                    try:
                        self.tls = context()
                    except (OSError, ssl.SSLError):
                        pass
        finally:
            os.close(fd)
        try:
            with self.tls.wrap_socket(request, server_side=True) as connection:
                Handler(connection, client_address, self)
        except (OSError, ssl.SSLError):
            request.close()

    def handle_error(self, request, client_address):
        # Never log request paths or tokens, including malformed requests.
        event('订阅请求处理失败', file=sys.stderr, flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'ezm-subscription'
    sys_version = ''

    def log_message(self, *_):
        pass

    def respond(self, code, data=b'', filename=None):
        self.send_response(code)
        self.send_header('Content-Type', 'application/yaml; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if code == 200 and filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def do_GET(self):
        routes = {f'{profile}.yaml': profile for profile in PROFILES}
        matched = None
        for filename, profile in routes.items():
            expected = '/' + self.server.options['token'] + '/' + filename
            if hmac.compare_digest(self.path.encode(), expected.encode()):
                matched = (filename, profile)
        if matched is None:
            self.respond(404)
            return
        filename, profile = matched
        # Readers never see partial multi-node publication during start/rebuild.
        try:
            with (ROOT / 'runtime/manage.lock').open('a+') as lock:
                deadline = time.monotonic() + 2
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.respond(503)
                            return
                        time.sleep(.02)
                data = render(documents(), profile)
        except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration, subprocess.SubprocessError):
            self.respond(503)
            return
        self.respond(200, data, filename)

    do_HEAD = do_GET


def run():
    options = settings()
    with Server(options) as server:
        write_state(state_file('subscription'), {'pid': os.getpid(), 'start': identity(os.getpid()),
                    'port': options['port'], 'listen': options['listen'], 'signature': options['signature']})
        # Default SIGTERM exits immediately; the parent owns PID cleanup.
        server.serve_forever(poll_interval=.2)


if __name__ == '__main__':
    try:
        action = sys.argv[1]
        if action == 'run':
            run()
        elif action == 'start':
            start()
        elif action == 'stop':
            stop('subscription')
        elif action == 'status':
            status()
        elif action == 'preflight':
            preflight(settings(create=True))
        else:
            raise ValueError('未知订阅管理命令')
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError) as error:
        # Avoid rendering configuration contents (including tokens/passwords).
        event('订阅操作失败：' + str(error), file=sys.stderr)
        sys.exit(1)
