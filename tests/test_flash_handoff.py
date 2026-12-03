#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Offline process-identity and partial-pivot recovery guards; no camera access."""
import base64
import copy
import hashlib
import json
import os
import termios
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from flash_handoff import FIELDS, parse_snapshot, vendor_plan, signal_command


def fixture():
    def row(pid, ppid, argv, exe='/oldroot/bin/busybox', **extra):
        return {'pid': pid, 'ppid': ppid, 'starttime': pid * 10, 'state': 'S', 'argv': argv,
                'exe': exe, 'cwd': '/oldroot/root', 'fd10': '', 'fd0': '/dev/console',
                'fd1': '/dev/console', 'cmdline_sha256': hashlib.sha256(b'\0'.join(argv) + b'\0').hexdigest(), **extra}
    return {1: row(1, 0, [b'init']),
            768: row(768, 1, [b'/bin/sh', b'/etc/init.d/rcS'], fd10='/oldroot/etc/init.d/rcS'),
            1156: row(1156, 768, [b'ash', b'/etc/init.d/S99rtsp.sh'], fd10='/oldroot/etc/init.d/S99rtsp.sh'),
            1177: row(1177, 1156, [b'cat'], fd1='pipe:[60]'),
            1178: row(1178, 1156, [b'./sample_venc', b'0', b'1'], exe='/oldroot/root/sample_venc', fd0='pipe:[60]'),
            1480: row(1480, 1, [b'/bin/busybox', b'telnetd'], exe='/bin/busybox')}


