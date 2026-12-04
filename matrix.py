#!/usr/bin/env python3
"""Matrix 事件通知。只用标准库，配置位于 botconfig/matrix.json。

使用 Matrix Client-Server API v3：
  密码登录 -> 加入指定聊天室（房间 ID 或别名，已加入/已被邀请均可）-> 发送 m.room.message。
access_token、device_id、房间 ID 缓存在 runtime/matrix-session.json，
避免每条消息都登录、在账号下产生大量设备；令牌失效时自动重新登录一次。
注意：不支持端到端加密（E2EE）。加密房间里机器人发出的是明文消息，客户端会标注“未加密”。
"""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

CONFIG_RELATIVE = 'botconfig/matrix.json'
SESSION_RELATIVE = 'runtime/matrix-session.json'
DEFAULT_EVENTS = ['power_on_battery', 'power_restored', 'low_battery', 'communication_lost',
                  'communication_restored', 'safe_shutdown_started', 'safe_shutdown_finished',
                  'safe_shutdown_interrupted', 'automation_result']
KEY_NAMES = {'duration_seconds': '停电时长（秒）', 'reason': '触发原因', 'mode': '执行模式',
             'countdown': '倒计时', 'devices': '设备', 'timeout': '超时未关机', 'started': '开始时间',
             'error': '错误', 'script': '脚本', 'status': '执行状态', 'job': '任务编号',
             'detected_on_start': '服务启动时已在电池供电', 'note': '说明', 'version': '版本'}
UPS_FIELDS = [('ups.status', '状态', ''), ('battery.charge', '电量', '%'), ('battery.runtime', '剩余', '秒'),
              ('input.voltage', '输入', 'V'), ('output.voltage', '输出', 'V'), ('ups.load', '负载', '%')]

# ---- 自定义消息格式（botconfig/matrix.json 的 template / templates）----
ICONS = {'power_on_battery': '🔋', 'power_restored': '✅', 'low_battery': '🪫', 'communication_lost': '📡',
         'communication_restored': '📶', 'safe_shutdown_started': '🛑', 'safe_shutdown_finished': '⏻',
         'safe_shutdown_interrupted': '⚠️', 'automation_result': '⚙️', 'service_started': '▶️', 'shutdown_due': '⏻'}
PLACEHOLDERS = {
    'icon': '事件图标（如 🔋 ✅ 🛑）', 'label': '事件名称（如 市电断开）', 'event': '事件代码（如 power_on_battery）',
    'host': '主机名称（默认当前系统 hostname，可由 Matrix 配置覆盖）', 'time': '检测时间 2026-12-01 01:13:48',
    'date': '检测日期 2026-12-01', 'clock': '检测时刻 01:13:48', 'iso_time': '带时区的 ISO 时间', 'uid': '事件编号',
    'ups_line': 'UPS 摘要一行（UPS：状态 OB | 电量 65% | …）', 'details': '事件附带信息，每项一行（停电时长、原因等）',
    'status': 'UPS 状态码（OL / OB / OB LB）', 'charge': '电池电量 %', 'runtime': '剩余运行时间（秒）',
    'runtime_min': '剩余运行时间（分钟）', 'input_voltage': '输入电压 V', 'output_voltage': '输出电压 V',
    'battery_voltage': '电池电压 V', 'load': '负载 %', 'duration': '停电时长（如 3 分 20 秒，仅市电恢复事件）',
}
for _key, _name in KEY_NAMES.items():
    PLACEHOLDERS.setdefault(_key, '事件信息：' + _name)
DEFAULT_TEMPLATE = '[UPS] {label} · {host}\n检测时间：{iso_time}\n{ups_line}\n{details}\n事件编号：{uid}'
TOKEN = re.compile(r'\{\{|\}\}|\{([A-Za-z_]+)\}')
MISSING = '—'


def parse_template(value, where):
    """模板可以是字符串，也可以是字符串列表（每项一行，JSON 里更好写）。未知占位符直接报错。"""
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        value = '\n'.join(value)
    if not isinstance(value, str) or not value.strip() or len(value) > 4000 or '\x00' in value:
        raise ValueError(where + ' 应为非空字符串或字符串列表（最多 4000 字）')
    unknown = sorted({m.group(1) for m in TOKEN.finditer(value) if m.group(1) and m.group(1) not in PLACEHOLDERS})
    if unknown:
        raise ValueError('{} 中有未知占位符 {}；可用占位符见 botconfig/README.md，或执行 app.py matrix-preview'.format(
            where, ', '.join('{' + u + '}' for u in unknown)))
    return value


