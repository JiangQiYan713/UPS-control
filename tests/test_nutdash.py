import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import node_distribution as distribution
from node import manage
import nutdash
import plan
import updates

PACKAGE = Path(__file__).resolve().parents[1]


def archive_bytes(tag, extra=None):
    files = {name: b'stub' for name in ('nutdash.py', 'app.py', 'start.sh', 'stop.sh')}
    entries = [dict(path=name, size=len(content), sha256=hashlib.sha256(content).hexdigest())
               for name, content in files.items()]
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('UPS-Control/MANIFEST.json', json.dumps(dict(version=tag, files=entries)))
        for filename, content in files.items():
            archive.writestr('UPS-Control/' + filename, content)
        if extra:
            archive.writestr(extra, b'unexpected')
    return output.getvalue()


class NutdashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_ups_usb_scan_and_duplicate_detection(self):
        import ups_registration as ups_cli
        found = ups_cli.parse_usb(
            '# NUT USB\n[nutdev1]\n driver = "usbhid-ups"\n port = "auto"\n vendorid = "051d"\n'
            ' productid = "0002"\n serial = "APC.42"\n'
            '[nutdev2]\n driver = "usbhid-ups"\n port = "auto"\n vendorid = "051d"\n'
            ' productid = "0002"\n serial = "APC.43"\n')
        self.assertEqual(len(found), 2)
        self.assertIn('serial = "APC[.]42"', ups_cli.usb_section('ups-a', found[0], found))
        with self.assertRaisesRegex(ValueError, '无法区分'):
            ups_cli.usb_section('ups-a', found[0], [found[0], dict(found[0])])

    def test_ups_scan_accepts_driver_alternatives_in_inline_comments(self):
        import ups_registration as ups_cli
        fixture = (
            'Scanning USB bus.\n'
            '[nutdev-usb1]\n'
            '        driver = "nutdrv_qx"    # alternately: blazer_usb\n'
            '        port = "auto"\n'
            '        vendorid = "0665"\n'
            '        productid = "5161"\n'
            '        # bus = "001"\n'
            '        # device = "005"\n'
            '        # busport = "001"\n'
        )
        result = SimpleNamespace(returncode=0, stdout=fixture, stderr='SNMP search disabled.')
        with patch.object(ups_cli, 'run', return_value=result) as run:
            devices = ups_cli.scan_usb()
        run.assert_called_once_with('nut-scanner', '-U', timeout=25)
        self.assertEqual(devices, [{'driver': 'nutdrv_qx', 'port': 'auto',
                                    'vendorid': '0665', 'productid': '5161'}])
        self.assertIn('driver = nutdrv_qx', ups_cli.usb_section('ladis', devices[0], devices))

    def test_ups_usb_registration_rolls_back_nut_configuration(self):
        import ups_registration as ups_cli
        config = self.root / 'ups.conf'
        mode = self.root / 'nut.conf'
        config.write_text('# existing settings\n')
        mode.write_text('MODE=none\n')
        candidate = {'driver': 'usbhid-ups', 'port': 'auto', 'vendorid': '051d'}
        with patch.object(ups_cli, 'NUT', self.root), patch.object(
                ups_cli, 'activate_nut', side_effect=ValueError('driver failed')), patch.object(ups_cli, 'best_effort'):
            with self.assertRaisesRegex(ValueError, 'driver failed'):
                ups_cli.register_usb('ladis', candidate, [candidate])
        self.assertEqual(config.read_text(), '# existing settings\n')
        self.assertEqual(mode.read_text(), 'MODE=none\n')

    def test_ups_register_and_unregister_keep_other_settings(self):
        import ups_registration as ups_cli
        args = nutdash.parser().parse_args(['ups', 'regist', 'remote@192.0.2.22'])
        upsc = SimpleNamespace(returncode=0, stdout='OL\n', stderr='')
        with patch.object(ups_cli, 'run', return_value=upsc), patch.object(nutdash, 'service_running', return_value=False):
            self.assertEqual(nutdash.dispatch(self.root, args), 0)
            path = self.root / 'config/settings.json'
            self.assertEqual(json.loads(path.read_bytes())['ups'], 'remote@192.0.2.22')
            self.assertTrue(json.loads(path.read_bytes())['ups_enabled'])
            args = nutdash.parser().parse_args(['ups', 'unregist', 'confirm'])
            self.assertEqual(nutdash.dispatch(self.root, args), 0)
            self.assertFalse(json.loads(path.read_bytes())['ups_enabled'])
            self.assertEqual(json.loads(path.read_bytes())['ups'], 'remote@192.0.2.22')

    def test_start_is_idempotent_and_stop_requires_confirmation(self):
        with patch.object(nutdash, 'service_running', return_value=True), patch.object(nutdash, 'run_script') as script:
            self.assertEqual(nutdash.start(self.root), 0)
            script.assert_not_called()
        args = nutdash.parser().parse_args(['stop'])
        with patch('builtins.input', return_value='no'), patch.object(nutdash, 'run_script') as script:
            self.assertEqual(nutdash.dispatch(self.root, args), 1)
            script.assert_not_called()

    def test_uninstall_detaches_and_preserves_data_modified_and_unlisted_files(self):
        program = self.root / 'UPS-Control'
        program.mkdir()
        data = self.root / 'UPS-Control-data'
        data.mkdir()
        data_file = data / 'settings.json'
        data_file.write_text('saved')
        entries = []
        for name in ('nutdash.py', 'app.py', 'uninstall.sh', 'local-change.py'):
            path = program / name
            path.write_bytes(b'installed')
            entries.append({'path': name, 'sha256': hashlib.sha256(b'installed').hexdigest()})
        (program / 'local-change.py').write_bytes(b'local modification')
        (program / 'notes.txt').write_bytes(b'notes')
        (program / 'MANIFEST.json').write_text(json.dumps({'files': entries}))
        args = nutdash.parser().parse_args(['uninstall', 'confirm'])
        with patch.object(nutdash, 'PACKAGE', program), patch.object(nutdash, 'run_script', return_value=0) as script:
            self.assertEqual(nutdash.dispatch(data, args), 0)
            self.assertEqual([call.args[1:] for call in script.call_args_list],
                             [('stop.sh',), ('uninstall.sh', '--detach')])
        self.assertEqual(sorted(path.name for path in program.iterdir()), ['local-change.py', 'notes.txt'])
        self.assertEqual(data_file.read_text(), 'saved')

    def test_known_versions_and_suspicious_archive(self):
        self.assertLess(updates.version('2.5.0-rc.2'), updates.version('v2.5.0'))
        self.assertLess(updates.version('2.5.0-rc.2'), updates.version('2.5.0-rc.12'))
        path = self.root / 'asset.zip'
        path.write_bytes(archive_bytes('2.5.0', 'UPS-Control/../escaped'))
        with self.assertRaises(ValueError):
            updates.extract(path, self.root / 'stage', 'v2.5.0')
        self.assertFalse((self.root / 'escaped').exists())

    def test_monitor_update_rolls_back_after_restart_failure(self):
        program = self.root / 'UPS-Control'
        program.mkdir()
        (program / 'app.py').write_text('old-data')
        data = self.root / 'UPS-Control-data'
        data.mkdir()
        (data / 'keep').touch()
        zip_data = archive_bytes('2.5.0')
        digest = 'sha256:' + hashlib.sha256(zip_data).hexdigest()
        asset = {'digest': digest, 'browser_download_url': 'https://github.com/example'}
        steps = []
        def run(action):
            steps.append(action)
            return int(steps == ['stop', 'start'])
        with patch.object(updates, 'candidates', return_value=(None, 'v2.5.0', asset)), patch.object(
                updates, 'read_url', return_value=zip_data):
            with self.assertRaisesRegex(ValueError, '已恢复旧版本'):
                updates.monitor_update(program, True, run, lambda: True)
        self.assertEqual(steps, ['stop', 'start', 'stop', 'start'])
        self.assertEqual((program / 'app.py').read_text(), 'old-data')
        self.assertTrue((data / 'keep').is_file())

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_unique_node_archive_and_signed_update(self):
        args = SimpleNamespace(name='backup-server', ip='192.0.2.21', platform='linux', user='root',
                               port=22, update_url='http://ups.example.org:8765', offline=False, ssh_source=None)
        private = self.root / plan.KEY_RELATIVE
        distribution.keypair(private, 'temporary-test-key')
        private.chmod(0o644)
        distribution.create(PACKAGE, self.root, args)
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        bundle, = (self.root / 'node-export').glob('*.zip')
        config = plan.load_config(self.root)
        self.assertEqual(config['countdown_seconds'], 300)
        self.assertEqual(config['device_wait_seconds'], 600)
        self.assertEqual(config['devices'][0]['name'], args.name)
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(set(archive.namelist()), {'node.json', 'manage.py', 'actions.py', 'README.md', 'safe_shutdown.exam.sh'})
            node_cfg = json.loads(archive.read('node.json'))
            self.assertEqual(node_cfg['node_id'], config['devices'][0]['node_id'])
            self.assertEqual(manage.fingerprint(node_cfg['monitor_key']), node_cfg['monitor_fingerprint'])
            initial = archive.read('actions.py')
        envelope = (self.root / distribution.UPDATE_FILE).read_bytes()
        self.assertNotIn(args.name.encode(), base64.b64decode(json.loads(envelope)['signed']))
        node_home = self.root / 'node'
        node_home.mkdir()
        action = node_home / 'actions.py'
        previous = initial.replace(b"VERSION = '1.3.2'", b"VERSION = '1.3.1'")
        action.write_bytes(previous)
        response = io.BytesIO(envelope)
        with patch.object(manage, 'HOME', node_home), patch.object(manage, 'urlopen', return_value=response):
            manage.update(node_cfg, True)
            self.assertEqual(action.read_bytes(), initial)
        broken = json.loads(envelope)
        broken['signed'] = base64.b64encode(b'forged payload').decode('ascii')
        with patch.object(manage, 'HOME', node_home), patch.object(
                manage, 'urlopen', return_value=io.BytesIO(json.dumps(broken).encode())):
            with self.assertRaisesRegex(ValueError, '签名验证失败'):
                manage.update(node_cfg, True)
            self.assertEqual(action.read_bytes(), initial)
        authorized = self.root / 'authorized_keys'
        unrelated = b'# unrelated existing entry\n'
        authorized.write_bytes(unrelated)
        with patch.object(manage, 'key_file', return_value=authorized):
            manage.change_key(node_cfg, True)
            manage.change_key(node_cfg, True)
            self.assertEqual(authorized.read_text().count(node_cfg['node_id']), 1)
            manage.change_key(node_cfg, False)
            self.assertEqual(authorized.read_bytes(), unrelated)

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_repackage_legacy_windows_keeps_config_until_ssh_activation(self):
        config = self.root / plan.CONFIG_RELATIVE
        config.parent.mkdir()
        device = dict(name='old-pc', ip='192.0.2.20', user='Admin', port=2222,
                      bat=r'C:\UPS Scripts\shutdown.bat', enabled=False, foreground=True, note='keep')
        original = json.dumps({'devices': [device]}).encode()
        config.write_bytes(original)
        args = nutdash.parser().parse_args(['device', 'repackage', 'old-pc', '--push', '--offline'])
        real_run = distribution.subprocess.run

        def transfer(command, *pos, **kwargs):
            if command[0] == 'sftp':
                self.assertIn('StrictHostKeyChecking=yes', command)
                self.assertEqual(command[-1], 'Admin@192.0.2.20')
                self.assertIn(b'"/C:/UPS Scripts/UPS-Node-win-', kwargs['input'])
                self.assertIn(b'.zip.part"\nrename ', kwargs['input'])
                return SimpleNamespace(returncode=1, stderr=b'SFTP unavailable')
            return real_run(command, *pos, **kwargs)

        with patch.object(distribution.shutil, 'which', return_value='/usr/bin/sftp'), patch.object(
                distribution.subprocess, 'run', side_effect=transfer):
            with self.assertRaisesRegex(ValueError, 'SFTP unavailable'):
                nutdash.dispatch(self.root, args)
        archive, = (self.root / 'node-export').glob('*.zip')
        settings = distribution.archive_settings(archive)
        self.assertEqual(settings['legacy_bat'], device['bat'])
        self.assertEqual(settings['port'], 2222)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.read_bytes(), original)
        args = nutdash.parser().parse_args(['device', 'activate', 'old-pc'])
        with self.assertRaisesRegex(ValueError, 'allow-background'):
            nutdash.dispatch(self.root, args)
        args.allow_background = True
        with patch.object(plan, 'check_device', return_value=(1, 'offline')):
            with self.assertRaisesRegex(ValueError, 'offline'):
                nutdash.dispatch(self.root, args)
        self.assertEqual(config.read_bytes(), original)
        reply = r'1.1.2 C:\UPS-Node\safe_shutdown.bat'
        with patch.object(plan, 'check_device', return_value=(0, 'NUTDASH_OK ' + settings['node_id'] + ' ' + reply)):
            self.assertEqual(nutdash.dispatch(self.root, args), 0)
        self.assertEqual(json.loads(config.read_bytes())['devices'], [dict(device, node_id=settings['node_id'], platform='win')])

        before = config.read_bytes()
        args = nutdash.parser().parse_args(['device', 'repackage', 'old-pc'])
        self.assertEqual(nutdash.dispatch(self.root, args), 0)
        refreshed = distribution.archive_settings(archive)
        self.assertEqual(refreshed['node_id'], settings['node_id'])
        self.assertIsNone(refreshed['updates_url'])
        self.assertNotIn('legacy_bat', refreshed)
        self.assertEqual(config.read_bytes(), before)

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_legacy_key_adoption_backs_up_and_preserves_other_keys(self):
        key, _ = distribution.keypair(self.root / 'key', 'legacy-test')
        authorization = self.root / 'authorized_keys'
        other = b'# other entries\n'
        legacy = other + (key + ' legacy\n').encode('ascii')
        authorization.write_bytes(legacy)
        settings = {'monitor_key': key, 'node_id': 'a' * 32, 'ssh_source': '192.0.2.1'}
        with patch.object(manage, 'HOME', self.root), patch.object(manage, 'key_file', return_value=authorization):
            with self.assertRaisesRegex(ValueError, '无法自动迁移'):
                manage.change_key(settings, True)
            self.assertEqual(authorization.read_bytes(), legacy)
            manage.change_key(settings, True, adopt_legacy=True)
            self.assertEqual((self.root / 'authorized_keys.before-nutdash').read_bytes(), legacy)
            self.assertTrue(authorization.read_bytes().startswith(other + b'restrict,command='))
            manage.change_key(dict(settings, ssh_source=None), True)
            self.assertIn(b'from="192.0.2.1"', authorization.read_bytes())
            self.assertEqual(authorization.read_bytes().count(key.encode('ascii')), 1)

    def test_migrated_windows_bat_is_copied_and_executed_without_cmd_wrapper(self):
        from node import actions
        original = b'@echo off\r\nrem local script\r\n'
        source = SimpleNamespace(drive='C:', suffix='.bat', parts=('C:\\', 'old.bat'),
                                 is_absolute=lambda: True, is_file=lambda: True, read_bytes=lambda: original)
        cfg = {'legacy_bat': r'C:\old.bat'}

        def local_path(value):
            return source if value == cfg['legacy_bat'] else Path(value)

        with patch.object(manage, 'HOME', self.root), patch.object(manage, 'Path', side_effect=local_path), patch.object(manage, 'protect_windows_path'):
            manage.adopt_windows_script(cfg)
            manage.adopt_windows_script(cfg)
        bat = self.root / 'safe_shutdown.bat'
        self.assertEqual(bat.read_bytes(), original)
        with patch.object(actions, 'ROOT', self.root), patch.object(actions, 'os', SimpleNamespace(name='nt')):
            self.assertEqual(actions.local_command(), (bat, ['cmd.exe', '/d', '/c', str(bat)]))

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_node_installer_creates_and_preserves_exam_script(self):
        args = SimpleNamespace(name='linux-node', ip='192.0.2.22', platform='linux', user='root',
                               port=22, update_url=None, offline=True, ssh_source=None)
        distribution.create(PACKAGE, self.root, args)
        archive, = (self.root / 'node-export').glob('*.zip')
        files = self.root / 'bundle'
        with zipfile.ZipFile(archive) as package:
            package.extractall(files)
        home = self.root / 'node'
        with patch.object(manage, 'SOURCE', files), patch.object(manage, 'HOME', home), patch.object(
                manage, 'require_node_ip'), patch.object(manage, 'change_key'):
            self.assertEqual(manage.install(False), 0)
            exam = home / 'safe_shutdown.exam.sh'
            self.assertEqual(exam.stat().st_mode & 0o777, 0o700)
            self.assertIn('"$node_dir/manage.py" exam', exam.read_text())
            exam.write_text('# local examination')
            self.assertEqual(manage.install(False), 0)
            self.assertEqual(exam.read_text(), '# local examination')

    def test_node_script_setting_checks_syntax_and_resets(self):
        from node import actions
        valid = self.root / 'valid.sh'
        valid.write_text('#!/bin/bash\ntrue\n')
        invalid = self.root / 'invalid.sh'
        invalid.write_text('if then\n')
        def encode(path):
            return base64.urlsafe_b64encode(str(path).encode()).decode()
        with patch.object(actions, 'ROOT', self.root), patch.object(manage, 'HOME', self.root), patch.dict(
                sys.modules, {'manage': manage}), patch.object(actions, 'validate_linux_script', side_effect=Path):
            with patch('builtins.print') as output:
                actions.script_operation(encode(valid), 'test')
                result = json.loads(output.call_args.args[0].split(' ', 1)[1])
                self.assertEqual(result['tested'], str(valid))
                self.assertEqual(actions.configured_script_path(), '')
                actions.script_operation(encode(valid), 'preview')
                result = json.loads(output.call_args.args[0].split(' ', 1)[1])
                self.assertEqual(result['preview'], valid.read_text())
                self.assertFalse(result['truncated'])
            actions.script_operation(encode(valid))
            self.assertEqual(actions.configured_script_path(), str(valid))
            with self.assertRaises(actions.subprocess.CalledProcessError):
                actions.script_operation(encode(invalid))
            self.assertEqual(actions.configured_script_path(), str(valid))
            actions.script_operation('-')
            self.assertEqual(actions.configured_script_path(), '')

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_targeted_ssh_update_requires_signature_and_never_changes_shared_feed(self):
        from node import actions
        signing, _ = distribution.keypair(self.root / distribution.SIGNING_KEY, 'test-signer')
        action = self.root / 'actions.py'
        active = (PACKAGE / 'node/actions.py').read_bytes()
        action.write_bytes(active.replace(b"VERSION = '1.3.2'", b"VERSION = '1.3.1'"))
        cfg = {'node_id': 'b' * 32, 'signing_key': signing}
        (self.root / 'node.json').write_text(json.dumps(cfg))
        signed, version, _ = distribution.sign_runner(PACKAGE, self.root)
        self.assertFalse((self.root / distribution.UPDATE_FILE).exists())
        with patch.object(actions, 'ROOT', self.root), patch.object(manage, 'HOME', self.root), patch.dict(
                sys.modules, {'manage': manage}), patch.dict(actions.os.environ, {'SSH_ORIGINAL_COMMAND': 'nutdash-update ' + cfg['node_id']}):
            with patch.object(actions.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b'invalid'))):
                with self.assertRaisesRegex(ValueError, '签名无效'):
                    actions.main()
            self.assertNotEqual(action.read_bytes(), active)
            for state in ('updated', 'current'):
                with patch.object(actions.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(signed))), patch('builtins.print') as reply:
                    self.assertEqual(actions.main(), 0)
                    reply.assert_called_once_with('NUTDASH_UPDATE {} {}'.format(version, state))
                self.assertEqual(action.read_bytes(), active)

    def test_windows_script_operations_validate_and_preview_without_execution(self):
        from node import actions
        script = self.root / 'custom.bat'
        script.write_text('@echo off\nrem test', encoding='utf-8')
        encoded = base64.urlsafe_b64encode(str(script).encode()).decode()
        with patch.object(actions, 'ROOT', self.root), patch.object(actions, 'os', SimpleNamespace(name='nt')), patch.object(
                manage, 'HOME', self.root), patch.dict(sys.modules, {'manage': manage}), patch.object(
                actions, 'validate_windows_script', return_value=script) as validated, patch('builtins.print') as reply:
            actions.script_operation(encoded, 'preview')
            self.assertIn('rem test', reply.call_args.args[0])
            self.assertEqual(actions.configured_script_path(), '')
            actions.script_operation(encoded)
            self.assertEqual(actions.local_command(), (script, ['cmd.exe', '/d', '/c', str(script)]))
            validated.assert_called_with(str(script))
            actions.script_operation('-')
            self.assertEqual(actions.configured_script_path(), '')

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_signed_script_edit_checks_revision_syntax_and_backs_up_exact_bytes(self):
        from node import actions
        script = self.root / 'safe_shutdown.sh'
        previous = b'#!/bin/bash\n# previous\ntrue\n'
        script.write_bytes(previous)
        script.chmod(0o750)
        signing, _ = distribution.keypair(self.root / distribution.SIGNING_KEY, 'script-test')
        cfg = {'node_id': 'c' * 32, 'signing_key': signing}
        revision = hashlib.sha256(previous).hexdigest()
        request = {'node_id': cfg['node_id'], 'path': '', 'revision': revision, 'content': '#!/bin/bash\nfalse\n'}

        def send(message, namespace=distribution.SCRIPT_NAMESPACE):
            signed, _ = distribution.sign_message(self.root, message, namespace)
            with patch.object(actions.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(signed))):
                return actions.receive_script_edit(cfg, '')

        with patch.object(actions, 'ROOT', self.root), patch.object(manage, 'HOME', self.root), patch.dict(
                sys.modules, {'manage': manage}), patch.object(actions, 'validate_linux_script', side_effect=Path):
            with self.assertRaisesRegex(ValueError, '签名验证失败'):
                send(request, distribution.NAMESPACE)
            with self.assertRaisesRegex(ValueError, '目标不匹配'):
                send(dict(request, node_id='d' * 32))
            with self.assertRaisesRegex(ValueError, 'Bash 语法'):
                send(dict(request, content='if then'))
            self.assertEqual(script.read_bytes(), previous)
            self.assertFalse(list(self.root.glob('*.bak')))
            result = send(request)
            self.assertEqual(Path(result['backup']).read_bytes(), previous)
            self.assertEqual(script.read_text(), request['content'])
            self.assertEqual(script.stat().st_mode & 0o777, 0o750)
            with self.assertRaisesRegex(ValueError, '已在节点上变更'):
                send(request)
            self.assertEqual(len(list(self.root.glob('*.bak'))), 1)

    @unittest.skipUnless(shutil.which('ssh-keygen'), '需要 OpenSSH 工具')
    def test_signature_files_keep_lf_under_windows_text_translation(self):
        from node import actions
        signing, _ = distribution.keypair(self.root / distribution.SIGNING_KEY, 'old-openssh-test')
        envelope, version, _ = distribution.sign_runner(PACKAGE, self.root)
        original_write_text = Path.write_text
        real_run = actions.subprocess.run

        def windows_write_text(path, data, *args, **options):
            return original_write_text(path, data.replace('\n', '\r\n'), *args, **options)

        def inspect_verify(command, **options):
            self.assertEqual(Path(command[4]).read_bytes(), ('ups-monitor ' + signing + '\n').encode('ascii'))
            armor = Path(command[-1]).read_bytes()
            self.assertTrue(armor.startswith(b'-----BEGIN SSH SIGNATURE-----\n'))
            self.assertNotIn(b'\r', armor)
            self.assertTrue(stat.S_ISREG(Path(options['stdin'].name).stat().st_mode))
            self.assertTrue(stat.S_ISREG(Path(options['stdout'].name).stat().st_mode))
            self.assertEqual(options['stdin'].read(), base64.b64decode(json.loads(envelope)['signed']))
            options['stdin'].seek(0)
            self.assertNotIn('input', options)
            return real_run(command, **options)

        with patch.object(Path, 'write_text', windows_write_text), patch.object(actions.subprocess, 'run', inspect_verify):
            _, verified = actions.verified_runner({'signing_key': signing}, envelope)
        self.assertEqual('.'.join(map(str, verified)), version)

    def test_push_checks_node_version_before_sending_signed_payload(self):
        device = {'node_id': 'a' * 32, 'platform': 'win'}
        reply = 'NUTDASH_OK ' + device['node_id'] + ' '
        with patch.object(plan, 'check_device', return_value=(0, reply + '1.3.2 system')), patch.object(
                plan, 'run_remote', return_value=(0, 'NUTDASH_ACL_OK')) as remote:
            self.assertFalse(plan.send_node_update(self.root, device, b'signed', '1.3.2')['updated'])
            remote.assert_called_once_with(self.root, device, 'nutdash-repair-acl ' + device['node_id'], 55)
        with patch.object(plan, 'check_device', return_value=(0, reply + '1.3.1 system')), patch.object(
                plan, 'run_remote', side_effect=[(0, 'NUTDASH_UPDATE 1.3.2 updated'), (0, 'NUTDASH_ACL_OK')]) as remote:
            self.assertTrue(plan.send_node_update(self.root, device, b'signed', '1.3.2')['updated'])
            self.assertEqual(remote.call_args_list[0].kwargs['payload'], b'signed')
        with patch.object(plan, 'check_device', return_value=(0, reply + '1.3.1 system')), patch.object(
                plan, 'run_remote', return_value=(1, '节点 OpenSSH 验签超时')):
            with self.assertRaisesRegex(ValueError, '下载新版节点部署包'):
                plan.send_node_update(self.root, device, b'signed', '1.3.2')

    def test_http_update_failure_and_bundle_address_prefer_current_panel(self):
        from http.client import RemoteDisconnected
        cfg_folder = self.root / 'config'
        cfg_folder.mkdir()
        (cfg_folder / 'run.conf').write_text('HOST=192.0.2.8\nPORT=8765\nTLS=0\n')
        (cfg_folder / 'web.json').write_text('{"host":"192.0.2.8","port":9443,"mode":"https"}')
        args = nutdash.parser().parse_args(['device', 'repackage', 'test', '--refresh-update-url'])
        saved = {'updates_url': 'http://192.0.2.8:8765/node-updates/current.json'}
        self.assertEqual(distribution.bundle_options(self.root, args, saved),
                         ('https://192.0.2.8:9443/node-updates/current.json', None, True))
        with patch.object(manage, 'HOME', self.root), patch.object(manage, 'urlopen', side_effect=RemoteDisconnected()):
            with self.assertRaisesRegex(ValueError, '请核对 HTTP/HTTPS、地址和端口'):
                manage.fetch_update(saved)

    def test_node_script_rejects_unapproved_directories_and_exam_template(self):
        from node import actions
        with patch.object(actions, 'ROOT', self.root):
            for path in ('/etc/profile.d/example.sh', str(self.root / 'safe_shutdown.exam.sh')):
                with self.assertRaises(ValueError):
                    actions.validate_linux_script(path)

    def test_script_paths_report_old_node_and_legacy_windows_uses_ssh(self):
        node = {'node_id': 'a' * 32}
        old_host = 'NUTDASH_OK ' + node['node_id'] + ' 1.0.0 system'
        with patch.object(plan, 'run_remote', side_effect=[
                (1, '请求与此节点的授权或标识不匹配'), (0, old_host)]):
            with self.assertRaisesRegex(ValueError, '1.0.0.*1.1.0'):
                plan.device_script_path(self.root, node)
        windows = {'bat': r'C:\ups\shutdown.bat'}
        with patch.object(plan, 'run_remote', return_value=(0, 'shutdown.bat')) as remote:
            self.assertEqual(plan.check_device(self.root, windows)[0], 0)
            self.assertIn('dir /b', remote.call_args.args[2])
            self.assertEqual(plan.send_shutdown(self.root, plan.DEFAULTS, windows)[0], True)
            self.assertEqual(remote.call_args.args[2], plan.bat_command(windows))

    def test_node_check_requires_matching_id(self):
        device = {'node_id': 'a' * 32}
        with patch.object(plan, 'run_remote', return_value=(0, 'unrelated response')):
            self.assertEqual(plan.check_device(self.root, device)[0], 1)
        with patch.object(plan, 'run_remote', return_value=(0, 'NUTDASH_OK ' + 'a' * 32 + ' 1.0.0')):
            self.assertEqual(plan.check_device(self.root, device)[0], 0)
