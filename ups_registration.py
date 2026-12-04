"""Discover NUT devices and select the UPS monitored by this installation."""
import copy
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import subprocess
import tempfile
import time

from core import DEFAULT, validate
from layout import atomic_json

NUT = Path('/etc/nut')
NAME = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_.-]{0,63}')
ASSIGNMENT = re.compile(r'^([a-z][a-z0-9_]*)\s*=\s*(?:"([^"]*)"|([^\s"#]+))\s*(?:#.*)?$')
SECTION = re.compile(r'^[ \t]*\[([^\]\r\n]+)\]', re.MULTILINE)
MODE = re.compile(r'^\s*MODE\s*=\s*["\']?([a-z]+)["\']?\s*(?:#.*)?$', re.MULTILINE)
USB_KEYS = ('vendorid', 'productid', 'serial', 'busport')


def run(*arguments, timeout=10):
    executable = shutil.which(arguments[0])
    if executable is None:
        raise ValueError('找不到 {}，请安装 NUT 对应组件'.format(arguments[0]))
    return subprocess.run([executable, *arguments[1:]], text=True, capture_output=True,
                          errors='replace', timeout=timeout)


def require(result):
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip()[:300] or 'NUT 命令执行失败')
    return result.stdout.strip()


def parse_usb(text):
    devices = []
    for match in re.split(r'^\s*\[[^\r\n]+\]\s*$', text, flags=re.MULTILINE)[1:]:
        options = {}
        for line in match.splitlines():
            field = ASSIGNMENT.fullmatch(line.strip())
            if field:
                options[field[1]] = field[2] if field[2] is not None else field[3]
        if re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', options.get('driver', '')) and options.get('port') == 'auto':
            devices.append(options)
    return devices


def scan_usb():
    return parse_usb(require(run('nut-scanner', '-U', timeout=25)))


def show_usb(devices):
    for index, entry in enumerate(devices, 1):
        identity = ' '.join(entry.get(key, '') for key in ('vendorid', 'productid', 'serial')).strip()
        print('{}  {}  {}'.format(index, entry['driver'], identity or '无 USB 标识'))


def local_names():
    result = run('upsc', '-l', '127.0.0.1')
    if result.returncode:
        return [], result.stderr.strip()
    return [name for name in result.stdout.splitlines() if NAME.fullmatch(name)], None


def settings(data):
    path = data / 'config/settings.json'
    content = path.read_bytes() if path.exists() else None
    config = json.loads(content) if content is not None else copy.deepcopy(DEFAULT)
    config.setdefault('ups_enabled', True)
    config.setdefault('laptop_power_saver', DEFAULT['laptop_power_saver'])
    return path, content, config


def list_devices(config):
    target = config['ups']
    print('当前监控：' + (target if config['ups_enabled'] else '已暂停（上次目标：{}）'.format(target)))
    if config['ups_enabled']:
        stat_result = run('upsc', target, 'ups.status')
        print('当前状态：' + ((stat_result.stdout if stat_result.returncode == 0 else stat_result.stderr).strip() or '无法读取'))
    names, error = local_names()
    if names:
        print('本机 NUT：' + '、'.join(name + '@127.0.0.1' for name in names))
    else:
        print('本机 NUT：' + (error or '没有 UPS'))


def check_active_shutdown(data):
    database = data / 'data/ups.sqlite3'
    if not database.exists():
        return
    connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=3)
    try:
        values = connection.execute("SELECT value FROM state WHERE key='plan'").fetchone()
    finally:
        connection.close()
    plan = json.loads(values[0]) if values else {}
    if plan.get('state') == 'shutdown' and not plan.get('finished'):
        raise ValueError('安全关机流程正在执行，请等待流程结束后再切换 UPS')


def replace_file(path, content):
    """Replace a NUT config without losing its owner, group or mode."""
    if path.is_symlink():
        raise ValueError('请先手动处理 NUT 配置符号链接：' + str(path))
    info = path.stat()
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        pending = Path(stream.name)
        try:
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def usb_section(name, device, devices):
    selected = {key: device[key] for key in USB_KEYS if device.get(key)}
    if any(not re.fullmatch(r'[A-Fa-f0-9]{4}', selected[key])
           for key in ('vendorid', 'productid') if key in selected):
        raise ValueError('扫描返回无效的 USB 厂商或产品 ID')
    if any(not re.fullmatch(r'[A-Za-z0-9 ._:-]{1,128}', value) for value in selected.values()):
        raise ValueError('USB 标识含特殊字符，请按设备文档手动配置 NUT')
    for other in devices:
        if other is not device and other['driver'] == device['driver'] and all(other.get(k) == v for k, v in selected.items()):
            raise ValueError('无法区分相同的 USB UPS，请暂时只连接目标设备，或手动指定 NUT 匹配条件')
    lines = ['[{}]'.format(name), '    driver = ' + device['driver'], '    port = auto']
    # NUT interprets these values as regular expressions. Escape dots in physical IDs.
    for key, value in selected.items():
        lines.append('    {} = "{}"'.format(key, value.replace('.', '[.]')))
    return '\n'.join(lines) + '\n'


def activate_nut(name):
    if not Path('/run/systemd/system').is_dir():
        raise ValueError('自动注册 USB 支持 systemd。可手动配置 NUT，再注册名称@地址')
    unit = 'nut-driver-enumerator.service'
    loaded = run('systemctl', 'show', '--property=LoadState', '--value', unit)
    modern = loaded.stdout.strip() == 'loaded'
    if modern:
        require(run('systemctl', 'restart', unit, timeout=25))
    else:
        require(run('upsdrvctl', 'start', name, timeout=25))
    require(run('systemctl', 'start', 'nut-server.service', timeout=25))
    require(run('upsd', '-c', 'reload'))


