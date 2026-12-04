"""Keep a battery-backed monitor in power-saver during confirmed UPS outages."""
import json
import logging
from pathlib import Path
import shutil
import subprocess
import time

from layout import atomic_json

PROFILES = {'power-saver', 'balanced', 'performance'}
STATE = Path('runtime/laptop-power.json')


def internal_battery(supplies=Path('/sys/class/power_supply')):
    for entry in supplies.glob('*'):
        try:
            if (entry / 'type').read_text().strip() != 'Battery':
                continue
            scope = entry / 'scope'
            if not scope.exists() or scope.read_text().strip() != 'Device':
                return True
        except OSError:
            continue
    return False


class LaptopPower:
    def __init__(self, data, setting):
        self.enabled = setting == 'enabled' or (setting == 'auto' and internal_battery())
        self.path = data / STATE
        self.original = None
        self.target = None
        self.applied = False
        self.retry_at = 0
        self.desired = None
        self.blocked = False
        try:
            if self.path.is_file():
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                if (not isinstance(saved, dict) or saved.get('profile') not in PROFILES
                        or not isinstance(saved.get('ups'), str)):
                    raise ValueError('笔记本电源状态文件无效')
                self.original, self.target = saved['profile'], saved['ups']
        except (OSError, ValueError, TypeError) as exc:
            self.blocked = True
            logging.warning('无法读取笔记本电源状态：%s', exc)

    def profile(self, *args):
        executable = shutil.which('powerprofilesctl')
        if executable is None:
            raise OSError('系统未安装 powerprofilesctl（power-profiles-daemon）')
        return subprocess.run([executable, *args], text=True, capture_output=True, check=True, timeout=3).stdout.strip()

    def restore(self):
        if self.blocked:
            raise ValueError('请修复或备份损坏的笔记本电源状态文件')
        if self.original is not None:
            if self.profile('get') != self.original:
                self.profile('set', self.original)
            self.path.unlink()
            logging.info('笔记本已恢复原电源配置：%s', self.original)
            self.original = self.target = None
        self.applied = False

    def reconcile(self, mode, ups):
        if self.blocked or (self.target is not None and self.target != ups):
            return
        if self.desired != mode:
            self.desired, self.retry_at = mode, 0
        if time.monotonic() < self.retry_at:
            return
        try:
            if mode == 'OL':
                self.restore()
            elif self.enabled and not self.applied:
                current = self.profile('get')
                if current not in PROFILES:
                    raise ValueError('未知电源配置：' + current)
                if self.original is None and current != 'power-saver':
                    atomic_json(self.path, {'profile': current, 'ups': ups})
                    self.original, self.target = current, ups
                if current != 'power-saver':
                    self.profile('set', 'power-saver')
                    logging.info('UPS 已转电池供电，笔记本已进入节电模式')
                self.applied = True
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.retry_at = time.monotonic() + 30
            logging.warning('笔记本电源配置切换失败，30 秒后重试：%s', exc)
