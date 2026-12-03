#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real native/ARM sockets: transport, framing, authentication and CLI.
Service atomic persistence is separately tested against the real service.
"""
import importlib.util
import json
import select
import socket
import subprocess
import sys
import tempfile
from integration import ROOT, port

spec = importlib.util.spec_from_file_location('camera_control', ROOT / 'scripts/camera-control.py')
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


def run(arch):
    server_port = port()
    prefix = [] if arch == 'host' else ['qemu-arm', '-L', str(ROOT / 'rootfs')]
    proc = subprocess.Popen(prefix + [str(ROOT / f'build/{arch}/rtsp_gate_server'), str(server_port), 'h264'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([proc.stdout], [], [], 5)[0]
        assert proc.stdout.readline().strip() == 'READY'
        url = f'rtsp://127.0.0.1:{server_port}/live'
        assert control.exchange(url, 'GET_PARAMETER', 'status\r\n') == {'fixture': True}
        assert control.exchange(url, 'GET_PARAMETER', '') == {}
        for token in (None, 'incorrect'):
            try:
                control.exchange(url, 'SET_PARAMETER', 'action: restart\r\n', token=token)
                raise AssertionError('unauthorized request succeeded')
            except control.ControlError as exc:
                assert '401' in str(exc)
        try:
            control.exchange(url, 'SET_PARAMETER', 'unknown: 1\r\n', token='fixture-token')
            raise AssertionError('invalid request succeeded')
        except control.ControlError as exc:
            assert '451' in str(exc)
        # A partial body must not dispatch the mutation or flush callback.
        with socket.create_connection(('127.0.0.1', server_port), timeout=3) as client:
            body = b'action: restart\r\n'
            head = f'SET_PARAMETER {url} RTSP/1.0\r\nCSeq: 9\r\nContent-Type: text/parameters\r\nAuthorization: Bearer fixture-token\r\nContent-Length: {len(body)}\r\n\r\n'.encode()
            client.sendall(head + body[:-1])
            assert not select.select([client, proc.stdout], [], [], .05)[0]
            client.sendall(body[-1:])
            response = b''
            while b'{"accepted":true}' not in response:
                response += client.recv(4096)
            assert response.startswith(b'RTSP/1.0 200 OK\r\nCSeq: 9\r\n')
            assert select.select([proc.stdout], [], [], 3)[0]
            assert proc.stdout.readline().strip() == 'FLUSHED'
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/camera-control.py'), url, 'get', 'status'], capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {'fixture': True}
        print(f'{arch}: RTSP control framing/auth/flush/CLI passed')
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)
        assert proc.returncode == 0, proc.stderr.read()


if __name__ == '__main__':
    for architecture in ('host', 'arm'):
        run(architecture)