class Guards(unittest.TestCase):
    def test_exact_factory_pipeline_only_targets_leaves_not_init_or_rescue(self):
        plan = vendor_plan(fixture())
        self.assertEqual([p['pid'] for p in plan], [1177, 1178])
        self.assertEqual([p['pid'] for p in plan[0]['ancestors']], [1156, 768, 1])
        for row in plan:
            self.assertNotIn(row['pid'], (1, 768, 1156, 1480))

    def test_unknown_ancestry_script_executable_pipeline_or_children_refused(self):
        changes = [(1156, 'ppid', 1), (1156, 'fd10', '/tmp/script'),
                   (768, 'exe', '/bin/busybox'), (1177, 'fd1', 'pipe:[61]'),
                   (1178, 'argv', [b'unknown']), (1178, 'exe', '/bin/busybox')]
        for pid, key, value in changes:
            rows = fixture(); rows[pid][key] = value
            with self.subTest(pid=pid, key=key), self.assertRaises(RuntimeError):
                vendor_plan(rows)
        rows = fixture(); rows[1480]['ppid'] = 1156
        with self.assertRaises(RuntimeError):
            vendor_plan(rows)

    def test_proc_snapshot_framing_and_starttime(self):
        lines = []
        for p in fixture().values():
            stat = '%d (name with spaces) %s\n' % (p['pid'], ' '.join(
                [p['state'], str(p['ppid'])] + ['0'] * 17 + [str(p['starttime'])]))
            fields = {**p, 'stat': stat.encode(), 'cmdline': b'\0'.join(p['argv']) + b'\0'}
            lines.append(str(p['pid']) + '|' + '|'.join(base64.b64encode(
                fields[f] if isinstance(fields[f], bytes) else (fields[f] + '\n').encode()).decode() for f in FIELDS))
        parsed = parse_snapshot('\n'.join(lines))
        self.assertEqual(parsed[1178]['starttime'], 11780)
        self.assertEqual([p['pid'] for p in vendor_plan(parsed)], [1177, 1178])
        with self.assertRaises(RuntimeError):
            parse_snapshot('not a process frame')

    def test_pipe_wire_survives_a_real_pty_with_tab_expansion(self):
        p = fixture()[1177]
        stat = '%d (cat) %s\n' % (p['pid'], ' '.join(
            [p['state'], str(p['ppid'])] + ['0'] * 17 + [str(p['starttime'])]))
        values = {**p, 'stat': stat.encode(), 'cmdline': b'cat\0'}
        line = str(p['pid']) + '|' + '|'.join(base64.b64encode(
            values[f] if isinstance(values[f], bytes) else (values[f] + '\n').encode()).decode() for f in FIELDS)
        master, slave = os.openpty()
        try:
            settings = termios.tcgetattr(slave)
            settings[1] |= termios.OPOST | termios.TAB3
            termios.tcsetattr(slave, termios.TCSANOW, settings)
            subprocess.run(['/bin/sh', '-c', 'printf "%s\\n" "$1"', 'wire-test', line],
                           stdout=slave, stderr=slave, check=True)
            output = os.read(master, 8192).decode().replace('\r', '')
            self.assertEqual(parse_snapshot(output)[1177]['cmdline_sha256'], p['cmdline_sha256'])
            # The previous whitespace wire is expanded by this same PTY and
            # must be refused, never guessed back into a process identity.
            subprocess.run(['/bin/sh', '-c', 'printf "%s\\n" "$1"', 'wire-test', line.replace('|', '\t')],
                           stdout=slave, stderr=slave, check=True)
            expanded = os.read(master, 8192).decode().replace('\r', '')
            self.assertNotIn('\t', expanded)
            with self.assertRaises(RuntimeError):
                parse_snapshot(expanded)
        finally:
            os.close(master); os.close(slave)

    def test_real_arm_shell_rechecks_pid_starttime_exe_argv_and_ancestor_before_signal(self):
        busybox = ROOT / 'build/rescue-busybox/busybox'
        self.assertTrue(busybox.is_file())
        with tempfile.TemporaryDirectory(prefix='handoff-guards-') as temp:
            root = Path(temp); proc = root / 'proc'; proc.mkdir()
            executable = root / 'old-busybox'; executable.write_bytes(b'old executable fixture')
            row = copy.deepcopy(vendor_plan(fixture())[0])
            row['exe'] = str(executable)
            for p in [row, *row['ancestors']]:
                directory = proc / str(p['pid']); directory.mkdir()
                p['exe'] = str(executable)
                (directory / 'exe').symlink_to(executable)
                stat = '%d (cat) %s\n' % (p['pid'], ' '.join(
                    ['S', str(p['ppid'])] + ['0'] * 17 + [str(p['starttime'])]))
                (directory / 'stat').write_text(stat)
                (directory / 'cmdline').write_bytes(b'\0'.join(p['argv']) + b'\0')
            expected_sha = hashlib.sha256(executable.read_bytes()).hexdigest()
            command = signal_command(row, 'TERM', expected_sha)
            applets = root / 'applets'
            applets.mkdir()
            supported = subprocess.check_output([shutil.which('qemu-arm'), str(busybox), '--list'], text=True).splitlines()
            for name in ('cat', 'readlink', 'sha256sum'):
                self.assertIn(name, supported, 'applet absent from the actual rescue BusyBox build')
                (applets / name).symlink_to(busybox)
            # Only the offline shell's kill builtin is replaced with an observable
            # log; every real /proc-style guard executes in the ARM rescue shell.
            log = root / 'signals'
            script = 'kill() { printf "%s\\n" "$*" >> ' + str(log) + '; }; ' + command.replace('/proc/', str(proc) + '/')
            def run():
                return subprocess.run([shutil.which('qemu-arm'), str(busybox), 'sh', '-c', script],
                                      capture_output=True, text=True, timeout=10, env={**os.environ, 'PATH': str(applets)})
            self.assertEqual(run().returncode, 0)
            self.assertEqual(log.read_text().strip(), '-TERM 1177')
            log.unlink()
            dry_script = signal_command(row, 'TERM', expected_sha, dry_run=True).replace('/proc/', str(proc) + '/')
            dry = subprocess.run([shutil.which('qemu-arm'), str(busybox), 'sh', '-c', dry_script],
                                 capture_output=True, text=True, timeout=10, env={**os.environ, 'PATH': str(applets)})
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(dry.stdout.strip(), 'GUARD_OK')
            self.assertFalse(log.exists())
            old_stat = (proc / '1177/stat').read_text()
            (proc / '1177/stat').write_text(old_stat.replace('11770', '99999'))
            self.assertNotEqual(run().returncode, 0); self.assertFalse(log.exists())
            (proc / '1177/stat').write_text(old_stat)
            (proc / '1177/cmdline').write_bytes(b'rescue-shell\0')
            self.assertNotEqual(run().returncode, 0); self.assertFalse(log.exists())
            (proc / '1177/cmdline').write_bytes(b'cat\0')
            (proc / '768/stat').write_text((proc / '768/stat').read_text().replace('7680', '99999'))
            self.assertNotEqual(run().returncode, 0); self.assertFalse(log.exists())
        with self.assertRaises(ValueError):
            signal_command({**row, 'pid': 1}, 'KILL', 'a' * 64)
        with self.assertRaises(ValueError):
            signal_command(row, 'QUIT', 'a' * 64)


if __name__ == '__main__':
    unittest.main()
