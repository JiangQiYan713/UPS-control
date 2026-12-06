"""Versioned, platform-neutral node shutdown entry point."""
import ast
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

VERSION = '1.3.2'
ROOT = Path(__file__).resolve().parent
UPDATE_LIMIT = 1024 * 1024
UPDATE_NAMESPACE = 'nutdash-node-v1'
SCRIPT_NAMESPACE = 'nutdash-node-script-v1'
SCRIPT_LIMIT = 64 * 1024


class SignatureError(ValueError):
    pass


def runner_version(data):
    tree = ast.parse(data)
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(isinstance(x, ast.Name) and x.id == 'VERSION' for x in statement.targets):
            value = ast.literal_eval(statement.value)
            if isinstance(value, str) and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', value):
                return tuple(map(int, value.split('.')))
    raise ValueError('节点执行器版本无效')


def verified_message(cfg, envelope, namespace):
    if len(envelope) > UPDATE_LIMIT:
        raise ValueError('节点更新包超过大小限制')
    document = json.loads(envelope)
    message = base64.b64decode(document['signed'], validate=True)
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        allowed = base / 'allowed-signers'
        allowed.write_bytes(('ups-monitor ' + cfg['signing_key'] + '\n').encode('ascii'))
        signature = base / 'signature'
        # Older ssh-keygen builds require an LF-terminated armor header, including on Windows.
        signature.write_bytes(document['signature'].encode('ascii'))
        message_file = base / 'message'
        message_file.write_bytes(message)
        try:
            # Use regular file handles from both Windows OpenSSH forced commands and local updates.
            # A pipe can leave the Win32 client waiting for end-of-input or output closure.
            with message_file.open('rb') as source, (base / 'verify.log').open('w+b') as report:
                process = subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', str(allowed), '-I', 'ups-monitor',
                                          '-n', namespace, '-s', str(signature)], stdin=source,
                                         stdout=report, stderr=subprocess.STDOUT, timeout=10)
                report.seek(0)
                error = report.read(8192).lower()
        except FileNotFoundError:
            raise SignatureError('节点找不到 ssh-keygen，请安装 OpenSSH 客户端') from None
        except subprocess.TimeoutExpired:
            raise SignatureError('节点 OpenSSH 读取签名文件超时，请在节点本机检查 ssh-keygen') from None
        if process.returncode:
            if any(message in error for message in (b'unknown option', b'invalid option', b'illegal option')):
                raise SignatureError('节点 OpenSSH 不支持签名验证，请检查 ssh-keygen -Y verify') from None
            if b'missing header' in error or b'sshsig_armor' in error:
                raise SignatureError('签名文件格式无效：OpenSSH 无法读取签名头') from None
            raise SignatureError('签名验证失败，请核对节点登记的签名公钥和监控机签名密钥') from None
    return json.loads(message)


def verified_runner(cfg, envelope):
    metadata = verified_message(cfg, envelope, UPDATE_NAMESPACE)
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
    except SignatureError:
        raise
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
    windows_item(ROOT, directory=True)
    windows_item(path)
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


def windows_item(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not kind(info.st_mode)
            or not directory and info.st_nlink != 1):
        raise ValueError('安装目录及脚本必须为实际路径，不能使用链接或重解析点：' + str(path))


def protect_windows_path(path, *, directory=False):
    windows_item(path, directory=directory)
    acl_command = (
        "$ErrorActionPreference='Stop'; $path=$env:UPS_ACL_PATH; "
        "$admins=[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'); "
        "$system=[Security.Principal.SecurityIdentifier]::new('S-1-5-18'); "
        "if ($env:UPS_ACL_DIRECTORY -eq '1') { "
        "$acl=[Security.AccessControl.DirectorySecurity]::new(); $inherit='ContainerInherit,ObjectInherit' "
        "} else { $acl=[Security.AccessControl.FileSecurity]::new(); $inherit='None' }; "
        "$acl.SetAccessRuleProtection($true,$false); $acl.SetOwner($admins); "
        "foreach($sid in @($admins,$system)){ $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new("
        "$sid,'FullControl',$inherit,'None','Allow')) }; Set-Acl -LiteralPath $path -AclObject $acl"
    )
    proc = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', acl_command],
                          env=dict(os.environ, UPS_ACL_PATH=str(path), UPS_ACL_DIRECTORY=str(int(directory))),
                          capture_output=True, timeout=12)
    if proc.returncode:
        raise ValueError('无法修复 Windows 所有者或 ACL，请使用管理员身份检查：' + str(path))


def repair_windows_defaults(root):
    paths = [root / name for name in ('safe_shutdown.bat', 'safe_shutdown.cmd')]
    present = [path for path in paths if path.exists() or path.is_symlink()]
    for path in present:
        windows_item(path)
    protect_windows_path(root, directory=True)
    for path in present:
        protect_windows_path(path)


