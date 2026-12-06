import copy
import http.client
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import Controller, DEFAULT
import plan as planlib
from migrate import migrate
from app import WebServer
import layout


def ups(mode='OL', low=False):
    return {'ups.status': mode + (' LB' if low else ''), 'input.voltage': '224.4' if mode == 'OL' else '0',
            'output.voltage': '220', 'battery.voltage': '12.1', 'battery.charge': '65', 'ups.load': '33'}


class TestSystem(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # 2.1 起 Controller 的 root 是数据目录；网页文件由程序包提供。
        self.root = Path(self.temp.name) / 'UPS-Control-data'
        self.root.mkdir()
        shutil.copytree(ROOT / 'templates/scripts', self.root / 'scripts')
        self.app = Controller(self.root, reader=lambda: ups('OB'))

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def confirm(self, value, ts):
        self.app.observe(value, now=ts)
        self.app.observe(value, now=ts+2)

    def kinds(self):
        return [r['type'] for r in self.app.store.rows('SELECT type FROM events')]

    def test_transition_debounce_and_no_false_restoration_on_start(self):
        self.confirm(ups(), 100)
        self.assertEqual(self.kinds(), [])
        self.app.observe(ups('OB'), now=103)
        self.app.observe(ups(), now=104)
        self.assertEqual(self.kinds(), [])
        self.confirm(ups('OB'), 106)
        self.confirm(ups(), 120)
        self.assertEqual(self.kinds(), ['power_on_battery', 'power_restored'])
        restored = self.app.store.rows("SELECT payload FROM events WHERE type='power_restored'")[0]
        self.assertEqual(json.loads(restored['payload'])['duration_seconds'], 14)
        self.assertEqual(len(self.app.store.rows('SELECT * FROM samples')), 8)

    def test_loss_is_not_outage_timer_and_reconnection_is_distinct(self):
        self.confirm(ups(), 100)
        for ts in [104,106,108]:
            self.app.observe(error='disconnected', now=ts)
        self.confirm(ups(), 110)
        self.assertEqual(self.kinds(), ['communication_lost', 'communication_restored'])
        self.assertIsNone(self.app.machine['since'])

    def test_outage_survives_restart_without_double_event(self):
        self.confirm(ups('OB'), 100)
        self.app.close()
        self.app = Controller(self.root, reader=lambda: ups('OB'))
        self.confirm(ups('OB'), 200)
        self.assertEqual(self.kinds().count('power_on_battery'), 1)
        self.assertEqual(self.app.machine['since'], 102)

    # ---- 断电倒计时 / 安全关机 ----
    def with_plan(self, **cfg):
        (self.root / 'shutdown').mkdir(exist_ok=True)
        base = {'mode': 'dry-run', 'countdown_seconds': 300, 'devices': []}
        base.update(cfg)
        (self.root / 'shutdown/shutdown.json').write_text(json.dumps(base, ensure_ascii=False))
        self.app.close()
        self.app = Controller(self.root, reader=lambda: ups('OB'))

    def wait_plan(self, cond, timeout=10):
        limit = time.time() + timeout
        while time.time() < limit:
            with self.app.plan_lock:
                plan = copy.deepcopy(self.app.plan)
            if cond(plan):
                return plan
            time.sleep(0.05)
        self.fail('plan state not reached: ' + json.dumps(plan, ensure_ascii=False))

    def harmless_scripts(self):
        for name in ['before_shutdown.sh', 'shutdown.sh']:
            (self.root / 'scripts' / name).write_text('echo {} >> "{}"\n'.format(name, self.root / 'ran.txt'))

    def test_laptop_switches_on_confirmed_outage_and_restores_after_restart(self):
        from laptop_power import LaptopPower, STATE
        current = 'balanced'
        changes = []

        def profile(_, *args):
            nonlocal current
            if args == ('get',):
                return current
            changes.append(args[1])
            current = args[1]

        with patch.object(LaptopPower, 'profile', profile):
            self.app.laptop_power = LaptopPower(self.root, 'enabled')
            self.app.observe(ups('OB'), now=100)
            self.assertEqual(changes, [])
            self.app.observe(ups('OB'), now=102)
            self.assertEqual(changes, ['power-saver'])
            self.assertTrue((self.root / STATE).is_file())
            self.app.observe(error='UPS connection lost', now=104)
            self.assertEqual(changes, ['power-saver'])
            self.app.close()
            self.app = Controller(self.root, reader=lambda: ups('OL'))
            self.app.observe(ups('OL'), now=106)
            self.assertEqual(changes, ['power-saver'])
            self.app.observe(ups('OL'), now=108)
            self.assertEqual(changes, ['power-saver', 'balanced'])
            self.assertFalse((self.root / STATE).exists())

    def test_laptop_live_shutdown_keeps_monitoring_and_finishes_outage(self):
        from laptop_power import LaptopPower
        self.with_plan(mode='live', countdown_seconds=10)
        self.app.laptop_power = LaptopPower(self.root, 'enabled')
        with patch('laptop_power.LaptopPower.profile', return_value='power-saver'), patch.object(
                self.app, 'poweroff_host') as poweroff, patch.object(self.app, 'run_script_now') as scripts:
            self.confirm(ups('OB'), 100)
            self.app.observe(ups('OB'), now=120)
            self.wait_plan(lambda p: p.get('self', {}).get('status') == 'done')
            poweroff.assert_not_called()
            scripts.assert_not_called()
            self.assertFalse(self.app.closed)
            self.assertTrue(self.app.plan['keep_monitor'])
            self.app.close()
            self.app = Controller(self.root, reader=lambda: ups('OL'))
            self.assertTrue(self.app.plan['keep_monitor'])
            self.confirm(ups('OL'), 140)
            self.assertEqual(self.app.plan, {'state': 'idle'})
            self.assertIn('power_restored', self.kinds())

    def test_monitor_policy_selects_action_from_completion_result(self):
        from laptop_power import LaptopPower
        device = {'name': 'node', 'ip': '192.0.2.1', 'user': 'u', 'bat': 'C:\\ups\\stop.bat'}
        for outcome, keep in (('offline', False), ('timeout', True)):
            with self.subTest(outcome=outcome):
                self.with_plan(mode='live', countdown_seconds=10, devices=[device],
                               monitor_on_success='shutdown', monitor_on_timeout='keep_running')
                self.app.store.set('machine', self.app.new_machine())
                self.app.machine = self.app.new_machine()
                self.app.laptop_power = LaptopPower(self.root, 'enabled')
                exit_requested = threading.Event()

                def finish_device(root, cfg, device, deadline, stop, update):
                    update(outcome, 'node result')

                with patch('laptop_power.LaptopPower.profile', return_value='power-saver'), patch(
                        'core.planlib.shutdown_device', finish_device), patch.object(
                        self.app, 'run_script_now', return_value=('done', 'ok')) as scripts, patch.object(
                        self.app, 'poweroff_host', side_effect=lambda *_: exit_requested.set()):
                    self.confirm(ups('OB'), 100)
                    self.app.observe(ups('OB'), now=120)
                    if keep:
                        plan = self.wait_plan(lambda p: p.get('keep_monitor') is True)
                        self.assertIn('超时', plan['self']['detail'])
                        scripts.assert_not_called()
                        self.assertFalse(exit_requested.is_set())
                    else:
                        self.assertTrue(exit_requested.wait(5))
                        scripts.assert_called_once()
                        self.assertEqual(scripts.call_args.args[0], 'before_shutdown.sh')
                    self.confirm(ups('OL'), 140)

    def test_power_restored_within_countdown_cancels(self):
        self.with_plan(countdown_seconds=300)
        self.confirm(ups(), 0)
        self.confirm(ups('OB'), 100)
        self.assertEqual(self.app.plan['state'], 'countdown')
        self.assertEqual(self.app.plan['deadline'], 402)
        self.confirm(ups('OB'), 390)
        self.assertEqual(self.app.plan['state'], 'countdown')
        self.confirm(ups(), 395)
        self.assertEqual(self.app.plan, {'state': 'idle'})
        restored = self.app.store.rows("SELECT payload FROM events WHERE type='power_restored'")[0]
        self.assertEqual(json.loads(restored['payload'])['countdown'], '断电倒计时已取消')
        self.assertNotIn('safe_shutdown_started', self.kinds())

    def test_countdown_expiry_dry_run_runs_whole_sequence_without_executing(self):
        self.with_plan(countdown_seconds=60, devices=[{'name': 'pc', 'ip': '127.0.0.1', 'user': 'u', 'bat': 'C:\\u.bat', 'port': 1}])
        self.harmless_scripts()
        exits = []
        self.app.request_exit = lambda: exits.append(1)
        self.confirm(ups('OB'), 100)
        self.app.observe(ups('OB'), now=170)
        plan = self.wait_plan(lambda p: p.get('self', {}).get('status') == 'done')
        self.assertTrue(plan['dry_run'])
        self.assertEqual(plan['devices']['pc']['status'], 'dry-run')
        self.assertFalse((self.root / 'ran.txt').exists())
        self.assertEqual(exits, [])
        jobs = self.app.store.rows("SELECT name,status FROM jobs WHERE name IN ('before_shutdown.sh','shutdown.sh') ORDER BY id")
        self.assertEqual(jobs, [{'name': 'before_shutdown.sh', 'status': 'dry-run'}, {'name': 'shutdown.sh', 'status': 'dry-run'}])
        self.assertIn('safe_shutdown_finished', self.kinds())
        self.confirm(ups(), 200)
        self.assertEqual(self.app.plan, {'state': 'idle'})

    def test_live_shutdown_not_aborted_by_power_restore_and_waits_for_all_devices(self):
        devices = [{'name': 'a', 'ip': '192.0.2.1', 'user': 'u', 'bat': 'C:\\a.bat'},
                   {'name': 'b', 'ip': '192.0.2.2', 'user': 'u', 'bat': 'C:\\b.bat'}]
        self.with_plan(mode='live', countdown_seconds=60, devices=devices)
        self.harmless_scripts()
        # 实际执行时 shutdown.sh 必须在数据库断开之后运行：此时 WAL 文件已写回并删除。
        (self.root / 'scripts/shutdown.sh').write_text(
            '[ -e data/ups.sqlite3-wal ] && s=db-open || s=db-closed; echo "shutdown.sh $s" >> "{}"\n'.format(self.root / 'ran.txt'))
        release, exits = threading.Event(), []
        self.app.request_exit = lambda: exits.append(1)
        def fake_device(root, cfg, device, deadline, stop, update):
            update('sent', 'bat 已执行')
            if device['name'] == 'b':
                release.wait(10)
            update('offline', '已确认关机')
        with patch('core.planlib.shutdown_device', fake_device):
            self.confirm(ups('OB'), 100)
            self.app.observe(ups('OB'), now=170)
            self.wait_plan(lambda p: p.get('devices', {}).get('a', {}).get('status') == 'offline')
            self.confirm(ups(), 175)   # 来电：不得中止
            plan = self.wait_plan(lambda p: True)
            self.assertEqual(plan['state'], 'shutdown')
            self.assertEqual(plan['devices']['b']['status'], 'sent')
            self.assertFalse((self.root / 'ran.txt').exists())   # b 未关机前本机不关
            release.set()
            self.wait_plan(lambda p: p.get('self', {}).get('status') == 'done')
        self.assertEqual((self.root / 'ran.txt').read_text().split(), ['before_shutdown.sh', 'shutdown.sh', 'db-closed'])
        limit = time.time() + 5   # 状态先置为 done，随后才调用 request_exit
        while not exits and time.time() < limit:
            time.sleep(0.02)
        self.assertEqual(exits, [1])
        self.assertTrue(self.app.closed)
        self.assertIn('exit=0', self.app.plan['self']['detail'])
        self.app.close()   # 可重复调用
        db = sqlite3.connect(str(self.root / 'data/ups.sqlite3'))
        note = json.loads(db.execute("SELECT payload FROM events WHERE type='power_restored'").fetchone()[0])['countdown']
        self.assertIn('不因恢复供电而中止', note)
        self.assertEqual(db.execute("SELECT status FROM jobs WHERE name='shutdown.sh'").fetchone()[0], 'handed_off')
        self.assertTrue(json.loads(db.execute("SELECT value FROM state WHERE key='plan'").fetchone()[0])['finished'])
        db.close()
        # 下次开机：已完成的实际关机不会续跑，回到无任务计划。
        self.app = Controller(self.root, reader=lambda: ups())
        self.assertEqual(self.app.plan, {'state': 'idle'})

    def test_low_battery_during_countdown_is_immediate_and_comm_loss_does_not_cancel(self):
        self.with_plan(countdown_seconds=300)
        self.confirm(ups('OB'), 100)
        self.app.observe(ups('OB', True), now=110)
        self.app.observe(ups('OB', True), now=112)
        self.assertEqual(self.app.plan['state'], 'shutdown')
        self.assertIn('低电量', self.app.plan['reason'])
        self.wait_plan(lambda p: p.get('self', {}).get('status') == 'done')
        self.app.close()
        (self.root / 'shutdown/shutdown.json').unlink()
        self.app = Controller(self.root, reader=lambda: ups('OB'))
        self.confirm(ups('OB'), 1000)
        for ts in [1010, 1100, 1310]:
            self.app.observe(error='disconnected', now=ts)
        self.assertEqual(self.app.plan['state'], 'shutdown')

    def test_restart_during_shutdown_is_not_resumed_and_redetects_outage(self):
        self.with_plan(countdown_seconds=60)
        with patch.object(self.app, 'run_sequence', lambda: None):
            self.confirm(ups('OB'), 100)
            self.app.observe(ups('OB'), now=170)
        self.assertEqual(self.app.plan['state'], 'shutdown')
        self.app.close()
        self.app = Controller(self.root, reader=lambda: ups('OB'))
        self.assertEqual(self.app.plan, {'state': 'idle'})
        self.assertIn('safe_shutdown_interrupted', self.kinds())
        self.confirm(ups('OB'), 500)
        self.assertEqual(self.app.plan['state'], 'countdown')
        self.assertEqual(self.kinds().count('power_on_battery'), 2)

    def test_plan_config_errors_force_dry_run(self):
        self.with_plan(mode='live', devices=[{'name': 'x', 'ip': '999.1.1.1', 'user': 'u', 'bat': 'C:\\x.bat'}])
        self.assertIn('静态 IP', self.app.plan_error)
        self.assertEqual(self.app.status()['mode'], 'dry-run')
        for bad, word in [({'mode': 'yes'}, 'mode'), ({'countdown_seconds': 5}, 'countdown_seconds'),
                          ({'devices': [{'name': 'x', 'ip': '10.0.0.1', 'user': 'u', 'bat': 'C:\\x.exe'}]}, 'bat'),
                          ({'devices': [{'name': 'x', 'ip': '10.0.0.1', 'user': 'u; rm', 'bat': 'C:\\x.bat'}]}, 'user'),
                          ({'devices': [{'name': 'x', 'ip': '10.0.0.1', 'user': 'u', 'bat': 'C:\\x.bat'}] * 2}, '重复')]:
            self.with_plan(**bad)
            self.assertIn(word, self.app.plan_error)
        self.with_plan(devices=[{'name': 'ok', 'ip': '192.168.31.21', 'user': 'Administrator', 'bat': 'C:\\ups\\shutdown.bat'}])
        self.assertIsNone(self.app.plan_error)
        self.assertEqual(self.app.plan_cfg['devices'][0]['port'], 22)

    def test_device_shutdown_retries_until_offline_or_timeout(self):
        cfg = dict(planlib.DEFAULTS, check_interval_seconds=0, retry_seconds=0, offline_confirm_checks=2)
        dev = {'name': 'pc', 'ip': '192.0.2.5', 'port': 22, 'user': 'u', 'bat': 'C:\\s.bat'}
        log = []
        online = iter([True, True, True, False, True, False, False])
        sends = iter([(False, 'SSH 连接失败'), (True, 'bat 已执行（exit=0）')])
        with patch('plan.probe', lambda d: {'online': next(online)}), patch('plan.send_shutdown', lambda r, c, d: next(sends)):
            result = planlib.shutdown_device(self.root, cfg, dev, time.time() + 60, threading.Event(), lambda s, d: log.append(s))
        self.assertEqual(result, 'offline')
        self.assertEqual(log, ['checking', 'sending', 'failed', 'sending', 'sent', 'confirming', 'sent', 'confirming', 'offline'])
        with patch('plan.probe', lambda d: {'online': True}), patch('plan.send_shutdown', lambda r, c, d: (True, 'ok')):
            result = planlib.shutdown_device(self.root, cfg, dev, time.time() + 0.2, threading.Event(), lambda s, d: log.append(s))
        self.assertEqual(result, 'timeout')

    def test_ssh_result_classification(self):
        dev = {'name': 'pc', 'ip': '192.0.2.5', 'port': 22, 'user': 'u', 'bat': 'C:\\s.bat'}
        cases = [((0, ''), True), ((None, ''), True), ((255, 'Connection to 192.0.2.5 closed by remote host.'), True),
                 ((255, 'Permission denied (publickey).'), False), ((255, 'ssh: connect to host port 22: Connection refused'), False),
                 ((1, "'C:\\s.bat' is not recognized"), False), ((1, "'C:\\s.bat' 不是内部或外部命令，也不是可运行的程序"), False),
                 ((1190, '已计划关机'), True), ((1, 'taskkill failed'), True)]
        for ret, ok in cases:
            with patch('plan.run_remote', lambda *a, ret=ret: ret):
                self.assertEqual(planlib.send_shutdown(self.root, planlib.DEFAULTS, dev)[0], ok, ret)
        self.assertEqual(planlib.ssh_command(self.root, dev, 'x')[-2:], ['u@192.0.2.5', 'x'])
        self.assertEqual(planlib.bat_command(dev), 'cmd /c "C:\\s.bat"')

    def test_foreground_runs_task_in_desktop_or_falls_back(self):
        dev = {'name': 'pc', 'ip': '192.0.2.5', 'port': 22, 'user': 'u', 'bat': 'C:\\ups\\s.bat', 'foreground': True}
        def fake(responses):
            calls = []
            def run(root, device, remote, timeout):
                calls.append(remote.split()[0])
                return responses[remote.split()[0]]
            return calls, run
        explorer = (0, 'explorer.exe   4242 Console   1   80,000 K')
        nobody = (0, '信息: 没有运行的任务匹配指定标准。')
        cases = [  # (tasklist, schtasks, cmd) -> 期望的已送达 / 调用顺序 / 说明关键字
            ({'tasklist': explorer, 'schtasks': (0, 'SUCCESS'), 'cmd': (0, '')}, True, ['tasklist', 'schtasks'], '桌面前台'),
            ({'tasklist': nobody, 'schtasks': (0, ''), 'cmd': (0, '')}, True, ['tasklist', 'cmd'], '未登录桌面'),
            ({'tasklist': explorer, 'schtasks': (1, 'ERROR: Access is denied.'), 'cmd': (0, '')}, True, ['tasklist', 'schtasks', 'cmd'], '前台启动失败'),
            ({'tasklist': (255, 'Permission denied (publickey).')}, False, ['tasklist'], 'SSH 连接失败'),
        ]
        for responses, ok, order, word in cases:
            calls, run = fake(responses)
            with patch('plan.run_remote', run):
                sent, detail = planlib.send_shutdown(self.root, planlib.DEFAULTS, dev)
            self.assertEqual((sent, calls), (ok, order), detail)
            self.assertIn(word, detail)
        self.assertEqual(planlib.task_command(dev), 'schtasks /create /tn UPS-Control-Shutdown /tr C:\\ups\\s.bat /sc once '
                         '/st 00:00 /rl highest /it /f && schtasks /run /tn UPS-Control-Shutdown')
        calls, run = fake({'cmd': (0, '')})
        with patch('plan.run_remote', run):   # 未开启 foreground：与以前相同，只执行一次后台 bat
            planlib.send_shutdown(self.root, planlib.DEFAULTS, dict(dev, foreground=False))
        self.assertEqual(calls, ['cmd'])
        with self.assertRaises(ValueError):
            self.with_plan(devices=[dict(dev, ip='192.168.31.21', foreground='yes')]); planlib.load_config(self.root)

    def test_script_syntax_revision_and_traversal(self):
        with self.assertRaises(ValueError):
            self.app.save_script('../config/settings.json', 'echo unsafe')
        with self.assertRaises(ValueError):
            self.app.save_script('on_battery.sh', 'if then\n')
        self.app.save_script('on_battery.sh', 'echo valid\n')
        self.assertTrue(list((self.root / 'scripts/history').iterdir()))

    def test_dry_run_never_executes_even_destructive_content(self):
        marker = self.root / 'SHOULD-NOT-EXIST'
        self.app.save_script('on_battery.sh', 'touch "' + str(marker) + '"\n')
        self.confirm(ups('OB'), 100)
        job = self.app.store.rows('SELECT * FROM jobs')[0]
        self.app.run_job(job)
        self.assertFalse(marker.exists())
        self.assertEqual(self.app.store.rows('SELECT status FROM jobs')[0]['status'], 'dry-run')

    def test_live_event_hook_executes(self):
        marker = self.root / 'worked'
        self.with_plan(mode='live')
        self.app.save_script('on_battery.sh', 'printf ok > "' + str(marker) + '"\n')
        self.confirm(ups('OB'), 100)
        self.app.run_job(self.app.store.rows('SELECT * FROM jobs')[0])
        self.assertTrue(marker.exists())

    def configure_mail(self):
        self.app.save_config({'smtp': {'enabled': True, 'host': 'smtp.example.com', 'sender': 'ups@example.com',
            'recipients': [{'email': 'a@example.com', 'events': ['power_on_battery','automation_result']},
                           {'email': 'b@example.com', 'events': ['power_on_battery']}]}})

    def test_per_recipient_delivery_no_duplicate_success_and_persistent_retry(self):
        self.configure_mail()
        self.confirm(ups('OB'), 100)
        rows = self.app.store.rows('''SELECT d.*,e.uid,e.ts,e.type,e.payload FROM deliveries d JOIN events e ON e.id=d.event_id''')
        class SMTP:
            def __init__(self, **kw): pass
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def send_message(self,msg,from_addr,to_addrs):
                if to_addrs == ['b@example.com']: raise TimeoutError('temporary')
                return {}
        with patch('core.smtplib.SMTP_SSL', SMTP):
            for row in rows: self.app.send_delivery(row)
        delivery = self.app.store.rows('SELECT recipient,status,attempts FROM deliveries ORDER BY id')
        self.assertEqual([d['status'] for d in delivery], ['sent', 'pending'])
        self.app.close()
        self.app = Controller(self.root)
        self.assertEqual(self.app.store.rows("SELECT COUNT(*) n FROM deliveries WHERE status='pending'")[0]['n'], 1)

    def test_rehearsal_never_sends_result_emails(self):
        self.configure_mail()
        event = self.app.record('power_on_battery', test=True, notify=False)
        self.app.hooks(event,['on_battery.sh'],force_dry=True)
        self.app.run_job(self.app.store.rows('SELECT * FROM jobs')[0])
        self.assertEqual(self.app.store.rows('SELECT COUNT(*) n FROM deliveries')[0]['n'], 0)
        self.assertEqual(self.app.store.rows("SELECT is_test FROM events WHERE type='automation_result'")[0]['is_test'], 1)

    def test_migration_includes_wal_preserves_test_flags_and_is_idempotent(self):
        source = Path(self.temp.name) / 'source'
        old = source / 'var/lib/ups-event-watch/events.sqlite3'
        old.parent.mkdir(parents=True)
        conn = sqlite3.connect(old)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE outbox(seq INTEGER PRIMARY KEY,event_id TEXT,payload TEXT,status TEXT,attempts INTEGER,last_error TEXT,accepted_at TEXT)')
        payload = {'event_type':'power_on_battery','sent_at_utc':'2026-10-07T13:10:38Z','is_test':True,'ups':{'status':'OL'}}
        conn.execute('INSERT INTO outbox VALUES(1,?,?,?,?,?,?)', ('old-1',json.dumps(payload),'accepted',1,None,'2026-10-07T13:10:39Z'))
        conn.commit()
        # Keep connection open: rows are still in WAL at migration time.
        self.app.close()
        report = migrate(self.root, source)
        self.assertEqual(report['imported_events'], 1)
        self.assertEqual(migrate(self.root, source)['imported_events'], 0)
        self.app = Controller(self.root)
        self.assertEqual(self.app.store.rows("SELECT is_test FROM events WHERE source='legacy-import'")[0]['is_test'], 1)
        self.assertEqual(self.app.store.rows('SELECT COUNT(*) n FROM deliveries')[0]['n'], 0)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)
        conn.close()

    def test_email_validation_and_secret_redaction(self):
        with self.assertRaises(ValueError):
            self.app.save_config({'smtp': {'recipients':[{'email':'x@example.com\nBcc:bad@example.com','events':[]}]}})
        self.app.save_config({'smtp': {'password':'PRIVATE'}})
        self.assertNotIn('PRIVATE', json.dumps(self.app.config(public=True)))
        self.assertNotIn('password_hash', json.dumps(self.app.config(public=True)))

    def test_unregister_stops_polling_and_discards_old_countdown(self):
        self.confirm(ups('OB'), 100)
        self.assertEqual(self.app.plan['state'], 'countdown')
        self.app.save_config({'ups_enabled': False})
        self.app.close()
        from unittest.mock import Mock
        reader = Mock(return_value=ups('OB'))
        self.app = Controller(self.root, reader=reader)
        self.assertEqual(self.app.plan, {'state': 'idle'})
        with patch.object(self.app.stop, 'wait', side_effect=lambda delay: self.app.stop.set()):
            self.app.poll_loop()
        reader.assert_not_called()
        self.assertEqual(self.kinds().count('power_on_battery'), 1)

    def test_target_change_does_not_invent_restore_for_other_ups(self):
        self.confirm(ups('OB'), 100)
        self.app.save_config({'ups':'different@127.0.0.1'})
        self.confirm(ups('OL'), 110)
        self.assertEqual(self.kinds().count('power_restored'),0)

    def test_script_timeout_kills_process_group(self):
        self.with_plan(mode='live')
        self.app.save_config({'automation':{'script_timeout_seconds':1}})
        self.app.save_script('on_battery.sh','sleep 30 &\nwait\n')
        self.confirm(ups('OB'), 100)
        before=time.monotonic()
        self.app.run_job(self.app.store.rows('SELECT * FROM jobs')[0])
        self.assertLess(time.monotonic()-before,5)
        self.assertEqual(self.app.store.rows('SELECT status FROM jobs')[0]['status'],'failed')

    def test_invalid_sample_is_retained_and_does_not_trigger_shutdown(self):
        self.with_plan(countdown_seconds=10)
        self.confirm(ups('OL'),100)
        for ts in range(105, 140, 2):
            self.app.observe({'ups.status':'OL OB'},now=ts)
        self.assertEqual(self.app.store.rows('SELECT valid FROM samples ORDER BY id DESC LIMIT 1')[0]['valid'],0)
        self.assertEqual(self.app.plan, {'state': 'idle'})
        self.assertNotIn('safe_shutdown_started',self.kinds())

    def test_event_tasks_and_machine_transition_rollback_together(self):
        self.confirm(ups('OL'),100)
        self.app.observe(ups('OB'),now=104)
        with patch.object(self.app,'hooks',side_effect=RuntimeError('simulated disk failure')):
            with self.assertRaises(RuntimeError):
                self.app.observe(ups('OB'),now=106)
        self.assertEqual(self.app.machine['mode'],'OL')
        self.assertNotIn('power_on_battery',self.kinds())
        self.app.observe(ups('OB'),now=108)
        self.assertEqual(self.kinds().count('power_on_battery'),1)

    def test_http_is_read_only_without_login(self):
        self.app.save_config({'smtp': {'password': 'PRIVATE'}, 'host_label': 'hostname-from-old-backup'})
        server = WebServer(('127.0.0.1',0), self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection('127.0.0.1',server.server_port)
        try:
            self.confirm(ups('OL'),time.time()-2)
            for url in ['/api/status','/api/settings','/api/events','/api/jobs','/api/deliveries','/api/samples?hours=24','/api/scripts','/api/migration','/api/audit']:
                client.request('GET',url)
                r=client.getresponse();self.assertEqual(r.status,200,url);body=r.read().decode()
                json.loads(body);self.assertNotIn('PRIVATE',body)
            with patch('core.socket.gethostname', return_value='current-monitor'):
                client.request('GET', '/api/settings')
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                settings = json.loads(response.read())
            self.assertEqual(settings['hostname'], 'current-monitor')
            self.assertEqual(self.app.config()['host_label'], 'hostname-from-old-backup')
            client.request('GET','/api/status')
            status=json.loads(client.getresponse().read())
            self.assertEqual(status['plan']['current'], {'state': 'idle'})
            for method, url in [('POST','/api/settings'),('POST','/api/scripts'),('POST','/api/login'),('POST','/api/device-script'),
                                ('POST','/api/device-update'),('POST','/api/monitor-policy'),('PUT','/api/settings')]:
                client.request(method,url,json.dumps({'automation':{'mode':'live'}}),{'Content-Type':'application/json'})
                r=client.getresponse();self.assertEqual(r.status,405);r.read()
            client.request('GET', '/api/device-check?device=win-node')
            r = client.getresponse(); self.assertEqual(r.status, 404); r.read()
            self.assertEqual(self.app.status()['mode'],'dry-run')
            client.request('GET','/api/export.csv?hours=24')
            r=client.getresponse();self.assertEqual(r.status,200)
            self.assertIn('224.4',r.read().decode())
            client.request('GET','/')
            r=client.getresponse();self.assertEqual(r.status,200)
            self.assertIn('frame-ancestors',r.getheader('Content-Security-Policy'))
            html=r.read().decode()
            self.assertIn('plan-banner',html);self.assertNotIn('password',html)
        finally:
            client.close();server.shutdown();server.server_close();thread.join()

    def test_configured_web_options_and_private_password_file(self):
        from app import web_options, https_credentials
        config = self.root / 'config/web.json'
        self.assertEqual(web_options(self.root, '127.0.0.1', 8765, False),
                         ('127.0.0.1', 8765, False))
        config.write_text('{"mode":"https","host":"127.0.0.2","port":9443}')
        self.assertEqual(web_options(self.root, '127.0.0.1', 8765, False),
                         ('127.0.0.2', 9443, True))
        config.write_text('{"mode":"https","host":"127.0.0.2","port":true}')
        with self.assertRaises(ValueError):
            web_options(self.root, '127.0.0.1', 8765, False)
        package = self.root / 'UPS-Control'
        password = package.parent / 'UPS-Control-password.txt'
        with self.assertRaises(ValueError):
            https_credentials(package)
        password.write_bytes(b'dummy-password\n')
        password.chmod(0o644)
        with self.assertRaises(ValueError):
            https_credentials(package)
        password.chmod(0o600)
        self.assertEqual(https_credentials(package), b'admin:dummy-password')
        real = password.rename(password.with_suffix('.bak'))
        password.symlink_to(real)
        with self.assertRaises(ValueError):
            https_credentials(package)

    @unittest.skipUnless(shutil.which('openssl'), '需要 openssl 来生成临时证书')
    def test_https_requires_password_for_page_api_and_export(self):
        import base64
        from contextlib import closing
        import ssl
        import subprocess
        from node_distribution import UPDATE_FILE, update_token
        self.with_plan(devices=[{'name': 'linux-node', 'ip': '192.0.2.8', 'user': 'root',
                                 'node_id': 'a' * 32, 'platform': 'linux'},
                                {'name': 'win-node', 'ip': '192.0.2.9', 'user': 'Admin',
                                 'node_id': 'b' * 32, 'platform': 'win'},
                                {'name': 'old-win', 'ip': '192.0.2.10', 'user': 'Admin', 'bat': r'C:\ups\old.bat'}])
        self.assertEqual(self.app.plan_status()['devices'][0]['script_path'], '/opt/ups-node/safe_shutdown.sh')
        token = update_token(self.root)
        (self.root / UPDATE_FILE).write_bytes(b'{"signed":"fixture"}')
        cert, key = self.root / 'cert.pem', self.root / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-days', '1', '-subj', '/CN=localhost', '-out', str(cert),
                        '-keyout', str(key)], check=True, capture_output=True, timeout=15)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server = WebServer(('127.0.0.1', 0), self.app, tls_context=context,
                           credentials=b'admin:dummy-password')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        trust = ssl.create_default_context(cafile=str(cert))
        with closing(http.client.HTTPSConnection('localhost', server.server_port, context=trust)) as client:
            try:
                for url in ('/', '/app.js', '/api/settings', '/api/export.csv', '/node-updates/current.json'):
                    client.request('GET', url)
                    response = client.getresponse()
                    self.assertEqual(response.status, 401, url)
                    self.assertTrue(response.getheader('WWW-Authenticate').startswith('Basic '))
                    response.read()
                    client.request('GET', url, headers={'Authorization': 'Basic !!!'})
                    response = client.getresponse()
                    self.assertEqual(response.status, 401, url)
                    response.read()
                bearer = {'Authorization': 'Bearer ' + token}
                for url, code in (('/node-updates/current.json', 200), ('/api/settings', 401)):
                    client.request('GET', url, headers=bearer)
                    response = client.getresponse()
                    self.assertEqual(response.status, code, url)
                    self.assertNotIn(token.encode(), response.read())
                headers = {'Authorization': 'Basic ' + base64.b64encode(
                    b'admin:dummy-password').decode('ascii')}
                endpoint = '/api/device-script'
                request = json.dumps({'device': 'linux-node', 'path': '/opt/ups-node/custom.sh'})
                action = {'Content-Type': 'application/json', 'Origin': 'https://localhost:' + str(server.server_port)}
                policy = {'monitor_on_success': 'keep_running', 'monitor_on_timeout': 'shutdown'}
                for fields, code in ((action, 401), ({**headers, **action, 'Origin': 'https://example.org'}, 403),
                                     ({**headers, **action}, 200)):
                    client.request('POST', '/api/monitor-policy', json.dumps(policy), fields)
                    response = client.getresponse()
                    self.assertEqual(response.status, code)
                    outcome = json.loads(response.read())
                    if code == 200:
                        self.assertEqual(outcome['selected'], policy)
                saved = json.loads((self.root / planlib.CONFIG_RELATIVE).read_bytes())
                self.assertEqual(saved['monitor_on_timeout'], 'shutdown')
                self.assertEqual(len(saved['devices']), 3)
                with patch.object(self.app, 'plan', {'state': 'countdown'}):
                    client.request('POST', '/api/monitor-policy', json.dumps(policy), {**headers, **action})
                    response = client.getresponse()
                    self.assertEqual(response.status, 409)
                    response.read()
                result = {'path': '/opt/ups-node/custom.sh', 'default': '/opt/ups-node/safe_shutdown.sh'}
                with patch('app.planlib.device_script_path', return_value=result) as remote:
                    for fields, code in ((action, 401), ({**headers, **action, 'Origin': 'https://example.org'}, 403)):
                        client.request('POST', endpoint, request, fields)
                        response = client.getresponse()
                        self.assertEqual(response.status, code)
                        response.read()
                    remote.assert_not_called()
                    client.request('POST', endpoint, request, {**headers, **action})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), result)
                    self.assertEqual(remote.call_args.args[2], result['path'])
                    selected = self.app.plan_status()['devices'][0]
                    self.assertEqual(selected['script_path'], result['path'])
                    self.assertFalse(selected['script_path_default'])
                    browser_result = {**result, 'tested': result['path'], 'preview': '#!/bin/bash', 'truncated': False}
                    remote.return_value = browser_result
                    for operation in ('test', 'preview'):
                        payload = json.dumps({**json.loads(request), 'operation': operation})
                        client.request('POST', endpoint, payload, {**headers, **action})
                        response = client.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(json.loads(response.read())['tested'], result['path'])
                        self.assertEqual(remote.call_args.kwargs['operation'], operation)
                    remote.return_value = result
                    client.request('GET', endpoint + '?device=linux-node', headers=headers)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    win_script = r'C:\UPS-Node\custom.bat'
                    remote.return_value = {'path': win_script, 'default': r'C:\UPS-Node\safe_shutdown.bat'}
                    client.request('POST', endpoint, json.dumps({'device': 'win-node', 'path': win_script}), {**headers, **action})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())['path'], win_script)
                network = {'ping': True, 'ssh_port': True, 'online': True}
                with patch('plan.probe', return_value=network), patch('plan.check_device', return_value=(255, 'Permission denied')):
                    client.request('GET', '/api/device-check?device=win-node', headers=headers)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    checked = json.loads(response.read())
                    self.assertFalse(checked['ok'])
                    self.assertEqual(checked['detail'], 'Permission denied')
                    cached = self.app.plan_status()['devices'][1]
                    self.assertTrue(cached['probe']['online'])
                    self.assertFalse(cached['check']['ok'])
                with patch('app.planlib.port_open', return_value=True), patch(
                        'app.sign_runner', return_value=(b'signed-fixture', '1.2.0', 'fingerprint')), patch(
                        'app.planlib.send_node_update', return_value={'updated': True, 'version': '1.2.0'}) as push:
                    for node, fields, code in (('win-node', {**bearer, **action}, 401),
                                               ('win-node', {**headers, **action, 'Origin': 'https://example.org'}, 403),
                                               ('old-win', {**headers, **action}, 400),
                                               ('win-node', {**headers, **action}, 200)):
                        client.request('POST', '/api/device-update', json.dumps({'device': node}), fields)
                        response = client.getresponse()
                        self.assertEqual(response.status, code, node)
                        outcome = json.loads(response.read())
                        if code == 200:
                            self.assertEqual(outcome['version'], '1.2.0')
                    push.assert_called_once()
                    self.assertEqual(push.call_args.args[1]['node_id'], 'b' * 32)
                    self.assertEqual(push.call_args.args[2], b'signed-fixture')
                    self.assertEqual((self.root / UPDATE_FILE).read_bytes(), b'{"signed":"fixture"}')
                edit = {'device': 'win-node', 'path': win_script, 'operation': 'write',
                        'revision': 'a' * 64, 'content': '@echo off\r\nrem test\r\n'}
                feedback = {'backup': 'old.bak', 'revision': 'b' * 64, 'saved': win_script}
                with patch('app.sign_message', return_value=(b'signed-edit', 'thumbprint')) as sign, patch(
                        'app.planlib.device_script_path', return_value=feedback) as remote:
                    client.request('POST', endpoint, json.dumps(edit), {**headers, **action})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), feedback)
                    self.assertEqual(sign.call_args.args[1]['node_id'], 'b' * 32)
                    self.assertEqual(remote.call_args.kwargs['payload'], b'signed-edit')
                    self.assertEqual(remote.call_args.kwargs['operation'], 'write')
                with patch('app.build_bundle') as build:
                    bundle = self.root / 'generated-test.zip'
                    bundle.write_bytes(b'zip fixture')
                    build.return_value = bundle, 'https://localhost'
                    client.request('POST', '/api/device-bundle', json.dumps({'device': 'win-node'}), {**headers, **action})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b'zip fixture')
                    self.assertEqual(build.call_args.args[3].update_url, 'https://localhost:' + str(server.server_port))
                for method, url, code in (('GET', '/', 200), ('GET', '/api/settings', 200),
                                          ('POST', '/api/settings', 405)):
                    client.request(method, url, headers=headers)
                    response = client.getresponse()
                    self.assertEqual(response.status, code, url)
                    self.assertNotIn(b'dummy-password', response.read())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_web_asset_contract_and_python38_syntax(self):
        import ast
        import re
        from html.parser import HTMLParser
        class IDs(HTMLParser):
            def __init__(self): super().__init__();self.ids=[]
            def handle_starttag(self,tag,attrs):
                for k,v in attrs:
                    if k=='id':self.ids.append(v)
        parser=IDs();parser.feed((ROOT/'web/index.html').read_text())
        self.assertEqual(len(parser.ids),len(set(parser.ids)))
        references=set(re.findall(r"\$\('([^']+)'\)",(ROOT/'web/app.js').read_text()))
        self.assertFalse(references-set(parser.ids), references-set(parser.ids))
        for p in ROOT.glob('*.py'):
            ast.parse(p.read_text(),feature_version=(3,8))


    # ---- Matrix 通知 ----
    def fake_matrix(self, password='pw'):
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        from urllib.parse import parse_qs, unquote, urlsplit
        state = {'tokens': set(), 'logins': [], 'messages': {}, 'joins': 0, 'sync': [], 'timeline': []}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code); self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def body(self):
                n = int(self.headers.get('Content-Length') or 0)
                return json.loads(self.rfile.read(n) or b'{}')
            def authed(self):
                ok = self.headers.get('Authorization', '')[7:] in state['tokens']
                if not ok: self.reply(401, {'errcode': 'M_UNKNOWN_TOKEN', 'error': 'bad token'})
                return ok
            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == '/_matrix/client/v3/sync' and self.authed():
                    state['sync'].append(parse_qs(url.query))
                    rooms = {'!room:test': {'timeline': {'events': state['timeline']}}}
                    return self.reply(200, {'next_batch': 'sync-{}'.format(len(state['sync'])), 'rooms': {'join': rooms}})
            def do_POST(self):
                b = self.body()
                if self.path == '/_matrix/client/v3/login':
                    state['logins'].append(b)
                    if b['password'] != password:
                        return self.reply(403, {'errcode': 'M_FORBIDDEN', 'error': 'Invalid password'})
                    token = 'tok%d' % len(state['logins']); state['tokens'].add(token)
                    return self.reply(200, {'access_token': token, 'device_id': b.get('device_id', 'DEV1'), 'user_id': '@bot:test'})
                if self.path.startswith('/_matrix/client/v3/join/') and self.authed():
                    state['joins'] += 1
                    return self.reply(200, {'room_id': '!room:test'})
            def do_PUT(self):
                parts = self.path.split('/')
                if self.authed():
                    state['messages'].setdefault(unquote(parts[-1]), (unquote(parts[5]), self.body()))
                    return self.reply(200, {'event_id': '$e' + parts[-1]})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return state, 'http://127.0.0.1:%d' % server.server_address[1]

    def with_matrix(self, url, **extra):
        (self.root / 'botconfig').mkdir(exist_ok=True)
        cfg = {'homeserver': url, 'user': '@bot:test', 'password': 'pw', 'room': '#ups:test'}
        cfg.update(extra)
        (self.root / 'botconfig/matrix.json').write_text(json.dumps(cfg))
        self.app.close()
        self.app = Controller(self.root, reader=lambda: ups('OB'))

    def deliver_all(self):
        for _ in range(10):
            rows = self.app.store.rows('''SELECT d.*,e.uid,e.ts,e.type,e.payload FROM deliveries d
                JOIN events e ON e.id=d.event_id WHERE d.status='pending' AND d.next_attempt<=? ORDER BY d.id''', (time.time(),))
            if not rows: return
            for row in rows: self.app.send_delivery(row)

    def test_matrix_delivery_relogin_and_idempotent_txn(self):
        state, url = self.fake_matrix()
        self.with_matrix(url)
        self.confirm(ups(), 100)
        self.confirm(ups('OB'), 110)
        self.deliver_all()
        rows = self.app.store.rows('SELECT recipient,status FROM deliveries')
        self.assertEqual(rows, [{'recipient': 'matrix:#ups:test', 'status': 'sent'}])
        (room, body), = state['messages'].values()
        self.assertEqual(room, '!room:test')
        self.assertIn('市电断开', body['body']); self.assertIn('电量 65%', body['body']); self.assertEqual(body['msgtype'], 'm.text')
        self.assertEqual(len(state['logins']), 1); self.assertEqual(state['joins'], 1)
        # 令牌失效后自动重新登录并复用设备 ID；同一投递重发不会产生重复消息。
        state['tokens'].clear()
        self.confirm(ups(), 130)
        self.deliver_all()
        self.assertEqual(len(state['messages']), 2)
        self.assertEqual(len(state['logins']), 2)
        self.assertEqual(state['logins'][1].get('device_id'), 'DEV1')
        self.assertIn('停电时长', list(state['messages'].values())[1][1]['body'])
        session = json.loads((self.root / 'runtime/matrix-session.json').read_text())
        self.assertNotIn('pw', json.dumps(session))
        # 服务重启后使用缓存令牌，不再登录/加入。
        self.with_matrix(url)
        self.app.record('low_battery', {'ups': ups('OB', True)})
        self.deliver_all()
        self.assertEqual((len(state['logins']), state['joins'], len(state['messages'])), (2, 2, 3))

    def test_matrix_uses_system_hostname_and_optional_bot_label(self):
        state, url = self.fake_matrix()
        self.with_matrix(url, template=['{label}', '{host}'])
        self.app.save_config({'host_label': 'old-host-from-backup'})
        with patch('matrix.socket.gethostname', return_value='current-machine'):
            self.app.record('power_restored', {})
            self.deliver_all()
        self.assertIn('current-machine', next(iter(state['messages'].values()))[1]['body'])
        self.assertNotIn('old-host-from-backup', next(iter(state['messages'].values()))[1]['body'])
        self.with_matrix(url, host_label='UPS room label')
        self.app.record('low_battery', {})
        self.deliver_all()
        self.assertIn('UPS room label', list(state['messages'].values())[-1][1]['body'])

    def test_matrix_command_sync_queries_only_and_skips_old_history(self):
        state, url = self.fake_matrix()
        self.with_matrix(url, commands={'enabled': True})
        def message(event_id, sender, body, **extra):
            return {'type': 'm.room.message', 'event_id': event_id, 'sender': sender,
                    'content': {'msgtype': 'm.text', 'body': body, **extra}}
        state['timeline'] = [message('$old', '@someone:test', '!nutdash')]
        self.app.poll_matrix_commands()
        self.assertEqual(state['messages'], {})
        found = json.loads(state['sync'][0]['filter'][0])
        self.assertEqual(found['room']['rooms'], ['!room:test'])
        state['timeline'] = [
            message('$status', '@someone:test', '!nutdash status'),
            message('$unknown', '@someone:test', '!nutdash shutdown'),
            message('$own', '@bot:test', '!nutdash'),
            message('$edited', '@someone:test', '!nutdash', **{'m.new_content': {}}),
        ]
        with patch.object(self.app, 'poweroff_host') as shutdown:
            self.app.poll_matrix_commands()
            self.app.poll_matrix_commands()
            shutdown.assert_not_called()
        self.assertEqual(state['sync'][1]['since'], ['sync-1'])
        self.assertEqual(len(state['messages']), 2)
        replies = [message for _, message in state['messages'].values()]
        self.assertTrue(all(reply['msgtype'] == 'm.notice' for reply in replies))
        self.assertIn('暂无有效', replies[0]['body'])
        self.assertIn('只读查询', replies[1]['body'])
        self.with_matrix(url, commands={'enabled': True})
        self.app.poll_matrix_commands()
        self.assertEqual(state['sync'][3]['since'], ['sync-3'])
        self.assertEqual(len(state['messages']), 2)

    def test_matrix_failures_retry_without_leaking_password_and_filter_events(self):
        state, url = self.fake_matrix(password='other')
        self.with_matrix(url, events=['power_on_battery'])
        self.app.record('service_started', {}, notify=False)
        self.app.record('power_restored', {'ups': ups()})
        self.app.record('power_on_battery', {'ups': ups('OB')}, test=True)
        self.assertEqual(self.app.store.rows('SELECT * FROM deliveries'), [])
        self.app.record('power_on_battery', {'ups': ups('OB')})
        self.deliver_all()
        row = self.app.store.rows('SELECT * FROM deliveries')[0]
        self.assertEqual((row['status'], row['attempts']), ('pending', 1))
        self.assertIn('M_FORBIDDEN', row['last_error']); self.assertNotIn('pw', row['last_error'])
        self.assertGreater(row['next_attempt'], time.time())

    def test_matrix_bad_config_does_not_block_monitoring(self):
        (self.root / 'botconfig').mkdir()
        for bad in ['{not json', json.dumps({'homeserver': 'ftp://x', 'user': 'u', 'password': 'p', 'room': '!r:x'}),
                    json.dumps({'homeserver': 'https://x', 'user': 'u', 'password': 'p', 'room': '!r:x', 'events': ['nope']})]:
            (self.root / 'botconfig/matrix.json').write_text(bad)
            self.app.close()
            self.app = Controller(self.root, reader=lambda: ups('OB'))
            self.assertTrue(self.app.status()['matrix']['error'])
            self.assertFalse(self.app.status()['matrix']['enabled'])
        self.confirm(ups(), 100); self.confirm(ups('OB'), 110)
        self.assertIn('power_on_battery', self.kinds())
        self.assertEqual(self.app.store.rows('SELECT * FROM deliveries'), [])
        (self.root / 'botconfig/matrix.json').write_text(json.dumps({'enabled': False}))
        self.app.close(); self.app = Controller(self.root, reader=lambda: ups('OB'))
        self.assertEqual(self.app.status()['matrix'], {'enabled': False, 'room': None, 'error': None})

    # ---- 2.1 程序包与数据目录分离 ----
    def fake_package(self, name='UPS-Control'):
        pkg = Path(self.temp.name) / 'parent' / name
        shutil.copytree(ROOT / 'templates', pkg / 'templates')
        (pkg / 'app.py').write_text('')
        return pkg

    def test_data_dir_is_sibling_and_never_inside_package(self):
        pkg = self.fake_package()
        with patch.dict('os.environ', {}, clear=True):
            self.assertEqual(layout.resolve(package=pkg), pkg.parent / 'UPS-Control-data')
        with patch.dict('os.environ', {'UPS_DATA_DIR': str(pkg / 'data')}):
            with self.assertRaises(ValueError):
                layout.resolve(package=pkg)
        for bad in [str(pkg), str(pkg.parent), 'relative/dir']:
            with self.assertRaises(ValueError):
                layout.resolve(bad, package=pkg)
        self.assertEqual(layout.resolve(str(Path(self.temp.name) / 'x'), package=pkg), Path(self.temp.name).resolve() / 'x')

    def test_prepare_installs_templates_without_overwriting_user_files(self):
        pkg = self.fake_package()
        data = pkg.parent / 'UPS-Control-data'
        self.assertEqual(layout.prepare(data, pkg), [])
        for rel in ['scripts/shutdown.sh', 'shutdown/shutdown.example.json', 'shutdown/README.md',
                    'botconfig/matrix.example.json', 'README.txt', 'config', 'data', 'runtime/jobs']:
            self.assertTrue((data / rel).exists(), rel)
        self.assertEqual(oct(data.stat().st_mode & 0o777), '0o700')
        (data / 'scripts/shutdown.sh').write_text('# 我的关机脚本')
        (data / 'shutdown/shutdown.json').write_text('{"mine": 1}')
        (data / 'shutdown/README.md').write_text('旧说明')
        (pkg / 'templates/scripts/shutdown.sh').write_text('# 新版默认')
        layout.prepare(data, pkg)
        self.assertEqual((data / 'scripts/shutdown.sh').read_text(), '# 我的关机脚本')
        self.assertEqual((data / 'shutdown/shutdown.json').read_text(), '{"mine": 1}')
        self.assertNotEqual((data / 'shutdown/README.md').read_text(), '旧说明')
        # 模拟升级：整包删除重建（解压覆盖），数据目录原样保留
        shutil.rmtree(pkg)
        pkg = self.fake_package()
        layout.prepare(data, pkg)
        self.assertEqual((data / 'shutdown/shutdown.json').read_text(), '{"mine": 1}')

    def legacy_tree(self, folder):
        for rel, text in [('config/settings.json', json.dumps(DEFAULT)), ('botconfig/matrix.json', '{"m": 1}'),
                          ('shutdown/shutdown.json', '{"s": 1}'), ('shutdown/id_ed25519', 'KEY'),
                          ('scripts/shutdown.sh', '# 用户改过'), ('logs/app.log', 'log'),
                          ('runtime/matrix-session.json', '{}'), ('runtime/app.pid', '1')]:
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(text)
        (folder / 'data').mkdir()
        db = sqlite3.connect(str(folder / 'data/ups.sqlite3'))
        db.execute('CREATE TABLE t(x)'); db.execute('INSERT INTO t VALUES(42)'); db.commit(); db.close()

    def test_in_package_legacy_data_moves_to_data_dir(self):
        pkg = self.fake_package()
        self.legacy_tree(pkg)
        data = pkg.parent / 'UPS-Control-data'
        notes = layout.prepare(data, pkg)
        self.assertIn('已把程序包内的旧版配置和数据移到数据目录', notes[0])
        self.assertEqual((data / 'botconfig/matrix.json').read_text(), '{"m": 1}')
        self.assertEqual((data / 'scripts/shutdown.sh').read_text(), '# 用户改过')
        self.assertEqual((data / 'shutdown/id_ed25519').read_text(), 'KEY')
        self.assertTrue((data / 'runtime/matrix-session.json').exists())
        self.assertFalse((data / 'runtime/app.pid').exists())
        self.assertEqual(sqlite3.connect(str(data / 'data/ups.sqlite3')).execute('SELECT x FROM t').fetchone()[0], 42)
        for rel in ['config', 'data', 'botconfig', 'shutdown', 'scripts', 'logs', 'runtime']:
            self.assertFalse((pkg / rel).exists(), rel)
        self.assertTrue((data / 'logs/layout-migration.log').exists())

    def test_import_old_copies_and_refuses_to_overwrite_or_running(self):
        pkg = self.fake_package()
        old = pkg.parent / 'UPS-Control-Portable-v2.0.0'
        old.mkdir()
        (old / 'app.py').write_text('')
        self.legacy_tree(old)
        data = pkg.parent / 'UPS-Control-data'
        self.assertTrue(any('import-old.sh' in n for n in layout.prepare(data, pkg)))
        import fcntl
        lock = open(old / 'runtime/service.lock', 'a')
        fcntl.flock(lock, fcntl.LOCK_EX)
        with self.assertRaisesRegex(ValueError, '仍在运行'):
            layout.adopt(old, data)
        lock.close()
        self.assertIn('shutdown', layout.adopt(old, data))
        self.assertEqual((data / 'shutdown/shutdown.json').read_text(), '{"s": 1}')
        self.assertTrue((old / 'shutdown/shutdown.json').exists())   # 原目录不动
        with self.assertRaisesRegex(ValueError, '已有配置或数据'):
            layout.adopt(old, data)
        self.assertEqual(layout.prepare(data, pkg), [])
        app = Controller(data, reader=lambda: ups(), package=pkg)
        try:
            s = app.status()
            self.assertEqual((s['data_dir'], s['package_dir']), (str(data.resolve()), str(pkg.resolve())))
        finally:
            app.close()

    # ---- 2.2 前台运行（MCSManager）----
    def test_console_status_and_stop_command(self):
        import app as appmod, io
        self.with_plan(countdown_seconds=300)
        self.confirm(ups('OB'), time.time())
        line = appmod.status_line(self.app)
        self.assertIn('断电倒计时中', line)
        self.assertIn('输入 0V', line)
        self.assertIn('关机模式：演练', line)
        stops, out = [], io.StringIO()
        with patch('sys.stdin', io.StringIO('\n  status \nfoo\nstop\nstatus\n')), patch('sys.stdout', out):
            appmod.console_commands(self.app, lambda *a: stops.append(1))
        self.assertEqual(stops, [1])
        text = out.getvalue()
        self.assertEqual(text.count('UPS 工作状态'), 1)      # stop 之后的输入不再处理
        self.assertIn('可用命令', text)
        stops = []
        with patch('sys.stdin', io.StringIO('')):            # 没有控制台输入：不停止服务
            appmod.console_commands(self.app, lambda *a: stops.append(1))
        self.assertEqual(stops, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
