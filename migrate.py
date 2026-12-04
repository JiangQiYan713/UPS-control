#!/usr/bin/env python3
"""Non-destructive, WAL-consistent legacy archive and event import."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime
from core import Controller, atomic_json, utc
import layout


def redact(value):
    if isinstance(value, dict):
        return {k: ('[已隐藏]' if re.search(r'password|passwd|token|secret|credential|private.?key', k, re.I) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def snapshot_db(source, target):
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    reader = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    writer = sqlite3.connect(str(target))
    try:
        reader.backup(writer)
        if writer.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('数据库完整性校验失败: ' + str(source))
    finally:
        writer.close()
        reader.close()
    target.chmod(0o600)


def migrate(root=None, source_root=Path('/')):
    root = root or layout.resolve()
    root, source_root = Path(root).resolve(), Path(source_root).resolve()
    if (root / 'runtime/service.lock').exists():
        import fcntl
        lock = open(root / 'runtime/service.lock', 'a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('请先停止新版服务再迁移')
    app = Controller(root)
    stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + str(time.time_ns() % 1000000)
    archive = root / 'backups' / ('legacy-' + stamp)
    archive.mkdir(mode=0o700)
    sources = ['var/lib/ups-event-watch', 'var/lib/ups-shutdown-dryrun',
               'usr/local/lib/ups-event-watch', 'etc/ups-event-watch', 'etc/ups-shutdown-dryrun',
               'etc/ups-executor', 'etc/nut', 'run/ups-event-watch/runtime.json',
               'var/log/ups-events.log', 'root/ladis-blazer-test.log', 'root/ladis-short-power-test.log']
    etc = source_root / 'etc'
    if etc.exists():
        sources += [str(p.relative_to(source_root)) for p in etc.glob('ups*.json')]
        sources += [str(p.relative_to(source_root)) for p in etc.glob('ups*.conf')]
    report = {'created': utc(), 'archive': str(archive.relative_to(root)), 'copied': [],
              'missing': [], 'errors': [], 'imported_events': 0, 'policy_evidence': [], 'configs': [],
              'note': '旧代码与策略原样归档；没有执行旧脚本，没有自动启用实际关机。新版阈值需在网页核对。'}
    try:
        for relative in sources:
            base = source_root / relative
            if not base.exists():
                report['missing'].append(relative)
                continue
            paths = [base] if base.is_file() else sorted(base.rglob('*'))
            for source in paths:
                rel = source.relative_to(source_root)
                if source.is_symlink():
                    report['errors'].append(str(rel) + ': 跳过符号链接')
                    continue
                if not source.is_file() or source.name.endswith(('-wal', '-shm', '.pyc', '.lock')):
                    continue
                target = archive / rel
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    with open(source, 'rb') as f:
                        header = f.read(16)
                    if header == b'SQLite format 3\x00':
                        snapshot_db(source, target)
                    else:
                        shutil.copyfile(source, target)
                        target.chmod(0o600)
                    digest = hashlib.sha256(target.read_bytes()).hexdigest()
                    report['copied'].append({'path': str(rel), 'size': target.stat().st_size, 'sha256': digest})
                    if source.suffix == '.json' and target.stat().st_size < 2 * 1024 * 1024:
                        try:
                            report['configs'].append({'path': str(rel), 'content': redact(json.loads(target.read_text()))})
                        except (ValueError, UnicodeError):
                            pass
                    if source.suffix in ('.py', '.sh') and target.stat().st_size < 2 * 1024 * 1024:
                        for n, line in enumerate(target.read_text(errors='replace').splitlines(), 1):
                            if re.search(r'shutdown|poweroff|dry.?run|onbatt|rehears|grace|timeout|countdown', line, re.I):
                                if not re.search(r'password|token|secret', line, re.I):
                                    report['policy_evidence'].append({'path': str(rel), 'line': n, 'text': line[:300]})
                except Exception as e:
                    report['errors'].append(str(rel) + ': ' + str(e))
        legacy_db = archive / 'var/lib/ups-event-watch/events.sqlite3'
        if legacy_db.exists():
            old = sqlite3.connect(legacy_db.as_uri() + '?mode=ro', uri=True)
            old.row_factory = sqlite3.Row
            try:
                tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'outbox' in tables:
                    for row in old.execute('SELECT * FROM outbox ORDER BY seq'):
                        payload = json.loads(row['payload'])
                        ts = datetime.fromisoformat(payload['sent_at_utc'].replace('Z', '+00:00')).timestamp()
                        payload['_legacy_delivery'] = {k: row[k] for k in ['status', 'attempts', 'last_error', 'accepted_at'] if k in row.keys()}
                        event = app.record(payload.get('event_type', 'legacy_event'), payload,
                                           test=bool(payload.get('is_test')), notify=False, ts=ts,
                                           uid='legacy:' + row['event_id'], source='legacy-import')
                        report['imported_events'] += int(event is not None)
                report['legacy_tables'] = sorted(tables)
            finally:
                old.close()
        # Preserve NUT configuration as a reference; the existing USB driver/server remain managed by NUT.
        if source_root == Path('/') and shutil.which('systemctl'):
            states = {}
            for unit in ['ups-event-watch.service', 'ups-executor.service', 'nut-monitor.service']:
                states[unit] = {}
                for verb in ['is-active', 'is-enabled']:
                    p = subprocess.run(['systemctl', verb, unit], capture_output=True, text=True)
                    states[unit][verb] = p.stdout.strip()
                p = subprocess.run(['systemctl', '--no-pager', 'cat', unit], capture_output=True, text=True)
                (archive / (unit + '.txt')).write_text(p.stdout)
            atomic_json(archive / 'service-states.json', states)
            report['service_states'] = states
        report['policy_evidence'] = report['policy_evidence'][:1500]
        atomic_json(archive / 'manifest.json', report)
        atomic_json(root / 'data/migration-report.json', report)
        app.store.audit('legacy_migration', json.dumps({'archive': report['archive'], 'imported': report['imported_events'], 'errors': report['errors']}))
    finally:
        app.close()
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-root', default='/')
    parser.add_argument('--data', help='数据目录（默认同 app.py）')
    args = parser.parse_args()
    os.umask(0o077)
    data = layout.resolve(args.data)
    layout.prepare(data)
    report = migrate(root=data, source_root=Path(args.source_root))
    print(json.dumps({k: report[k] for k in ['archive', 'imported_events', 'missing', 'errors', 'note']}, ensure_ascii=False, indent=2))
    if report['errors']:
        raise SystemExit('迁移存在错误；请查看 data/migration-report.json，未完成旧服务切换。')
