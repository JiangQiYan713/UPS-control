import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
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
        distribution.create(PACKAGE, self.root, args)
        bundle, = (self.root / 'node-export').glob('*.zip')
        config = plan.load_config(self.root)
        self.assertEqual(config['countdown_seconds'], 300)
        self.assertEqual(config['device_wait_seconds'], 600)
        self.assertEqual(config['devices'][0]['name'], args.name)
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(set(archive.namelist()), {'node.json', 'manage.py', 'actions.py', 'README.md'})
            node_cfg = json.loads(archive.read('node.json'))
            self.assertEqual(node_cfg['node_id'], config['devices'][0]['node_id'])
            self.assertEqual(manage.fingerprint(node_cfg['monitor_key']), node_cfg['monitor_fingerprint'])
            initial = archive.read('actions.py')
        envelope = (self.root / distribution.UPDATE_FILE).read_bytes()
        self.assertNotIn(args.name.encode(), base64.b64decode(json.loads(envelope)['signed']))
        node_home = self.root / 'node'
        node_home.mkdir()
        action = node_home / 'actions.py'
        previous = initial.replace(b"VERSION = '1.0.0'", b"VERSION = '0.9.0'")
        action.write_bytes(previous)
        response = io.BytesIO(envelope)
        with patch.object(manage, 'HOME', node_home), patch.object(manage, 'urlopen', return_value=response):
            manage.update(node_cfg, True)
            self.assertEqual(action.read_bytes(), initial)
        broken = json.loads(envelope)
        broken['signed'] = base64.b64encode(b'forged payload').decode('ascii')
        with patch.object(manage, 'HOME', node_home), patch.object(
                manage, 'urlopen', return_value=io.BytesIO(json.dumps(broken).encode())):
            with self.assertRaises(manage.subprocess.CalledProcessError):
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

    def test_node_check_requires_matching_id(self):
        device = {'node_id': 'a' * 32}
        with patch.object(plan, 'run_remote', return_value=(0, 'unrelated response')):
            self.assertEqual(plan.check_device(self.root, device)[0], 1)
        with patch.object(plan, 'run_remote', return_value=(0, 'NUTDASH_OK ' + 'a' * 32 + ' 1.0.0')):
            self.assertEqual(plan.check_device(self.root, device)[0], 0)