def best_effort(*args, timeout=10):
    try:
        return run(*args, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print('NUT 回退提示：' + str(exc), file=sys.stderr)
        return None


def wait_status(target):
    for _ in range(8):
        result = run('upsc', target, 'ups.status', timeout=5)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        time.sleep(1)
    require(result)
    raise ValueError('NUT 没有返回 UPS 状态')


def register_usb(name, selected, devices):
    if not NAME.fullmatch(name):
        raise ValueError('UPS 名称可用字母、数字、点、下划线和连字符')
    ups_path, mode_path = NUT / 'ups.conf', NUT / 'nut.conf'
    ups_old, mode_old = ups_path.read_bytes(), mode_path.read_bytes()
    ups_text, mode_text = ups_old.decode('utf-8'), mode_old.decode('utf-8')
    if name.lower() in {item.lower() for item in SECTION.findall(ups_text)}:
        raise ValueError('该 UPS 名称已存在。可运行 nutdash ups regist ' + name + '@127.0.0.1')
    modes = list(MODE.finditer(mode_text))
    if len(modes) != 1 or modes[0][1] not in ('none', 'standalone', 'netserver'):
        raise ValueError('请先确认本机 NUT 的 MODE；netclient 模式可注册远程 UPS')
    section = usb_section(name, selected, devices)
    target = name + '@127.0.0.1'
    changed_mode = modes[0][1] == 'none'
    started = False
    installed = False
    try:
        replace_file(ups_path, (ups_text.rstrip('\n') + '\n\n' + section).encode('utf-8'))
        installed = True
        if changed_mode:
            mode_text = mode_text[:modes[0].start(1)] + 'standalone' + mode_text[modes[0].end(1):]
            replace_file(mode_path, mode_text.encode('utf-8'))
        started = True
        activate_nut(name)
        wait_status(target)
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        if started:
            best_effort('upsdrvctl', 'stop', name, timeout=25)
        if changed_mode and installed:
            replace_file(mode_path, mode_old)
        if installed:
            replace_file(ups_path, ups_old)
        if started:
            unit = 'nut-driver-enumerator.service'
            server = best_effort('systemctl', 'show', '--property=LoadState', '--value', unit)
            if server and server.stdout.strip() == 'loaded':
                best_effort('systemctl', 'restart', unit, timeout=25)
            best_effort('upsd', '-c', 'reload')
        raise
    return target


def select_target(name):
    names, _ = local_names()
    if names:
        for index, local in enumerate(names, 1):
            print('{}  {}@127.0.0.1'.format(index, local))
        answer = input('输入编号注册现有 NUT UPS，或回车扫描 USB：').strip()
        if answer and answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1] + '@127.0.0.1', None
        if answer:
            raise ValueError('编号无效')
    devices = scan_usb()
    if not devices:
        raise ValueError('未检测到 USB UPS。远程 NUT 可用 nutdash ups regist 名称@地址')
    show_usb(devices)
    if len(devices) == 1:
        index = 0
    else:
        answer = input('选择 USB UPS 编号：').strip()
        if not answer.isascii() or not answer.isdigit() or not 1 <= int(answer) <= len(devices):
            raise ValueError('编号无效')
        index = int(answer) - 1
    name = name or input('设置 NUT 名称 [ladis]：').strip() or 'ladis'
    return name + '@127.0.0.1', (name, devices[index], devices)


def dispatch(data, args, ask, is_running, reload_service):
    if args.operation == 'scan':
        devices = scan_usb()
        if not devices:
            print('未检测到可识别的 USB UPS。')
        show_usb(devices)
        return 0
    path, previous, config = settings(data)
    if args.operation == 'list':
        list_devices(config)
        return 0
    running = is_running()
    if running:
        check_active_shutdown(data)
    if args.operation == 'unregist':
        if not config['ups_enabled']:
            print('UPS 监控已暂停。')
            return 0
        if not ask('注销当前 UPS 并暂停采集', args.confirm):
            return 1
        config['ups_enabled'] = False
    else:
        if args.target and args.name:
            raise ValueError('--name 仅用于首次设置本机 USB UPS')
        target, usb = (args.target, None) if args.target else select_target(args.name)
        if '@' not in target:
            target += '@127.0.0.1'
        if not NAME.fullmatch(target.split('@', 1)[0]):
            raise ValueError('UPS 名称无效')
        config.update(ups=target, ups_enabled=True)
        validate(config)
        if usb:
            if not ask('将 {} 加入本机 NUT 配置'.format(usb[0]), args.yes):
                return 1
            register_usb(*usb)
        else:
            if not require(run('upsc', target, 'ups.status')):
                raise ValueError('NUT 没有返回 UPS 状态')
    if running:
        check_active_shutdown(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, config)
    if running and reload_service():
        if previous is None:
            path.unlink()
        else:
            replace_file(path, previous)
        if reload_service():
            raise ValueError('已恢复原监控配置，但服务仍未能启动')
        raise ValueError('服务未能重新加载，已恢复原监控配置')
    print('已注册 ' + config['ups'] if config['ups_enabled'] else '已注销 UPS，采集已暂停；历史数据及 NUT 配置保留。')
    return 0
