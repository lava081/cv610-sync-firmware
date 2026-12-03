#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the actual ordinary startup script with isolated kernel/device views."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MediaGate(unittest.TestCase):
    def run_gate(self, lease, *, missing=None, release='5.10.221'):
        with tempfile.TemporaryDirectory(prefix='media-gate-') as tmp:
            p = Path(tmp)
            for name in ['bin', 'modules', 'run/camera', 'pid1/run/rescue', 'pid1/sbin']:
                (p / name).mkdir(parents=True)
            modules = ['ot_sys', 'ot_vi', 'ot_isp', 'ot_vpss', 'ot_venc', 'ot_h264e', 'ot_mipi_rx']
            for name in modules:
                if name != missing:
                    (p / 'modules' / name).mkdir()
            (p / 'meminfo').write_text('MemTotal: 33000 kB\n')
            (p / 'watchdog').touch()
            (p / 'pid1/run/rescue/active').touch()
            # A failed retry must clear a marker left by an earlier successful run.
            (p / 'run/camera/media.ready').touch()
            for name, body in {
                'uname': 'echo "$TEST_RELEASE"',
                'camera_ctl': 'echo sc4336p',
                'logger': 'exit 0',
                'load-camera-media': 'echo unexpected loader >&2; exit 99',
                'insmod': 'echo unexpected insmod >&2; exit 99',
            }.items():
                f = p / 'bin' / name
                f.write_text('#!/bin/sh\n' + body + '\n')
                f.chmod(0o755)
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
            source = (ROOT / 'board/hi3516cv610/overlay/etc/init.d/S20media').read_text()
            for old, new in [('/sys/module', str(p / 'modules')), ('/proc/meminfo', str(p / 'meminfo')),
                             ('/proc/1/root', str(p / 'pid1')), ('/run/camera', str(p / 'run/camera')),
                             ('/dev/watchdog', str(p / 'watchdog'))]:
                source = source.replace(old, new)
            script = p / 'startup'
            script.write_text(source)
            env = {**os.environ, 'PATH': str(p / 'bin') + ':' + os.environ['PATH'],
                   'TEST_LEASE': lease, 'TEST_RELEASE': release, 'TEST_CALLS': str(p / 'calls')}
            result = subprocess.run(['sh', str(script), 'start'], env=env, capture_output=True, text=True)
            calls = (p / 'calls').read_text() if (p / 'calls').exists() else ''
            return result.returncode, (p / 'run/camera/media.ready').exists(), calls

    def test_loaded_modules_with_wait_cannot_bypass_watchdog(self):
        code, ready, calls = self.run_gate('WAIT')
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)
        self.assertIn('--wait-rescue', calls)

    def test_confirmed_rescue_allows_retry(self):
        code, ready, calls = self.run_gate('RESCUE')
        self.assertEqual(code, 0)
        self.assertTrue(ready)
        self.assertIn('--wait-rescue', calls)

    def test_confirmed_application_lease_remains_valid(self):
        code, ready, calls = self.run_gate('APP')
        self.assertEqual(code, 0)
        self.assertTrue(ready)
        self.assertNotIn('--wait-rescue', calls)

    def test_loaded_core_does_not_skip_other_module_checks(self):
        code, ready, _ = self.run_gate('APP', missing='ot_isp')
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)

    def test_loaded_core_does_not_skip_kernel_abi(self):
        code, ready, _ = self.run_gate('APP', release='5.10.221-rt113')
        self.assertNotEqual(code, 0)
        self.assertFalse(ready)


if __name__ == '__main__':
    unittest.main()
