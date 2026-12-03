#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise maintenance request compatibility and bounded failure handling."""
import importlib.util
import os
from pathlib import Path
import subprocess
import shlex
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('ram_rescue', ROOT / 'scripts/telnet-ram-rescue.py')
rescue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rescue)


class LocalShell:
    def __init__(self, path):
        self.path = path

    def run(self, command, timeout):
        return subprocess.check_output(
            ['/bin/sh', '-c', command], text=True, timeout=timeout,
            env={**os.environ, 'PATH': str(self.path) + ':' + os.environ['PATH']},
            stderr=subprocess.DEVNULL)


class MaintenanceRequest(unittest.TestCase):
    def test_old_firmware_failure_ack_and_timeout(self):
        with tempfile.TemporaryDirectory(prefix='rescue-request-') as directory:
            base = Path(directory)
            tools = base / 'tools'
            tools.mkdir()
            # Execute a sandbox CLI without requiring privileges or real chroot.
            chroot = tools / 'chroot'
            chroot.write_text('#!/bin/sh\nroot=$1; shift; executable=$1; shift; '
                              'if [ "$executable" = /bin/sh ]; then shift; '
                              'command=$(printf "%s" "$1" | sed "s@/usr/bin/camera_diagnostics@\\\"$root/usr/bin/camera_diagnostics\\\"@g"); '
                              'exec /bin/sh -c "$command"; fi; '
                              'exec "$root$executable" "$@"\n')
            chroot.chmod(0o755)
            target = base / 'root with spaces'
            cli = target / 'usr/bin/camera_diagnostics'
            cli.parent.mkdir(parents=True)
            shell = LocalShell(tools)
            self.assertEqual(rescue.planned_shutdown(shell, str(target))['status'], 'unsupported')
            events = base / 'events'
            cli.write_text('#!/bin/sh\nprintf "%s:%s\\n" "$1" "${2:-}" >> ' +
                           shlex.quote(str(events)) + '\n'
                           'case "$1:$2" in event:PLANNED_FIRMWARE_UPGRADE_REQUEST|shutdown:) exit 0;; *) exit 7;; esac\n')
            cli.chmod(0o755)
            report = rescue.planned_shutdown(shell, str(target))
            self.assertEqual(report['status'], 'acknowledged')
            self.assertTrue(report['request_only'])
            self.assertEqual(events.read_text().splitlines(),
                             ['event:PLANNED_FIRMWARE_UPGRADE_REQUEST', 'shutdown:'])
            cli.write_text('#!/bin/sh\nexit 7\n')
            self.assertEqual(rescue.planned_shutdown(shell, str(target))['status'], 'warning')
            cli.write_text('#!/bin/sh\nsleep 30\n')
            started = time.monotonic()
            self.assertEqual(rescue.planned_shutdown(shell, str(target))['status'], 'warning')
            self.assertLess(time.monotonic() - started, 5)

    def test_transport_failure_is_nonblocking_warning(self):
        class Disconnected:
            def run(self, command, timeout):
                raise TimeoutError('unreachable maintenance CLI')
        self.assertEqual(rescue.planned_shutdown(Disconnected())['status'], 'warning')


if __name__ == '__main__':
    unittest.main()
