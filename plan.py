#!/usr/bin/env python3
"""安全关机计划：设备列表（shutdown/shutdown.json）、在线检测、通过 SSH 执行 Windows 关机 bat。只用标准库。

流程（由 core.Controller 驱动）：
  市电断开 -> 断电倒计时（默认 300 秒）-> 倒计时内恢复供电则取消
  倒计时结束 / UPS 低电量 -> 安全关机（不再因恢复供电而中止）
    -> 并行登录每台设备执行指定 bat -> 反复检测直到确认离线（或等待超时）
    -> 服务器执行 before_shutdown.sh、shutdown.sh -> 关闭自身服务
"""
import base64
import fcntl
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time

CONFIG_RELATIVE = 'shutdown/shutdown.json'
KEY_RELATIVE = 'shutdown/id_ed25519'
KNOWN_HOSTS_RELATIVE = 'shutdown/known_hosts'
DEFAULT_LINUX_SCRIPT = '/opt/ups-node/safe_shutdown.sh'
DEFAULTS = {'mode': 'dry-run', 'countdown_seconds': 300, 'low_battery_immediate': True,
            'device_wait_seconds': 600, 'check_interval_seconds': 5, 'offline_confirm_checks': 3,
            'command_timeout_seconds': 30, 'retry_seconds': 30, 'monitor_on_success': 'auto', 'monitor_on_timeout': 'auto'}
MONITOR_POLICY_KEYS = ('monitor_on_success', 'monitor_on_timeout')
MONITOR_POLICY_VALUES = ('auto', 'keep_running', 'shutdown')
RANGES = {'countdown_seconds': (10, 86400), 'device_wait_seconds': (30, 7200), 'check_interval_seconds': (1, 60),
          'offline_confirm_checks': (1, 20), 'command_timeout_seconds': (5, 300), 'retry_seconds': (5, 600)}
# bat 路径错误时 cmd 的提示（英文/中文 Windows）：没有执行任何东西，需要改配置后重试。
BAT_MISSING = ('is not recognized', 'cannot find the path', '不是内部或外部命令', '找不到指定的路径', '系统找不到指定的文件')
# ssh 退出码 255 时，出现这些字样说明指令没有送达（需要重试），否则视为连接在执行中被关机断开。
SSH_FAILURES = ('Permission denied', 'Connection refused', 'timed out', 'No route to host', 'Could not resolve',
                'Host key verification failed', 'IDENTIFICATION HAS CHANGED', 'Network is unreachable',
                'Load key', 'No such file', 'Connection closed by', 'kex_exchange_identification')


def defaults():
    cfg = dict(DEFAULTS)
    cfg.update(devices=[], configured=False)
    return cfg


def monitor_policy(cfg):
    settings = {key: cfg[key] for key in MONITOR_POLICY_KEYS}
    if any(value not in MONITOR_POLICY_VALUES for value in settings.values()):
        raise ValueError('监控机策略必须是 auto、keep_running 或 shutdown')
    return settings


