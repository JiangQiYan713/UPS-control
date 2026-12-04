#!/usr/bin/env python3
"""Local provisioning and signed updates for registered UPS Control nodes."""
import argparse
import ast
import base64
from contextlib import contextmanager
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
from urllib.request import Request, HTTPRedirectHandler, HTTPSHandler, build_opener, urlopen

WINDOWS = os.name == 'nt'
HOME = Path(os.environ.get('SystemDrive', 'C:') + '/UPS-Node' if WINDOWS else '/opt/ups-node')
SOURCE = Path(__file__).resolve().parent
NAMESPACE = 'nutdash-node-v1'
LIMIT = 1024 * 1024


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def atomic(path, content, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            pending.chmod(mode)
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


@contextmanager
def lock(name):
    with (HOME / name).open('a+b') as file:
        if WINDOWS:
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def config_at(root):
    cfg = json.loads((root / 'node.json').read_text(encoding='utf-8'))
    if not re.fullmatch(r'[a-f0-9]{32}', cfg['node_id']) or cfg['platform'] not in ('win', 'linux', 'nas'):
        raise ValueError('节点标识或平台无效')
    if (cfg['platform'] == 'win') != WINDOWS:
        raise ValueError('部署包平台与本机不符')
    return cfg


def task_name(cfg, kind):
    return 'UPS-Control-{}-{}'.format(kind, cfg['node_id'])


def key_file():
    parent = Path(os.environ['ProgramData']) / 'ssh' if WINDOWS else Path('/root/.ssh')
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = parent / ('administrators_authorized_keys' if WINDOWS else 'authorized_keys')
    if parent.is_symlink() or path.is_symlink():
        raise ValueError('SSH 授权路径不能是符号链接')
    return path


def key_parts(key):
    if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]+={0,2}', key):
        raise ValueError('公钥格式无效')
    return key.split()[1]


def fingerprint(key):
    import hashlib
    body = base64.b64decode(key_parts(key), validate=True)
    return 'SHA256:' + base64.b64encode(hashlib.sha256(body).digest()).decode('ascii').rstrip('=')


def change_key(cfg, add):
    key = cfg['monitor_key']
    identity = key_parts(key)
    marker = 'nutdash-node:' + cfg['node_id']
    path = key_file()
    old = path.read_bytes() if path.exists() else b''
    key_id, end = identity.encode('ascii'), marker.encode('ascii')
    def managed(line):
        fields = line.split()
        return bool(fields and key_id in fields and fields[-1] == end)
    lines = old.splitlines(keepends=True)
    others = [line for line in lines if not managed(line)]
    if add and any(key_id in line.split() for line in others):
        raise ValueError('此授权文件已有同一公钥，请先处理原授权后再安装')
    if add:
        options = 'restrict,command="{}"'.format(str(HOME / 'dispatch.cmd') if WINDOWS else str(HOME / 'dispatch'))
        if cfg.get('ssh_source'):
            options += ',from="{}"'.format(ipaddress.ip_address(cfg['ssh_source']))
        retained = b''.join(others)
        if retained and retained[-1:] != b'\n':
            retained += b'\n'
        content = retained + ('{} {} {}\n'.format(options, key, marker)).encode('ascii')
    else:
        content = b''.join(others)
    if content != old:
        atomic(path, content)
    if WINDOWS and path.exists():
        run('icacls', str(path), '/inheritance:r', '/grant:r', '*S-1-5-18:F', '*S-1-5-32-544:F')


def script(path, args):
    if WINDOWS:
        exe = sys.executable
        if any(c in exe for c in ('"', '%', '\r', '\n')):
            raise ValueError('Python 路径含 Windows 命令批处理特殊字符')
        atomic(path, ('@echo off\r\n"{}" {}\r\n'.format(exe, args)).encode('utf-8'))
    else:
        atomic(path, ('#!/bin/sh\nexec /usr/bin/python3 {}\n'.format(args)).encode('ascii'), 0o700)


def require_node_ip(cfg):
    expected = ipaddress.ip_address(cfg['ip'])
    if WINDOWS:
        output = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive',
                                          '-Command', 'Get-NetIPAddress | Select-Object -ExpandProperty IPAddress'],
                                         text=True)
        addresses = output.split()
    else:
        output = subprocess.check_output(['ip', '-o', 'address', 'show'], text=True)
        addresses = re.findall(r'\binet6?\s+(\S+)/\d+', output)
    if str(expected) not in {str(ipaddress.ip_address(address.split('%')[0])) for address in addresses}:
        raise ValueError('本机没有该部署包登记的 IP 地址：' + str(expected))


