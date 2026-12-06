#!/usr/bin/env python3
import argparse
import base64
import binascii
import csv
from datetime import datetime
import fcntl
import hmac
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
from pathlib import Path
import secrets
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

from core import Controller, SCRIPT_NAMES, LABELS, utc
import layout
from node_distribution import SCRIPT_NAMESPACE, UPDATE_FILE, UPDATE_TOKEN, archive_path, archive_settings, build_bundle, sign_message, sign_runner
import plan as planlib

ROOT = Path(__file__).resolve().parent      # 程序包：代码与网页
DATA = None                                  # 数据目录：配置与数据，main() 中确定


def web_options(data, host, port, tls):
    path = data / 'config/web.json'
    if path.is_symlink():
        raise ValueError('config/web.json 不能是符号链接')
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return host, port, tls
    try:
        cfg = json.loads(raw)
    except ValueError:
        raise ValueError('config/web.json 不是合法 JSON') from None
    if not isinstance(cfg, dict) or set(cfg) != {'mode', 'host', 'port'}:
        raise ValueError('config/web.json 必须且只能指定 mode、host 和 port')
    if cfg['mode'] not in ('http', 'https'):
        raise ValueError('config/web.json 的 mode 必须是 http 或 https')
    if not isinstance(cfg['host'], str) or not re.fullmatch(r'[a-zA-Z0-9._-]+', cfg['host']):
        raise ValueError('config/web.json 的 host 必须是 IPv4 地址或主机名')
    if type(cfg['port']) is not int or not 1 <= cfg['port'] <= 65535:
        raise ValueError('config/web.json 的 port 必须是 1–65535 的整数')
    return cfg['host'], cfg['port'], cfg['mode'] == 'https'


