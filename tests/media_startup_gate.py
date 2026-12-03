#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the real RT startup, loader and readiness check in isolated path views.

Only insmod/kernel/sysfs/lease endpoints are simulated. No host or board module,
watchdog, network or mount configuration is changed.
"""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'board/hi3516cv610/overlay'


class MediaGate(unittest.TestCase):
    def run_gate(self, lease, *, missing=None, release='5.10.221-rt113',
                 loader_fail=False, preloaded=False, mixed=False):
        with tempfile.TemporaryDirectory(prefix='media-gate-') as tmp:
            p = Path(tmp)
            for name in ['bin', 'modules', 'payloads', 'run/camera', 'pid1/run/rescue',
                         'pid1/sbin', 'config', 'log']:
                (p / name).mkdir(parents=True)
            names = [Path(n).stem for n in (ROOT / 'board/hi3516cv610/rt-modules.list').read_text().splitlines()]
            rows = []
            for name in names:
                body = ('test payload ' + name).encode()
                (p / 'payloads' / (name + '.ko')).write_bytes(body)
                rows.append(f'{name} {name}.ko {hashlib.sha256(body).hexdigest()} -')
                if preloaded and name != missing:
                    (p / 'modules' / name).mkdir()
            manifest = '\n'.join(rows) + '\n'
            (p / 'config/rt-media.modules').write_text(manifest)
            (p / 'config/rt-media.conf').write_text("RT_KERNEL_RELEASE='5.10.221-rt113'\nRT_MODULE_DIR='" + str(p / 'payloads') + "'\n")
            if preloaded:
                (p / 'run/camera/rt-media.verified').write_text(hashlib.sha256(manifest.encode()).hexdigest() + '\n')
            if mixed:
                (p / 'modules/ot_venc').mkdir()
            (p / 'meminfo').write_text('MemTotal: 33000 kB\n')
            (p / 'pid1/run/rescue/active').touch()
            # A failed retry must clear a previously successful media gate.
            (p / 'run/camera/media.ready').touch()
            for name, body in {
                'uname': 'echo "$TEST_RELEASE"',
                'camera_ctl': 'echo sc4336p',
                'logger': 'exit 0',
                'insmod': '''printf '%s\\n' "$*" >> "$TEST_INSERTIONS"
[ "$TEST_LOADER_FAIL" = 0 ] || exit 7
name=${1##*/}; name=${name%.ko}
[ "$name" = "$TEST_MISSING" ] || mkdir "$TEST_MODULES/$name"
''',
            }.items():
                path = p / 'bin' / name
                path.write_text('#!/bin/sh\n' + body + '\n')
                path.chmod(0o755)
            helper = p / 'pid1/sbin/rescue-watchdog'
            helper.write_text('''#!/bin/sh
printf '%s\\n' "$*" >> "$TEST_CALLS"
case "$*" in
 *--status*) echo "$TEST_LEASE"; exit 0;;
 *--wait-rescue*) [ "$TEST_LEASE" = RESCUE ];;
 *) exit 99;;
esac
''')
            helper.chmod(0o755)
            paths = [('/etc/camera', str(p / 'config')), ('/sys/module', str(p / 'modules')),
                     ('/proc/meminfo', str(p / 'meminfo')), ('/proc/1/root', str(p / 'pid1')),
                     ('/run/camera', str(p / 'run/camera')), ('/tmp/log', str(p / 'log'))]
            for relative, target in [('etc/init.d/S20media', p / 'startup'),
                                     ('usr/sbin/load-camera-media', p / 'bin/load-camera-media'),
                                     ('usr/sbin/camera-media-ready', p / 'bin/camera-media-ready')]:
                source = (OVERLAY / relative).read_text()
                for old, new in paths:
                    source = source.replace(old, new)
                target.write_text(source)
                target.chmod(0o755)
            env = {**os.environ, 'PATH': str(p / 'bin') + ':' + os.environ['PATH'],
                   'TEST_LEASE': lease, 'TEST_RELEASE': release, 'TEST_CALLS': str(p / 'calls'),
                   'TEST_INSERTIONS': str(p / 'insertions'), 'TEST_MODULES': str(p / 'modules'),
                   'TEST_MISSING': missing or '', 'TEST_LOADER_FAIL': str(int(loader_fail))}
            result = subprocess.run(['sh', str(p / 'startup'), 'start'], env=env,
                                    capture_output=True, text=True)
            calls = (p / 'calls').read_text() if (p / 'calls').exists() else ''
            insertions = (p / 'insertions').read_text() if (p / 'insertions').exists() else ''
            return result.returncode, (p / 'run/camera/media.ready').exists(), calls, insertions

    def test_wait_cannot_bypass_watchdog(self):
        code, ready, calls, _ = self.run_gate('WAIT', preloaded=True)
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)
        self.assertIn('--wait-rescue', calls)

    def test_confirmed_rescue_allows_start(self):
        code, ready, calls, insertions = self.run_gate('RESCUE')
        self.assertEqual(code, 0)
        self.assertTrue(ready)
        self.assertIn('--wait-rescue', calls)
        self.assertEqual(len(insertions.splitlines()), 26)
        self.assertIn('open_wdt.ko nodeamon=1 default_margin=60', insertions)

    def test_application_lease_allows_idempotent_retry(self):
        code, ready, calls, insertions = self.run_gate('APP', preloaded=True)
        self.assertEqual(code, 0)
        self.assertTrue(ready)
        self.assertIn('--status', calls)
        self.assertNotIn('--wait-rescue', calls)
        self.assertFalse(insertions)

    def test_loader_failure_clears_ready(self):
        code, ready, _, _ = self.run_gate('RESCUE', loader_fail=True)
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)

    def test_missing_module_clears_ready(self):
        code, ready, _, _ = self.run_gate('APP', missing='open_isp')
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)

    def test_non_rt_kernel_rejected_before_insertion(self):
        code, ready, _, insertions = self.run_gate('APP', release='5.10.221')
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)
        self.assertFalse(insertions)

    def test_mixed_module_stack_rejected(self):
        code, ready, _, _ = self.run_gate('APP', preloaded=True, mixed=True)
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)


if __name__ == '__main__':
    unittest.main()