def install(enable_updates):
    cfg = config_at(SOURCE)
    require_node_ip(cfg)
    if fingerprint(cfg['monitor_key']) != cfg['monitor_fingerprint'] or fingerprint(cfg['signing_key']) != cfg['signing_fingerprint']:
        raise ValueError('监控机公钥与记录的指纹不匹配')
    if HOME.is_symlink():
        raise ValueError('节点安装目录不能是符号链接')
    if (HOME / 'node.json').exists() and config_at(HOME)['node_id'] != cfg['node_id']:
        raise ValueError('此设备已登记其他节点标识，请使用原节点包或由管理员撤销并移走旧安装目录')
    HOME.mkdir(mode=0o700, exist_ok=True)
    if WINDOWS:
        run('icacls', str(HOME), '/inheritance:r', '/grant:r', '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F')
    else:
        HOME.chmod(0o700)
    with lock('install.lock'):
        for filename in ('node.json', 'manage.py', 'actions.py', 'updates-ca.crt'):
            origin = SOURCE / filename
            target = HOME / filename
            if origin == target or not origin.is_file():
                continue
            if filename == 'actions.py' and target.is_file() and runner_version(target.read_bytes()) >= runner_version(origin.read_bytes()):
                continue
            atomic(target, origin.read_bytes())
        if not WINDOWS:
            exam = HOME / 'safe_shutdown.exam.sh'
            source_exam = SOURCE / exam.name
            if source_exam.is_file() and not exam.exists() and not exam.is_symlink():
                atomic(exam, source_exam.read_bytes(), 0o700)
        if WINDOWS:
            script(HOME / 'dispatch.cmd', '"{}" dispatch'.format(HOME / 'manage.py'))
            script(HOME / 'shutdown-worker.cmd', '"{}" execute'.format(HOME / 'manage.py'))
            script(HOME / 'update.cmd', '"{}" update confirm'.format(HOME / 'manage.py'))
            # An on-demand task keeps the work independent from the SSH session.
            task = task_name(cfg, 'Shutdown')
            worker = str(HOME / 'shutdown-worker.cmd')
            powershell = (
                "$ErrorActionPreference='Stop'; "
                "$action=New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/d /c {}'; "
                "Register-ScheduledTask -TaskName '{}' -Action $action -User 'SYSTEM' "
                "-RunLevel Highest -Force | Out-Null"
            ).format(worker, task)
            run('powershell.exe', '-NoProfile', '-NonInteractive', '-Command', powershell)
        else:
            script(HOME / 'dispatch', str(HOME / 'manage.py') + ' dispatch')
        change_key(cfg, True)
        if enable_updates and cfg.get('updates_url'):
            autostart(cfg, True)
    print('节点已安装在 {}。监控机指纹：{}'.format(HOME, cfg['monitor_fingerprint']))
    return 0