def load_config(root, *, path=None):
    """返回配置；文件不存在时返回默认值（演练、无设备）；格式错误抛出 ValueError。"""
    path = path or Path(root) / CONFIG_RELATIVE
    if not path.exists():
        return defaults()
    if path.is_symlink():
        raise ValueError('shutdown/shutdown.json 不能是符号链接')
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError) as e:
        raise ValueError('shutdown/shutdown.json 不是合法 JSON：' + str(e))
    if not isinstance(raw, dict):
        raise ValueError('shutdown/shutdown.json 顶层必须是对象')
    cfg = defaults()
    cfg['configured'] = True
    for key in DEFAULTS:
        if key in raw:
            cfg[key] = raw[key]
    if cfg['mode'] not in ('dry-run', 'live'):
        raise ValueError('mode 只能是 dry-run（演练）或 live（实际执行）')
    if type(cfg['low_battery_immediate']) is not bool:
        raise ValueError('low_battery_immediate 必须是 true 或 false')
    for key, (lo, hi) in RANGES.items():
        if type(cfg[key]) is not int or not lo <= cfg[key] <= hi:
            raise ValueError('{} 应为 {}–{} 的整数'.format(key, lo, hi))
    monitor_policy(cfg)
    devices = raw.get('devices', [])
    if not isinstance(devices, list) or len(devices) > 50:
        raise ValueError('devices 必须是列表，最多 50 台')
    names, ips = set(), set()
    for i, d in enumerate(devices, 1):
        where = '第 {} 台设备'.format(i)
        if not isinstance(d, dict):
            raise ValueError(where + '格式不正确')
        dev = {'name': d.get('name', ''), 'ip': d.get('ip', ''), 'user': d.get('user', ''),
               'bat': d.get('bat', ''), 'port': d.get('port', 22), 'enabled': d.get('enabled', True),
               'foreground': d.get('foreground', False)}
        if not isinstance(dev['name'], str) or not 1 <= len(dev['name']) <= 60 or any(ord(c) < 32 for c in dev['name']):
            raise ValueError(where + '的 name 应为 1–60 个字符')
        where = '设备「{}」'.format(dev['name'])
        if dev['name'] in names:
            raise ValueError(where + '名称重复')
        try:
            dev['ip'] = str(ipaddress.ip_address(dev['ip']))
        except (TypeError, ValueError):
            raise ValueError(where + '的 ip 应为静态 IP 地址，例如 192.168.31.21')
        if dev['ip'] in ips:
            raise ValueError(where + '的 ip 与其他设备重复')
        if not isinstance(dev['user'], str) or not re.fullmatch(r'[A-Za-z0-9._\-]{1,64}', dev['user']):
            raise ValueError(where + '的 user 应为 SSH 登录用户名（字母、数字、._-）')
        node = d.get('node_id')
        if node is not None:
            if not isinstance(node, str) or not re.fullmatch(r'[a-f0-9]{32}', node):
                raise ValueError(where + '的 node_id 无效')
            if d.get('platform') not in ('win', 'linux', 'nas'):
                raise ValueError(where + '的平台应为 win、linux 或 nas')
            if any(existing.get('node_id') == node for existing in cfg['devices']):
                raise ValueError(where + '的 node_id 重复')
            dev.update(node_id=node, platform=d['platform'])
        elif (not isinstance(dev['bat'], str) or not 1 <= len(dev['bat']) <= 260 or '"' in dev['bat']
              or any(ord(c) < 32 for c in dev['bat']) or not dev['bat'].lower().endswith(('.bat', '.cmd'))):
            raise ValueError(where + '的 bat 应为 .bat 或 .cmd 路径')
        if type(dev['port']) is not int or not 1 <= dev['port'] <= 65535:
            raise ValueError(where + '的 port 不正确')
        if type(dev['enabled']) is not bool:
            raise ValueError(where + '的 enabled 必须是 true 或 false')
        if type(dev['foreground']) is not bool:
            raise ValueError(where + '的 foreground 必须是 true 或 false')
        names.add(dev['name'])
        ips.add(dev['ip'])
        cfg['devices'].append(dev)
    return cfg


