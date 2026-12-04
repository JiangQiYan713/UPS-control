#!/usr/bin/env python3
"""Restore the first recorded legacy service enable/active states (no data deletion)."""
import json
import subprocess
import sys

import layout

root = layout.resolve(sys.argv[1] if len(sys.argv) > 1 else None)
states = sorted((root / 'backups').glob('legacy-*/service-states.json'))
if not states:
    raise SystemExit('没有旧服务状态备份，请人工检查。')
saved = json.loads(states[0].read_text())
for unit in ['ups-event-watch.service', 'ups-executor.service']:
    original = saved.get(unit, {})
    if original.get('is-enabled') == 'enabled':
        subprocess.run(['systemctl', 'enable', unit], check=True)
    if original.get('is-active') == 'active':
        subprocess.run(['systemctl', 'start', unit], check=True)
print('已按首份迁移记录恢复旧自定义服务；NUT 配置与原始数据没有改动。')
