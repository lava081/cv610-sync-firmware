#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Two independent mock services: UTC frame IDs, capture control and loss gating.

Only observer evidence is injected. This never changes the host clock, connects
an external device, or measures physical exposure/PTP accuracy.
"""
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time

from rtsp_gate_integration import Client

ROOT = Path(__file__).resolve().parents[1]


def control(path, request, lines=False):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(str(path))
        s.sendall((request + '\n').encode())
        chunks = []
        while part := s.recv(8192):
            chunks.append(part)
    data = b''.join(chunks)
    return [json.loads(x) for x in data.splitlines()] if lines else json.loads(data)


def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def evidence(directory):
    staged = directory / 'ptp.state.tmp'
    staged.write_text(f'{time.monotonic_ns()} 1 100 2000000 1 100\n')
    staged.replace(directory / 'ptp.state')


def exercise(arch):
    prefix = [] if arch == 'host' else ['qemu-arm', '-L', str(ROOT / 'rootfs')]
    binary = ROOT / ('build/host/camera_service' if arch == 'host' else 'build/arm/camera_service-sim')
    original_binary = hashlib.sha256(binary.read_bytes()).digest()
    with tempfile.TemporaryDirectory(prefix='cam-sync-pair-') as tmp:
        tmp = Path(tmp)
        running = []
        clients = []
        try:
            for name in ['a', 'b']:
                directory = tmp / name
                directory.mkdir()
                fixture = directory / 'fixture.annexb'
                fixture.write_bytes(b'\0\0\0\1\x65' + b'\x77' * 100)
                conf = directory / 'camera.conf'
                server_port = port()
                conf.write_text(f'rtsp_port={server_port}\nfps=25\nwatchdog=0\n')
                deploy = directory / 'deploy.json'
                deploy.write_text(json.dumps({
                    'network': {'interface': 'lo', 'ip': '127.0.0.1', 'netmask': '255.0.0.0', 'gateway': '0.0.0.0'},
                    'capture': {'mode': 'synchronized', 'phase_us': 1000,
                                'tolerance_us': 50, 'gate_unsynced': True, 'exposure_us': 10000}}))
                log = (directory / 'stderr').open('wb')
                proc = subprocess.Popen(prefix + [str(binary), '-c', str(conf), '--deploy', str(deploy),
                                                   '-s', str(directory / 'ctl.sock'), '--fixture', str(fixture)],
                                        stderr=log)
                running.append((proc, directory, log))
                deadline = time.monotonic() + 5
                while not (directory / 'ctl.sock').exists():
                    assert proc.poll() is None, (directory / 'stderr').read_text()
                    assert time.monotonic() < deadline
                    time.sleep(.02)
                # The control socket is created just before the RTSP listener.
                while True:
                    try:
                        client = Client(server_port, 'tcp')
                        break
                    except ConnectionRefusedError:
                        assert proc.poll() is None, (directory / 'stderr').read_text()
                        assert time.monotonic() < deadline
                        time.sleep(.02)
                client.play()
                clients.append(client)
                # Desynchronize process launch deliberately; no synchronized start() call.
                time.sleep(.13)
            for _, directory, _ in running:
                state = control(directory / 'ctl.sock', 'status')
                assert state['backend'] == 'MOCK_TEST_ONLY'
                assert state['frame_sync_state'] == 'WAIT_CLOCK' and not state['frame_sync_valid']
                frame = control(directory / 'ctl.sock', 'frame')
                assert not frame['frame_sync_valid'] and frame['send_timestamp_ns'] == 0
            for client in clients:
                client.quiet()

            deadline = time.monotonic() + 25
            while True:
                for proc, directory, _ in running:
                    assert proc.poll() is None, (directory / 'stderr').read_text()
                    evidence(directory)
                states = [control(d / 'ctl.sock', 'status') for _, d, _ in running]
                if all(s['frame_sync_state'] == 'LOCKED_ESTIMATED' and s['frame_sync_valid'] for s in states):
                    break
                assert time.monotonic() < deadline, states
                time.sleep(.10)
            # Collect matching IDs over more than a single frame.
            for _ in range(8):
                for _, d, _ in running:
                    evidence(d)
                time.sleep(.10)
            pair = []
            for _, directory, _ in running:
                frames = control(directory / 'ctl.sock', 'frames 0', lines=True)[1:]
                valid = {f['utc_frame_id']: f for f in frames if f['frame_sync_valid']}
                assert valid
                for f in valid.values():
                    target = f['target_capture_timestamp_ns']
                    expected = f['utc_frame_id'] // 25 * 1000000000 + f['utc_frame_id'] % 25 * 1000000000 // 25 + 1000000
                    assert target == expected
                    assert f['capture_timestamp_ns'] - target == f['capture_phase_error_ns']
                    assert abs(f['capture_phase_error_ns']) <= 50000
                    assert f['capture_assumed'] and f['timestamp_valid']
                    assert f['send_timestamp_ns'] > 0
                pair.append(valid)
            common = pair[0].keys() & pair[1].keys()
            assert len(common) >= 5
            for frame_id in common:
                a, b = pair[0][frame_id], pair[1][frame_id]
                assert a['target_capture_timestamp_ns'] == b['target_capture_timestamp_ns']
                assert abs(a['capture_timestamp_ns'] - b['capture_timestamp_ns']) <= 100000

            for _, directory, _ in running:
                (directory / 'ptp.state').unlink()
            time.sleep(3.6)
            for _, directory, _ in running:
                state = control(directory / 'ctl.sock', 'status')
                frame = control(directory / 'ctl.sock', 'frame')
                assert state['frame_sync_state'] == 'WAIT_CLOCK' and not state['frame_sync_valid']
                assert not frame['frame_sync_valid'] and not frame['timestamp_valid']
                assert frame['send_timestamp_ns'] == 0

            # Drain already queued packets, then check the actual RTSP socket,
            # not just metadata: stale PTP must close media admission too.
            for client in clients:
                while client.packet(.03) is not None:
                    pass
                client.quiet()

            # A recovered GM requalifies the same running service. No reload,
            # restart, threshold change or unsynchronized fallback is allowed.
            initial = [control(d / 'ctl.sock', 'status') for _, d, _ in running]
            deadline = time.monotonic() + 25
            while True:
                for proc, directory, _ in running:
                    assert proc.poll() is None, (directory / 'stderr').read_text()
                    evidence(directory)
                states = [control(d / 'ctl.sock', 'status') for _, d, _ in running]
                if all(s['frame_sync_state'] == 'LOCKED_ESTIMATED' and s['frame_sync_valid'] for s in states):
                    break
                assert time.monotonic() < deadline, states
                time.sleep(.10)
            for before, after, client, (_, directory, _) in zip(initial, states, clients, running):
                assert after['uptime_ns'] > before['uptime_ns']
                assert after['frames_encoded'] > before['frames_encoded']
                frame = control(directory / 'ctl.sock', 'frame')
                assert frame['frame_sync_valid'] and frame['timestamp_valid']
                assert frame['send_timestamp_ns'] > 0
                resumed = client.access_unit()
                # Fixture is an IDR access unit: the socket resumes with random
                # access only after both PTP and capture-phase qualification.
                assert all((packet[12] & 31) == 5 for packet in resumed)

            # Model reboot's media-process boundary using the same persisted
            # files. Runtime PTP evidence is deliberately absent on startup.
            proc, directory, log = running[0]
            clients[0].close()
            proc.terminate()
            proc.wait(timeout=5)
            (directory / 'ptp.state').unlink()
            replacement = subprocess.Popen(proc.args, stderr=log)
            running[0] = (replacement, directory, log)
            deadline = time.monotonic() + 5
            while not (directory / 'ctl.sock').exists():
                assert replacement.poll() is None, (directory / 'stderr').read_text()
                assert time.monotonic() < deadline
                time.sleep(.02)
            server_port = int((directory / 'camera.conf').read_text().splitlines()[0].split('=')[1])
            while True:
                try:
                    clients[0] = Client(server_port, 'tcp')
                    break
                except ConnectionRefusedError:
                    assert replacement.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(.02)
            clients[0].play()
            clients[0].quiet()
            assert control(directory / 'ctl.sock', 'status')['frame_sync_state'] == 'WAIT_CLOCK'
            deadline = time.monotonic() + 25
            while True:
                evidence(directory)
                state = control(directory / 'ctl.sock', 'status')
                if state['frame_sync_state'] == 'LOCKED_ESTIMATED' and state['frame_sync_valid']:
                    break
                assert replacement.poll() is None, (directory / 'stderr').read_text()
                assert time.monotonic() < deadline, state
                time.sleep(.10)
            assert control(directory / 'ctl.sock', 'frame')['send_timestamp_ns'] > 0
            assert all((packet[12] & 31) == 5 for packet in clients[0].access_unit())

            assert hashlib.sha256(binary.read_bytes()).digest() == original_binary
        finally:
            for client in clients:
                client.close()
            for proc, directory, log in running:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
                log.close()
    print(f'PASS paired frame synchronization {arch}: independent mock services, common UTC IDs, actual control-loop/RTSP loss gating, automatic qualified recovery and persisted-config restart (no physical precision claim)')


if __name__ == '__main__':
    exercise('host')
    exercise('arm')
