#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise startup capture policy on native and ARM/QEMU mock services.

The external mode uses GPIO edges as a phase reference for continuous capture.
This test does not exercise a real GPIO pin, Sensor, exposure or PTP clock.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

from integration import ROOT, control, port


def wait_for(proc, sock, log, predicate, timeout=12):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        assert proc.poll() is None, log.read_text()[-4000:]
        try:
            last = control(sock, 'status')
            if predicate(last):
                return last
        except (ConnectionRefusedError, FileNotFoundError, ConnectionResetError):
            pass
        time.sleep(.03)
    raise AssertionError(f'capture status did not converge: {last}; {log.read_text()[-4000:]}')


def write_settings(path, mode, edge='rising'):
    settings = json.loads((ROOT / 'deploy.json').read_text())
    settings['capture'] = {
        'mode': mode,
        'phase_us': 0,
        'tolerance_us': 50,
        'gate_unsynced': True,
        'exposure_us': 10000,
        'trigger_edge': edge,
    }
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(settings))
    temporary.replace(path)


def exercise(architecture):
    prefix = []
    binary = ROOT / 'build/host/camera_service'
    if architecture == 'arm':
        prefix = ['qemu-arm', '-L', str(ROOT / 'rootfs')]
        binary = ROOT / 'build/arm/camera_service-sim'
    original_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix='cam-capture-policy-') as directory:
        directory = Path(directory)
        fixture = directory / 'fixture.annexb'
        fixture.write_bytes(b'\x00\x00\x00\x01\x65' + b'\x77' * 200)
        config, deploy = directory / 'camera.conf', directory / 'deploy.json'
        config.write_text(f'rtsp_port={port()}\nfreeze_timeout_ms=1000\n')
        sock, log = directory / 'control.sock', directory / 'service.log'
        command = prefix + [str(binary), '-c', str(config), '--deploy', str(deploy),
                            '-s', str(sock), '--fixture', str(fixture)]
        proc = None
        with log.open('ab') as output:
            def start():
                return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=output)

            def restart(current):
                assert control(sock, 'restart')['restarting']
                assert current.wait(timeout=5) == 0, log.read_text()[-4000:]
                return start()

            try:
                write_settings(deploy, 'synchronized')
                subprocess.run(prefix + [str(binary), '--check-config', '-c', str(config),
                                         '--deploy', str(deploy)], check=True,
                               stdout=subprocess.DEVNULL, stderr=output)
                proc = start()
                status = wait_for(proc, sock, log, lambda s: s['frames_encoded'] >= 3)
                assert status['backend'] == 'MOCK_TEST_ONLY'
                assert status['capture_mode'] == 'software'
                assert status['frame_sync_state'] == 'WAIT_CLOCK'
                assert not status['frame_sync_valid']
                frames = control(sock, 'frames 0', lines=True)[1:]
                assert frames and all(not frame['frame_sync_valid'] and
                                      frame['send_timestamp_ns'] == 0 for frame in frames)
                assert all(frame['sync_reference'] == 'PTP_UTC' for frame in frames)
                assert control(sock, 'health')['rtp_packets'] == 0

                # Editing JSON never hot-switches the running capture reference.
                write_settings(deploy, 'external')
                config.write_text(config.read_text() + 'ptp_mode=off\n')
                assert control(sock, 'reload')['restart_required']
                assert control(sock, 'status')['capture_mode'] == 'software'
                proc = restart(proc)
                status = wait_for(proc, sock, log, lambda s: s['frames_encoded'] >= 3)
                assert status['capture_mode'] == 'external'
                assert status['frame_sync_state'] == 'WAIT_REFERENCE'
                before = status['frames_encoded']
                time.sleep(1.4)  # Capture continues even without a reference edge.
                status = wait_for(proc, sock, log, lambda s: s['frames_encoded'] > before)
                assert not status['frozen'] and status['frame_sync_state'] == 'WAIT_REFERENCE'
                frame = control(sock, 'frame')
                assert frame['sync_reference'] == 'GPIO_MONOTONIC'
                assert 'external_sensor_trigger' not in frame
                assert not frame['timestamp_valid'] and not frame['frame_sync_valid']
                assert frame['send_timestamp_ns'] == 0 and frame['utc_frame_id'] == 0
                assert control(sock, 'health')['rtp_packets'] == 0

                write_settings(deploy, 'external', edge='falling')
                assert control(sock, 'reload')['restart_required']
                assert control(sock, 'status')['capture_mode'] == 'external'

                write_settings(deploy, 'free_running')
                assert control(sock, 'reload')['restart_required']
                assert control(sock, 'status')['capture_mode'] == 'external'
                proc = restart(proc)
                status = wait_for(proc, sock, log, lambda s: s['frames_encoded'] >= 3)
                assert status['capture_mode'] == 'off' and status['frame_sync_state'] == 'OFF'
                frame = control(sock, 'frame')
                assert frame['sync_reference'] == 'NONE'
                assert 'external_sensor_trigger' not in frame
                assert frame['send_timestamp_ns'] > 0 and not frame['frame_sync_valid']
                assert control(sock, 'restart')['restarting']
                assert proc.wait(timeout=5) == 0, log.read_text()[-4000:]
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
        assert original_hash == hashlib.sha256(binary.read_bytes()).hexdigest()
    print(f'PASS capture policy {architecture}: startup JSON, WAIT_CLOCK video gate, '
          'reload/restart reference boundary, continuous GPIO-reference wait with video gate, free-running; '
          'no hardware exposure/PTP validation')


if __name__ == '__main__':
    for arch in ['host', 'arm']:
        exercise(arch)