def read_editable_script(script, windows):
    with script.open('rb') as source:
        content = source.read(SCRIPT_LIMIT + 1)
    if len(content) > SCRIPT_LIMIT or b'\0' in content:
        raise ValueError('网页编辑仅支持不超过 64 KiB 的文本脚本')
    try:
        encoding = 'utf-8-sig' if content.startswith(b'\xef\xbb\xbf') else 'utf-8'
        text = content.decode(encoding)
    except UnicodeDecodeError:
        if not windows:
            raise ValueError('SH 脚本请先在节点上转换为 UTF-8') from None
        encoding = 'mbcs'
        text = content.decode(encoding)
    return content, text, encoding


def write_script(script, revision, text, windows):
    from manage import atomic, lock
    with lock('shutdown.lock'):
        script = (validate_windows_script if windows else validate_linux_script)(str(script))
        previous, _, encoding = read_editable_script(script, windows)
        active = hashlib.sha256(previous).hexdigest()
        if revision != active:
            raise ValueError('脚本已在节点上变更，请重新打开后再保存')
        newline = '\r\n' if windows and b'\r\n' in previous else '\n'
        content = text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', newline).encode(encoding)
        if len(content) > SCRIPT_LIMIT or b'\0' in content:
            raise ValueError('网页编辑仅支持不超过 64 KiB 的文本脚本')
        if content == previous:
            return {'revision': active, 'backup': '', 'saved': str(script)}
        mode = stat.S_IMODE(script.stat().st_mode) & 0o777
        with tempfile.NamedTemporaryFile(dir=str(script.parent), delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                if windows:
                    protect_windows_path(pending)
                else:
                    pending.chmod(mode)
                    check = subprocess.run(['/bin/bash', '-n', str(pending)], capture_output=True, timeout=6)
                    if check.returncode:
                        raise ValueError('Bash 语法检查失败：' + check.stderr.decode('utf-8', errors='replace')[-750:])
                if read_editable_script(script, windows)[0] != previous:
                    raise ValueError('脚本已在节点上变更，请重新打开后再保存')
                stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                backup = script.with_name('{}.{}.{}.bak'.format(script.name[:45], stamp, uuid.uuid4().hex[:12]))
                atomic(backup, previous)
                if windows:
                    protect_windows_path(backup)
                os.replace(pending, script)
            finally:
                pending.unlink(missing_ok=True)
    return {'revision': hashlib.sha256(content).hexdigest(), 'backup': str(backup), 'saved': str(script)}


def receive_script_edit(cfg, value):
    try:
        request = verified_message(cfg, sys.stdin.buffer.read(UPDATE_LIMIT + 1), SCRIPT_NAMESPACE)
        if (request['node_id'] != cfg['node_id'] or request['path'] != value
                or not re.fullmatch(r'[a-f0-9]{64}', request['revision']) or not isinstance(request['content'], str)):
            raise ValueError('更新目标不匹配')
    except SignatureError:
        raise
    except (ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise ValueError('脚本更新签名无效或目标不匹配') from exc
    windows = os.name == 'nt'
    script = value or str(default_script(windows))
    return write_script(script, request['revision'], request['content'], windows)


def default_script(windows):
    if not windows:
        return ROOT / 'safe_shutdown.sh'
    cmd = ROOT / 'safe_shutdown.cmd'
    bat = ROOT / 'safe_shutdown.bat'
    return cmd if cmd.exists() or cmd.is_symlink() else bat


def script_operation(encoded=None, operation='set', cfg=None):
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
        elif operation == 'write':
            details = receive_script_edit(cfg, value)
        else:
            inspect_path = validate_linux_script if operation == 'read' and not windows else validate
            script = inspect_path(str(value or default))
            details['tested'] = str(script)
            if operation == 'read':
                content, text, encoding = read_editable_script(script, windows)
                details.update(content=text, encoding=encoding, revision=hashlib.sha256(content).hexdigest())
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
    if windows and command == 'nutdash-repair-acl ' + config['node_id']:
        from manage import lock
        expected_root = Path(os.environ.get('SystemDrive', 'C:') + '/UPS-Node')
        if ROOT != expected_root:
            raise ValueError('Windows 自动权限修复仅适用于系统盘上的 UPS-Node 安装目录')
        with lock('shutdown.lock'):
            repair_windows_defaults(expected_root)
        print('NUTDASH_ACL_OK')
        return 0
    for operation in ('set', 'test', 'preview', 'read', 'write'):
        prefix = 'nutdash-script-{} {} '.format(operation, config['node_id'])
        if command.startswith(prefix) and len(command) <= len(prefix) + 320:
            return script_operation(command[len(prefix):], operation, config)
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