def human_seconds(value):
    try:
        sec = int(float(value))
    except (TypeError, ValueError):
        return MISSING
    h, rest = divmod(max(sec, 0), 3600)
    m, s = divmod(rest, 60)
    return (('{} 小时 '.format(h) if h else '') + ('{} 分 '.format(m) if h or m else '') + '{} 秒'.format(s)).strip()


def placeholder_values(label, host, detected, uid, payload, kind):
    ups = payload.get('ups') if isinstance(payload.get('ups'), dict) else {}
    parts = ['{} {}{}'.format(name, ups[key], unit) for key, name, unit in UPS_FIELDS if ups.get(key) not in (None, '')]
    details = []
    for key, value in payload.items():
        if key in ('ups', 'outage'):
            continue
        details.append('{}：{}'.format(KEY_NAMES.get(key, key), value if not isinstance(value, (dict, list)) else json.dumps(value, ensure_ascii=False)))
    try:
        dt = datetime.fromisoformat(detected)
        date, clock = dt.strftime('%Y-%m-%d'), dt.strftime('%H:%M:%S')
    except (TypeError, ValueError):
        date, clock = detected, ''
    def u(key):
        return str(ups[key]) if ups.get(key) not in (None, '') else MISSING
    runtime = ups.get('battery.runtime')
    values = {'icon': ICONS.get(kind, '🔔'), 'label': label, 'event': kind or MISSING, 'host': host,
              'time': (date + ' ' + clock).strip(), 'date': date, 'clock': clock or MISSING, 'iso_time': detected,
              'uid': uid, 'ups_line': 'UPS：' + ' | '.join(parts) if parts else '', 'details': '\n'.join(details),
              'status': u('ups.status'), 'charge': u('battery.charge'), 'runtime': u('battery.runtime'),
              'runtime_min': str(round(float(runtime) / 60, 1)) if str(runtime or '').replace('.', '', 1).isdigit() else MISSING,
              'input_voltage': u('input.voltage'), 'output_voltage': u('output.voltage'),
              'battery_voltage': u('battery.voltage'), 'load': u('ups.load'),
              'duration': human_seconds(payload['duration_seconds']) if 'duration_seconds' in payload else MISSING}
    for key in KEY_NAMES:
        if key in payload and key not in values:
            v = payload[key]
            values[key] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return values


def render(template, values):
    """逐行替换；只由占位符组成、替换后为空的行会被去掉（如没有 UPS 数据时的 {ups_line}）。"""
    def sub(m):
        if m.group(0) == '{{':
            return '{'
        if m.group(0) == '}}':
            return '}'
        value = values.get(m.group(1))
        return MISSING if value is None else str(value)
    out = []
    for line in template.split('\n'):
        text = TOKEN.sub(sub, line)
        if not text.strip() and TOKEN.search(line):
            continue
        out.append(text.rstrip())
    return '\n'.join(out).strip('\n')


class MatrixError(Exception):
    def __init__(self, message, status=None, errcode=None):
        super().__init__(message)
        self.status = status
        self.errcode = errcode


