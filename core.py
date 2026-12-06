#!/usr/bin/env python3
"""Portable UPS collector. Python 3.8+, standard library only."""
import copy
import csv
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import signal
import smtplib
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage

import matrix
from layout import atomic_json
from laptop_power import LaptopPower
import plan as planlib

VERSION = '2.5.0-rc.10'
LABELS = {'power_on_battery': '市电断开 / 电池供电', 'power_restored': '市电恢复',
          'low_battery': 'UPS 低电量', 'communication_lost': 'UPS 通信中断',
          'communication_restored': 'UPS 通信恢复', 'shutdown_due': '自动关机条件满足（旧版）',
          'safe_shutdown_started': '进入安全关机', 'safe_shutdown_finished': '负载节点关机流程结束',
          'safe_shutdown_interrupted': '安全关机流程被中断',
          'automation_result': '自动化执行结果', 'service_started': '监测服务启动',
          'mail_test': '邮件配置测试'}
EVENT_HOOKS = ('on_battery.sh', 'on_restore.sh', 'on_low_battery.sh')
IDLE = {'state': 'idle'}
SCRIPT_NAMES = ('on_battery.sh', 'on_restore.sh', 'on_low_battery.sh',
                'before_shutdown.sh', 'shutdown.sh')
DEFAULT = {
    'ups': 'ladis@127.0.0.1', 'ups_enabled': True, 'upsc_path': '/usr/bin/upsc', 'poll_seconds': 2,
    'confirm_samples': 2, 'communication_failures': 3, 'retention_days': 90,
    'host_label': socket.gethostname(), 'laptop_power_saver': 'auto',
    'smtp': {'enabled': False, 'host': '', 'port': 465, 'security': 'ssl',
             'username': '', 'password': '', 'sender': '', 'recipients': []},
    'automation': {'mode': 'dry-run', 'shutdown_after_seconds': 600,
                   'shutdown_on_low_battery': True, 'low_battery_grace_seconds': 10,
                   'script_timeout_seconds': 60,
                   'enabled_hooks': ['on_battery.sh', 'on_restore.sh',
                                     'on_low_battery.sh', 'before_shutdown.sh', 'shutdown.sh']}}


