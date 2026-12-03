#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise GPIO-reference policy with queued synthetic IRQ observations.

The mock Sensor runs continuously and its real mock capture deadlines change
only through the same rate-control API used by the production adapter. No GPIO,
device, host clock, or physical exposure is exercised by this test.
"""
from collections import deque
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from integration import ROOT, control, port


class EdgeSource:
    def __init__(self, path, anchor, fps):
        self.path, self.anchor, self.fps = path, anchor, fps
        self.stop = threading.Event()
        self.history = deque(maxlen=64)
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        sequence = 1
        while not self.stop.is_set():
            now = time.monotonic_ns()
            changed = False
            while self.anchor + (sequence - 1) * 1000000000 // self.fps <= now:
                stamp = self.anchor + (sequence - 1) * 1000000000 // self.fps
                self.history.append(f'{sequence} {stamp}\n')
                sequence += 1
                changed = True
            if changed:
                staged = self.path.with_suffix('.pending')
                staged.write_text(''.join(self.history))
                staged.replace(self.path)
            self.stop.wait(.001)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3)
        assert not self.thread.is_alive()


def wait_for(proc, sock, log, condition, timeout=25):
    deadline = time.monotonic() + timeout
    latest = None
    while time.monotonic() < deadline:
        assert proc.poll() is None, log.read_text()[-4000:]
        try:
            latest = control(sock, 'status')
            if condition(latest):
                return latest
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
            pass
        time.sleep(.03)
    raise AssertionError((latest, log.read_text()[-4000:]))


def exercise(architecture):
    binary = ROOT / ('build/host/camera_service' if architecture == 'host' else 'build/arm/camera_service-sim')
    prefix = [] if architecture == 'host' else ['qemu-arm', '-L', str(ROOT / 'rootfs')]
    original_binary = hashlib.sha256(binary.read_bytes()).digest()
    with tempfile.TemporaryDirectory(prefix='cam-gpio-reference-') as temporary:
        directory = Path(temporary)
        fixture = directory / 'fixture.annexb'
        fixture.write_bytes(b'\x00\x00\x00\x01\x65' + b'\x77' * 200)
        config = directory / 'camera.conf'
        config.write_text(f'rtsp_port={port()}\nfps=25\nptp_mode=off\nfreeze_timeout_ms=1000\n')
        deploy = directory / 'deploy.json'
        settings = json.loads((ROOT / 'deploy.json').read_text())
        settings['capture'] = {'mode': 'external', 'phase_us': 1000, 'tolerance_us': 50,
                               'gate_unsynced': True, 'exposure_us': 10000, 'trigger_edge': 'rising'}
        deploy.write_text(json.dumps(settings))
        sock, log = directory / 'control.sock', directory / 'service.log'
        source = None
        with log.open('wb') as output:
            proc = subprocess.Popen(prefix + [str(binary), '-c', str(config), '--deploy', str(deploy),
                                               '-s', str(sock), '--fixture', str(fixture)], stderr=output)
            try:
                waiting = wait_for(proc, sock, log, lambda s: s['frames_encoded'] >= 5)
                assert waiting['capture_mode'] == 'external'
                assert waiting['external_reference_ready'] and not waiting['external_reference_stable']
                assert waiting['frame_sync_state'] == 'WAIT_REFERENCE'
                first = control(sock, 'frame')
                assert first['sync_reference'] == 'GPIO_MONOTONIC' and first['send_timestamp_ns'] == 0
                # A deliberate quarter-period offset requires actual rate
                # correction rather than simultaneous process startup.
                anchor = first['monotonic_timestamp_ns'] + 10000000
                source = EdgeSource(Path(str(fixture) + '.reference'), anchor, 25)
                source.start()
                locked = wait_for(proc, sock, log, lambda s: s['frame_sync_valid'] and
                                  s['frame_sync_state'] == 'LOCKED_ESTIMATED')
                assert locked['external_reference_stable'] and locked['reference_edge_count'] >= 3
                assert locked['frame_sync_updates'] > 0 and locked['sync_state'] != 'LOCKED'
                time.sleep(.4)
                frames = control(sock, 'frames 0', lines=True)[1:]
                valid = [f for f in frames if f['frame_sync_valid']]
                assert len(valid) >= 3
                for frame in valid:
                    assert frame['sync_reference'] == 'GPIO_MONOTONIC'
                    assert not frame['timestamp_valid']
                    assert frame['utc_frame_id'] == 0 and frame['target_capture_timestamp_ns'] == 0
                    assert frame['reference_frame_id'] and frame['reference_epoch']
                    assert frame['raw_pts'] == frame['monotonic_timestamp_ns'] // 1000
                    error = frame['monotonic_timestamp_ns'] - frame['target_capture_monotonic_ns']
                    assert error == frame['capture_phase_error_ns'] and abs(error) <= 50000
                    assert 'external_sensor_trigger' not in frame
                assert any(f['send_timestamp_ns'] > 0 for f in valid)
                old_epoch, before = locked['reference_epoch'], locked['frames_encoded']
                source.close()
                source = None
                lost = wait_for(proc, sock, log, lambda s: not s['external_reference_stable'] and
                                s['frame_sync_state'] == 'WAIT_REFERENCE' and s['frames_encoded'] > before)
                assert lost['reference_epoch'] > old_epoch
                assert not lost['frame_sync_valid'] and not lost['frozen']
                time.sleep(.15)
                frame = control(sock, 'frame')
                assert not frame['frame_sync_valid'] and frame['send_timestamp_ns'] == 0
                assert not frame['timestamp_valid']
                assert hashlib.sha256(binary.read_bytes()).digest() == original_binary
            finally:
                if source:
                    source.close()
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=8)
    print(f'PASS GPIO reference integration {architecture}: continuous mock capture, queued edge timestamps, '
          'real capture-rate correction, phase qualification, independent UTC validity and reference-loss gate '
          '(no physical GPIO/PTP precision claim)')


if __name__ == '__main__':
    exercise('host')
    exercise('arm')