def load_config(root, allowed_events):
    """返回 None 表示未配置（文件不存在）；格式错误时抛出 ValueError。"""
    path = Path(root) / CONFIG_RELATIVE
    if not path.exists():
        return None
    if path.is_symlink():
        raise ValueError('botconfig/matrix.json 不能是符号链接')
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError) as e:
        raise ValueError('botconfig/matrix.json 不是合法 JSON：' + str(e))
    if not isinstance(raw, dict):
        raise ValueError('botconfig/matrix.json 顶层必须是对象')
    cfg = {'enabled': raw.get('enabled', True), 'homeserver': raw.get('homeserver', ''),
           'user': raw.get('user', ''), 'password': raw.get('password', ''), 'room': raw.get('room', ''),
           'events': raw.get('events', DEFAULT_EVENTS), 'verify_tls': raw.get('verify_tls', True),
           'msgtype': raw.get('msgtype', 'm.text'), 'template': raw.get('template'), 'templates': raw.get('templates', {}),
           'host_label': raw.get('host_label', ''), 'commands': raw.get('commands', {})}
    label = cfg['host_label']
    if not isinstance(label, str) or len(label) > 120 or any(ord(c) < 32 for c in label):
        raise ValueError('Matrix host_label 应为最多 120 字的单行文本')
    commands = cfg['commands']
    if not isinstance(commands, dict) or set(commands) - {'enabled', 'poll_seconds', 'battery_poll_seconds'}:
        raise ValueError('commands 应为包含 enabled、poll_seconds、battery_poll_seconds 的对象')
    commands = dict({'enabled': False, 'poll_seconds': 30, 'battery_poll_seconds': 120}, **commands)
    if (type(commands['enabled']) is not bool
            or any(type(commands[key]) is not int or not 10 <= commands[key] <= 3600
                   for key in ('poll_seconds', 'battery_poll_seconds'))
            or commands['battery_poll_seconds'] < commands['poll_seconds']):
        raise ValueError('Matrix 查询间隔应为 10–3600 秒，电池模式间隔应不短于市电模式')
    cfg['commands'] = commands
    if type(cfg['enabled']) is not bool or type(cfg['verify_tls']) is not bool:
        raise ValueError('enabled / verify_tls 必须是 true 或 false')
    for key in ['homeserver', 'user', 'password', 'room']:
        value = cfg[key]
        if not isinstance(value, str) or len(value) > 1024 or any(ord(c) < 32 for c in value):
            raise ValueError(key + ' 格式不正确')
    if not cfg['enabled']:
        return cfg
    cfg['homeserver'] = cfg['homeserver'].rstrip('/')
    if not re.fullmatch(r'https?://[^\s/?#]+(/[^\s?#]*)?', cfg['homeserver']):
        raise ValueError('homeserver 应为 https://matrix.example.org 这样的地址')
    if not cfg['user'] or not cfg['password']:
        raise ValueError('请填写 user 和 password')
    if not re.fullmatch(r'[!#][^\s:]+:\S+', cfg['room']):
        raise ValueError('room 应为 !房间ID:服务器 或 #别名:服务器')
    if cfg['msgtype'] not in ('m.text', 'm.notice'):
        raise ValueError('msgtype 只能是 m.text 或 m.notice')
    if not isinstance(cfg['events'], list) or not cfg['events'] or any(e not in allowed_events for e in cfg['events']):
        raise ValueError('events 必须是非空列表，可选值：' + ', '.join(allowed_events))
    cfg['template'] = parse_template(cfg['template'], 'template') if cfg['template'] is not None else None
    if not isinstance(cfg['templates'], dict):
        raise ValueError('templates 应为对象：{"事件代码": "模板", ...}')
    for kind, value in list(cfg['templates'].items()):
        if kind not in allowed_events:
            raise ValueError('templates 中的 {} 不是有效事件代码，可选值：{}'.format(kind, ', '.join(allowed_events)))
        cfg['templates'][kind] = parse_template(value, 'templates.' + kind)
    return cfg


def host_name(cfg):
    return (cfg or {}).get('host_label', '').strip() or socket.gethostname()


def room_commands(events, own_user):
    for event in events:
        if (not isinstance(event, dict) or event.get('type') != 'm.room.message' or not event.get('sender')
                or event['sender'] == own_user or not isinstance(event.get('event_id'), str)):
            continue
        content = event.get('content', {})
        if (not isinstance(content, dict) or content.get('msgtype') != 'm.text' or isinstance(content.get('m.new_content'), dict)
                or not isinstance(content.get('body'), str)):
            continue
        words = content['body'].strip().casefold().split()
        if words and words[0] == '!nutdash':
            command = words[1] if len(words) == 2 else 'status' if len(words) == 1 else 'help'
            yield event['event_id'], command


def format_message(label, host, detected, uid, payload, kind='', cfg=None):
    """按 templates[事件] → template → 内置格式 的顺序选模板。"""
    cfg = cfg or {}
    template = (cfg.get('templates') or {}).get(kind) or cfg.get('template') or DEFAULT_TEMPLATE
    text = render(template, placeholder_values(label, host, detected, uid, payload, kind))
    return text or render(DEFAULT_TEMPLATE, placeholder_values(label, host, detected, uid, payload, kind))


