#!/usr/bin/env python3
"""程序包与数据目录分离（2.1 起）。

  上级目录/
    UPS-Control/        程序包：升级时直接用新 zip 解压覆盖，里面没有任何需要保留的东西
    UPS-Control-data/   配置与数据：升级不会碰它

数据目录默认是程序包旁边的 UPS-Control-data，可用环境变量 UPS_DATA_DIR 或 app.py --data 指定。
程序包里的 templates/ 只是模板：首次启动时复制到数据目录，之后以数据目录里的文件为准。
"""
import fcntl
import json
import os
from pathlib import Path
import shutil
import time

PACKAGE = Path(__file__).resolve().parent
DATA_NAME = 'UPS-Control-data'
DATA_DIRS = ['config', 'data', 'logs', 'runtime', 'runtime/jobs', 'backups', 'scripts', 'scripts/history',
             'botconfig', 'shutdown']
# ≤2.0.0 放在程序包内、需要保留的配置和数据（runtime 里只有 Matrix 登录缓存值得带走）。
LEGACY_ITEMS = ['config', 'data', 'logs', 'backups', 'scripts', 'botconfig', 'shutdown',
                'runtime/matrix-session.json']
LEGACY_MARKERS = ['config/settings.json', 'data/ups.sqlite3', 'botconfig/matrix.json', 'shutdown/shutdown.json']
# 模板里的说明和示例每次启动都刷新成新版；用户自己的文件（无 .example / 不是 README）只在缺失时复制。
DOC_NAMES = ('README.md',)
README = '''UPS Control 配置与数据目录
============================
这里保存全部配置和数据，升级程序时不要删除本目录。
升级：sudo bash stop.sh -> 用新 zip 解压覆盖程序目录 -> sudo bash start.sh

  config/settings.json      监测参数与邮件（config/run.conf 是上次启动的地址/端口）
  config/web.json           面板监听与协议（可选，参考 config/web.example.json）
  botconfig/matrix.json     Matrix 通知（参考 botconfig/matrix.example.json）
  shutdown/shutdown.json    安全关机设备列表（参考 shutdown/shutdown.example.json）
  shutdown/id_ed25519*      远程关机用的 SSH 密钥
  scripts/*.sh              本机事件脚本与关机脚本
  data/ups.sqlite3          采样、事件、通知记录
  logs/                     运行日志
  backups/                  旧版迁移备份
  runtime/                  运行时文件（PID、锁、Matrix 登录缓存）
README.md 与 *.example.* 由程序在每次启动时更新，请不要修改它们；其余文件程序不会覆盖。
'''


def resolve(explicit=None, package=PACKAGE):
    raw = explicit or os.environ.get('UPS_DATA_DIR') or str(Path(package).resolve().parent / DATA_NAME)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError('数据目录必须是绝对路径：' + raw)
    path = path.resolve()
    pkg = Path(package).resolve()
    if path == pkg or pkg in path.parents or path in pkg.parents:
        raise ValueError('数据目录不能与程序包互相包含（否则解压覆盖时可能误删数据）：' + str(path))
    return path


def has_data(folder):
    return any((Path(folder) / m).exists() for m in LEGACY_MARKERS)


