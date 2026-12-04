"""Build enrolled node packages and publish signed node-agent updates."""
import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
import uuid
from zipfile import ZIP_DEFLATED, ZipFile

import plan

UPDATE_FILE = Path('node-updates/current.json')
UPDATE_TOKEN = Path('node-updates/access-token')
SIGNING_KEY = Path('shutdown/node-update-signing')
NAMESPACE = 'nutdash-node-v1'


def keypair(path, label):
    public = path.with_suffix(path.suffix + '.pub')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or public.is_symlink():
        raise ValueError('SSH 密钥不能是符号链接：' + str(path))
    if not path.exists() and not public.exists():
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', label, '-f', str(path)], check=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as key_file:
        info = os.fstat(key_file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise ValueError('SSH 私钥必须是当前服务账号拥有的普通文件：' + str(path))
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(key_file.fileno(), 0o600)
            print('已将本机 SSH 私钥权限收紧为 0600：' + str(path))
    derived = subprocess.check_output(['ssh-keygen', '-y', '-f', str(path)], stdin=subprocess.DEVNULL, text=True)
    supplied = public.read_text(encoding='ascii').strip().split()
    if len(supplied) < 2 or derived.split()[:2] != supplied[:2] or supplied[0] != 'ssh-ed25519':
        raise ValueError('SSH 私钥与公钥文件不匹配：' + str(public))
    fingerprint = subprocess.check_output(['ssh-keygen', '-lf', str(public)], text=True).split()[1]
    return ' '.join(supplied[:2]), fingerprint


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def update_token(data):
    path = data / UPDATE_TOKEN
    if not path.exists():
        atomic_write(path, secrets.token_urlsafe(32).encode('ascii'))
    return path.read_text(encoding='ascii')


def publish(package, data):
    payload = (package / 'node/actions.py').read_bytes()
    match = re.search(rb"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$", payload, re.MULTILINE)
    if not match:
        raise ValueError('节点执行器没有合法版本号')
    key = data / SIGNING_KEY
    update_token(data)
    _, finger = keypair(key, 'nutdash-node-updates')
    message = json.dumps({'version': match[1].decode('ascii'), 'runner': base64.b64encode(payload).decode('ascii')}).encode('ascii')
    signature = subprocess.check_output(['ssh-keygen', '-Y', 'sign', '-f', str(key), '-n', NAMESPACE],
                                        input=message, stderr=subprocess.DEVNULL)
    envelope = json.dumps({'signed': base64.b64encode(message).decode('ascii'), 'signature': signature.decode('ascii')})
    atomic_write(data / UPDATE_FILE, envelope.encode('ascii'))
    print('已签发节点版本 {}。签名公钥指纹：{}。'.format(match[1].decode('ascii'), finger))
    return 0


def default_update_url(data):
    config = data / 'config/run.conf'
    if not config.is_file():
        return None
    settings = dict(line.split('=', 1) for line in config.read_text().splitlines() if '=' in line)
    host = settings.get('HOST', '')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', host) or host in ('localhost', '0.0.0.0') or host.startswith('127.'):
        return None
    port = settings.get('PORT', '')
    if not port.isdigit():
        return None
    return '{}://{}:{}'.format('https' if settings.get('TLS') == '1' else 'http', host, port)


def create(package, data, args):
    config_path = data / plan.CONFIG_RELATIVE
    current = plan.load_config(data)
    if any(d['name'] == args.name for d in current['devices']):
        raise ValueError('节点名称已存在：' + args.name)
    ip = str(ipaddress.ip_address(args.ip or input('节点固定 IP：').strip()))
    default_user = 'Administrator' if args.platform == 'win' else 'root'
    user = args.user
    if user is None and args.platform == 'win' and not args.ip:
        user = input('节点 SSH 管理员账号 [{}]：'.format(default_user)).strip()
    user = user or default_user
    if args.platform != 'win' and user != 'root':
        raise ValueError('当前 Linux/NAS 节点包固定使用 root 的受限公钥入口')
    base = '' if args.offline else (args.update_url or default_update_url(data) or '').rstrip('/')
    if base:
        parsed = urlsplit(base)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path:
            raise ValueError('--update-url 必须是节点可达的面板基址，例如 https://ups.example.org:8765')
        source = base + '/node-updates/current.json'
    else:
        source = None
    node = dict(name=args.name, ip=ip, user=user, port=args.port, node_id=uuid.uuid4().hex, platform=args.platform)
    # Preserve user-defined fields and existing devices while validating the candidate before committing it.
    raw = json.loads(config_path.read_text(encoding='utf-8')) if current['configured'] else {'mode': 'dry-run'}
    raw.setdefault('devices', []).append(node)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(config_path.parent)) as temp:
        candidate = Path(temp) / 'shutdown.json'
        candidate.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        plan.load_config(data, path=candidate)
    public, fingerprint = keypair(data / plan.KEY_RELATIVE, 'ups-control')
    signing_pub, signing_fingerprint = keypair(data / SIGNING_KEY, 'nutdash-node-updates')
    bundle_cfg = dict(node, monitor_key=public, monitor_fingerprint=fingerprint, signing_key=signing_pub,
                      signing_fingerprint=signing_fingerprint, updates_url=source,
                      ssh_source=str(ipaddress.ip_address(args.ssh_source)) if args.ssh_source else None)
    if source and source.startswith('https://'):
        bundle_cfg['updates_token'] = update_token(data)
    if source and not (data / UPDATE_FILE).exists():
        publish(package, data)
    export = data / 'node-export'
    export.mkdir(exist_ok=True)
    output = export / ('UPS-Node-{}-{}.zip'.format(args.platform, node['node_id']))
    with tempfile.TemporaryDirectory(dir=str(export)) as temp:
        bundle = Path(temp) / 'node.zip'
        with ZipFile(bundle, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('node.json', json.dumps(bundle_cfg, ensure_ascii=False, indent=2).encode('utf-8'))
            for filename in ('manage.py', 'actions.py', 'README.md'):
                archive.write(package / 'node' / filename, filename)
            if args.platform != 'win':
                exam = 'safe_shutdown.exam.sh'
                archive.write(package / 'node' / exam, exam)
            certificate = data / 'config/tls.crt'
            if source and source.startswith('https://') and certificate.is_file():
                archive.write(certificate, 'updates-ca.crt')
        os.replace(bundle, output)
    try:
        atomic_write(config_path, (json.dumps(raw, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))
    except OSError:
        output.unlink()
        raise
    print('已注册「{}」。部署包：{}'.format(args.name, output))
    print('请把 ZIP 拷到该节点，解压到一个仅管理员可写的临时目录。')
    print('Windows：py -3 manage.py install' if args.platform == 'win' else 'Linux/NAS：sudo python3 manage.py install')
    if source is None:
        print('本包离线部署。要启用定期更新，请使用 --update-url 指定节点可达的地址。')
    print('检查连接：sudo nutdash device check "{}"。监控服务重新加载后读取新节点。'.format(args.name))
    return 0