def https_credentials(package):
    path = package.parent / 'UPS-Control-password.txt'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as password_file:
            info = os.fstat(password_file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('UPS-Control-password.txt 必须是由服务账号拥有、权限为 0600 的普通文件')
            password = password_file.read(1025).rstrip(b'\r\n')
    except OSError:
        raise ValueError('HTTPS 无法读取程序目录上一级的 UPS-Control-password.txt') from None
    if not password or len(password) > 1024 or any(c < 32 or c == 127 for c in password):
        raise ValueError('UPS-Control-password.txt 必须包含一行非空密码，最多 1024 字节')
    try:
        password.decode('utf-8')
    except UnicodeError:
        raise ValueError('UPS-Control-password.txt 必须使用 UTF-8') from None
    return b'admin:' + password


class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, controller, *, tls_context=None, credentials=None):
        if (tls_context is None) != (credentials is None):
            raise ValueError('HTTPS 证书和密码必须同时配置')
        self.controller = controller
        self.credentials = credentials
        super().__init__(address, Handler, bind_and_activate=False)
        try:
            self.server_bind()
            if tls_context is not None:
                self.socket = tls_context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
            self.server_activate()
        except (OSError, ValueError):
            self.server_close()
            raise

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    server_version = 'UPS-Control'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, fmt, *args):
        # Do not log URL parameters, passwords, or user-provided strings.
        logging.info('http %s %s', self.client_address[0], args[1] if len(args) > 1 else '-')

    @property
    def app(self):
        return self.server.controller

    def send(self, code, body, kind='application/json; charset=utf-8', extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def authorize(self):
        expected = self.server.credentials
        if expected is None:
            return True
        scheme, _, encoded = self.headers.get('Authorization', '').partition(' ')
        if scheme.lower() == 'basic':
            try:
                supplied = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                supplied = b''
            if hmac.compare_digest(supplied, expected):
                return True
        self.send(401, {'error': '请使用管理员密码登录'},
                  extra={'WWW-Authenticate': 'Basic realm="UPS Control", charset="UTF-8"'})
        return False

    def authorize_node_update(self):
        if self.server.credentials is None:
            return True
        supplied = self.headers.get('Authorization', '')
        if supplied.startswith('Bearer '):
            try:
                expected = (self.app.root / UPDATE_TOKEN).read_bytes()
            except FileNotFoundError:
                expected = b''
            if expected and hmac.compare_digest(supplied[7:].encode('utf-8'), expected):
                return True
        return self.authorize()

    def selected_device(self, name):
        device = next((node for node in self.app.plan_cfg['devices'] if node['name'] == name), None)
        if device is None:
            raise ValueError('请选择已登记的节点')
        return device

    def device_script(self, name, path=None, operation="set", *, change=None):
        device = self.selected_device(name)
        if 'node_id' not in device:
            raise ValueError('旧 Windows SSH/BAT 节点只能检查连接。请先安装节点包并接入受管模式')
        started = time.monotonic()
        if operation == 'write':
            envelope, _ = sign_message(self.app.root, {'node_id': device['node_id'], 'path': path,
                                       'revision': change['revision'], 'content': change['content']}, SCRIPT_NAMESPACE)
            result = planlib.device_script_path(self.app.root, device, path, operation=operation, payload=envelope)
        else:
            result = planlib.device_script_path(self.app.root, device, path, operation=operation)
        if operation == 'set':
            self.app.remember_device_script(name, result['path'], started if path is None else time.monotonic())
        return result

    def update_device(self, name):
        device = self.selected_device(name)
        if 'node_id' not in device:
            raise ValueError('旧 Windows SSH/BAT 节点请用 device repackage --push 传包，再安装并接入受管模式')
        if not planlib.port_open(device['ip'], device['port']):
            raise ValueError('SSH 端口不通，未向节点发送更新')
        with (self.app.root / 'runtime/nutdash.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            envelope, version, _ = sign_runner(ROOT, self.app.root)
            result = planlib.send_node_update(self.app.root, device, envelope, version)
        self.app.store.audit('device_update', '{}: {}'.format(name, result['version']))
        return result

    def download_device_bundle(self, name):
        device = self.selected_device(name)
        if 'node_id' not in device:
            raise ValueError('旧 Windows 节点请先使用 nutdash device repackage 生成迁移包')
        node = {key: device[key] for key in ('name', 'ip', 'user', 'port', 'node_id', 'platform')}
        with (self.app.root / 'runtime/nutdash.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            prior = archive_settings(archive_path(self.app.root, node))
            address = 'https://' + self.headers['Host']
            options = SimpleNamespace(update_url=address, offline=False, ssh_source=prior.get('ssh_source'))
            output, _ = build_bundle(ROOT, self.app.root, node, options)
            return self.send(200, output.read_bytes(), 'application/zip',
                             {'Content-Disposition': 'attachment; filename="{}"'.format(output.name)})

    def do_GET(self):
        try:
            path = urlsplit(self.path).path
            if path == '/node-updates/current.json':
                if not self.authorize_node_update():
                    return
                published = self.app.root / UPDATE_FILE
                if published.is_file() and not published.is_symlink():
                    return self.send(200, published.read_bytes())
                return self.send(404, {'error': '未发布节点版本'})
            if not self.authorize():
                return
            static = {'/': ('index.html', 'text/html; charset=utf-8'),
                      '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                      '/style.css': ('style.css', 'text/css; charset=utf-8'),
                      '/theme.js': ('theme.js', 'text/javascript; charset=utf-8')}
            if path in static:
                name, kind = static[path]
                return self.send(200, (ROOT / 'web' / name).read_bytes(), kind)
            q = parse_qs(urlsplit(self.path).query)
            if self.app.closed and path.startswith('/api/'):
                return self.send(503, {'error': '安全关机：数据库已断开，本机正在关机'})
            if path == '/api/status':
                return self.send(200, self.app.status())
            if path == '/api/device-check':
                if self.server.credentials is None:
                    return self.send(404, {'error': '请通过 HTTPS 检查节点连接'})
                device = self.selected_device(q.get('device', [''])[0])
                return self.send(200, self.app.inspect_device(device))
            if path == '/api/device-script':
                if self.server.credentials is None:
                    return self.send(404, {'error': '请通过 HTTPS 管理节点的脚本路径'})
                return self.send(200, self.device_script(q.get('device', [''])[0]))
            if path == '/api/settings':
                cfg = self.app.config(public=True)
                m = self.app.matrix_cfg
                cfg['matrix'] = {'enabled': bool(m), 'error': self.app.matrix_error,
                                 'homeserver': m['homeserver'] if m else None, 'user': m['user'] if m else None,
                                 'room': m['room'] if m else None, 'events': m['events'] if m else [],
                                 'commands_enabled': bool(m and m['commands']['enabled'])}
                return self.send(200, cfg)
            if path == '/api/events':
                rows = self.app.store.rows('SELECT * FROM events ORDER BY id DESC LIMIT 300')
                for row in rows:
                    row['payload'] = json.loads(row['payload'])
                    row['label'] = LABELS.get(row['type'], row['type'])
                return self.send(200, rows)
            if path == '/api/deliveries':
                return self.send(200, self.app.store.rows('SELECT * FROM deliveries ORDER BY id DESC LIMIT 300'))
            if path == '/api/jobs':
                return self.send(200, self.app.store.rows('SELECT id,event_id,name,mode,status,created,finished,result FROM jobs ORDER BY id DESC LIMIT 100'))
            if path == '/api/audit':
                return self.send(200, self.app.store.rows('SELECT * FROM audit ORDER BY id DESC LIMIT 100'))
            if path == '/api/samples':
                # Time buckets retain a representative sample and total sample count.
                hours = max(1, min(2160, int(q.get('hours', ['24'])[0])))
                bucket = max(2, int(hours * 3600 / 600))
                rows = self.app.store.rows('''SELECT s.*,g.count FROM samples s JOIN
                    (SELECT MAX(id) id,COUNT(*) count FROM samples WHERE ts>=? GROUP BY CAST(ts/? AS INTEGER)) g
                    ON s.id=g.id ORDER BY s.ts''', (time.time() - hours * 3600, bucket))
                for row in rows:
                    row['values'] = json.loads(row.pop('values_json'))
                return self.send(200, rows)
            if path == '/api/scripts':
                return self.send(200, {name: self.app.script_path(name).read_text(encoding='utf-8') for name in SCRIPT_NAMES})
            if path == '/api/migration':
                report = self.app.root / 'data/migration-report.json'
                return self.send(200, json.loads(report.read_text()) if report.exists() else {'message': '尚未执行旧版迁移'})
            if path == '/api/export.csv':
                hours = max(1, min(87600, int(q.get('hours', ['24'])[0])))
                rows = self.app.store.rows('SELECT * FROM samples WHERE ts>=? ORDER BY id DESC LIMIT 100000', (time.time() - hours * 3600,))
                out = io.StringIO()
                writer = csv.writer(out)
                writer.writerow(['time_utc', 'status', 'valid', 'input_voltage', 'output_voltage', 'battery_voltage', 'battery_charge_estimate', 'load_percent', 'error'])
                for r in reversed(rows):
                    v = json.loads(r['values_json'])
                    writer.writerow([utc(r['ts']), r['status'], r['valid']] + [v.get(k, '') for k in ['input.voltage', 'output.voltage', 'battery.voltage', 'battery.charge', 'ups.load']] + [r['error'] or ''])
                return self.send(200, '\ufeff' + out.getvalue(), 'text/csv; charset=utf-8', {'Content-Disposition': 'attachment; filename="ups-samples.csv"'})
            return self.send(404, {'error': '路径不存在'})
        except (ValueError, KeyError) as e:
            self.send(400, {'error': str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception('GET failed')
            self.send(500, {'error': '服务内部错误，详情见数据目录 logs/app.log'})

    def same_https_origin(self):
        try:
            origin = urlsplit(self.headers.get('Origin', ''))
            target = urlsplit('https://' + self.headers.get('Host', ''))
            return (origin.scheme == 'https' and origin.hostname
                    and not (origin.path or origin.query or origin.fragment or origin.username)
                    and not (target.path or target.query or target.fragment or target.username)
                    and origin.hostname == target.hostname
                    and (origin.port or 443) == (target.port or 443))
        except ValueError:
            return False

    def do_POST(self):
        if not self.authorize():
            return
        path = urlsplit(self.path).path
        if self.command != 'POST' or self.server.credentials is None or path not in ('/api/device-script', '/api/device-update', '/api/device-bundle', '/api/monitor-policy'):
            return self.send(405, {'error': '请通过 HTTPS 管理节点'}, extra={'Allow': 'GET'})
        if not self.same_https_origin():
            return self.send(403, {'error': '请从当前 HTTPS 面板提交修改'})
        if self.app.closed:
            return self.send(503, {'error': '监控服务正在停止'})
        if self.headers.get('Transfer-Encoding') or self.headers.get_content_type() != 'application/json':
            return self.send(415, {'error': '请求须使用 JSON'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= (400000 if path == '/api/device-script' else 4096):
                raise ValueError('请求长度无效')
            change = json.loads(self.rfile.read(size))
            if path == '/api/monitor-policy':
                if not isinstance(change, dict) or set(change) != set(planlib.MONITOR_POLICY_KEYS):
                    raise ValueError('请选择节点关机完成和超时后的监控机动作')
                with (self.app.root / 'runtime/nutdash.lock').open('a') as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    policy = self.app.save_monitor_policy(change)
                if policy is None:
                    return self.send(409, {'error': '关机流程进行中，请在任务结束后修改监控机策略'})
                return self.send(200, policy)
            if path in ('/api/device-update', '/api/device-bundle'):
                if not isinstance(change, dict) or set(change) != {'device'} or not isinstance(change['device'], str):
                    raise ValueError('请选择节点')
                if path == '/api/device-bundle':
                    return self.download_device_bundle(change['device'])
                with self.app.plan_lock:
                    busy = self.app.plan['state'] != 'idle'
                if busy:
                    return self.send(409, {'error': '断电倒计时或安全关机期间暂不能更新节点'})
                return self.send(200, self.update_device(change['device']))
            if (not isinstance(change, dict) or set(change) - {'device', 'path', 'operation', 'content', 'revision'}
                    or not isinstance(change.get('path'), str) or not isinstance(change.get('device'), str)):
                raise ValueError('请选择节点并输入脚本路径')
            operation = change.get('operation', 'set')
            if operation not in ('set', 'test', 'preview', 'read', 'write'):
                raise ValueError('未知的脚本操作')
            if operation == 'write':
                if (not isinstance(change.get('revision'), str) or not re.fullmatch(r'[a-f0-9]{64}', change['revision'])
                        or not isinstance(change.get('content'), str) or len(change['content'].encode('utf-8')) > 64 * 1024):
                    raise ValueError('脚本内容过大或版本无效，请重新打开编辑器')
            elif set(change) & {'content', 'revision'}:
                raise ValueError('此操作不接受脚本内容')
            if operation in ('set', 'write'):
                with self.app.plan_lock:
                    plan = self.app.plan
                    busy = plan['state'] == 'shutdown' and not plan.get('finished')
                if busy:
                    return self.send(409, {'error': '关机任务正在执行，请在任务结束后修改路径'})
            if operation == 'write':
                result = self.device_script(change['device'], change['path'], operation, change=change)
                if result['backup']:
                    self.app.store.audit('device_script_content_saved', '{}: {}'.format(change['device'], result['saved']))
            else:
                result = self.device_script(change['device'], change['path'], operation)
            if operation == 'set':
                self.app.store.audit('device_script_changed', '{}: {}'.format(change['device'], result['path'] or '恢复默认'))
            return self.send(200, result)
        except BlockingIOError:
            return self.send(409, {'error': '另一个 nutdash 运维操作正在执行'})
        except subprocess.SubprocessError:
            logging.exception('Node update failed')
            return self.send(400, {'error': '无法生成签名更新，请检查监控机 OpenSSH 工具及签名密钥'})
        except (ValueError, OSError) as exc:
            return self.send(400, {'error': str(exc)})

    do_PUT = do_DELETE = do_PATCH = do_POST


PREVIEW_UPS = {'ups.status': 'OB', 'battery.charge': '65', 'battery.runtime': '1260', 'input.voltage': '0',
               'output.voltage': '220', 'battery.voltage': '12.1', 'ups.load': '21'}
PREVIEW_EVENTS = [('power_on_battery', {'ups': PREVIEW_UPS, 'countdown': '300 秒后进入安全关机'}),
                  ('power_restored', {'ups': dict(PREVIEW_UPS, **{'ups.status': 'OL', 'input.voltage': '224'}),
                                      'duration_seconds': 125, 'countdown': '断电倒计时已取消'}),
                  ('safe_shutdown_started', {'ups': PREVIEW_UPS, 'reason': '断电超过 300 秒', 'mode': 'live',
                                             'devices': ['pc1', 'nas']}),
                  ('safe_shutdown_finished', {'devices': {'pc1': 'offline', 'nas': 'offline'}, 'timeout': []})]


def matrix_preview():
    """用示例数据按当前模板生成几条消息，只打印、不发送。"""
    import matrix
    try:
        cfg = matrix.load_config(DATA, [k for k in LABELS if k != 'mail_test'])
    except ValueError as e:
        print('Matrix 配置错误：' + str(e))
        return 2
    cfg = cfg or {}
    source = '自定义模板' if cfg.get('template') or cfg.get('templates') else '内置格式'
    print('消息格式预览（{}，示例数据，不会发送）\n'.format(source))
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    for kind, payload in PREVIEW_EVENTS:
        own = ' ← templates.' + kind if kind in (cfg.get('templates') or {}) else ''
        print('==== {}（{}）{} ===='.format(LABELS.get(kind, kind), kind, own))
        print(matrix.format_message(LABELS.get(kind, kind), matrix.host_name(cfg), now, 'a1b2c3d4e5f6', payload, kind, cfg) + '\n')
    print('可用占位符：')
    for key, text in matrix.PLACEHOLDERS.items():
        print('  {{{}}}  {}'.format(key, text))
    print('  {{ 和 }} 输出字面的大括号')
    return 0


def matrix_command(send):
    import matrix
    from core import LABELS
    try:
        cfg = matrix.load_config(DATA, [k for k in LABELS if k != 'mail_test'])
    except ValueError as e:
        print('Matrix 通知：配置错误 - ' + str(e))
        return 2
    if cfg is None:
        print('Matrix 通知：未配置（没有 botconfig/matrix.json）')
        return 0 if not send else 1
    if not cfg['enabled']:
        print('Matrix 通知：已关闭（enabled=false）')
        return 0 if not send else 1
    print('Matrix 通知：已启用 -> {} @ {}'.format(cfg['room'], cfg['homeserver']))
    if not send:
        return 0
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    text = matrix.format_message('Matrix 通知测试', matrix.host_name(cfg), now, 'test', {'ups': PREVIEW_UPS,
                                 'note': '收到这条消息说明 botconfig/matrix.json 配置可用（UPS 数据为示例）'}, 'matrix_test', cfg)
    try:
        event_id, room_id = matrix.MatrixClient(cfg, DATA).send_text(text, 'ups-test-' + secrets.token_hex(8))
    except matrix.MatrixError as e:
        print('发送失败：' + str(e))
        return 1
    print('发送成功：房间 {}，消息 {}'.format(room_id, event_id))
    return 0


def plan_command(connect):
    try:
        cfg = planlib.load_config(DATA)
    except ValueError as e:
        print('安全关机配置错误：' + str(e))
        print('（监控仍会启动，但按演练处理、不关闭任何设备）')
        return 2
    if not cfg['configured']:
        print('安全关机：未配置 shutdown/shutdown.json（演练模式，无设备）')
    else:
        print('安全关机：{}；断电 {} 秒后执行；设备最多等待 {} 秒；{} 台设备'.format(
            '实际执行' if cfg['mode'] == 'live' else '演练（不执行 bat 和关机）', cfg['countdown_seconds'],
            cfg['device_wait_seconds'], sum(d['enabled'] for d in cfg['devices'])))
    if not connect:
        return 0
    pub = DATA / (planlib.KEY_RELATIVE + '.pub')
    print('本机公钥（加到每台 Windows 的 authorized_keys）：')
    print('  ' + (pub.read_text().strip() if pub.exists() else '尚未生成，执行 sudo bash start.sh 会自动生成'))
    bad = 0
    for d in cfg['devices']:
        print('\n[{}] {}  用户 {}  端口 {}{}'.format(d['name'], d['ip'], d['user'], d['port'], '' if d['enabled'] else '  （已停用）'))
        state = planlib.probe(d)
        print('  ping：{}   SSH 端口：{}'.format({True: '通', False: '不通', None: '无 ping 命令'}[state['ping']],
                                                '开放' if state['ssh_port'] else '不通'))
        if not state['ssh_port']:
            print('  -> 无法连接 SSH，请检查设备是否开机、OpenSSH Server 是否启动、防火墙是否放行 {} 端口'.format(d['port']))
            bad += 1
            continue
        rc, text = planlib.check_device(DATA, d)
        if 'node_id' in d:
            print('  节点检查：' + (text or '无响应'))
            bad += rc != 0
        elif rc == 0:
            print('  SSH 免密登录：成功；bat 文件存在：{}'.format(d['bat']))
            if d['foreground']:
                desk, _ = planlib.logged_in(DATA, d)
                print('  前台执行（foreground）：{}'.format(
                    '用户 {} 已登录桌面，关机时 bat 窗口会显示在桌面上'.format(d['user']) if desk else
                    '用户 {} 当前未登录桌面，关机时将改为后台执行'.format(d['user']) if desk is False else '无法确认是否登录桌面'))
            else:
                print('  执行方式：后台（看不到窗口；如需在桌面上显示 bat 窗口，给该设备加 "foreground": true）')
        elif rc == 1:
            print('  SSH 免密登录：成功；但找不到 bat：{}'.format(d['bat']))
            bad += 1
        else:
            print('  SSH 免密登录：失败 -> {}'.format(text.splitlines()[-1] if text else ('超时' if rc is None else 'exit=' + str(rc))))
            bad += 1
    print('\n检查完成（不会执行 bat）：{} 台有问题'.format(bad))
    return 1 if bad else 0


def device_shutdown(target, yes=False, wait=True):
    """单独测试安全关机中“让一台 Windows 执行 bat 并确认关机”这一步。

    与断电后的流程用同一段代码（同样的 SSH 参数、超时、重试、离线确认），但不需要断电、不看演练/实际执行模式、
    不碰服务器本机，也不影响正在运行的服务。会真的执行 bat。
    """
    try:
        cfg = planlib.load_config(DATA)
    except ValueError as e:
        print('安全关机配置错误：' + str(e))
        return 2
    if not target:
        print('用法：sudo python3 UPS-Control/app.py device-shutdown 设备名称或IP [--yes] [--no-wait]')
        print('可选设备：' + ('、'.join('{}（{}）'.format(d['name'], d['ip']) for d in cfg['devices']) or '无（请先配置 shutdown/shutdown.json）'))
        return 2
    found = [d for d in cfg['devices'] if target in (d['name'], d['ip'])]
    if not found:
        print('shutdown.json 里没有名称或 IP 为「{}」的设备。可选：{}'.format(
            target, '、'.join('{}（{}）'.format(d['name'], d['ip']) for d in cfg['devices']) or '无'))
        return 2
    d = found[0]
    print('设备：{}  {}  用户 {}  端口 {}{}'.format(d['name'], d['ip'], d['user'], d['port'], '' if d['enabled'] else '  （在配置中已停用，仍按要求执行）'))
    if 'node_id' in d:
        print('节点：{} / {}'.format(d['platform'], d['node_id']))
    else:
        print('bat：{}（{}）'.format(d['bat'], '前台：已登录桌面时在桌面上显示窗口' if d['foreground'] else '后台执行，看不到窗口'))
    print('将真的执行关机（不论 shutdown.json 是 dry-run 还是 live）；{}。'.format(
        '然后最多等待 {} 秒确认关机'.format(cfg['device_wait_seconds']) if wait else '执行后不等待关机'))
    if not yes:
        try:
            answer = input('确认请输入设备名称「{}」：'.format(d['name']))
        except EOFError:
            answer = ''
        if answer.strip() != d['name']:
            print('已取消。')
            return 1
    log = DATA / 'logs/device-shutdown.log'
    started = time.monotonic()
    def update(status, detail):
        line = '[{}] +{:>3}s {:<10} {}'.format(time.strftime('%H:%M:%S'), int(time.monotonic() - started), status, detail)
        print(line, flush=True)
        with open(log, 'a', encoding='utf-8') as f:
            f.write('{} {} {}\n'.format(time.strftime('%Y-%m-%d'), d['name'], line))
    if not wait:
        update('sending', '正在下发关机命令')
        sent, detail = planlib.send_shutdown(DATA, cfg, d)
        update('sent' if sent else 'failed', detail)
        return 0 if sent else 1
    stop = threading.Event()
    try:
        result = planlib.shutdown_device(DATA, cfg, d, time.time() + cfg['device_wait_seconds'], stop, update)
    except KeyboardInterrupt:
        stop.set()
        print('\n已停止等待（已发出的关机指令不会撤回）。')
        return 130
    print({'offline': '结果：已确认关机。', 'timeout': '结果：等待超时，设备仍在线。'}.get(result, '结果：' + result))
    print('记录：' + str(log))
    return 0 if result == 'offline' else 1


PLAN_NAMES = {'idle': '无任务计划', 'countdown': '断电倒计时中', 'shutdown': '安全关机进行中'}


def status_line(app):
    """控制台 status 命令与启动时输出的一行摘要。"""
    s = app.status()
    plan = s['plan']['current']
    text = 'UPS 工作状态：' + PLAN_NAMES.get(plan['state'], plan['state'])
    if plan['state'] == 'countdown' and plan.get('deadline'):
        text += '（剩余 {} 秒）'.format(max(0, int(plan['deadline'] - s['now'])))
    if plan['state'] == 'shutdown':
        devs = plan.get('devices', {})
        text += '（{}/{} 台已关机）'.format(sum(d.get('status') in ('offline', 'dry-run') for d in devs.values()), len(devs))
    latest = s['latest']
    if latest and latest['valid']:
        v = latest['values']
        text += ' | UPS {} 输入 {}V 电量 {}% 负载 {}%'.format(v.get('ups.status', '?'), v.get('input.voltage', '?'),
                                                         v.get('battery.charge', '?'), v.get('ups.load', '?'))
    elif latest:
        text += ' | UPS 读取失败：' + str(latest.get('error') or '')[:120]
    else:
        text += ' | 等待第一份采样'
    return text + ' | 关机模式：' + ('实际执行' if s['mode'] == 'live' else '演练')


def console_commands(app, stop):
    """前台运行时读取控制台输入（MCSManager 的命令框）：stop / status / help。"""
    for line in sys.stdin:
        cmd = line.strip().lower()
        if cmd in ('stop', 'exit', 'quit', 'end'):
            print('收到 {}，正在停止网页与 UPS 监控…'.format(cmd), flush=True)
            stop(None, None)
            return
        if cmd in ('status', 's'):
            print(status_line(app), flush=True)
        elif cmd:
            print('可用命令：status 查看状态；stop 停止服务（也可以用 MCSManager 的停止按钮）', flush=True)
    # stdin 关闭（没有控制台）时只结束读取，不停止服务。


def drop_pid():
    """前台运行时 start.sh 写的 PID 就是本进程；退出时清掉，避免留下过期 PID。"""
    pid = DATA / 'runtime/app.pid'
    try:
        if pid.read_text().strip() == str(os.getpid()):
            pid.unlink()
    except OSError:
        pass


class ConsoleFilter(logging.Filter):
    def filter(self, record):
        return not record.getMessage().startswith('http ')   # 网页轮询请求太多，不刷到控制台


def main():
    global DATA
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', help='数据目录（默认：程序包旁的 UPS-Control-data，或环境变量 UPS_DATA_DIR）')
    parser.add_argument('command', nargs='?', choices=['serve', 'init', 'prepare', 'data-dir', 'import-old', 'matrix-check',
                                                       'matrix-test', 'matrix-preview', 'plan-check', 'devices-check',
                                                       'device-shutdown', 'web-options'], default='serve')
    parser.add_argument('source', nargs='?', help='import-old：旧版程序目录；device-shutdown：设备名称或 IP')
    parser.add_argument('--yes', action='store_true', help='device-shutdown：不再询问确认')
    parser.add_argument('--no-wait', action='store_true', help='device-shutdown：只执行 bat，不等待确认关机')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--tls', action='store_true')
    parser.add_argument('--console', action='store_true', help='前台运行：日志同时输出到控制台，并接受 stop/status 命令')
    parser.add_argument('--remember', action='store_true', help='端口监听成功后把地址/端口/TLS 记到 config/run.conf')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        DATA = layout.resolve(args.data)
    except ValueError as e:
        raise SystemExit(str(e))
    if args.command == 'data-dir':
        print(DATA)
        return
    if args.command in ('serve', 'web-options'):
        try:
            args.host, args.port, args.tls = web_options(DATA, args.host, args.port, args.tls)
            credentials = https_credentials(ROOT) if args.tls else None
        except (OSError, ValueError) as e:
            raise SystemExit(str(e)) from None
        if args.command == 'web-options':
            print('{}\n{}\n{}'.format(args.host, args.port, int(args.tls)))
            return
    if args.command == 'import-old':
        if not args.source:
            raise SystemExit('用法：app.py import-old 旧版程序目录')
        try:
            moved = layout.adopt(Path(args.source).expanduser(), DATA)
            notes = layout.prepare(DATA)
        except (ValueError, OSError) as e:
            raise SystemExit('迁移失败：' + str(e))
        print('已从 {} 复制到 {}：{}'.format(Path(args.source).resolve(), DATA, ', '.join(moved)))
        print('原目录保持不变，确认新版运行正常后可自行删除。')
        for note in notes:
            print(note)
        return
    try:
        notes = layout.prepare(DATA)
    except (ValueError, OSError) as e:
        raise SystemExit('数据目录准备失败：' + str(e))
    if args.command == 'prepare':
        for note in notes:
            print(note)
        return
    if args.command == 'matrix-preview':
        raise SystemExit(matrix_preview())
    if args.command in ('matrix-check', 'matrix-test'):
        # 不占用服务锁：服务运行中也可以检查/测试 Matrix 配置。
        raise SystemExit(matrix_command(args.command == 'matrix-test'))
    if args.command == 'device-shutdown':
        raise SystemExit(device_shutdown(args.source, args.yes, not args.no_wait))
    if args.command in ('plan-check', 'devices-check'):
        raise SystemExit(plan_command(args.command == 'devices-check'))
    lock = open(DATA / 'runtime/service.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('服务已在运行；请勿同时启动多个采集进程')
    app = Controller(DATA, package=ROOT)
    if args.command == 'init':
        app.close()
        return
    handler = RotatingFileHandler(DATA / 'logs/app.log', maxBytes=5 * 1024 * 1024, backupCount=5, encoding='utf-8')
    handlers = [handler]
    if args.console:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter('[%(asctime)s] %(message)s', '%m-%d %H:%M:%S'))
        console.addFilter(ConsoleFilter())
        handlers.append(console)
    logging.basicConfig(level=logging.INFO, handlers=handlers, format='%(asctime)s %(levelname)s %(message)s')
    server = None
    try:
        context = None
        if args.tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(DATA / 'config/tls.crt'), str(DATA / 'config/tls.key'))
        server = WebServer((args.host, args.port), app, tls_context=context, credentials=credentials)
        if args.remember:
            layout.write_run_conf(DATA, args.host, server.server_port, args.tls)
    except (OSError, ValueError) as e:
        if server is not None:
            server.server_close()
        app.close()
        drop_pid()
        raise SystemExit('无法启动面板 {}:{}：{}'.format(args.host, args.port, e)) from None
    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    app.request_exit = lambda: stop(None, None)   # 安全关机完成后关闭自身服务
    app.start()
    print('UPS Control {}: {}://{}:{}, data={}'.format(app.status()['version'], 'https' if args.tls else 'http', args.host, args.port, DATA), flush=True)
    if args.console:
        print('运行中。控制台命令：status 查看状态，stop 停止。', flush=True)
        first = threading.Timer(5, lambda: print(status_line(app), flush=True))
        first.daemon = True
        first.start()
        threading.Thread(target=console_commands, args=(app, stop), daemon=True, name='console').start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        app.close()
        drop_pid()
        if args.console:
            print('已停止：网页与 UPS 监控均已关闭。', flush=True)


if __name__ == '__main__':
    main()
