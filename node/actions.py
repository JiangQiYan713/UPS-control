"""Versioned, platform-neutral node shutdown entry point."""
import ast
import base64
import binascii
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

VERSION = '1.2.0'
ROOT = Path(__file__).resolve().parent
UPDATE_LIMIT = 1024 * 1024
UPDATE_NAMESPACE = 'nutdash-node-v1'


def runner_version(data):
    tree = ast.parse(data)
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(isinstance(x, ast.Name) and x.id == 'VERSION' for x in statement.targets):
            value = ast.literal_eval(statement.value)
            if isinstance(value, str) and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', value):
                return tuple(map(int, value.split('.')))
    raise ValueError('节点执行器版本无效')


def verified_runner(cfg, envelope):
    if len(envelope) > UPDATE_LIMIT:
        raise ValueError('节点更新包超过大小限制')
    document = json.loads(envelope)
    message = base64.b64decode(document['signed'], validate=True)
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        allowed = base / 'allowed-signers'
        allowed.write_text('ups-monitor ' + cfg['signing_key'] + '\n', encoding='ascii')
        signature = base / 'signature'
        signature.write_text(document['signature'], encoding='ascii')
        subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', str(allowed), '-I', 'ups-monitor',
                        '-n', UPDATE_NAMESPACE, '-s', str(signature)], input=message, capture_output=True,
                       check=True, timeout=10)
    metadata = json.loads(message)
    payload = base64.b64decode(metadata['runner'], validate=True)
    version = runner_version(payload)
    if '.'.join(map(str, version)) != metadata['version']:
        raise ValueError('签名版本与节点执行器不一致')
    return payload, version


def receive_update(cfg):
    from manage import atomic, lock
    envelope = sys.stdin.buffer.read(UPDATE_LIMIT + 1)
    try:
        payload, offered = verified_runner(cfg, envelope)
    except (ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError) as exc:
        raise ValueError('签名无效或更新包损坏') from exc
    target = ROOT / 'actions.py'
    with lock('update.lock'):
        current = runner_version(target.read_bytes())
        if offered > current:
            atomic(target, payload)
    result = 'updated' if offered > current else 'current'
    print('NUTDASH_UPDATE {} {}'.format('.'.join(map(str, max(current, offered))), result))
    return 0


def configured_script_path():
    configured = ROOT / 'script-path.json'
    if configured.is_symlink():
        raise ValueError('脚本路径配置不能是符号链接')
    if configured.is_file():
        record = json.loads(configured.read_text(encoding='utf-8'))
        if isinstance(record, dict) and isinstance(record.get('path'), str):
            return record['path']
        raise ValueError('脚本路径配置无效')
    return ''


def validate_linux_script(value):
    path = Path(value)
    if (not path.is_absolute() or path.as_posix() != value or '..' in path.parts
            or path.suffix != '.sh' or path.name.endswith('.exam.sh')):
        raise ValueError('请输入非演练脚本的 .sh 绝对路径')
    roots = [ROOT]
    policy = ROOT / 'script-roots.json'
    if policy.is_symlink():
        raise ValueError('脚本目录配置不能是符号链接')
    if policy.is_file():
        entries = json.loads(policy.read_text(encoding='utf-8'))
        if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
            raise ValueError('script-roots.json 应为绝对路径列表')
        for entry in entries:
            directory = Path(entry)
            if not directory.is_absolute() or '..' in directory.parts or directory == Path('/'):
                raise ValueError('请指定明确的脚本目录，不能使用根目录')
            roots.append(directory)
    if not any(root in path.parents for root in roots):
        raise ValueError('目录未经受控节点批准。默认目录为 /opt/ups-node；其他目录由节点管理员写入 script-roots.json')
    for item in (path, *path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            raise ValueError('受控节点上的路径不存在：' + str(item)) from None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('请使用节点上的实际路径，以下路径是符号链接：' + str(item))
        expected = stat.S_ISREG if item == path else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('脚本及其上级目录必须由 root 持有，并禁止普通用户写入：' + str(item))
    return path


def script_argument(encoded):
    try:
        value = '' if encoded == '-' else base64.b64decode(encoded, altchars=b'-_', validate=True).decode('utf-8')
    except (UnicodeError, binascii.Error):
        raise ValueError('脚本路径编码无效') from None
    if len(value.encode('utf-8')) > 240 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('脚本路径格式无效')
    return value


def check_script(path):
    script = validate_linux_script(str(path))
    subprocess.run(['/bin/bash', '-n', str(script)], check=True, timeout=6)
    return script


def validate_windows_script(value):
    path = Path(value)
    if (not path.is_absolute() or path.parent != ROOT or path.suffix.lower() not in ('.bat', '.cmd')
            or any(c in path.name for c in '%!&|^<>()"') or ':' in path.name):
        raise ValueError('请选择节点安装目录内的 BAT/CMD 绝对路径，文件名不得包含批处理控制字符')
    if not path.is_file():
        raise ValueError('受控节点上的 BAT/CMD 不存在：' + value)
    for item in (ROOT, path):
        if item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('安装目录及脚本必须为实际路径，不能使用链接或重解析点')
    # A SYSTEM task may only run a custom script that ordinary accounts cannot replace or edit.
    acl_check = (
        "$ErrorActionPreference='Stop'; $trusted=@('S-1-5-18','S-1-5-32-544'); "
        "foreach($path in @($env:UPS_SCRIPT_ROOT,$env:UPS_SCRIPT_FILE)){ "
        "$acl=Get-Acl -LiteralPath $path; "
        "if($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted){exit 2}; "
        "foreach($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])){ "
        "if($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $trusted "
        "-and ([int]$rule.FileSystemRights -band 852310)){exit 2}}}; exit 0"
    )
    check = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', acl_check],
                           env=dict(os.environ, UPS_SCRIPT_ROOT=str(ROOT), UPS_SCRIPT_FILE=str(path)),
                           capture_output=True, timeout=8)
    if check.returncode:
        raise ValueError('安装目录和脚本须由 Administrators 或 SYSTEM 所有，且仅允许这两者写入')
    return path