def running(folder):
    """该目录（新版数据目录或旧版程序包）的服务是否正在运行。"""
    lock = Path(folder) / 'runtime/service.lock'
    if not lock.exists():
        return False
    with open(lock, 'a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


def _copy(src, dst):
    if src.is_symlink():
        raise ValueError('拒绝迁移符号链接：' + str(src))
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(src, dst)


def adopt(source, data, remove_source=False):
    """把 ≤2.0.0 的包内配置和数据复制到数据目录。返回已迁移的条目。

    只往“空”数据目录迁移（没有 settings.json / 数据库 / matrix.json / shutdown.json），绝不覆盖已有数据。
    remove_source=True 用于程序包内的旧数据：复制成功后从程序包删除，避免两份配置分不清该改哪一份。
    """
    source, data = Path(source).resolve(), Path(data).resolve()
    if not has_data(source):
        raise ValueError('{} 里没有找到旧版配置或数据'.format(source))
    if has_data(data):
        raise ValueError('数据目录 {} 已有配置或数据，为避免覆盖，未迁移'.format(data))
    if running(source):
        raise ValueError('{} 的服务仍在运行，请先在该目录执行 sudo bash stop.sh'.format(source))
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    moved = []
    for item in LEGACY_ITEMS:
        src = source / item
        if src.exists() or src.is_symlink():
            _copy(src, data / item)
            moved.append(item)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    (data / 'logs').mkdir(exist_ok=True, mode=0o700)
    with open(data / 'logs/layout-migration.log', 'a', encoding='utf-8') as f:
        f.write('{} 从 {} 迁移：{}{}\n'.format(stamp, source, ', '.join(moved),
                                             '（已从程序包删除原件）' if remove_source else '（原目录保留不变）'))
    if remove_source:
        for item in moved:
            src = source / item
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
        # 包内 runtime/ 只剩旧的锁、PID 和任务临时文件，一并清掉，程序包里不再留任何运行数据。
        if (source / 'runtime').is_dir() and not (source / 'runtime').is_symlink():
            shutil.rmtree(source / 'runtime')
    return moved


def prepare(data, package=PACKAGE):
    """建立数据目录结构并放入模板。返回需要提示用户的消息列表。"""
    data, package = Path(data), Path(package)
    notes = []
    if has_data(package):
        # 解压到了旧版目录、或旧版文件夹被改名为 UPS-Control：包内还留着旧数据。
        if has_data(data):
            notes.append('提示：程序包内仍有旧版配置/数据（{}），但数据目录已有数据，未自动迁移；'
                         '确认不需要后可删除程序包内的 config data botconfig shutdown scripts 等目录'.format(package))
        else:
            moved = adopt(package, data, remove_source=True)
            notes.append('已把程序包内的旧版配置和数据移到数据目录 {}：{}'.format(data, ', '.join(moved)))
    if data.is_symlink():
        raise ValueError('数据目录不能是符号链接：' + str(data))
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(data, 0o700)
    for folder in DATA_DIRS:
        p = data / folder
        if p.is_symlink():
            raise ValueError('数据目录中的 {} 不能是符号链接'.format(folder))
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
    templates = package / 'templates'
    for src in sorted(templates.rglob('*')):
        if not src.is_file():
            continue
        rel = src.relative_to(templates)
        dst = data / rel
        if dst.is_symlink():
            raise ValueError('拒绝写入符号链接：' + str(dst))
        doc = src.name in DOC_NAMES or '.example.' in src.name
        if doc or not dst.exists():
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o700 if dst.suffix == '.sh' else 0o600)
    (data / 'README.txt').write_text(README, encoding='utf-8')
    if not has_data(data):
        for sibling in sorted(data.parent.iterdir()):
            if sibling.is_dir() and sibling not in (data, package.resolve()) and (sibling / 'app.py').exists() and has_data(sibling):
                notes.append('提示：发现旧版程序目录 {}（数据在包内）。如需沿用其配置和历史数据，请先在那里停止服务，'
                             '然后执行 sudo bash import-old.sh {}'.format(sibling, sibling))
    return notes


def atomic_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + '.tmp')
    with open(temp, 'w', encoding='utf-8') as f:
        os.chmod(temp, 0o600)
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def write_run_conf(data, host, port, tls):
    """记住上次成功启动的参数，start.sh 不带参数时沿用。"""
    path = Path(data) / 'config/run.conf'
    tmp = path.with_name('run.conf.tmp')
    tmp.write_text('HOST={}\nPORT={}\nTLS={}\n'.format(host, port, int(bool(tls))), encoding='utf-8')
    os.replace(tmp, path)
