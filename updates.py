"""Verified portable-package update for the monitor."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
from urllib.request import Request, urlopen
import zipfile

from core import VERSION

REPOSITORY = 'https://github.com/JiangQiYan713/UPS-control'
API = 'https://api.github.com/repos/JiangQiYan713/UPS-control/releases'
LIMIT = 32 * 1024 * 1024


def version(value):
    match = re.fullmatch(r'v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.(0|[1-9]\d*))?', value)
    if not match:
        raise ValueError('无法识别版本号：' + value)
    major, minor, patch, rc = match.groups()
    return int(major), int(minor), int(patch), rc is None, int(rc or 0)


def read_url(url, maximum):
    request = Request(url, headers={'User-Agent': 'UPS-Control/' + VERSION})
    with urlopen(request, timeout=20) as response:
        if not response.geturl().startswith('https://'):
            raise ValueError('GitHub 连接必须使用 HTTPS')
        result = response.read(maximum + 1)
    if len(result) > maximum:
        raise ValueError('GitHub 响应超过大小限制')
    return result


def candidates():
    current = version(VERSION)
    releases = json.loads(read_url(API + '?per_page=30', LIMIT))
    result = []
    for release in releases:
        tag = release.get('tag_name', '')
        try:
            key = version(tag)
        except ValueError:
            continue
        if key <= current or release['draft'] or (current[3] and release['prerelease']):
            continue
        name = 'UPS-Control-Portable-{}.zip'.format('v' + tag.lstrip('v'))
        url = '{}/releases/download/{}/{}'.format(REPOSITORY, tag, name)
        for asset in release['assets']:
            if asset['name'] == name and asset['browser_download_url'] == url:
                result.append((key, tag, asset))
    return max(result, key=lambda item: item[0], default=None)


def extract(zip_path, destination, tag):
    destination.mkdir(mode=0o755)
    destination.chmod(0o755)
    with zipfile.ZipFile(zip_path) as archive:
        entries = {}
        size = 0
        for item in archive.infolist():
            original = item.filename
            name = PurePosixPath(original)
            mode = item.external_attr >> 16
            if (original != name.as_posix() + ('/' if item.is_dir() else '')
                    or not name.parts or name.parts[0] != 'UPS-Control'
                    or '..' in name.parts or '\\' in original
                    or stat.S_IFMT(mode) not in (0, stat.S_IFDIR, stat.S_IFREG)):
                raise ValueError('更新包存在不安全的路径或文件类型')
            if item.is_dir():
                continue
            if len(name.parts) < 2:
                raise ValueError('更新包应包含 UPS-Control/ 目录')
            path = name.relative_to('UPS-Control').as_posix()
            size += item.file_size
            if path in entries or size > LIMIT or len(entries) >= 500:
                raise ValueError('更新包存在重复文件或超过大小限制')
            entries[path] = item
        manifest_path = 'MANIFEST.json'
        if manifest_path not in entries:
            raise ValueError('更新包缺少文件清单')
        manifest = json.loads(archive.read(entries[manifest_path]))
        if version(manifest['version']) != version(tag):
            raise ValueError('更新包内版本与 GitHub 标签不一致')
        manifest_files = {row['path']: row for row in manifest['files']}
        if (len(manifest_files) != len(manifest['files'])
                or set(entries) != set(manifest_files) | {manifest_path}
                or not {'nutdash.py', 'app.py', 'start.sh', 'stop.sh'} <= entries.keys()):
            raise ValueError('更新包清单不匹配，或不支持自动更新')
        for path, item in entries.items():
            content = archive.read(item)
            if path != manifest_path:
                row = manifest_files[path]
                if len(content) != row['size'] or hashlib.sha256(content).hexdigest() != row['sha256']:
                    raise ValueError('更新包文件校验失败：' + path)
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            for parent in target.relative_to(destination).parents:
                (destination / parent).chmod(0o755)
            target.write_bytes(content)
            target.chmod(0o755 if path == 'nutdash.py' or (item.external_attr >> 16) & 0o100 else 0o644)


def monitor_update(package, apply, run, is_running):
    found = candidates()
    if found is None:
        print('当前版本 {}，未发现更新的可部署版本。'.format(VERSION))
        return 0
    _, tag, asset = found
    print('当前版本 {}，GitHub 可用版本 {}。'.format(VERSION, tag))
    if not apply:
        return 0
    digest = asset.get('digest') or ''
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', digest):
        raise ValueError('GitHub 未提供部署 ZIP 的 SHA-256，已取消更新')
    content = read_url(asset['browser_download_url'], LIMIT)
    if 'sha256:' + hashlib.sha256(content).hexdigest() != digest:
        raise ValueError('部署 ZIP 与 GitHub 记录的 SHA-256 不一致')
    work = Path(tempfile.mkdtemp(prefix='.ups-control-update-', dir=str(package.parent)))
    stage = work / 'stage'
    backup = work / 'previous'
    archive = work / 'package.zip'
    try:
        archive.write_bytes(content)
        extract(archive, stage, tag)
        if (package / '.git').exists():
            raise ValueError('此目录是 Git 工作区，请使用部署 ZIP 安装后再自动更新')
        if any((package / item).exists() for item in layout_markers()):
            raise ValueError('程序目录内还有旧配置或数据，请先迁移再更新')
        if run('stop'):
            raise ValueError('未能停止旧服务')
        try:
            os.replace(package, backup)
        except OSError:
            run('start')
            raise
        try:
            os.replace(stage, package)
            if run('start') or not is_running():
                raise ValueError('新版本启动失败')
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            if package.exists():
                if run('stop'):
                    raise ValueError('无法停止新服务，请手动恢复 ' + str(backup)) from exc
                os.replace(package, stage)
            os.replace(backup, package)
            if run('start') or not is_running():
                raise ValueError('已恢复旧程序，但旧服务未能启动') from exc
            raise ValueError('更新失败，已恢复旧版本：' + str(exc)) from exc
        print('已更新并重新启动。旧程序备份：' + str(backup))
        return 0
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(stage, ignore_errors=True)
        if not backup.exists():
            work.rmdir()


def layout_markers():
    # The upgrade only replaces the application; do not move an older in-tree data directory.
    return ('config/settings.json', 'data/ups.sqlite3', 'shutdown/shutdown.json', 'botconfig/matrix.json')