def default_script(windows):
    if not windows:
        return ROOT / 'safe_shutdown.sh'
    cmd = ROOT / 'safe_shutdown.cmd'
    bat = ROOT / 'safe_shutdown.bat'
    return cmd if cmd.exists() or cmd.is_symlink() else bat


def script_operation(encoded=None, operation='set'):
    windows = os.name == 'nt'
    default = default_script(windows)
    validate = validate_windows_script if windows else check_script
    details = {}
    if encoded is not None:
        value = script_argument(encoded)
        if operation == 'set':
            from manage import atomic, lock
            with lock('shutdown.lock'):
                if value:
                    validate(value)
                atomic(ROOT / 'script-path.json', json.dumps({'path': value}).encode('utf-8'))
        else:
            script = validate(str(value or default))
            details['tested'] = str(script)
            if operation == 'preview':
                with script.open('rb') as source:
                    content = source.read(8193)
                try:
                    preview = content[:8192].decode('utf-8-sig')
                except UnicodeDecodeError:
                    preview = content[:8192].decode('mbcs' if windows else 'utf-8', errors='replace')
                details.update(preview=preview, truncated=len(content) > 8192)
    print('NUTDASH_SCRIPT ' + json.dumps(dict(path=configured_script_path(), default=str(default), **details)))
    return 0


def local_command():
    windows = os.name == 'nt'
    configured = configured_script_path()
    if configured:
        local = validate_windows_script(configured) if windows else validate_linux_script(configured)
        return local, ['cmd.exe', '/d', '/c', str(local)] if windows else ['/bin/bash', str(local)]
    local = default_script(windows)
    if local.is_symlink():
        raise ValueError('safe_shutdown 不得为符号链接')
    if local.is_file():
        if not windows:
            validate_linux_script(str(local))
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
    windows = os.name == 'nt'
    command = os.environ.get('SSH_ORIGINAL_COMMAND', '')
    if command == 'nutdash-update ' + config['node_id']:
        return receive_update(config)
    if command == 'nutdash-script-get ' + config['node_id']:
        return script_operation()
    for operation in ('set', 'test', 'preview'):
        prefix = 'nutdash-script-{} {} '.format(operation, config['node_id'])
        if command.startswith(prefix) and len(command) <= len(prefix) + 320:
            return script_operation(command[len(prefix):], operation)
    local, binary = local_command()
    if command == 'nutdash-check ' + config['node_id']:
        if local.exists() and not windows:
            subprocess.run(['/bin/bash', '-n', str(local)], check=True, timeout=10)
        if not local.exists() and not Path(binary[0]).is_file():
            raise ValueError('找不到系统关机命令，请安装 safe_shutdown 脚本')
        print('NUTDASH_OK {} {} {}'.format(config['node_id'], VERSION, str(local) if local.exists() else 'system'))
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
