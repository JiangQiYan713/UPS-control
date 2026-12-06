"""Build enrolled node packages and publish signed node-agent updates."""
import base64
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
import uuid
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

import plan

UPDATE_FILE = Path('node-updates/current.json')
UPDATE_TOKEN = Path('node-updates/access-token')
SIGNING_KEY = Path('shutdown/node-update-signing')
NAMESPACE = 'nutdash-node-v1'
SCRIPT_NAMESPACE = 'nutdash-node-script-v1'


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


def sign_message(data, message, namespace):
    key = data / SIGNING_KEY
    _, finger = keypair(key, 'nutdash-node-updates')
    content = json.dumps(message).encode('ascii')
    signature = subprocess.check_output(['ssh-keygen', '-Y', 'sign', '-f', str(key), '-n', namespace],
                                        input=content, stderr=subprocess.DEVNULL, timeout=10)
    envelope = json.dumps({'signed': base64.b64encode(content).decode('ascii'), 'signature': signature.decode('ascii')})
    return envelope.encode('ascii'), finger


def sign_runner(package, data):
    payload = (package / 'node/actions.py').read_bytes()
    match = re.search(rb"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$", payload, re.MULTILINE)
    if not match:
        raise ValueError('节点执行器没有合法版本号')
    version = match[1].decode('ascii')
    envelope, finger = sign_message(data, {'version': version, 'runner': base64.b64encode(payload).decode('ascii')}, NAMESPACE)
    return envelope, version, finger


def publish(package, data):
    update_token(data)
    envelope, version, finger = sign_runner(package, data)
    atomic_write(data / UPDATE_FILE, envelope)
    print('已签发节点版本 {}。签名公钥指纹：{}。'.format(version, finger))
    return 0


def default_update_url(data):
    config = data / 'config/run.conf'
    settings = dict(line.split('=', 1) for line in config.read_text().splitlines() if '=' in line) if config.is_file() else {}
    web_config = config.with_name('web.json')
    if web_config.is_file():
        web = json.loads(web_config.read_text(encoding='utf-8'))
        if not isinstance(web, dict) or web.get('mode') not in ('http', 'https'):
            raise ValueError('监控机 config/web.json 无效，请先检查面板配置')
        scheme, host, port = web['mode'], web.get('host', ''), str(web.get('port', ''))
    else:
        scheme = 'https' if settings.get('TLS') == '1' else 'http'
        host, port = settings.get('HOST', ''), settings.get('PORT', '')
    if not isinstance(host, str):
        raise ValueError('监控机面板 host 无效')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', host) or host in ('localhost', '0.0.0.0') or host.startswith('127.'):
        return None
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        return None
    return '{}://{}:{}'.format(scheme, host, port)


def archive_path(data, node):
    return data / 'node-export' / 'UPS-Node-{}-{}.zip'.format(node['platform'], node['node_id'])


def archive_settings(output):
    if not output.exists():
        return {}
    try:
        with ZipFile(output) as archive:
            return json.loads(archive.read('node.json'))
    except (BadZipFile, KeyError, ValueError) as exc:
        raise ValueError('原 ZIP 已损坏，请先移走并重新打包：' + str(output)) from exc


def bundle_options(data, args, prior):
    endpoint = '/node-updates/current.json'
    if args.offline:
        base = ''
    elif args.update_url:
        base = args.update_url.rstrip('/')
    elif 'updates_url' in prior and not prior.get('updates_auto') and not getattr(args, 'refresh_update_url', False):
        base = (prior['updates_url'] or '')[:-len(endpoint)]
    else:
        base = default_update_url(data) or ''
    if base:
        parsed = urlsplit(base)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path:
            raise ValueError('--update-url 必须是节点可达的面板基址，例如 https://ups.example.org:8765')
    ssh_source = str(ipaddress.ip_address(args.ssh_source)) if args.ssh_source else prior.get('ssh_source')
    auto = not args.offline and not args.update_url and (getattr(args, 'refresh_update_url', False)
            or prior.get('updates_auto', 'updates_url' not in prior))
    if getattr(args, 'refresh_update_url', False) and not base:
        raise ValueError('面板使用通配或本机监听地址，请用 --update-url 提供节点可访问的地址')
    return (base + endpoint if base else None), ssh_source, auto