def utc(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat(timespec='seconds')


def email_address(value):
    if not isinstance(value, str) or len(value) > 254 or not re.fullmatch(r'[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+', value):
        raise ValueError('邮箱地址格式不正确')
    if any(ord(c) < 32 for c in value):
        raise ValueError('邮箱包含控制字符')
    return value


def validate(cfg):
    for key, lo, hi in [('poll_seconds', 1, 60), ('confirm_samples', 1, 10),
                        ('communication_failures', 1, 30), ('retention_days', 1, 3650)]:
        if type(cfg[key]) is not int or not lo <= cfg[key] <= hi:
            raise ValueError(key + ' 超出范围')
    if type(cfg['ups_enabled']) is not bool:
        raise ValueError('ups_enabled 必须为 true 或 false')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+@(?:[A-Za-z0-9_.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?', cfg['ups']):
        raise ValueError('UPS 名称格式应为 ladis@127.0.0.1')
    if cfg['upsc_path'] != '/usr/bin/upsc':
        raise ValueError('upsc_path 固定为 /usr/bin/upsc')
    if not isinstance(cfg['host_label'], str) or not 1 <= len(cfg['host_label']) <= 120 or any(ord(c) < 32 for c in cfg['host_label']):
        raise ValueError('主机名称格式不正确')
    if cfg['laptop_power_saver'] not in ('auto', 'enabled', 'disabled'):
        raise ValueError('laptop_power_saver 必须是 auto、enabled 或 disabled')
    smtp = cfg['smtp']
    if type(smtp['enabled']) is not bool or smtp['security'] not in ('ssl', 'starttls'):
        raise ValueError('SMTP 必须使用 SSL 或 STARTTLS')
    if type(smtp['port']) is not int or not 1 <= smtp['port'] <= 65535:
        raise ValueError('SMTP 端口不正确')
    for key in ['host', 'username', 'password', 'sender']:
        if not isinstance(smtp[key], str) or len(smtp[key]) > 1024 or '\n' in smtp[key] or '\r' in smtp[key]:
            raise ValueError('SMTP 字段格式不正确')
    if not isinstance(smtp['recipients'], list) or len(smtp['recipients']) > 100:
        raise ValueError('最多支持 100 个通知邮箱')
    seen = set()
    for r in smtp['recipients']:
        address = email_address(r['email'])
        if address.lower() in seen:
            raise ValueError('收件邮箱重复')
        seen.add(address.lower())
        if not isinstance(r['events'], list) or any(e not in LABELS for e in r['events']):
            raise ValueError('收件事件类型不正确')
    if smtp['enabled']:
        if not smtp['host'] or not smtp['recipients']:
            raise ValueError('请设置 SMTP 主机和至少一个收件人')
        email_address(smtp['sender'])
    a = cfg['automation']
    if a['mode'] not in ('dry-run', 'live') or type(a['shutdown_on_low_battery']) is not bool:
        raise ValueError('自动化模式不正确')
    for k, lo, hi in [('shutdown_after_seconds', 0, 604800), ('low_battery_grace_seconds', 0, 3600),
                     ('script_timeout_seconds', 1, 600)]:
        if type(a[k]) is not int or not lo <= a[k] <= hi:
            raise ValueError(k + ' 超出范围')
    if not isinstance(a['enabled_hooks'], list) or any(s not in SCRIPT_NAMES for s in a['enabled_hooks']):
        raise ValueError('未知脚本')
    return cfg


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.local = threading.local()
        self.db = sqlite3.connect(str(path), timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL,
          ts REAL NOT NULL, type TEXT NOT NULL, is_test INTEGER NOT NULL DEFAULT 0,
          source TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS events_time ON events(ts);
        CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY,ts REAL NOT NULL,
          status TEXT,valid INTEGER NOT NULL,values_json TEXT NOT NULL,error TEXT);
        CREATE INDEX IF NOT EXISTS samples_time ON samples(ts);
        CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL REFERENCES events(id),
          recipient TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
          next_attempt REAL NOT NULL DEFAULT 0,last_error TEXT,sent_at REAL,UNIQUE(event_id,recipient));
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL REFERENCES events(id),
          name TEXT NOT NULL,content TEXT NOT NULL,mode TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
          created REAL NOT NULL,finished REAL,result TEXT,UNIQUE(event_id,name));
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,ts REAL NOT NULL,action TEXT NOT NULL,detail TEXT NOT NULL);
        ''')
        # A job interrupted by a reboot may have caused side effects. Never replay it blindly.
        with self.tx() as db:
            db.execute("UPDATE jobs SET status='unknown',result='进程中断，实际结果未知；未自动重放',finished=? WHERE status='running'", (time.time(),))

    @contextmanager
    def tx(self):
        with self.lock:
            outer = not getattr(self.local, 'depth', 0)
            if outer:
                self.db.execute('BEGIN IMMEDIATE')
            self.local.depth = getattr(self.local, 'depth', 0) + 1
            try:
                yield self.db
                if outer:
                    self.db.commit()
            except BaseException:
                if outer:
                    self.db.rollback()
                raise
            finally:
                self.local.depth -= 1

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def get(self, key, default=None):
        rows = self.rows('SELECT value FROM state WHERE key=?', (key,))
        return json.loads(rows[0]['value']) if rows else default

    def set(self, key, value):
        with self.tx() as db:
            db.execute('INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, json.dumps(value)))

    def audit(self, action, detail=''):
        with self.tx() as db:
            db.execute('INSERT INTO audit(ts,action,detail) VALUES(?,?,?)', (time.time(), action, detail[:2000]))


class Controller:
    def __init__(self, root, reader=None, package=None):
        # root 是数据目录（2.1 起与程序包分开存放）；package 是程序包目录。
        self.root = Path(root).resolve()
        self.package = Path(package or Path(__file__).parent).resolve()
        for folder in ['config', 'data', 'logs', 'runtime', 'runtime/jobs', 'backups', 'scripts', 'scripts/history']:
            p = self.root / folder
            if p.is_symlink():
                raise ValueError('数据目录不能是符号链接: ' + folder)
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cfg_lock = threading.RLock()
        self.cfg_path = self.root / 'config/settings.json'
        if self.cfg_path.exists():
            self.cfg = json.loads(self.cfg_path.read_text())
            self.cfg.pop('auth', None)   # 2.0 起网页不再需要登录密码
        else:
            self.cfg = copy.deepcopy(DEFAULT)
            atomic_json(self.cfg_path, self.cfg)
        self.cfg.setdefault('ups_enabled', DEFAULT['ups_enabled'])
        self.cfg.setdefault('laptop_power_saver', DEFAULT['laptop_power_saver'])
        validate(self.cfg)
        self.laptop_power = LaptopPower(self.root, self.cfg['laptop_power_saver'])
        self.store = Store(self.root / 'data/ups.sqlite3')
        self.stop = threading.Event()
        self.reader = reader or self.read_ups
        self.observed_target = self.store.get('machine_target', self.cfg['ups'])
        reset_ups = not self.cfg['ups_enabled'] or self.observed_target != self.cfg['ups']
        self.failures = 0
        self.candidate = None
        self.candidate_count = 0
        self.machine = self.new_machine() if reset_ups else self.store.get('machine', self.new_machine())
        if reset_ups:
            self.observed_target = self.cfg['ups']
            self.store.set('machine_target', self.observed_target)
        self.latest = None
        self.threads = []
        self.closed = False
        self.request_exit = None   # app.py 设置：安全关机完成后关闭自身服务
        self.device_status = {}
        self.device_checks = {}
        self.device_scripts = {}
        self.sequence_pending = False
        self.plan_lock = threading.RLock()
        self.load_matrix()
        self.load_plan()
        self.plan = dict(IDLE) if reset_ups else self.store.get('plan', dict(IDLE))
        finished_on_battery = (self.plan.get('finished') and self.plan.get('keep_monitor')
                               and self.machine.get('mode') == 'OB')
        if self.plan['state'] == 'shutdown' and not finished_on_battery:
            if not self.plan.get('finished'):
                # 服务被停止/重启时不自动续跑安全关机（避免来电重启后又把刚开机的设备关掉）。
                self.record('safe_shutdown_interrupted', {'started': self.plan.get('started'),
                            'devices': {k: v.get('status') for k, v in self.plan.get('devices', {}).items()}})
            self.plan = dict(IDLE)
        if self.plan['state'] != 'countdown' and self.machine.get('mode') == 'OB' and not finished_on_battery:
            # 没有进行中的倒计时却记录为电池供电：重新确认，确认断电后会重新开始倒计时。
            self.machine['mode'] = None
        self.store.set('plan', self.plan)
        self.store.set('machine', self.machine)

    @staticmethod
    def new_machine():
        return {'mode': None, 'low': False, 'since': None, 'low_since': None,
                'outage': None, 'fired': False, 'comm_lost': False}

    def load_plan(self):
        """读取 shutdown/shutdown.json；有误时退回演练模式且不关任何设备，监控照常。"""
        self.plan_error = None
        try:
            self.plan_cfg = planlib.load_config(self.root)
        except ValueError as e:
            self.plan_error = str(e)
            logging.error('安全关机配置无效：%s', e)
            self.plan_cfg = planlib.defaults()

    def monitor_policy(self, cfg=None):
        selected = planlib.monitor_policy(self.plan_cfg if cfg is None else cfg)
        automatic = 'keep_running' if self.laptop_power.enabled else 'shutdown'
        return {'selected': selected, 'effective': {key: automatic if value == 'auto' else value
                                                     for key, value in selected.items()}}

    def save_monitor_policy(self, requested):
        policy = planlib.monitor_policy(requested)
        path = self.root / planlib.CONFIG_RELATIVE
        with self.plan_lock:
            if self.closed or (self.plan['state'] != 'idle' and not self.plan.get('finished')):
                return None
            if path.is_symlink():
                raise ValueError('shutdown/shutdown.json 不能是符号链接')
            planlib.load_config(self.root)
            raw = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
            raw.update(policy)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_json(path, raw)
            self.plan_cfg = dict(self.plan_cfg, configured=True, **policy)
        self.store.audit('monitor_policy_changed', json.dumps(policy, ensure_ascii=False))
        return self.monitor_policy()

    def load_matrix(self):
        """读取 botconfig/matrix.json；配置有误只影响 Matrix 通知，不影响监控。"""
        self.matrix_cfg, self.matrix, self.matrix_error = None, None, None
        try:
            cfg = matrix.load_config(self.root, [k for k in LABELS if k != 'mail_test'])
        except ValueError as e:
            self.matrix_error = str(e)
            logging.error('Matrix 配置无效：%s', e)
            return
        if cfg and cfg['enabled']:
            self.matrix_cfg = cfg
            self.matrix = matrix.MatrixClient(cfg, self.root)

    def config(self, public=False):
        with self.cfg_lock:
            cfg = copy.deepcopy(self.cfg)
        if public:
            cfg['hostname'] = socket.gethostname()
            cfg.pop('auth', None)
            cfg['smtp']['password_set'] = bool(cfg['smtp']['password'])
            cfg['smtp']['password'] = ''
        return cfg

    def save_config(self, changes):
        with self.cfg_lock:
            cfg = self.config()
            for key in ['ups', 'ups_enabled', 'poll_seconds', 'confirm_samples', 'communication_failures', 'retention_days', 'host_label', 'laptop_power_saver']:
                if key in changes:
                    cfg[key] = changes[key]
            for section in ['smtp', 'automation']:
                if section in changes:
                    for key in DEFAULT[section]:
                        if key in changes[section]:
                            if section == 'smtp' and key == 'password' and changes[section][key] == '':
                                continue
                            cfg[section][key] = changes[section][key]
            validate(cfg)
            atomic_json(self.cfg_path, cfg)
            self.cfg = cfg
        self.store.audit('settings_saved', 'automation=' + cfg['automation']['mode'])

    def read_ups(self):
        cfg = self.config()
        p = subprocess.run([cfg['upsc_path'], cfg['ups']], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=5, text=True)
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300] or 'upsc failed')
        values = dict(line.split(': ', 1) for line in p.stdout.splitlines() if ': ' in line)
        return values

    def record(self, kind, payload=None, test=False, notify=True, ts=None, uid=None, source='monitor'):
        ts = time.time() if ts is None else ts
        payload = payload or {}
        cfg = self.config()
        with self.store.tx() as db:
            cur = db.execute('INSERT OR IGNORE INTO events(uid,ts,type,is_test,source,payload) VALUES(?,?,?,?,?,?)',
                             (uid or secrets.token_hex(16), ts, kind, int(test), source, json.dumps(payload, ensure_ascii=False)))
            if not cur.rowcount:
                return None
            event_id = cur.lastrowid
            if notify and not test and cfg['smtp']['enabled']:
                for recipient in cfg['smtp']['recipients']:
                    if kind in recipient['events'] or kind == 'mail_test':
                        db.execute('INSERT INTO deliveries(event_id,recipient) VALUES(?,?)', (event_id, recipient['email']))
            if notify and not test and self.matrix_cfg and kind in self.matrix_cfg['events']:
                db.execute('INSERT INTO deliveries(event_id,recipient) VALUES(?,?)', (event_id, 'matrix:' + self.matrix_cfg['room']))
        # 前台运行（MCSManager 控制台）时会显示这一行。
        brief = {k: v for k, v in payload.items() if k not in ('ups', 'outage')}
        logging.getLogger('ups.event').info('事件 #%s %s%s %s', event_id, LABELS.get(kind, kind), '（测试）' if test else '',
                                            json.dumps(brief, ensure_ascii=False)[:300] if brief else '')
        return event_id

    def hooks(self, event_id, names, force_dry=False):
        cfg = self.config()['automation']
        mode = 'dry-run' if force_dry or self.plan_error else self.plan_cfg['mode']
        for name in names:
            if name not in cfg['enabled_hooks']:
                continue
            path = self.root / 'scripts' / name
            if path.is_symlink() or not path.is_file():
                continue
            content = path.read_text(encoding='utf-8')
            with self.store.tx() as db:
                db.execute('INSERT OR IGNORE INTO jobs(event_id,name,content,mode,created) VALUES(?,?,?,?,?)',
                           (event_id, name, content, mode, time.time()))

    def observe(self, values=None, error=None, now=None):
        with self.plan_lock:
            previous = (copy.deepcopy(self.machine), self.observed_target,
                        self.candidate, self.candidate_count, self.failures, self.latest, copy.deepcopy(self.plan))
        try:
            # State, event, recipient tasks, and script snapshots commit as one durable transition.
            with self.store.tx():
                confirmed = self._observe(values, error, now)
                with self.plan_lock:
                    snapshot = copy.deepcopy(self.plan)
                self.store.set('plan', snapshot)
        except BaseException:
            with self.plan_lock:
                (self.machine, self.observed_target, self.candidate,
                 self.candidate_count, self.failures, self.latest, previous_plan) = previous
                if previous_plan['state'] != 'shutdown':   # 安全关机进行中的设备进度由关机线程维护，不回滚
                    self.plan = previous_plan
            self.sequence_pending = False
            raise
        if self.sequence_pending:
            self.sequence_pending = False
            thread = threading.Thread(target=self.run_sequence, name='safe-shutdown', daemon=True)
            thread.start()
            self.threads.append(thread)

        if confirmed:
            self.laptop_power.reconcile(confirmed, self.observed_target)

    def _observe(self, values=None, error=None, now=None):
        now = time.time() if now is None else now
        cfg = self.config()
        if self.observed_target != cfg['ups']:
            self.observed_target = cfg['ups']
            self.machine = self.new_machine()
            self.candidate = None
            self.candidate_count = 0
            self.failures = 0
        self.store.set('machine_target', self.observed_target)
        values = values or {}
        tokens = set(str(values.get('ups.status', '')).split())
        if not error and (('OL' in tokens) == ('OB' in tokens)):
            error = '无法确认 OL/OB 供电状态'
        valid = not bool(error)
        with self.store.tx() as db:
            db.execute('INSERT INTO samples(ts,status,valid,values_json,error) VALUES(?,?,?,?,?)',
                       (now, values.get('ups.status'), int(valid), json.dumps(values), error))
        self.latest = {'ts': now, 'valid': valid, 'values': values, 'error': error}
        if not valid:
            self.failures += 1
            self.candidate = None
            self.candidate_count = 0
            if self.failures >= cfg['communication_failures'] and not self.machine['comm_lost']:
                self.machine['comm_lost'] = True
                self.record('communication_lost', {'error': error}, ts=now)
            # 通信中断不取消倒计时：最后确认的是电池供电，到时间照样进入安全关机。
            self.plan_tick(values, now)
            self.store.set('machine', self.machine)
            return
        self.failures = 0
        if self.machine['comm_lost']:
            self.machine['comm_lost'] = False
            self.record('communication_restored', {'ups': values}, ts=now)
        key = ('OB' if 'OB' in tokens else 'OL', 'LB' in tokens)
        if key == self.candidate:
            self.candidate_count += 1
        else:
            self.candidate, self.candidate_count = key, 1
        if self.candidate_count < cfg['confirm_samples']:
            self.store.set('machine', self.machine)
            return
        mode, low = key
        old = self.machine['mode']
        if mode != old:
            if mode == 'OB':
                self.machine.update(mode='OB', since=now, outage=secrets.token_hex(12), fired=False, low_since=None)
                countdown = self.plan_cfg['countdown_seconds']
                with self.plan_lock:
                    state = self.plan['state']
                    if state == 'idle':
                        self.plan = {'state': 'countdown', 'started': now, 'deadline': now + countdown}
                event = self.record('power_on_battery', {'ups': values, 'detected_on_start': old is None,
                                    'countdown': '{} 秒后进入安全关机'.format(countdown) if state == 'idle' else
                                                 ('倒计时进行中' if state == 'countdown' else '安全关机已在进行'),
                                    'outage': self.machine['outage']}, ts=now)
                self.hooks(event, ['on_battery.sh'])
            else:
                if old == 'OB':
                    elapsed = max(0, now - (self.machine['since'] or now))
                    with self.plan_lock:
                        state = self.plan['state']
                        if state == 'countdown':
                            note = '断电倒计时已取消'
                            self.plan = dict(IDLE)
                        elif state == 'shutdown' and self.plan.get('finished') and (self.plan.get('dry_run') or self.plan.get('keep_monitor')):
                            note = '安全关机演练已结束' if self.plan.get('dry_run') else '负载关机流程已结束，监控持续运行'
                            self.plan = dict(IDLE)
                        elif state == 'shutdown':
                            note = '安全关机正在进行，不因恢复供电而中止'
                        else:
                            note = '无任务计划'
                    event = self.record('power_restored', {'ups': values, 'duration_seconds': round(elapsed),
                                        'countdown': note, 'outage': self.machine['outage']}, ts=now)
                    self.hooks(event, ['on_restore.sh'])
                self.machine.update(mode='OL', since=None, outage=None, fired=False, low_since=None)
        if low and mode == 'OB' and not self.machine['low']:
            self.machine['low_since'] = now
            event = self.record('low_battery', {'ups': values}, ts=now)
            self.hooks(event, ['on_low_battery.sh'])
        if not low:
            self.machine['low_since'] = None
        self.machine['low'] = low and mode == 'OB'
        self.plan_tick(values, now)
        self.store.set('machine', self.machine)
        return mode

    def plan_tick(self, values, now):
        """倒计时到点，或倒计时中 UPS 报告低电量：进入安全关机。在采样事务内调用。"""
        with self.plan_lock:
            if self.plan['state'] != 'countdown':
                return
            low = self.machine['low'] and self.plan_cfg['low_battery_immediate']
            if now < self.plan['deadline'] and not low:
                return
            reason = 'UPS 报告低电量，立即关机' if now < self.plan['deadline'] else '断电持续超过 {} 秒'.format(self.plan_cfg['countdown_seconds'])
            devices = [d for d in self.plan_cfg['devices'] if d['enabled']]
            self.plan = {'state': 'shutdown', 'started': now, 'countdown_started': self.plan['started'],
                         'reason': reason, 'dry_run': self.plan_cfg['mode'] != 'live' or bool(self.plan_error),
                         'wait_deadline': now + self.plan_cfg['device_wait_seconds'], 'finished': False,
                         'devices': {d['name']: {'ip': d['ip'], 'status': 'pending', 'detail': '等待开始', 'ts': now} for d in devices},
                         'self': {'status': 'waiting', 'detail': '等待其他设备关机'}}
            dry = self.plan['dry_run']
        event_id = self.record('safe_shutdown_started', {
            'ups': values or {}, 'reason': reason, 'mode': '演练（不执行 bat 和关机）' if dry else '实际执行',
            'devices': ', '.join('{}({})'.format(d['name'], d['ip']) for d in devices) or '无'}, ts=now)
        with self.plan_lock:
            self.plan['event_id'] = event_id
        self.sequence_pending = True

    def poll_loop(self):
        last_clean = 0
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                if self.config()['ups_enabled']:
                    try:
                        values = self.reader()
                    except Exception as e:
                        self.observe(error=str(e)[:300])
                    else:
                        self.observe(values)
                if time.time() - last_clean > 3600:
                    with self.store.tx() as db:
                        db.execute('DELETE FROM samples WHERE ts<?', (time.time() - self.config()['retention_days'] * 86400,))
                    last_clean = time.time()
            except Exception:
                logging.exception('collector iteration failed')
            self.stop.wait(max(0.1, self.config()['poll_seconds'] - (time.monotonic() - started)))

    def send_matrix(self, row):
        try:
            if not self.matrix or row['recipient'] != 'matrix:' + self.matrix_cfg['room']:
                raise matrix.MatrixError('Matrix 未启用或聊天室已更改；修正 botconfig/matrix.json 后重启服务')
            detected = datetime.fromtimestamp(row['ts']).astimezone().isoformat(timespec='seconds')
            text = matrix.format_message(LABELS.get(row['type'], row['type']), matrix.host_name(self.matrix_cfg), detected,
                                         row['uid'], json.loads(row['payload']), row['type'], self.matrix_cfg)
            self.matrix.send_text(text, 'ups-{}-{}'.format(row['uid'], row['id']))
            with self.store.tx() as db:
                db.execute("UPDATE deliveries SET status='sent',attempts=attempts+1,sent_at=?,last_error=NULL WHERE id=?", (time.time(), row['id']))
        except Exception as e:
            error = str(e)[:300] if isinstance(e, matrix.MatrixError) else type(e).__name__
            delay = min(3600, 5 * 2 ** min(row['attempts'], 10))
            with self.store.tx() as db:
                db.execute("UPDATE deliveries SET status='pending',attempts=attempts+1,next_attempt=?,last_error=? WHERE id=?", (time.time() + delay, error, row['id']))

    def matrix_reply(self, command):
        help_text = '只读查询：!nutdash status（状态）、!nutdash ups（采样）、!nutdash devices（节点概况）'
        if command not in ('status', 'ups', 'devices'):
            return help_text
        host = matrix.host_name(self.matrix_cfg)
        if command == 'devices':
            devices = [d for d in self.plan_status()['devices'] if d['enabled']]
            known = [d for d in devices if d.get('probe')]
            online = sum(d['probe']['online'] for d in known)
            return '{}：{} 台启用，{} 台在线，{} 台离线，{} 台待检测。'.format(
                host, len(devices), online, len(known) - online, len(devices) - len(known))
        cfg = self.config()
        latest = self.latest
        if not cfg['ups_enabled']:
            body = 'UPS 采集已暂停'
        elif not latest or not latest.get('valid') or time.time() - latest['ts'] > max(15, cfg['poll_seconds'] * 3):
            body = '暂无有效的近期 UPS 采样'
        else:
            values = latest['values']
            body = 'UPS：' + ' | '.join('{} {}{}'.format(name, str(values[key])[:40], unit)
                                       for key, name, unit in matrix.UPS_FIELDS if key in values)
        if command == 'status':
            with self.plan_lock:
                state = self.plan['state']
            phase = {'idle': '无关机任务', 'countdown': '断电倒计时', 'shutdown': '已进入关机流程'}
            body += '\n关机状态：' + phase.get(state, state) + '\n' + help_text
        return host + '\n' + body

    def poll_matrix_commands(self):
        key = 'matrix_sync_' + hashlib.sha256((self.matrix.key + '\n' + self.matrix_cfg['room']).encode()).hexdigest()
        cursor, commands = self.matrix.receive_commands(self.store.get(key))
        for event_id, command in commands:
            if self.stop.is_set():
                return
            txn = 'nutdash-query-' + hashlib.sha256(event_id.encode()).hexdigest()
            self.matrix.send_text(self.matrix_reply(command), txn, msgtype='m.notice')
        if not self.stop.is_set():
            self.store.set(key, cursor)

    def matrix_command_loop(self):
        intervals = self.matrix_cfg['commands']
        last_poll = None
        while not self.stop.is_set():
            interval = intervals['battery_poll_seconds'] if self.machine.get('mode') == 'OB' else intervals['poll_seconds']
            if last_poll is None or time.monotonic() - last_poll >= interval:
                try:
                    self.poll_matrix_commands()
                except (matrix.MatrixError, ValueError, TypeError, AttributeError, KeyError) as exc:
                    logging.warning('Matrix 查询同步失败：%s', exc)
                last_poll = time.monotonic()
            self.stop.wait(min(5, interval))

    def send_delivery(self, row):
        if row['recipient'].startswith('matrix:'):
            return self.send_matrix(row)
        cfg = self.config()
        s = cfg['smtp']
        if not s['enabled']:
            return
        payload = json.loads(row['payload'])
        msg = EmailMessage()
        msg['From'] = s['sender']
        msg['To'] = row['recipient']
        msg['Subject'] = '[UPS] {} · {}'.format(LABELS.get(row['type'], row['type']), cfg['host_label'])
        msg['Message-ID'] = '<ups-{}-{}@{}>'.format(row['uid'], row['id'], socket.getfqdn().replace(' ', '-'))
        detected = datetime.fromtimestamp(row['ts']).astimezone().isoformat(timespec='seconds')
        msg.set_content('主机：{}\n事件：{}\n检测时间：{}\n事件编号：{}\n\n{}\n\n此邮件由 UPS Control 自动发送。离线期间会排队，实际投递时间可能晚于检测时间。'.format(
            cfg['host_label'], LABELS.get(row['type'], row['type']), detected, row['uid'], json.dumps(payload, ensure_ascii=False, indent=2)))
        context = ssl.create_default_context()
        try:
            cls = smtplib.SMTP_SSL if s['security'] == 'ssl' else smtplib.SMTP
            kwargs = {'host': s['host'], 'port': s['port'], 'timeout': 12}
            if s['security'] == 'ssl':
                kwargs['context'] = context
            with cls(**kwargs) as smtp:
                if s['security'] == 'starttls':
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                if s['username']:
                    smtp.login(s['username'], s['password'])
                refused = smtp.send_message(msg, from_addr=s['sender'], to_addrs=[row['recipient']])
                if refused:
                    raise RuntimeError('SMTP 拒绝收件人')
            with self.store.tx() as db:
                db.execute("UPDATE deliveries SET status='sent',attempts=attempts+1,sent_at=?,last_error=NULL WHERE id=?", (time.time(), row['id']))
        except Exception as e:
            # Do not log SMTP exception text: some servers echo credentials or message bodies.
            code = getattr(e, 'smtp_code', None)
            error = type(e).__name__ + (' SMTP=' + str(code) if code else '')
            delay = min(3600, 5 * 2 ** min(row['attempts'], 10))
            with self.store.tx() as db:
                db.execute("UPDATE deliveries SET status='pending',attempts=attempts+1,next_attempt=?,last_error=? WHERE id=?", (time.time() + delay, error, row['id']))

    def mail_loop(self):
        while not self.stop.is_set():
            try:
                rows = self.store.rows('''SELECT d.*,e.uid,e.ts,e.type,e.payload FROM deliveries d
                    JOIN events e ON e.id=d.event_id WHERE d.status='pending' AND d.next_attempt<=?
                    ORDER BY d.id LIMIT 1''', (time.time(),))
                if rows:
                    self.send_delivery(rows[0])
            except Exception:
                logging.exception('mail worker failed')
            self.stop.wait(0.5)

    def script_path(self, name):
        if name not in SCRIPT_NAMES:
            raise ValueError('未知脚本')
        path = self.root / 'scripts' / name
        if path.is_symlink():
            raise ValueError('脚本不能是符号链接')
        return path

    def save_script(self, name, content):
        if not isinstance(content, str) or len(content.encode()) > 65536 or '\x00' in content:
            raise ValueError('脚本最多 64 KiB，不能包含 NUL')
        p = subprocess.run(['/bin/bash', '-n'], input=content, text=True, capture_output=True, timeout=5)
        if p.returncode:
            raise ValueError('Bash 语法错误：' + p.stderr[:500])
        path = self.script_path(name)
        if path.exists():
            version = '{}-{}-{}'.format(time.time_ns(), secrets.token_hex(3), name)
            previous = self.root / 'scripts/history' / version
            previous.write_text(path.read_text())
            previous.chmod(0o600)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(content, encoding='utf-8')
        tmp.chmod(0o700)
        os.replace(tmp, path)
        digest = hashlib.sha256(content.encode()).hexdigest()
        self.store.audit('script_saved', name + ' sha256=' + digest)
        return digest

    def run_job(self, job):
        parent = self.store.rows('SELECT * FROM events WHERE id=?', (job['event_id'],))[0]
        if job['mode'] == 'dry-run':
            result = '演练：未执行脚本；sha256=' + hashlib.sha256(job['content'].encode()).hexdigest()
            status = 'dry-run'
        else:
            work = self.root / 'runtime/jobs'
            path = work / ('job-{}.sh'.format(job['id']))
            path.write_text(job['content'], encoding='utf-8')
            path.chmod(0o700)
            event = self.store.rows('SELECT * FROM events WHERE id=?', (job['event_id'],))[0]
            event_path = work / ('event-{}.json'.format(job['id']))
            atomic_json(event_path, event)
            env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': str(self.root / 'runtime'),
                   'TMPDIR': str(self.root / 'runtime'), 'PYTHONDONTWRITEBYTECODE': '1',
                   'UPS_PACKAGE_DIR': str(self.package), 'UPS_DATA_DIR': str(self.root), 'UPS_EVENT_FILE': str(event_path),
                   'UPS_EVENT_TYPE': event['type'], 'UPS_EVENT_ID': str(event['id']),
                   'UPS_DRY_RUN': '0', 'LANG': 'C.UTF-8'}
            output = work / ('output-{}.log'.format(job['id']))
            try:
                with open(output, 'wb') as handle:
                    proc = subprocess.Popen(['/bin/bash', str(path)], cwd=str(self.root), env=env,
                                            stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
                    deadline = time.monotonic() + self.config()['automation']['script_timeout_seconds']
                    aborted = None
                    while proc.poll() is None:
                        if self.stop.is_set():
                            aborted = '服务停止，已终止脚本进程组；已发生的业务操作无法自动撤销'
                        elif time.monotonic() >= deadline:
                            aborted = '执行超时，已终止进程组'
                        elif output.stat().st_size > 5 * 1024 * 1024:
                            aborted = '脚本输出超过 5 MiB，已终止进程组'
                        if aborted:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            proc.wait()
                            raise RuntimeError(aborted)
                        time.sleep(0.1)
                status = 'done' if proc.returncode == 0 else 'failed'
                with open(output, 'rb') as f:
                    f.seek(max(0, output.stat().st_size - 16000))
                    text = f.read().decode('utf-8', errors='replace')
                result = 'exit={}\n{}'.format(proc.returncode, text)
            except Exception as e:
                result, status = type(e).__name__ + ': ' + str(e), 'failed'
        with self.store.tx() as db:
            db.execute('UPDATE jobs SET status=?,finished=?,result=? WHERE id=?', (status, time.time(), result, job['id']))
        self.record('automation_result', {'job': job['id'], 'script': job['name'], 'status': status},
                    test=bool(parent['is_test']), notify=not bool(parent['is_test']))
        return status, result

    def job_loop(self):
        while not self.stop.is_set():
            try:
                with self.store.tx() as db:
                    row = db.execute("SELECT * FROM jobs WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
                    job = dict(row) if row else None
                    if job:
                        db.execute("UPDATE jobs SET status='running' WHERE id=?", (job['id'],))
                if job:
                    self.run_job(job)
            except Exception:
                logging.exception('automation worker failed')
            self.stop.wait(0.5)

    def start(self):
        self.record('service_started', {'version': VERSION}, notify=False)
        workers = [('collector', self.poll_loop), ('mail', self.mail_loop), ('automation', self.job_loop),
                   ('devices', self.device_loop)]
        if self.matrix and self.matrix_cfg['commands']['enabled']:
            workers.append(('matrix-commands', self.matrix_command_loop))
        for name, target in workers:
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    # ---------------- 安全关机流程 ----------------
    def _plan_update(self, fn):
        with self.plan_lock:
            fn(self.plan)
            snapshot = copy.deepcopy(self.plan)
            if self.closed:
                return
        self.store.set('plan', snapshot)   # 不在持有 plan_lock 时等待数据库锁，避免与采集线程互锁

    def _set_self(self, status, detail):
        self._plan_update(lambda p: p['self'].update(status=status, detail=detail, ts=time.time()))

    def _device_updater(self, name):
        def update(status, detail):
            self._plan_update(lambda p: p['devices'][name].update(status=status, detail=detail, ts=time.time()))
        return update

    def run_script_now(self, name, event_id, mode):
        if name not in self.config()['automation']['enabled_hooks']:
            return 'skipped', '已在 settings.json 的 enabled_hooks 中停用'
        path = self.root / 'scripts' / name
        if path.is_symlink() or not path.is_file():
            return 'skipped', '脚本不存在'
        with self.store.tx() as db:
            db.execute('INSERT OR IGNORE INTO jobs(event_id,name,content,mode,status,created) VALUES(?,?,?,?,?,?)',
                       (event_id, name, path.read_text(encoding='utf-8'), mode, 'running', time.time()))
            job = dict(db.execute('SELECT * FROM jobs WHERE event_id=? AND name=?', (event_id, name)).fetchone())
        return self.run_job(job)

    def run_sequence(self):
        """安全关机：一旦开始，不因恢复供电而中止；只有服务被停止（stop.sh）才会中断。"""
        try:
            with self.plan_lock:
                dry, event_id = self.plan['dry_run'], self.plan['event_id']
                wait_deadline = self.plan['wait_deadline']
            cfg = self.plan_cfg
            devices = [d for d in cfg['devices'] if d['enabled']]
            if dry:
                for d in devices:
                    online = planlib.probe(d)['online']
                    self._device_updater(d['name'])('dry-run', '演练：未执行 bat（设备当前{}）'.format('在线' if online else '离线'))
            else:
                workers = []
                for d in devices:
                    def work(d=d):
                        update = self._device_updater(d['name'])
                        try:
                            planlib.shutdown_device(self.root, cfg, d, wait_deadline, self.stop, update)
                        except Exception as e:
                            logging.exception('device shutdown failed: %s', d['name'])
                            update('timeout', '内部错误：' + type(e).__name__)
                    t = threading.Thread(target=work, name='device-' + d['name'], daemon=True)
                    t.start()
                    workers.append(t)
                for t in workers:
                    t.join()
            if self.stop.is_set():
                return
            with self.plan_lock:
                states = copy.deepcopy(self.plan['devices'])
            offline = [n for n, v in states.items() if v['status'] in ('offline', 'dry-run')]
            remaining = [n for n in states if n not in offline]
            finished_event = self.record('safe_shutdown_finished', {
                'mode': '演练' if dry else '实际执行',
                'devices': '；'.join('{}：{}'.format(n, v['detail']) for n, v in states.items()) or '无',
                'timeout': '、'.join(remaining) or '无'})
            # 关机前尽量把通知发出去（最多等 20 秒）。
            self._set_self('notifying', '发送通知（最多等待 20 秒）')
            limit = time.monotonic() + 20
            while time.monotonic() < limit and not self.stop.is_set() and self.store.rows(
                    "SELECT 1 FROM deliveries WHERE event_id=? AND status='pending' LIMIT 1", (finished_event,)):
                self.stop.wait(1)
            outcome = 'monitor_on_timeout' if remaining else 'monitor_on_success'
            monitor_action = self.monitor_policy(cfg)['effective'][outcome]
            if not dry and monitor_action == 'keep_running':
                with self.store.tx():
                    with self.plan_lock:
                        if self.machine.get('mode') == 'OL':
                            self.plan = dict(IDLE)
                        else:
                            self.plan.update(finished=True, finished_at=time.time(), keep_monitor=True)
                            detail = '节点等待已超时，监控机继续运行' if remaining else '节点关机流程已结束，监控机继续运行'
                            self.plan['self'] = {'status': 'done', 'detail': detail}
                        self.store.set('plan', self.plan)
                return
            mode = 'dry-run' if dry else 'live'
            self._set_self('before_shutdown', '执行 before_shutdown.sh')
            status, result = self.run_script_now('before_shutdown.sh', event_id, mode)
            self._plan_update(lambda p: p.update(finished=True, finished_at=time.time()))
            if dry:
                self._set_self('shutting_down', 'before_shutdown.sh：{}；执行 shutdown.sh'.format(status))
                self.run_script_now('shutdown.sh', event_id, mode)
                self._set_self('done', '演练完成：未执行 bat 与关机。市电恢复后回到“无任务计划”')
            else:
                self.poweroff_host(event_id, status)
        except Exception as e:
            logging.exception('safe shutdown sequence failed')
            self._set_self('failed', '流程内部错误：' + type(e).__name__)

    def poweroff_host(self, event_id, before_status):
        """实际执行的最后一步：先停止其他线程、断开数据库，再执行 shutdown.sh 关闭本机，最后关闭自身服务。

        数据库在关机命令之前就已安全关闭（WAL 写回主库），因此 shutdown.sh 的执行结果只写入 logs/app.log。
        """
        enabled = 'shutdown.sh' in self.config()['automation']['enabled_hooks']
        path = self.root / 'scripts/shutdown.sh'
        if not enabled or path.is_symlink() or not path.is_file():
            note = '已在 settings.json 的 enabled_hooks 中停用' if not enabled else '脚本不存在'
            with self.store.tx() as db:
                db.execute('INSERT OR IGNORE INTO jobs(event_id,name,content,mode,status,created,finished,result) '
                           'VALUES(?,?,?,?,?,?,?,?)', (event_id, 'shutdown.sh', '', 'live', 'skipped', time.time(), time.time(), note))
            self._set_self('done', 'shutdown.sh 未执行（{}）；本机不会关机，关闭自身服务'.format(note))
            logging.warning('安全关机：shutdown.sh 未执行（%s）', note)
            if self.request_exit:
                self.request_exit()
            return
        content = path.read_text(encoding='utf-8')
        with self.store.tx() as db:
            db.execute('INSERT OR IGNORE INTO jobs(event_id,name,content,mode,status,created,finished,result) VALUES(?,?,?,?,?,?,?,?)',
                       (event_id, 'shutdown.sh', content, 'live', 'handed_off', time.time(), time.time(),
                        '数据库断开后执行；执行结果见 logs/app.log'))
        self._set_self('shutting_down', 'before_shutdown.sh：{}；已断开数据库，执行 shutdown.sh 关闭本机'.format(before_status))
        timeout = self.config()['automation']['script_timeout_seconds']
        logging.info('安全关机：其他设备已处理完毕，断开数据库')
        self.close()
        logging.info('安全关机：数据库已关闭，执行 shutdown.sh')
        script = self.root / 'runtime/jobs/poweroff.sh'
        script.write_text(content, encoding='utf-8')
        script.chmod(0o700)
        env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': str(self.root / 'runtime'),
               'TMPDIR': str(self.root / 'runtime'), 'PYTHONDONTWRITEBYTECODE': '1',
               'UPS_PACKAGE_DIR': str(self.package), 'UPS_DATA_DIR': str(self.root),
               'UPS_EVENT_TYPE': 'safe_shutdown', 'UPS_EVENT_ID': str(event_id), 'UPS_DRY_RUN': '0', 'LANG': 'C.UTF-8'}
        try:
            proc = subprocess.run(['/bin/bash', str(script)], cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, timeout=timeout)
            text = proc.stdout.decode('utf-8', 'replace')[-4000:].strip()
            logging.info('安全关机：shutdown.sh exit=%s %s', proc.returncode, text)
            detail = 'shutdown.sh exit={}；数据库已断开，关闭自身服务'.format(proc.returncode)
        except Exception as e:
            logging.error('安全关机：shutdown.sh 执行失败：%s', e)
            detail = 'shutdown.sh 执行失败（{}）；数据库已断开，关闭自身服务'.format(type(e).__name__)
        with self.plan_lock:
            self.plan['self'].update(status='done', detail=detail, ts=time.time())
        if self.request_exit:
            self.request_exit()

    def remember_device_script(self, name, path, observed_at):
        with self.plan_lock:
            previous_at, previous_path = self.device_scripts.get(name, (0, None))
            if observed_at >= previous_at:
                self.device_scripts[name] = (observed_at, previous_path if path is None else path)

    def inspect_device(self, device, network=None):
        name = device['name']
        started = time.monotonic()
        result = planlib.inspect_device(self.root, device, network)
        with self.plan_lock:
            previous_at, _ = self.device_checks.get(name, (0, None))
            if started >= previous_at:
                self.device_checks[name] = (started, result)
                self.device_status[name] = result['probe']
        if result['ok'] and result['script']:
            self.remember_device_script(name, result['script'], started)
        return result

    def device_loop(self):
        """每 30 秒检测一次设备是否在线，供网页显示。"""
        while not self.stop.is_set():
            try:
                devices = [d for d in self.plan_cfg['devices'] if d['enabled']]
                def check(d):
                    name = d['name']
                    probe = planlib.probe(d)
                    with self.plan_lock:
                        previous = self.device_status.get(name)
                        self.device_status[name] = probe
                        last, _ = self.device_checks.get(name, (0, None))
                    if not previous or previous['ssh_port'] != probe['ssh_port'] or time.monotonic() - last >= 120:
                        self.inspect_device(d, probe)
                workers = [threading.Thread(target=check, args=(d,), daemon=True) for d in devices]
                for t in workers:
                    t.start()
                for t in workers:
                    t.join(25)
            except Exception:
                logging.exception('device monitor failed')
            self.stop.wait(30)

    def plan_status(self):
        with self.plan_lock:
            current = copy.deepcopy(self.plan)
            scripts = {name: path for name, (_, path) in self.device_scripts.items()}
            checks = {name: {key: result[key] for key in ('ok', 'ts', 'version')}
                      for name, (_, result) in self.device_checks.items()}
            network = self.device_status.copy()
        cfg = self.plan_cfg
        devices = []
        for device in cfg['devices']:
            name = device['name']
            platform = device.get('platform', 'win')
            legacy = 'node_id' not in device
            default = planlib.DEFAULT_LINUX_SCRIPT if platform in ('linux', 'nas') else ''
            devices.append({key: device[key] for key in ('name', 'ip', 'user', 'bat', 'port', 'enabled', 'foreground')})
            devices[-1].update(platform=platform, probe=network.get(name), check=checks.get(name), legacy_ssh=legacy,
                               script_path=device['bat'] if legacy else scripts.get(name) or default,
                               script_path_default=not legacy and not scripts.get(name))
        return {'current': current, 'error': self.plan_error, 'configured': cfg['configured'],
                'mode': 'dry-run' if self.plan_error else cfg['mode'],
                'countdown_seconds': cfg['countdown_seconds'], 'device_wait_seconds': cfg['device_wait_seconds'],
                'low_battery_immediate': cfg['low_battery_immediate'], 'monitor_policy': self.monitor_policy(cfg), 'devices': devices}

    def status(self):
        return {'version': VERSION, 'root': str(self.root), 'data_dir': str(self.root), 'package_dir': str(self.package), 'latest': self.latest, 'now': time.time(),
                'machine': copy.deepcopy(self.machine), 'mode': 'dry-run' if self.plan_error else self.plan_cfg['mode'],
                'plan': self.plan_status(),
                'mail': [] if self.closed else self.store.rows('SELECT status,COUNT(*) AS count FROM deliveries GROUP BY status'),
                'matrix': {'enabled': bool(self.matrix_cfg), 'room': self.matrix_cfg['room'] if self.matrix_cfg else None,
                           'error': self.matrix_error},
                'laptop_power': {'enabled': self.laptop_power.enabled,
                                 'power_saver': self.laptop_power.applied},
                'threads': {t.name: t.is_alive() for t in self.threads}}

    def close(self):
        """停止后台线程并断开数据库。可重复调用（实际安全关机时会在关机命令之前先调用一次）。"""
        with self.plan_lock:
            if self.closed:
                return
            self.closed = True
        self.stop.set()
        for t in self.threads:
            if t is not threading.current_thread():
                t.join(timeout=20)
        with self.store.lock:
            self.store.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self.store.db.close()
