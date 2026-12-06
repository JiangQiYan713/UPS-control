#!/usr/bin/python3
"""Global administration command for the installed UPS Control monitor."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

PACKAGE = Path(__file__).resolve().parent
sys.path.insert(0, str(PACKAGE))
sys.dont_write_bytecode = True
import layout
from laptop_power import LaptopPower
import node_distribution
import plan
import updates
import ups_registration

HELP = '''在任意目录运行 nutdash，不带参数时显示本说明。
运维    status | start | stop [confirm] | reload
自启    autostart enable | autostart disable [confirm]
更新    update check | update confirm
卸载    uninstall [confirm]（保留数据）
UPS     ups list | ups scan | ups regist [名称@地址] [--name 名称] [--yes]
        ups unregist [confirm]
节点    device list | device check <名称>
        device shutdown <名称> [confirm] | device shutdownall [confirm]
        device create <名称> <win/linux/nas> [--ip 地址] [--user 用户]
                      [--port 22] [--update-url 面板基址 | --offline]
                      [--ssh-source 监控机IP]
        device repackage <名称> [--update-url 面板基址 | --offline]
                         [--ssh-source 监控机IP] [--push]
        device activate <名称> [--allow-background]
        device publish
'''


def parser():
    cli = argparse.ArgumentParser(description=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument('--data', help='覆盖默认数据目录')
    actions = cli.add_subparsers(dest='action')
    for action in ('status', 'start', 'reload'):
        actions.add_parser(action)
    for verb in ('stop', 'uninstall'):
        actions.add_parser(verb).add_argument('confirm', nargs='?', choices=['confirm'])
    autostart = actions.add_parser('autostart').add_subparsers(dest='operation', required=True)
    autostart.add_parser('enable')
    autostart.add_parser('disable').add_argument('confirm', nargs='?', choices=['confirm'])
    actions.add_parser('update').add_argument('operation', choices=['check', 'confirm'])
    ups = actions.add_parser('ups').add_subparsers(dest='operation', required=True)
    for verb in ('list', 'scan'):
        ups.add_parser(verb)
    regist = ups.add_parser('regist')
    regist.add_argument('target', nargs='?', help='已有 NUT UPS 名称或名称@地址')
    regist.add_argument('--name', help='新 USB UPS 的 NUT 名称')
    regist.add_argument('--yes', action='store_true', help='接受本机配置变更')
    ups.add_parser('unregist').add_argument('confirm', nargs='?', choices=['confirm'])
    device = actions.add_parser('device').add_subparsers(dest='operation', required=True)
    for verb in ('list', 'publish'):
        device.add_parser(verb)
    device.add_parser('check').add_argument('name')
    single = device.add_parser('shutdown')
    single.add_argument('name')
    single.add_argument('confirm', nargs='?', choices=['confirm'])
    device.add_parser('shutdownall').add_argument('confirm', nargs='?', choices=['confirm'])
    create = device.add_parser('create')
    create.add_argument('name')
    create.add_argument('platform', choices=['win', 'linux', 'nas'])
    create.add_argument('--ip')
    create.add_argument('--user')
    create.add_argument('--port', type=int, default=22)
    repackage = device.add_parser('repackage', help='按已有条目重新生成部署包')
    repackage.add_argument('name')
    repackage.add_argument('--push', action='store_true', help='用 SFTP 传至旧 Windows 节点 BAT 所在目录')
    for command in (create, repackage):
        enrollment = command.add_mutually_exclusive_group()
        enrollment.add_argument('--update-url')
        enrollment.add_argument('--offline', action='store_true')
        if command is repackage:
            enrollment.add_argument('--refresh-update-url', action='store_true', help='按监控机当前网页配置重新生成更新地址')
        command.add_argument('--ssh-source', help='可选：允许使用本公钥的监控机来源 IP')
    activate = device.add_parser('activate', help='验证已安装的旧 Windows 节点，再原地切换为受管模式')
    activate.add_argument('name')
    activate.add_argument('--allow-background', action='store_true', help='允许原前台节点改为 SYSTEM 后台运行')
    return cli


def ask(message, confirmed):
    if confirmed:
        return True
    try:
        return input(message + '。输入 confirm 确认：').strip() == 'confirm'
    except EOFError:
        return False


def run_script(data, name, *args):
    env = dict(os.environ, UPS_DATA_DIR=str(data))
    return subprocess.run(['/bin/bash', str(PACKAGE / name), *args], env=env).returncode


def service_running(data):
    path = data / 'runtime/service.lock'
    if not path.exists():
        return False
    with path.open('r') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def start(data):
    if service_running(data):
        print('服务已运行。')
        return 0
    return run_script(data, 'start.sh')


def autostart(data, args):
    unit = Path('/etc/systemd/system/ups-control.service')
    owned = unit.is_file() and '# ups-control data={}\n'.format(data) in unit.read_text(encoding='utf-8')
    if args.operation == 'enable':
        if owned:
            return subprocess.run(['systemctl', 'enable', unit.name]).returncode
        return run_script(data, 'autostart.sh', 'on', '--local')
    if not ask('禁用开机自启', args.confirm):
        return 1
    if not owned:
        print('当前部署未注册开机自启。')
        return 0
    return subprocess.run(['systemctl', 'disable', unit.name]).returncode


def shutdown_devices(data, cfg, devices, confirmed):
    if not devices:
        print('没有启用的节点。')
        return 1
    names = '、'.join(d['name'] for d in devices)
    print('将对以下节点执行真实关机，包括在演练模式下：' + names)
    if not ask('执行关机', confirmed):
        return 1
    stop = threading.Event()
    deadline = time.time() + cfg['device_wait_seconds']
    log = data / 'logs/device-shutdown.log'
    log.parent.mkdir(exist_ok=True)
    print_lock = threading.Lock()

    def execute(device):
        def update(status, detail):
            message = '{} [{}] {} {}'.format(time.strftime('%F %T'), device['name'], status, detail)
            with print_lock:
                print(message, flush=True)
                with log.open('a', encoding='utf-8') as output:
                    output.write(message + '\n')
        return plan.shutdown_device(data, cfg, device, deadline, stop, update)

    with ThreadPoolExecutor(max_workers=len(devices)) as workers:
        results = workers.map(execute, devices)
        try:
            return int(any(result != 'offline' for result in list(results)))
        except KeyboardInterrupt:
            stop.set()
            return 130


def device_command(data, args):
    if args.operation == 'create':
        return node_distribution.create(PACKAGE, data, args)
    if args.operation == 'publish':
        return node_distribution.publish(PACKAGE, data)
    cfg = plan.load_config(data)
    devices = cfg['devices']
    if args.operation == 'list':
        for device in devices:
            print('{}\t{}:{}\t{}\t{}'.format(device['name'], device['ip'], device['port'],
                                               device.get('platform', 'win'), '启用' if device['enabled'] else '停用'))
        return 0
    if args.operation == 'shutdownall':
        return shutdown_devices(data, cfg, [d for d in devices if d['enabled']], args.confirm)
    device = next((d for d in devices if d['name'] == args.name), None)
    if device is None:
        raise ValueError('找不到节点：' + args.name)
    if args.operation == 'repackage':
        return node_distribution.repackage(PACKAGE, data, device, args)
    if args.operation == 'activate':
        return node_distribution.activate(data, device, args.allow_background)
    if args.operation == 'shutdown':
        return shutdown_devices(data, cfg, [device], args.confirm)
    result = plan.inspect_device(data, device)
    print('{}：{}'.format(device['name'], result['detail']))
    return int(not result['ok'])


def installed_files(package):
    if (package / '.git').exists():
        return []
    manifest_path = package / 'MANIFEST.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    entries = manifest['files']
    if not isinstance(entries, list) or not {'nutdash.py', 'app.py', 'uninstall.sh'} <= {row['path'] for row in entries}:
        raise ValueError('安装清单不完整，无法卸载程序文件')
    verified = []
    preserved = []
    for row in entries:
        name = row['path']
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
            raise ValueError('安装清单包含无效路径')
        target = package / relative
        if any(path.is_symlink() for path in (target, *target.parents) if path != package):
            preserved.append(name)
            continue
        if not target.exists():
            continue
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != row['sha256']:
            preserved.append(name)
            continue
        verified.append(target)
    if preserved:
        print('保留已修改的程序文件：' + '、'.join(preserved))
    return verified + [manifest_path]


def uninstall(data, args):
    if not ask('卸载当前 UPS Control，保留配置和数据', args.confirm):
        return 1
    files = installed_files(PACKAGE)
    # Restore the laptop policy before the application and its recovery command are removed.
    if run_script(data, 'stop.sh'):
        return 1
    try:
        laptop = LaptopPower(data, 'disabled')
        laptop.restore()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print('卸载提示：恢复笔记本电源配置失败，原配置记录保留于数据目录：' + str(exc), file=sys.stderr)
    if run_script(data, 'uninstall.sh', '--detach'):
        return 1
    folders = set()
    for path in files:
        path.unlink(missing_ok=True)
        folders.update(parent for parent in path.parents if parent == PACKAGE or PACKAGE in parent.parents)
    for folder in sorted(folders, key=lambda path: len(path.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass  # Preserve unlisted files and directories.
    if not files:
        print('服务和命令入口已移除，Git 工作区已保留。')
    print('卸载完成，数据已保留：' + str(data))
    return 0


def dispatch(data, args):
    if args.action == 'status':
        if Path('/run/systemd/system').is_dir():
            return run_script(data, 'autostart.sh', 'status')
        print('开机自启：当前未运行 systemd。', flush=True)
        return run_script(data, 'status.sh')
    if args.action == 'start':
        return start(data)
    if args.action == 'stop':
        return run_script(data, 'stop.sh') if ask('停止 UPS 监控服务', args.confirm) else 1
    if args.action == 'uninstall':
        return uninstall(data, args)
    if args.action == 'reload':
        return run_script(data, 'stop.sh') or start(data)
    if args.action == 'autostart':
        return autostart(data, args)
    if args.action == 'device':
        return device_command(data, args)
    if args.action == 'ups':
        return ups_registration.dispatch(data, args, ask, lambda: service_running(data),
                                         lambda: run_script(data, 'stop.sh') or start(data))
    return updates.monitor_update(PACKAGE, args.operation == 'confirm',
                                  lambda action: run_script(data, action + '.sh'), lambda: service_running(data))


def main():
    cli = parser()
    args = cli.parse_args()
    if not args.action:
        cli.print_help()
        return 0
    try:
        data = layout.resolve(args.data)
        if args.action == 'update' and args.operation == 'check':
            return dispatch(data, args)
        if os.geteuid() != 0:
            sudo = Path('/usr/bin/sudo')
            if not sudo.is_file():
                print('执行运维命令需要管理员权限。', file=sys.stderr)
                return 1
            forwarded = [] if args.data else ['--data', str(data)]
            os.execv(str(sudo), [str(sudo), '--', '/usr/bin/python3', str(PACKAGE / 'nutdash.py'),
                                 *forwarded, *sys.argv[1:]])
        os.umask(0o077)
        if (args.action == 'status'
                or (args.action == 'device' and args.operation in ('list', 'check'))
                or (args.action == 'ups' and args.operation in ('list', 'scan'))):
            return dispatch(data, args)
        (data / 'runtime').mkdir(parents=True, exist_ok=True)
        with (data / 'runtime/nutdash.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('另一个 nutdash 运维操作正在执行')
            return dispatch(data, args)
    except (OSError, ValueError, KeyError, TypeError, updates.zipfile.BadZipFile, subprocess.SubprocessError, EOFError) as exc:
        print('nutdash: {}'.format(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