def build_bundle(package, data, node, args, *, legacy=None):
    output = archive_path(data, node)
    source, ssh_source, auto = bundle_options(data, args, archive_settings(output))
    public, fingerprint = keypair(data / plan.KEY_RELATIVE, 'ups-control')
    signing_pub, signing_fingerprint = keypair(data / SIGNING_KEY, 'nutdash-node-updates')
    bundle_cfg = dict(node, monitor_key=public, monitor_fingerprint=fingerprint, signing_key=signing_pub,
                      signing_fingerprint=signing_fingerprint, updates_url=source, updates_auto=auto, ssh_source=ssh_source)
    if legacy is not None:
        bundle_cfg.update(legacy_bat=legacy['bat'], legacy_foreground=legacy['foreground'])
    if source and source.startswith('https://'):
        bundle_cfg['updates_token'] = update_token(data)
    if source and not (data / UPDATE_FILE).exists():
        publish(package, data)
    output.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(output.parent)) as temp:
        bundle = Path(temp) / 'node.zip'
        with ZipFile(bundle, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('node.json', json.dumps(bundle_cfg, ensure_ascii=False, indent=2).encode('utf-8'))
            for filename in ('manage.py', 'actions.py', 'README.md'):
                archive.write(package / 'node' / filename, filename)
            if node['platform'] != 'win':
                exam = 'safe_shutdown.exam.sh'
                archive.write(package / 'node' / exam, exam)
            certificate = data / 'config/tls.crt'
            if source and source.startswith('https://') and certificate.is_file():
                archive.write(certificate, 'updates-ca.crt')
        bundle.chmod(0o600)
        os.replace(bundle, output)
    return output, source


def validated_plan(data, raw):
    path = data / plan.CONFIG_RELATIVE
    content = (json.dumps(raw, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(path.parent)) as temp:
        candidate = Path(temp) / path.name
        candidate.write_bytes(content)
        plan.load_config(data, path=candidate)
    return content


def print_bundle(output, source, node, *, legacy=False):
    print('部署包：' + str(output), flush=True)
    print('请解压到节点上仅管理员可写的临时目录。')
    if legacy:
        print('Windows：管理员终端执行 py -3 manage.py install --adopt-legacy')
        print('节点安装成功后，在监控机执行 nutdash device activate "{}"，再执行 nutdash reload。'.format(node['name']))
    else:
        print('Windows：py -3 manage.py install' if node['platform'] == 'win' else 'Linux/NAS：sudo python3 manage.py install')
    if source is None:
        print('本包离线部署。要启用定期更新，请使用 --update-url 指定节点可达的地址。')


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
    node = dict(name=args.name, ip=ip, user=user, port=args.port, node_id=uuid.uuid4().hex, platform=args.platform)
    raw = json.loads(config_path.read_text(encoding='utf-8')) if current['configured'] else {'mode': 'dry-run'}
    raw.setdefault('devices', []).append(node)
    content = validated_plan(data, raw)
    output, source = build_bundle(package, data, node, args)
    try:
        atomic_write(config_path, content)
    except OSError:
        output.unlink()
        raise
    print('已注册「{}」。'.format(args.name))
    print_bundle(output, source, node)
    print('检查连接：sudo nutdash device check "{}"。监控服务重新加载后读取新节点。'.format(args.name))
    return 0


def legacy_identity(device):
    return uuid.uuid5(uuid.NAMESPACE_URL, 'nutdash:legacy-win:' + device['ip']).hex


def windows_bat_path(value):
    path = PureWindowsPath(value)
    if (not path.is_absolute() or not re.fullmatch(r'[A-Za-z]:', path.drive) or '..' in path.parts
            or any(re.search(r'[<>:"|?*\x00-\x1f]', part) for part in path.parts[1:])):
        raise ValueError('旧 BAT 必须配置 Windows 本地盘符的绝对路径')
    return path


def push_bundle(data, device, output):
    folder = windows_bat_path(device['bat']).parent
    if not shutil.which('sftp'):
        raise ValueError('监控机未安装 sftp，请手动拷贝上面生成的 ZIP')
    name = output.stem + '-' + uuid.uuid4().hex[:12] + '.zip'
    destination = '/' + (folder / name).as_posix()
    pending = destination + '.part'
    batch = 'put "{}" "{}"\nrename "{}" "{}"\n'.format(output.name, pending, pending, destination)
    host = ipaddress.ip_address(device['ip'])
    target = '[{}]'.format(host) if host.version == 6 else str(host)
    command = ['sftp', '-b', '-', '-P', str(device['port']), *plan.ssh_options(data, 'yes'),
               device['user'] + '@' + target]
    try:
        result = subprocess.run(command, input=batch.encode('utf-8'), cwd=output.parent,
                                capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise ValueError('SFTP 传送超时，本地 ZIP 已保留') from None
    if result.returncode:
        raise ValueError('SFTP 未成功，本地 ZIP 已保留。请检查 SSH 主机密钥及目录权限：'
                         + plan.decode(result.stderr).strip()[-500:])
    print('已上传到节点：' + str(folder / name))


def repackage(package, data, device, args):
    legacy = 'node_id' not in device
    if args.push and not legacy:
        raise ValueError('已受管节点的受限 SSH 密钥不能传文件。请手动拷贝部署包，或使用签名更新')
    node = {key: device[key] for key in ('name', 'ip', 'user', 'port')}
    if legacy:
        windows_bat_path(device['bat'])
        node.update(node_id=legacy_identity(device), platform='win')
    else:
        node.update(node_id=device['node_id'], platform=device['platform'])
    output, source = build_bundle(package, data, node, args, legacy=device if legacy else None)
    print_bundle(output, source, node, legacy=legacy)
    if legacy and device['foreground']:
        print('原条目启用了桌面前台模式。验证 BAT 可在 SYSTEM 后台运行后，安装和切换时均须加 --allow-background。')
    if args.push:
        push_bundle(data, device, output)
    return 0


def activate(data, device, allow_background):
    if 'node_id' in device:
        print('该节点已处于受管模式。')
        return 0
    if device['foreground'] and not allow_background:
        raise ValueError('原 BAT 在桌面前台运行，受管模式会改用 SYSTEM 后台。确认脚本可后台运行后再加 --allow-background')
    node = dict(device, node_id=legacy_identity(device), platform='win')
    prior = archive_settings(archive_path(data, node))
    expected = {key: node[key] for key in ('name', 'ip', 'user', 'port', 'node_id', 'platform')}
    expected.update(legacy_bat=device['bat'], legacy_foreground=device['foreground'])
    if any(prior.get(key) != value for key, value in expected.items()):
        raise ValueError('找不到与当前配置匹配的迁移包，请先运行 device repackage')
    rc, detail = plan.check_device(data, node)
    prefix = 'NUTDASH_OK ' + node['node_id'] + ' '
    reply = next((line[len(prefix):].partition(' ')[2] for line in detail.splitlines() if line.startswith(prefix)), '')
    script = 'safe_shutdown' + PureWindowsPath(device['bat']).suffix.lower()
    if rc or PureWindowsPath(reply).name.lower() != script:
        raise ValueError('未确认节点已接入并读取旧 BAT 的副本，原配置仍保留。节点回复：' + detail)
    path = data / plan.CONFIG_RELATIVE
    raw = json.loads(path.read_text(encoding='utf-8'))
    if device not in plan.load_config(data)['devices']:
        raise ValueError('节点配置已变化，请重新检查后再切换')
    record = next(row for row in raw['devices'] if row['name'] == device['name'])
    record.update(node_id=node['node_id'], platform='win')
    atomic_write(path, validated_plan(data, raw))
    print('已原地切换「{}」。请执行 sudo nutdash reload。'.format(device['name']))
    return 0
