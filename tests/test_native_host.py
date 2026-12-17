"""Exercise the exact bundled host entry point, including app death and PWA routes."""
import json
import os
import platform
import plistlib
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


class NativeHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        bundle = self.root / 'bundle'
        bundle.mkdir()
        for name in ('gravedecay.py', 'gravenet.py', 'benchmark.py', 'native_updates.py', 'operations.py', 'api_contract.py'):
            shutil.copy(ROOT / 'dashboard' / name, bundle / name)
        shutil.copy(ROOT / 'clients/apple/host/host.py', bundle / 'host.py')
        shutil.copytree(ROOT / 'dashboard/static', bundle / 'static')
        shutil.copytree(ROOT / 'web/net', bundle / 'net')
        self.command = [sys.executable, '-I', '-B', '-u', str(bundle / 'host.py'),
                        '--root', str(self.root / 'data')]
        app = os.environ.get('GRAVEDECAY_TEST_APP')
        if app:
            info = plistlib.loads((Path(app) / 'Contents/Info.plist').read_bytes())
            self.assertRegex(info['CFBundleVersion'], r'^[0-9]+\.[0-9]+\.[0-9]+$')
            self.assertEqual(info['CFBundleVersion'], info['CFBundleShortVersionString'])
            self.assertTrue(info['SUVerifyUpdateBeforeExtraction'])
            self.assertTrue(info['SURequireSignedFeed'])
            signature = subprocess.run(['codesign', '-dv', '--verbose=4', app], capture_output=True, text=True, check=True)
            self.assertIn('runtime', signature.stderr)
            entitlements = subprocess.run(['codesign', '-d', '--entitlements', ':-', app], capture_output=True, check=True)
            self.assertTrue(plistlib.loads(entitlements.stdout)['com.apple.security.cs.disable-library-validation'])
            bundle = Path(app) / 'Contents/Resources/NativeHost'
            for architecture in ('aarch64', 'x86_64'):
                self.assertTrue((bundle / architecture / 'python/bin/python3').is_file())
            architecture = 'aarch64' if platform.machine() == 'arm64' else 'x86_64'
            self.command = [str(bundle / architecture / 'python/bin/python3'), '-I', '-B', '-u',
                            str(bundle / 'host.py'), '--root', str(self.root / 'data')]
        self.environment = dict(os.environ, GRAVEDECAY_ALLOWED_USERS='owner@example.test')

    def start(self, network_port=0):
        error = (self.root / 'errors.log').open('w+')
        self.addCleanup(error.close)
        child = subprocess.Popen(self.command + ['--port', '0', '--network-port', str(network_port)],
                                 env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error)
        def cleanup():
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
            child.stdin.close()
            child.stdout.close()
        self.addCleanup(cleanup)
        if not select.select([child.stdout], [], [], 40)[0]:
            self.fail('Host did not become ready within 40 seconds')
        line = child.stdout.readline()
        if not line:
            error.seek(0)
            self.fail('Host startup failed: ' + error.read())
        return child, json.loads(line)

    def request(self, port, path, headers=None, data=None):
        req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', headers=headers or {}, data=data)
        return urllib.request.urlopen(req, timeout=15)

    def test_pwa_owner_boundary_fresh_state_and_parent_death(self):
        child, ready = self.start()
        port = ready['port']
        with self.request(port, '/grave/') as response:
            self.assertIn(b'Graveyard', response.read())
        with self.request(port, '/grave/manifest.webmanifest') as response:
            manifest = json.load(response)
            self.assertEqual(urllib.parse.urljoin('/grave/manifest.webmanifest', manifest['start_url']), '/grave/')
            self.assertEqual(manifest['scope'], '/')
        with self.request(port, '/grave/sw.js') as response:
            self.assertEqual(response.headers['Service-Worker-Allowed'], '/')
        with self.request(port, '/grave/api/v1/summary') as response:
            first = json.load(response)
            expected = {'dashboard': '/grave/', 'network': '/net/'}
            if os.environ.get('GRAVEDECAY_TEST_APP'):
                expected['discord_models'] = '/grave/'
            self.assertEqual(first['links'], expected)
        with self.request(port, '/api/state') as response:
            state = json.load(response)
            self.assertEqual(state['access'], 'read-only')
            self.assertEqual(state['platform'], 'macos')
            for key in ('macos_native', 'macos_agents', 'repos', 'github', 'settings', 'apps'):
                self.assertNotIn(key, state)
        for headers in ({}, {'Tailscale-User-Login': 'other@example.test'}):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                self.request(port, '/api/settings', headers, b'{}')
            self.assertEqual(raised.exception.code, 403)
        owner = {'Tailscale-User-Login': 'owner@example.test', 'Content-Type': 'application/json'}
        with self.request(port, '/api/settings', owner, b'{"poll_ms":5000}') as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.request(port, '/api/admin/upgrade', owner, b'{"channel":"release"}')
        self.assertEqual(raised.exception.code, 503)
        for path in ('/api/admin/releases', '/api/admin/update-status'):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                self.request(port, path, {'Tailscale-User-Login': 'other@example.test'})
            self.assertEqual(raised.exception.code, 403)
        mailbox = self.root / 'data/updates'
        mailbox.mkdir()
        (mailbox / 'status.json').write_text(json.dumps({'state': 'idle', 'current': 'v0.28.0',
            'releases': ['v0.29.0'], 'latest': 'v0.29.0', 'available': True}))
        with self.request(port, '/api/admin/releases', owner) as response:
            self.assertEqual(json.load(response)['latest'], 'v0.29.0')
        with self.request(port, '/api/admin/upgrade', owner, b'{"tag":"v0.29.0"}') as response:
            self.assertEqual(response.status, 202)
        with self.request(port, '/api/admin/update-status', owner) as response:
            self.assertEqual(json.load(response)['state'], 'queued')
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.request(port, '/api/admin/upgrade', owner, b'{"tag":"v0.29.0"}')
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual((self.root / 'data/config/secrets/dashboard-local-token').stat().st_mode & 0o777, 0o600)
        # No desktop refresh is involved: HTTP collection must advance on its own.
        time.sleep(5.1)
        with self.request(port, '/api/v1/summary') as response:
            self.assertNotEqual(first['observed_at'], json.load(response)['observed_at'])
        subprocess.run(self.command + ['--port', str(port), '--network-port', str(ready['network_port']), '--check'],
                       env=self.environment, check=True, capture_output=True, timeout=30)
        child.stdin.close()
        child.wait(timeout=5)
        for number in (port, ready['network_port']):
            with socket.socket() as probe:
                self.assertNotEqual(probe.connect_ex(('127.0.0.1', number)), 0)

    def test_discord_remote_rides_in_the_host_and_its_findings_reach_the_doctor(self):
        bundle = self.root / 'bundle'
        for name in ('t3-discord.py', 'digger-slack.py'):
            shutil.copy(ROOT / 'libexec' / name, bundle / name)
        store = self.root / 'data/config/discord'
        store.mkdir(parents=True, mode=0o700)
        config = {'mode': 'auto', 'owner': '1' * 18, 'users': [], 'channels': {'5' * 18: {'project': '/tmp'}},
                  'daily_turns': 40, 'thread_turns': 12}
        (store / 'discord.json').write_text(json.dumps(config))
        (store / 'discord.json').chmod(0o600)

        def mode():
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    return json.loads((store / '.status').read_text())['mode']
                except (OSError, ValueError):
                    time.sleep(0.1)
        child, ready = self.start()   # a remote that is on but cannot connect never blocks the host
        self.assertEqual(mode(), 'auto')
        with self.request(ready['port'], '/grave/api/v1/summary') as response:
            self.assertEqual(json.load(response)['links']['discord_models'], '/grave/')
        headers = {'Tailscale-User-Login': 'owner@example.test', 'X-Grave-Client': '1'}
        with self.request(ready['port'], '/grave/api/v1/discord/models', headers) as response:
            row = json.load(response)['channels'][0]
            self.assertEqual(row['project'], '/tmp')
        change = dict(channel=row['id'], revision=row['revision'], mode='ask', provider='', model='', effort='')
        with self.request(ready['port'], '/grave/api/v1/discord/models', headers, json.dumps(change).encode()) as response:
            self.assertEqual(json.load(response)['channels'][0]['mode'], 'ask')
        doctor = self.command + ['--port', str(ready['port']), '--network-port', str(ready['network_port']), '--check']
        failed = subprocess.run(doctor, env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('no bot token', failed.stderr)
        (store / 'discord.json').write_text(json.dumps(dict(config, mode='off')))
        deadline = time.time() + 15
        while mode() != 'off' and time.time() < deadline:
            time.sleep(0.2)
        subprocess.run(doctor, env=self.environment, check=True, capture_output=True, timeout=30)
        prepare = (ROOT / 'clients/apple/scripts/prepare-native-host.py').read_text()
        self.assertIn("for name in ('t3-discord.py', 'digger-slack.py'):", prepare)
        self.assertIn("'discord'):", prepare)
        self.assertTrue(os.access(ROOT / 'clients/apple/host/discord', os.X_OK))

    def test_network_collision_does_not_leave_dashboard_running(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            result = subprocess.run(self.command + ['--port', '0', '--network-port', str(occupied.getsockname()[1])],
                                    env=self.environment, input=b'', capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b'"ready": true', result.stdout)


if __name__ == '__main__':
    unittest.main()