class MatrixClient:
    def __init__(self, cfg, root):
        self.cfg = cfg
        self.session_path = Path(root) / SESSION_RELATIVE
        self.lock = threading.Lock()
        self.key = hashlib.sha256((cfg['homeserver'] + '\n' + cfg['user']).encode()).hexdigest()
        self.session = self._load_session()

    def _load_session(self):
        try:
            data = json.loads(self.session_path.read_text(encoding='utf-8'))
            if data.get('key') == self.key:
                return data
        except (OSError, ValueError):
            pass
        return {'key': self.key, 'access_token': None, 'device_id': None, 'rooms': {}}

    def _save_session(self):
        self.session_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.session_path.with_name(self.session_path.name + '.tmp')
        with open(temp, 'w', encoding='utf-8') as f:
            os.chmod(temp, 0o600)
            json.dump(self.session, f)
        os.replace(temp, self.session_path)

    def _request(self, method, path, body=None, auth=True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.cfg['homeserver'] + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'UPS-Control'})
        if auth:
            req.add_header('Authorization', 'Bearer ' + (self.session['access_token'] or ''))
        context = ssl.create_default_context()
        if not self.cfg['verify_tls']:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, timeout=15, context=context) as resp:
                text = resp.read().decode('utf-8', 'replace')
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode('utf-8', 'replace'))
            except ValueError:
                detail = {}
            errcode = detail.get('errcode')
            # 只记录服务器返回的错误码和说明，不回显请求内容（其中可能有密码）。
            message = 'HTTP {} {} {}'.format(e.code, errcode or '', str(detail.get('error', ''))[:200]).strip()
            raise MatrixError(message, e.code, errcode)
        except urllib.error.URLError as e:
            raise MatrixError('无法连接 Matrix 服务器：' + str(e.reason)[:200])
        except (OSError, ValueError) as e:
            raise MatrixError('Matrix 请求失败：' + type(e).__name__)

    def login(self):
        body = {'type': 'm.login.password', 'identifier': {'type': 'm.id.user', 'user': self.cfg['user']},
                'password': self.cfg['password'], 'initial_device_display_name': 'UPS Control'}
        if self.session.get('device_id'):
            body['device_id'] = self.session['device_id']
        result = self._request('POST', '/_matrix/client/v3/login', body, auth=False)
        if not result.get('access_token'):
            raise MatrixError('登录响应缺少 access_token')
        self.session.update(access_token=result['access_token'], device_id=result.get('device_id'),
                            user_id=result.get('user_id'), rooms={})
        self._save_session()

    def room_id(self):
        room = self.cfg['room']
        cached = self.session['rooms'].get(room)
        if cached:
            return cached
        # join 对已加入的房间是幂等的；对邀请会直接接受；别名会解析成房间 ID。
        result = self._request('POST', '/_matrix/client/v3/join/' + urllib.parse.quote(room, safe=''), {})
        room_id = result.get('room_id')
        if not room_id:
            raise MatrixError('加入聊天室失败：响应缺少 room_id')
        self.session['rooms'][room] = room_id
        self._save_session()
        return room_id

    def _in_room(self, operation):
        with self.lock:
            for attempt in range(3):
                try:
                    if not self.session.get('access_token'):
                        self.login()
                    return operation(self.room_id())
                except MatrixError as e:
                    if attempt < 2 and e.status == 401:
                        self.session['access_token'] = None   # 令牌失效：重新登录
                        continue
                    if attempt < 2 and e.status == 403 and e.errcode == 'M_FORBIDDEN' and self.session['rooms'].get(self.cfg['room']):
                        self.session['rooms'].pop(self.cfg['room'], None)   # 可能被移出房间：重新加入
                        continue
                    raise

    def send_text(self, text, txn_id, msgtype=None):
        """发送一条消息，返回 (event_id, room_id)。txn_id 相同的重试不会在聊天室里重复出现。"""
        def send(room_id):
            path = '/_matrix/client/v3/rooms/{}/send/m.room.message/{}'.format(
                urllib.parse.quote(room_id, safe=''), urllib.parse.quote(txn_id, safe=''))
            result = self._request('PUT', path, {'msgtype': msgtype or self.cfg['msgtype'], 'body': text})
            return result.get('event_id'), room_id
        return self._in_room(send)

    def receive_commands(self, since):
        def sync(room):
            room_filter = {'rooms': [room], 'timeline': {'types': ['m.room.message'], 'limit': 50},
                           'state': {'types': []}, 'ephemeral': {'types': []}, 'account_data': {'types': []}}
            criteria = {'room': room_filter, 'presence': {'types': []}, 'account_data': {'types': []}}
            params = {'timeout': 0, 'filter': json.dumps(criteria, separators=(',', ':'))}
            if since:
                params['since'] = since
            data = self._request('GET', '/_matrix/client/v3/sync?' + urllib.parse.urlencode(params))
            next_batch = data.get('next_batch')
            if not isinstance(next_batch, str) or not next_batch:
                raise MatrixError('Matrix 同步响应缺少 next_batch')
            # First sync starts at the current position without replying to old history.
            events = data.get('rooms', {}).get('join', {}).get(room, {}).get('timeline', {}).get('events', [])
            own_user = self.session.get('user_id') or self.cfg['user']
            return next_batch, list(room_commands(events, own_user)) if since else []
        return self._in_room(sync)
