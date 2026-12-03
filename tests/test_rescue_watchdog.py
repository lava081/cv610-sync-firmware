#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Host-only protocol tests; fake ioctls are compiled out of the ARM helper."""
import fcntl
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / 'build/rescue-watchdog-host-test'


class Watchdog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BINARY.parent.mkdir(exist_ok=True)
        subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-misleading-indentation', '-DRESCUE_WATCHDOG_TEST', str(ROOT / 'tools/rescue-watchdog.c'), '-o', str(BINARY)], check=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rescue-wd-')
        self.root = Path(self.tmp.name)
        self.socket = self.root / 'state/wd.sock'
        self.trace = self.root / 'trace'
        self.device = self.root / 'device'
        self.device.touch()
        self.children = []
        self.server = None
        self.connections = []
        self.device_fds = []

    def start(self, fail=None, extra=None):
        env = {**os.environ, 'RESCUE_TEST_TRACE': str(self.trace), 'RESCUE_TEST_DEVICE': str(self.device)}
        if fail:
            env['RESCUE_TEST_FAIL'] = fail
        if extra:
            env.update(extra)
        self.server = subprocess.Popen([str(BINARY), '--socket', str(self.socket)], env=env)
        self.until(lambda: self.socket.exists())
        self.until(lambda: self.status() in ('RESCUE', 'APP_LOST'))

    def tearDown(self):
        for c in self.connections:
            c.close()
        for fd in self.device_fds:
            os.close(fd)
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait()
            if child.stdout:
                child.stdout.close()
        if self.server:
            self.server.terminate()
            self.server.wait(timeout=3)
        self.tmp.cleanup()

    def until(self, predicate, seconds=3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.03)
        self.fail('condition timed out')

    def connect(self):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        c.settimeout(2)
        try:
            c.connect(str(self.socket))
        except OSError:
            c.close()
            raise
        self.connections.append(c)
        return c

    @staticmethod
    def command(c, text):
        c.send(text.encode())
        return c.recv(100).decode()

    def status(self):
        try:
            c = self.connect()
        except (ConnectionRefusedError, FileNotFoundError):
            return None
        try:
            return self.command(c, 'STATUS')
        finally:
            c.close()
            self.connections.remove(c)

    def app(self):
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        # This exclusive mock-device lock proves the feeder closed before READY.
        fd = os.open(self.device, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.device_fds.append(fd)
        self.assertEqual(self.command(c, 'ACQUIRED'), 'OK')
        return c, fd

    def test_handoff_release_and_no_automatic_feed(self):
        self.start()
        self.assertEqual(self.socket.stat().st_mode & 0o777, 0o600)
        c, fd = self.app()
        before = self.trace.read_text()
        time.sleep(.3)
        self.assertEqual(self.trace.read_text(), before)
        os.close(fd)
        self.device_fds.remove(fd)
        self.assertEqual(self.command(c, 'RELEASE'), 'OK')
        self.until(lambda: self.status() == 'RESCUE')
        operations = self.trace.read_text().splitlines()
        self.assertEqual(operations[:6], ['OPEN', 'TIMEOUT', 'GETTIMEOUT', 'ENABLE', 'FEED', 'GETSTATUS'])
        self.assertIn('DISABLE', operations)

    def test_disconnect_after_acquired_never_takes_over(self):
        self.start()
        c, fd = self.app()
        c.close()
        self.connections.remove(c)
        os.close(fd)
        self.device_fds.remove(fd)
        self.until(lambda: self.status() == 'APP_LOST')
        before = self.trace.read_text()
        time.sleep(.3)
        self.assertEqual(self.trace.read_text(), before)
        self.assertEqual(self.command(self.connect(), 'TAKE'), 'UNAVAILABLE')
        self.server.terminate()
        self.server.wait()
        self.start()
        self.assertEqual(self.status(), 'APP_LOST')

    def test_disconnect_or_failed_before_acquired_recovers(self):
        self.start()
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        c.close()
        self.connections.remove(c)
        self.until(lambda: self.status() == 'RESCUE')
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        self.assertEqual(self.command(c, 'FAILED'), 'OK')
        self.until(lambda: self.status() == 'RESCUE')

    def test_handoff_deadline_recovers_without_app_ack(self):
        self.start()
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        self.until(lambda: self.status() == 'RESCUE', seconds=7)
        self.assertEqual(self.command(c, 'ACQUIRED'), 'DENIED')

    def test_disable_failure_keeps_rescue_ownership(self):
        self.start(fail='DISABLE')
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'UNAVAILABLE')
        self.assertEqual(self.status(), 'RESCUE')
        # The feeder still owns the exclusive device after a failed DISABLE.
        fd = os.open(self.device, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_explicit_recover_stops_owner_and_holds_restart(self):
        self.start()
        code = '''import socket,os,fcntl,time,sys
s=socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET);s.connect(sys.argv[1]);s.send(b'TAKE');assert s.recv(99)==b'READY'
f=os.open(sys.argv[2],os.O_RDWR);fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
s.send(b'ACQUIRED');assert s.recv(99)==b'OK';print('owned',flush=True)
while True:time.sleep(1)
'''
        child = subprocess.Popen(['python3', '-c', code, str(self.socket), str(self.device)], stdout=subprocess.PIPE, text=True)
        self.children.append(child)
        self.assertEqual(child.stdout.readline().strip(), 'owned')
        c = self.connect()
        self.assertEqual(self.command(c, 'RECOVER'), 'RECOVERING')
        self.until(lambda: child.poll() is not None)
        self.until(lambda: self.status() == 'RESCUE')
        self.assertEqual(self.command(c, 'TAKE'), 'HELD')
        self.assertEqual(self.command(c, 'RESUME'), 'OK')
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        self.assertEqual(self.command(c, 'FAILED'), 'OK')

    def test_partial_disable_failure_rearms_before_claiming_rescue(self):
        self.start(extra={'RESCUE_TEST_DISABLE_STATUS_FAIL': '1'})
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'UNAVAILABLE')
        self.assertEqual(self.status(), 'RESCUE')
        operations = self.trace.read_text().splitlines()
        index = operations.index('DISABLE')
        self.assertEqual(operations[index:index+7], ['DISABLE', 'GETSTATUS', 'TIMEOUT', 'GETTIMEOUT', 'ENABLE', 'FEED', 'GETSTATUS'])
        self.assertEqual(self.command(c, 'TAKE'), 'READY')
        self.assertEqual(self.command(c, 'FAILED'), 'OK')

    def test_partial_disable_and_rearm_failure_never_claims_rescue(self):
        self.start(extra={'RESCUE_TEST_DISABLE_STATUS_FAIL': '1', 'RESCUE_TEST_REARM_FAIL': '1'})
        c = self.connect()
        self.assertEqual(self.command(c, 'TAKE'), 'UNAVAILABLE')
        self.until(lambda: self.status() == 'WAIT')
        self.assertEqual(self.command(c, 'TAKE'), 'UNAVAILABLE')

    @unittest.skipUnless(os.geteuid() == 0, 'peer credential check needs a root test runner')
    def test_nonroot_peer_rejected_even_if_socket_permissions_relaxed(self):
        self.start()
        self.root.chmod(0o755)
        self.socket.parent.chmod(0o777)
        self.socket.chmod(0o666)
        code = """import os,socket,sys
os.setgroups([]);os.setgid(65534);os.setuid(65534)
s=socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET);s.settimeout(2);s.connect(sys.argv[1])
try:
 s.send(b'TAKE');result=s.recv(99);assert result!=b'READY'
except (ConnectionResetError,BrokenPipeError):pass
"""
        subprocess.run(['python3', '-c', code, str(self.socket)], check=True, timeout=3)
        self.assertEqual(self.status(), 'RESCUE')

    def test_other_connection_cannot_ack_or_release(self):
        self.start()
        c, fd = self.app()
        other = self.connect()
        self.assertEqual(self.command(other, 'RELEASE'), 'DENIED')
        self.assertEqual(self.command(other, 'ACQUIRED'), 'DENIED')
        os.close(fd)
        self.device_fds.remove(fd)
        self.assertEqual(self.command(c, 'RELEASE'), 'OK')


if __name__ == '__main__':
    unittest.main()
