#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Native and ARM production service control through real RTSP sockets.
Media is mocked; this does not prove sensor AE or exposure alignment.
"""
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('camera_control', ROOT / 'scripts/camera-control.py')
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


def exercise(arm):
    with tempfile.TemporaryDirectory(prefix='cam-rtsp-control-') as tmp:
        base = Path(tmp)
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        config, deploy, token = (base / name for name in ('camera.conf', 'deploy.json', 'token'))
        config.write_text(f'rtsp_port={port}\nwatchdog=0\nae_auto=0\n')
        settings = json.loads((ROOT / 'deploy.json').read_text())
        deploy.write_text(json.dumps(settings))
        token.write_text('a' * 64 + '\n')
        fixture = base / 'fixture.h264'
        fixture.write_bytes(b'\0\0\0\1\x65' + b'\x77' * 200)
        binary = ROOT / ('build/arm/camera_service-sim' if arm else 'build/host/camera_service')
        prefix = ['qemu-arm', '-L', str(ROOT / 'rootfs')] if arm else []
        proc = subprocess.Popen(prefix + [str(binary), '-c', str(config), '--deploy', str(deploy), '--control-token', str(token), '-s', str(base / 'control.sock'), '--fixture', str(fixture)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        url = f'rtsp://127.0.0.1:{port}/live'
        def call(method, body, key=None):
            return client.exchange(url, method, body, 3, key)
        try:
            deadline = time.monotonic() + 8
            while True:
                try:
                    initial = call('GET_PARAMETER', 'config\r\nactive_config\r\ncapabilities\r\n')
                    break
                except OSError:
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(.03)
            assert initial['active_config']['exposure_us'] == '10000'
            assert initial['capabilities']['live_exposure_level'] is True
            try:
                call('SET_PARAMETER', 'exposure_level: 5\r\n')
                raise AssertionError('unauthenticated write allowed')
            except client.ControlError as error:
                assert '401' in str(error)
            result = call('SET_PARAMETER', 'exposure_level: 5\r\n', 'a' * 64)
            assert result['saved'] and result['restart_required']
            after = call('GET_PARAMETER', 'config\r\nactive_config\r\nhealth\r\n')
            assert after['config']['exposure_us'] == '30000' and after['active_config']['exposure_us'] == '10000'
            assert json.loads(deploy.read_text())['capture']['exposure_level'] == 5
            for field in ('gain_auto: 0', 'gain_auto: 1', 'gain_q10: 2048'):
                try:
                    call('SET_PARAMETER', field + '\r\n', 'a' * 64)
                    raise AssertionError('read-only AGC policy accepted')
                except client.ControlError as error:
                    assert '451' in str(error)
            before = deploy.read_bytes()
            try:
                call('SET_PARAMETER', 'live_exposure_level: 2\r\n')
                raise AssertionError('unauthenticated live write allowed')
            except client.ControlError as error:
                assert '401' in str(error)
            assert call('SET_PARAMETER', 'live_exposure_level: 2\r\n', 'a' * 64) == {
                'applied': True, 'live_exposure_level': 2, 'exposure_us': 3000,
                'restart_required': False,
            }
            live = call('GET_PARAMETER', 'config\r\nactive_config\r\nhealth\r\nlive_exposure_level\r\n')
            assert live['config']['exposure_us'] == '30000'
            assert live['active_config']['exposure_us'] == '3000'
            assert live['health']['exposure_us'] == 3000
            assert live['live_exposure_level'] == {'level': 2, 'exposure_us': 3000}
            try:
                call('SET_PARAMETER', 'exposure_level: 3\r\nexposure_us: 10000\r\n', 'a' * 64)
                raise AssertionError('conflicting exposure fields accepted')
            except client.ControlError as error:
                assert '451' in str(error)
            assert deploy.read_bytes() == before
            time.sleep(.3)
            frames = call('GET_PARAMETER', 'frames: 0,2\r\n')['frames']
            assert 0 < frames['count'] <= 2 and frames['next_after_seq'] > 0
            paged = subprocess.run([sys.executable, str(ROOT / 'scripts/camera-control.py'), url, 'get', 'frames', '--after-seq', str(frames['next_after_seq']), '--limit', '2'], check=True, capture_output=True, text=True, timeout=5)
            assert json.loads(paged.stdout)['frames']['count'] <= 2
            frame = call('GET_PARAMETER', 'frame\r\n')['frame']
            assert frame['frame_seq'] >= frames['next_after_seq'] and frame['exposure_time_us'] == 3000
            call('SET_PARAMETER', 'action: idr\r\n', 'a' * 64)
            last = call('GET_PARAMETER', 'control_last_result\r\n')['control_last_result']
            assert last['action_id'] == 3 and last['result'] == 0 and not last['pending']
            assert call('SET_PARAMETER', 'action: restart\r\n', 'a' * 64)['accepted']
            assert proc.wait(timeout=8) == 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=8)
    print('PASS real service RTSP control:', 'ARM/QEMU' if arm else 'native')


if __name__ == '__main__':
    exercise(False)
    exercise(True)