def ping(ip, timeout=1):
    exe = shutil.which('ping')
    if not exe:
        return None
    try:
        return subprocess.run([exe, '-n', '-c', '1', '-W', str(timeout), ip], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout + 3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def port_open(ip, port, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe(device):
    """ping 或 SSH 端口任一有响应即视为在线。"""
    p = ping(device['ip'])
    t = port_open(device['ip'], device['port'])
    return {'online': bool(p) or t, 'ping': p, 'ssh_port': t, 'ts': time.time()}


def decode(data):
    for enc in ('utf-8', 'gbk'):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode('utf-8', 'replace')


def ssh_options(root, host_key_policy='accept-new'):
    root = Path(root)
    return ['-i', str(root / KEY_RELATIVE), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
            '-o', 'StrictHostKeyChecking=' + host_key_policy,
            '-o', 'UserKnownHostsFile=' + str(root / KNOWN_HOSTS_RELATIVE), '-o', 'ServerAliveInterval=5',
            '-o', 'ServerAliveCountMax=2', '-o', 'LogLevel=ERROR', '-o', 'IdentitiesOnly=yes']


def ssh_command(root, device, remote):
    return ['ssh', '-p', str(device['port']), *ssh_options(root),
            '{}@{}'.format(device['user'], device['ip']), remote]


def run_remote(root, device, remote, timeout, *, output_limit=500, payload=None):
    """返回 (returncode 或 None=超时, 输出文本)。"""
    if not shutil.which('ssh'):
        return 255, '本机没有 ssh 命令（请安装 openssh-client）'
    try:
        source = {'stdin': subprocess.DEVNULL} if payload is None else {'input': payload}
        p = subprocess.run(ssh_command(root, device, remote), **source,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, ''
    text = (decode(p.stdout) + '\n' + decode(p.stderr)).strip()
    return p.returncode, text[-output_limit:]


def bat_command(device):
    # cmd /c 在 Windows 默认 shell 为 cmd 或 PowerShell 时都能执行 bat。
    return 'cmd /c "{}"'.format(device['bat'])


TASK_NAME = 'UPS-Control-Shutdown'


def desktop_command(device):
    """查询 user 是否已登录桌面（有自己的 explorer.exe）。"""
    return 'tasklist /fi "username eq {}" /fi "imagename eq explorer.exe" /nh'.format(device['user'])


def task_command(device):
    """用任务计划在 user 的桌面会话里前台运行 bat（窗口可见，与双击相同），命令立即返回。

    Windows 的服务（sshd）启动的程序只能在后台会话运行，无法直接显示到桌面；
    /it 任务由 Windows 在已登录用户的桌面会话中启动，/rl highest 以管理员权限运行。
    """
    bat = device['bat']
    # 普通路径原样传入（与实测成功的命令一致）；含空格等字符时按 schtasks 文档写成 "\"路径\""。
    tr = bat if re.fullmatch(r'[A-Za-z0-9:\\._\-]+', bat) else '"\\"{}\\""'.format(bat)
    return ('schtasks /create /tn {0} /tr {1} /sc once /st 00:00 /rl highest /it /f'
            ' && schtasks /run /tn {0}').format(TASK_NAME, tr)


def logged_in(root, device, timeout=20):
    """返回 True / False（已连接并确认）或 None（SSH 失败）及说明。"""
    rc, text = run_remote(root, device, desktop_command(device), timeout)
    if rc is None or rc == 255:
        return None, text.splitlines()[-1] if text else '超时'
    return 'explorer.exe' in text.lower(), text


def send_foreground(root, cfg, device):
    """foreground=true：已登录桌面时在桌面前台运行 bat；未登录（没有桌面可显示）时退回后台执行。返回 None 表示需退回。"""
    desk, text = logged_in(root, device, cfg['command_timeout_seconds'])
    if desk is None:
        if any(m in text for m in SSH_FAILURES):
            return False, 'SSH 连接失败：' + text
        return None, ''
    if not desk:
        return None, '用户 {} 未登录桌面，改为后台执行；'.format(device['user'])
    rc, out = run_remote(root, device, task_command(device), cfg['command_timeout_seconds'])
    if rc == 0:
        return True, '已在桌面前台启动 bat（任务计划 {}）'.format(TASK_NAME)
    if rc == 255 and any(m in out for m in SSH_FAILURES):
        return False, 'SSH 连接失败：' + (out.splitlines()[-1] if out else '未知错误')
    return None, '前台启动失败（{}），改为后台执行；'.format(out.strip().splitlines()[-1] if out.strip() else 'exit={}'.format(rc))


def check_device(root, device, timeout=20):
    if 'node_id' in device:
        rc, text = run_remote(root, device, 'nutdash-check ' + device['node_id'], timeout)
        expected = 'NUTDASH_OK ' + device['node_id'] + ' '
        if rc == 0 and not any(line.startswith(expected) for line in text.splitlines()):
            return 1, 'SSH 已连接，但未收到登记节点的检查结果'
        return rc, text
    return run_remote(root, device, 'cmd /c dir /b "{}"'.format(device['bat']), timeout)


def inspect_device(root, device, network=None):
    network = probe(device) if network is None else network
    rc, text = check_device(root, device) if network['ssh_port'] else (1, 'SSH 端口不通')
    version, script = '', ''
    if rc == 0 and 'node_id' in device:
        prefix = 'NUTDASH_OK ' + device['node_id'] + ' '
        reply = next((line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)), '')
        version, _, script = reply.partition(' ')
    return {'ok': rc == 0, 'detail': text or ('连接和脚本检查通过' if rc == 0 else 'SSH 或脚本检查失败'),
            'probe': network, 'version': version, 'script': script, 'ts': time.time()}


def node_update_result(root, device, version, updated):
    result = {'version': version, 'updated': updated}
    if device.get('platform') == 'win' and tuple(map(int, version.split('.'))) >= (1, 3, 0):
        status, reply = run_remote(root, device, 'nutdash-repair-acl ' + device['node_id'], 55)
        result['acl'] = '已修复 Windows 安装目录及默认 BAT/CMD 权限' if status == 0 and 'NUTDASH_ACL_OK' in reply.splitlines() else ('Windows 权限修复未完成：' + (reply or '节点无应答'))
    return result


def send_node_update(root, device, payload, offered):
    rc, report = check_device(root, device, timeout=12)
    prefix = 'NUTDASH_OK ' + device['node_id'] + ' '
    if rc == 0:
        for line in report.splitlines():
            if line.startswith(prefix):
                installed = line[len(prefix):].partition(' ')[0]
                if re.fullmatch(r'\d+\.\d+\.\d+', installed) and tuple(map(int, installed.split('.'))) >= tuple(map(int, offered.split('.'))):
                    return node_update_result(root, device, installed, False)
    rc, text = run_remote(root, device, 'nutdash-update ' + device['node_id'], 25, payload=payload)
    for line in text.splitlines():
        match = re.fullmatch(r'NUTDASH_UPDATE (\d+\.\d+\.\d+) (updated|current)', line)
        if rc == 0 and match:
            return node_update_result(root, device, match[1], match[2] == 'updated')
    if '请求与此节点的授权或标识不匹配' in text:
        raise ValueError('节点执行器暂不支持网页推送。请先通过签名更新源升级一次，或用新部署包重装执行器')
    if device.get('platform') == 'win' and '签名无效或更新包损坏' in text:
        raise ValueError('Windows 节点的旧执行器无法完成验签。请下载新版节点部署包，在节点上安装一次后再推送')
    if device.get('platform') == 'win' and '节点 OpenSSH 验签超时' in text:
        raise ValueError('旧 Windows 执行器的 OpenSSH 验签超时。请下载新版节点部署包，在节点本机安装一次')
    raise ValueError('无法确认节点已更新：' + (text or 'SSH 无应答或超时，请重新检查节点版本'))


def script_request_error(root, device, code, text):
    if code is None:
        return '等待节点 SSH 响应超时，无法验证脚本路径'
    if code == 255:
        return '节点 SSH 连接或公钥认证失败：' + (text or '没有返回诊断信息')
    if ('请求与此节点的授权或标识不匹配' in text or not text
            or device.get('platform') == 'win' and '仅 Linux/NAS 节点支持此脚本操作' in text):
        check_code, report = check_device(root, device)
        prefix = 'NUTDASH_OK ' + device['node_id'] + ' '
        if check_code == 0:
            line = next((line for line in report.splitlines() if line.startswith(prefix)), '')
            version = line[len(prefix):].split(' ', 1)[0]
            if version:
                minimum = '1.2.0' if device.get('platform') == 'win' else '1.1.0'
                return 'SSH 已连接，节点执行器为 {}。当前平台的网页路径管理需要至少 {}。{}'.format(version, minimum, text)
        return '节点未识别路径请求，请核对部署包的节点标识并更新节点执行器。' + (' 节点回复：' + report if report else '')
    return text


def device_script_path(root, device, path=None, *, operation='set', payload=None):
    if path is None:
        command = 'nutdash-script-get ' + device['node_id']
    else:
        if not isinstance(path, str) or len(path.encode('utf-8')) > 240 or any(
                ord(char) < 32 or ord(char) == 127 for char in path):
            raise ValueError('脚本路径格式无效')
        encoded = base64.urlsafe_b64encode(path.encode('utf-8')).decode('ascii') if path else '-'
        command = 'nutdash-script-{} {} {}'.format(operation, device['node_id'], encoded)
    limit = {'preview': 60000, 'read': 400000}.get(operation, 4096)
    options = {'output_limit': limit}
    if payload is not None:
        options['payload'] = payload
    rc, text = run_remote(root, device, command, 45 if operation == 'write' else 20, **options)
    if rc != 0:
        if operation in ('read', 'write') and ('请求与此节点的授权或标识不匹配' in text or not text):
            raise ValueError('网页脚本编辑需要节点执行器 1.3.0，请先推送签名更新或安装新版节点包')
        raise ValueError(script_request_error(root, device, rc, text))
    prefix = 'NUTDASH_SCRIPT '
    for line in text.splitlines():
        if line.startswith(prefix):
            reply = json.loads(line[len(prefix):])
            if not isinstance(reply, dict):
                break
            keys = ['path', 'default']
            if operation in ('test', 'preview'):
                keys.append('tested')
            if operation == 'preview':
                keys.append('preview')
            elif operation == 'read':
                keys += ['tested', 'content', 'encoding', 'revision']
            elif operation == 'write':
                keys += ['backup', 'saved', 'revision']
            if all(isinstance(reply.get(key), str) for key in keys):
                result = {key: reply[key] for key in keys}
                if operation == 'preview':
                    result['truncated'] = reply.get('truncated') is True
                return result
    raise ValueError('节点未返回脚本路径，请确认执行器已更新到 1.1.0')


def send_shutdown(root, cfg, device):
    """执行关机 bat。返回 (是否已送达, 说明)。"""
    if 'node_id' in device:
        rc, text = run_remote(root, device, 'nutdash-shutdown ' + device['node_id'], cfg['command_timeout_seconds'])
        if 'NUTDASH_ACCEPTED' in text:
            return True, '节点已接受关机请求'
        # SSH 可能在应答前断开，继续观察，避免重新运行关机脚本。
        if rc is None or (rc == 255 and not any(message in text for message in SSH_FAILURES)):
            return True, '节点未返回明确确认，等待离线'
        return False, text or '节点未确认关机请求'
    note = ''
    if device.get('foreground'):
        sent, note = send_foreground(root, cfg, device)
        if sent is not None:
            return sent, note
    sent, detail = send_background(root, cfg, device)
    return sent, note + detail


def send_background(root, cfg, device):
    rc, text = run_remote(root, device, bat_command(device), cfg['command_timeout_seconds'])
    if rc is None:
        return True, '已执行，{} 秒内未返回（通常是设备正在关机）'.format(cfg['command_timeout_seconds'])
    if rc == 0:
        return True, 'bat 已执行（exit=0）'
    if rc == 255 and not any(m in text for m in SSH_FAILURES):
        return True, '执行中连接被断开（通常是设备正在关机）'
    if rc == 255:
        return False, 'SSH 连接失败：' + (text.splitlines()[-1] if text else '未知错误')
    last = text.strip().splitlines()[-1] if text.strip() else ''
    if any(m in text for m in BAT_MISSING):
        return False, '找不到 bat（{}）：{}'.format(device['bat'], last)
    # 2.4.1：bat 已经运行过（只是返回码非 0），不再重复执行，避免每次重试都弹关机提示；只等待设备关机。
    return True, 'bat 已执行但返回 exit={}{}；不再重复执行'.format(rc, '（' + last + '）' if last else '')


def shutdown_device(root, cfg, device, deadline, stop, update):
    """Share a lock between CLI requests and an outage's automatic shutdown."""
    locks = Path(root) / 'runtime/device-locks'
    locks.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(device['ip'].encode('ascii')).hexdigest()
    with (locks / identity).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            update('checking', '同一节点已有正在执行的关机流程，等待离线')
            return wait_for_shutdown(root, cfg, device, deadline, stop, update, already_sent=True)
        return wait_for_shutdown(root, cfg, device, deadline, stop, update)


def wait_for_shutdown(root, cfg, device, deadline, stop, update, already_sent=False):
    """一台设备的安全关机：在线则发送 bat，然后反复检测直到确认离线或超过 deadline。"""
    offline, sent, last_try = 0, already_sent, None
    if not already_sent:
        update('checking', '检测设备状态')
    while not stop.is_set():
        if time.time() >= deadline:
            update('timeout', '等待超时，设备仍在线' + ('（关机指令已发送）' if sent else '（关机指令未能送达）'))
            return 'timeout'
        state = probe(device)
        if not state['online']:
            offline += 1
            if offline >= cfg['offline_confirm_checks']:
                update('offline', '已确认关机' if sent else '开始时已离线 / 无响应，视为已关机')
                return 'offline'
            update('confirming', '无响应，确认中（{}/{}）'.format(offline, cfg['offline_confirm_checks']))
        else:
            if offline and sent:
                update('sent', '设备仍有响应，等待关机')
            offline = 0
            if not sent and (last_try is None or time.monotonic() - last_try >= cfg['retry_seconds']):
                update('sending', '正在执行关机 bat')
                last_try = time.monotonic()
                sent, detail = send_shutdown(root, cfg, device)
                if sent:
                    update('sent', detail + '，等待关机')
                else:
                    update('failed', '{}；{} 秒后重试'.format(detail, cfg['retry_seconds']))
        stop.wait(cfg['check_interval_seconds'])
    return 'aborted'