def autostart(cfg, enable):
    if enable and not cfg.get('updates_url'):
        raise ValueError('节点包未配置更新源')
    if WINDOWS:
        name = task_name(cfg, 'Update')
        if enable:
            run('schtasks', '/create', '/f', '/sc', 'HOURLY', '/mo', '6', '/ru', 'SYSTEM',
                '/tn', name, '/tr', 'cmd.exe /d /c ' + str(HOME / 'update.cmd'))
        elif subprocess.run(['schtasks', '/query', '/tn', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            run('schtasks', '/delete', '/tn', name, '/f')
        return 0
    units = Path('/etc/systemd/system')
    if not Path('/run/systemd/system').is_dir():
        raise ValueError('本机没有 systemd，请用系统计划任务定时运行 manage.py update confirm')
    service = units / 'ups-node-update.service'
    timer = units / 'ups-node-update.timer'
    marker = '# UPS-Control node updater\n'
    for path in (service, timer):
        if path.is_symlink() or (path.exists() and not path.read_text().startswith(marker)):
            raise ValueError('已存在其他来源的定时更新单元：' + str(path))
    if enable:
        atomic(service, (marker + '[Service]\nType=oneshot\nExecStart=/usr/bin/python3 /opt/ups-node/manage.py update confirm\n').encode(), 0o644)
        atomic(timer, (marker + '[Timer]\nOnCalendar=*-*-* 00,06,12,18:20:00\nPersistent=true\n[Install]\nWantedBy=timers.target\n').encode(), 0o644)
        run('systemctl', 'daemon-reload')
        run('systemctl', 'enable', '--now', timer.name)
    elif timer.exists():
        run('systemctl', 'disable', '--now', timer.name)
    return 0


def runner_version(data):
    tree = ast.parse(data)
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(isinstance(x, ast.Name) and x.id == 'VERSION' for x in statement.targets):
            value = ast.literal_eval(statement.value)
            if isinstance(value, str) and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', value):
                return tuple(map(int, value.split('.')))
    raise ValueError('节点执行器版本无效')


class NoUpdateRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def update(cfg, apply):
    url = cfg.get('updates_url')
    if not url:
        raise ValueError('节点包未配置更新地址')
    context = ssl.create_default_context()
    certificate = HOME / 'updates-ca.crt'
    if certificate.is_file():
        context.load_verify_locations(cafile=str(certificate))
    if url.startswith('https://'):
        token = cfg.get('updates_token')
        if not token:
            raise ValueError('HTTPS 更新缺少节点下载凭据')
        request = Request(url, headers={'Authorization': 'Bearer ' + token})
        opener = build_opener(NoUpdateRedirect(), HTTPSHandler(context=context))
        response = opener.open(request, timeout=15)
    else:
        response = urlopen(url, timeout=15, context=context)
    with response:
        envelope = response.read(LIMIT + 1)
    if len(envelope) > LIMIT:
        raise ValueError('节点更新包超过大小限制')
    document = json.loads(envelope)
    message = base64.b64decode(document['signed'], validate=True)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        allowed = base / 'allowed-signers'
        allowed.write_text('ups-monitor ' + cfg['signing_key'] + '\n', encoding='ascii')
        signature = base / 'signature'
        signature.write_text(document['signature'], encoding='ascii')
        run('ssh-keygen', '-Y', 'verify', '-f', str(allowed), '-I', 'ups-monitor',
            '-n', NAMESPACE, '-s', str(signature), input=message, capture_output=True)
    metadata = json.loads(message)
    target = HOME / 'actions.py'
    payload = base64.b64decode(metadata['runner'], validate=True)
    new = runner_version(payload)
    if '.'.join(map(str, new)) != metadata['version']:
        raise ValueError('签名版本与节点执行器不一致')
    with lock('update.lock'):
        current = runner_version(target.read_bytes())
        print('节点版本 {}，监控机发布版本 {}。'.format('.'.join(map(str, current)), metadata['version']))
        if new > current and apply:
            atomic(target, payload)
            print('节点执行器已更新，下次请求使用新版。')
    return 0


def main():
    cli = argparse.ArgumentParser(description='UPS Control 节点本地配置')
    cli.add_argument('action', choices=['install', 'revoke', 'autostart', 'exam', 'update', 'dispatch', 'execute'])
    cli.add_argument('option', nargs='?', default='')
    cli.add_argument('--no-autostart', action='store_true', help='安装时暂不注册定时更新任务')
    args = cli.parse_args()
    admin = ctypes.windll.shell32.IsUserAnAdmin() if WINDOWS else os.geteuid() == 0
    if not admin:
        raise ValueError('请以管理员身份运行')
    if args.action == 'install':
        return install(not args.no_autostart)
    cfg = config_at(HOME)
    if args.action in ('exam', 'dispatch'):
        command = 'nutdash-check ' + cfg['node_id'] if args.action == 'exam' else os.environ.get('SSH_ORIGINAL_COMMAND', '')
        env = dict(os.environ, SSH_ORIGINAL_COMMAND=command)
        return subprocess.run([sys.executable, '-B', str(HOME / 'actions.py')], env=env).returncode
    if args.action == 'execute':
        return subprocess.run([sys.executable, '-B', str(HOME / 'actions.py'), '--worker']).returncode
    if args.action == 'revoke':
        with lock('install.lock'):
            change_key(cfg, False)
        print('已撤销本节点授权。')
        return 0
    if args.action == 'autostart' and args.option in ('enable', 'disable'):
        return autostart(cfg, args.option == 'enable')
    if args.action == 'update' and args.option in ('check', 'confirm'):
        return update(cfg, args.option == 'confirm')
    cli.error('使用 autostart enable|disable 或 update check|confirm')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError) as exc:
        print('UPS Node: ' + str(exc), file=sys.stderr)
        sys.exit(1)
