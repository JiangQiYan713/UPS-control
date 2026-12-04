"""Versioned, platform-neutral node shutdown entry point."""
import json
import os
from pathlib import Path
import subprocess
import sys

VERSION = '1.0.0'
ROOT = Path(__file__).resolve().parent


def local_command():
    windows = os.name == 'nt'
    local = ROOT / ('safe_shutdown.cmd' if windows else 'safe_shutdown.sh')
    if local.is_symlink():
        raise ValueError('safe_shutdown 不得为符号链接')
    if local.is_file():
        binary = ['cmd.exe', '/d', '/c', str(local)] if windows else ['/bin/bash', str(local)]
    elif windows:
        shutdown = Path(os.environ['SystemRoot']) / 'System32' / 'shutdown.exe'
        binary = [str(shutdown), '/s', '/t', '0']
    else:
        binary = ['/sbin/shutdown', '-h', 'now']
    return local, binary


def execute():
    from manage import lock
    with lock('shutdown.lock'):
        _, binary = local_command()
        return subprocess.run(binary, cwd=str(ROOT), stdin=subprocess.DEVNULL).returncode


def main():
    config = json.loads((ROOT / 'node.json').read_text(encoding='utf-8'))
    local, binary = local_command()
    windows = os.name == 'nt'
    command = os.environ.get('SSH_ORIGINAL_COMMAND', '')
    if command == 'nutdash-check ' + config['node_id']:
        if local.exists() and not windows:
            subprocess.run(['/bin/bash', '-n', str(local)], check=True, timeout=10)
        if not local.exists() and not Path(binary[0]).is_file():
            raise ValueError('找不到系统关机命令，请安装 safe_shutdown 脚本')
        print('NUTDASH_OK {} {} {}'.format(config['node_id'], VERSION, local.name if local.exists() else 'system'))
        return 0
    if command != 'nutdash-shutdown ' + config['node_id']:
        print('请求与此节点的授权或标识不匹配', file=sys.stderr)
        return 1
    if windows:
        subprocess.run(['schtasks', '/run', '/tn', 'UPS-Control-Shutdown-' + config['node_id']],
                       check=True, timeout=10, stdout=subprocess.DEVNULL)
    else:
        with (ROOT / 'shutdown.log').open('ab') as log:
            subprocess.Popen([sys.executable, '-B', str(ROOT / 'manage.py'), 'execute'],
                             cwd=str(ROOT), start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT)
    print('NUTDASH_ACCEPTED', flush=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(execute() if sys.argv[1:] == ['--worker'] else main())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
