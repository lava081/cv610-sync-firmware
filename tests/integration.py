#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise actual service over RTSP/RTP/RTCP and UNIX IPC, native and ARM/QEMU."""
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class RTSP:
    def __init__(self, p):
        self.s = socket.create_connection(('127.0.0.1', p), timeout=3)
        self.s.settimeout(3)
        self.base = f'rtsp://127.0.0.1:{p}/live'
        self.seq = 0
        self.session = None
        self.buf = b''

    def req(self, method, extra='', track=False):
        self.seq += 1
        req = f'{method} {self.base}{"/trackID=0" if track else ""} RTSP/1.0\r\nCSeq: {self.seq}\r\n'
        if self.session:
            req += f'Session: {self.session}\r\n'
        self.s.sendall((req + extra + '\r\n').encode())
        while b'\r\n\r\n' not in self.buf:
            self.buf += self.s.recv(8192)
        header, self.buf = self.buf.split(b'\r\n\r\n', 1)
        n = int(re.search(rb'Content-Length: (\d+)', header)[1])
        while len(self.buf) < n:
            self.buf += self.s.recv(8192)
        body, self.buf = self.buf[:n], self.buf[n:]
        match = re.search(rb'Session: ([^;\r]+)', header)
        if match:
            self.session = match[1].decode()
        return header, body

    def packet(self):
        while len(self.buf) < 4:
            self.buf += self.s.recv(8192)
        assert self.buf[0] == 36
        n = struct.unpack('!H', self.buf[2:4])[0]
        while len(self.buf) < n + 4:
            self.buf += self.s.recv(8192)
        ch, data = self.buf[1], self.buf[4:4+n]
        self.buf = self.buf[4+n:]
        return ch, data


def control(path, command, lines=False):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(str(path))
        s.sendall((command + '\n').encode())
        buf = b''
        while True:
            data = s.recv(4096)
            if not data:
                break
            buf += data
    return [json.loads(x) for x in buf.splitlines()] if lines else json.loads(buf)


def exercise(arch, codec):
    with tempfile.TemporaryDirectory(prefix='cam-integration-') as tmp:
        tmp = Path(tmp)
        fixture = tmp / 'fixture.annexb'
        # Valid framing and a fragmented IDR; decoder verification is separate.
        fixture.write_bytes(b'\x00\x00\x00\x01' + (b'\x26\x01' if codec == 'h265' else b'\x65') + b'\x77' * 9000)
        p = port()
        config = tmp / 'camera.conf'
        config.write_text(f'rtsp_port={p}\ncodec={codec}\n')
        sock = tmp / 'control.sock'
        prefix = []
        binary = ROOT / 'build/host/camera_service'
        if arch == 'arm':
            prefix = ['qemu-arm', '-L', str(ROOT / 'rootfs')]
            binary = ROOT / 'build/arm/camera_service-sim'
        cmd = prefix + [str(binary), '-c', str(config), '-s', str(sock), '--fixture', str(fixture)]
        with (tmp / 'stderr').open('wb') as log:
            proc = subprocess.Popen(cmd, stderr=log)
            try:
                deadline = time.monotonic() + 10
                while not sock.exists():
                    assert proc.poll() is None, (tmp / 'stderr').read_text()
                    assert time.monotonic() < deadline
                    time.sleep(.02)
                while True:
                    try:
                        info = control(sock, 'status')
                        if info['frames_encoded'] > 0:
                            break
                        assert time.monotonic() < deadline
                        time.sleep(.02)
                    except (ConnectionRefusedError, FileNotFoundError):
                        assert proc.poll() is None, (tmp / 'stderr').read_text()
                        assert time.monotonic() < deadline
                        time.sleep(.02)
                assert info['backend'] == 'MOCK_TEST_ONLY'
                assert not info['timestamp_valid']
                frame = control(sock, 'frame')
                assert frame['frame_seq'] > 0 and frame['capture_timestamp_ns'] > 0 and frame['capture_assumed']
                assert not frame['timestamp_valid']
                frames = control(sock, 'frames 0', lines=True)
                assert frames[0]['available_count'] > 0
                assert all(x['frame_seq'] > 0 for x in frames[1:])
                assert control(sock, 'health')['sensor_ok']
                assert control(sock, 'idr')['accepted']
                assert control(sock, 'snapshot')['accepted']
                assert control(sock, 'raw')['accepted']
                assert control(sock, 'health')['snapshot_state'] == 2
                config.write_text(config.read_text()+'brightness=60\n')
                assert control(sock, 'reload')['applied']
                if codec == 'h264':
                    for _ in range(7):
                        observed = time.monotonic_ns()
                        (tmp / 'ptp.state.tmp').write_text(f'{observed} 1 100 2000000 1 100\n')
                        (tmp / 'ptp.state.tmp').replace(tmp / 'ptp.state')
                        time.sleep(.15)
                    locked = control(sock, 'frame')
                    assert locked['sync_state'] == 'LOCKED' and locked['timestamp_valid']
                    assert locked['capture_assumed'] and locked['clock_uncertainty_ns'] >= 2000000
                    # No real clock changes: this injects observer evidence only.
                    (tmp / 'ptp.state').unlink()

                r = RTSP(p)
                assert b'200 OK' in r.req('OPTIONS')[0]
                h, sdp = r.req('DESCRIBE')
                assert b'200 OK' in h and (b'H265/90000' if codec == 'h265' else b'H264/90000') in sdp
                h, _ = r.req('SETUP', 'Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n', True)
                assert b'200 OK' in h
                assert b'200 OK' in r.req('PLAY')[0]
                packets = []
                reports = []
                while not reports or len(packets) < 10:
                    channel, data = r.packet()
                    (packets if channel == 0 else reports).append(data)
                assert all(x[0] == 0x80 and x[1] & 127 == 96 for x in packets)
                seqs = [struct.unpack('!H', x[2:4])[0] for x in packets]
                assert all(b == (a + 1) % 65536 for a, b in zip(seqs, seqs[1:]))
                assert any(x[1] & 128 for x in packets)
                assert reports[0][1] == 200
                rr = bytes([0x81, 201, 0, 7]) + struct.pack('!I', 0x12345678) + packets[0][8:12]
                rr += bytes([0, 0, 0, 3]) + struct.pack('!IIII', seqs[-1], 90, 0, 0)
                r.s.sendall(bytes([36, 1]) + struct.pack('!H', len(rr)) + rr)
                deadline = time.monotonic() + 3
                while True:
                    receiver = control(sock, 'health')
                    if receiver['rtcp_receiver_reports'] >= 1:
                        break
                    assert time.monotonic() < deadline, receiver
                assert receiver['receiver_jitter_90khz'] == 90, receiver
                assert receiver['receiver_cumulative_loss'] == 3
                r.s.close()

                # UDP media and RTCP go to the RTSP peer, not arbitrary destinations.
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    for _ in range(100):
                        udp.bind(('127.0.0.1', 0))
                        a = udp.getsockname()[1]
                        try:
                            rtcp.bind(('127.0.0.1', a+1))
                            break
                        except OSError:
                            udp.close()
                            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    udp.settimeout(3)
                    rtcp.settimeout(3)
                    r = RTSP(p)
                    h, _ = r.req('SETUP', f'Transport: RTP/AVP;unicast;client_port={a}-{a+1}\r\n', True)
                    assert b'200 OK' in h
                    assert b'200 OK' in r.req('PLAY')[0]
                    data = udp.recv(2048)
                    assert len(data) <= 1400 and data[1] & 127 == 96
                    assert rtcp.recv(2048)[1] == 200
                    assert b'200 OK' in r.req('TEARDOWN')[0]
                    r.s.close()
                finally:
                    udp.close()
                    rtcp.close()

                r = RTSP(p)
                assert b'454 ' in r.req('PLAY')[0]
                r.s.sendall(b'X' * 8192)  # overlong request is disconnected
                time.sleep(.1)
                try:
                    assert r.s.recv(100) == b''
                except ConnectionResetError:
                    pass
                r.s.close()
                assert control(sock, 'status')['frames_encoded'] > 5
                # Duplicate service cannot unlink a live control socket.
                again = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
                assert again.returncode and sock.exists()
                assert control(sock, 'status')['clients'] <= 4
                assert control(sock, 'restart')['restarting']
                assert proc.wait(timeout=5) == 0
                prior_sequence = frame['frame_seq']
                proc = subprocess.Popen(cmd, stderr=log)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        next_frame = control(sock, 'frame')
                        if next_frame['frame_seq']:
                            break
                    except (ConnectionRefusedError, FileNotFoundError):
                        pass
                    assert proc.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(.02)
                assert next_frame['frame_seq'] > prior_sequence and next_frame['frame_seq'] >= 4097
                proc.terminate()
                assert proc.wait(timeout=5) == 0
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
        print(f'PASS integration {arch} {codec}: RTSP TCP/UDP, fragmentation, RTCP, IPC, parser bounds, exclusive lock, shutdown')


def runtime_config(arch):
    binary = ROOT / f'build/{arch}/camera_ctl'
    command = [str(binary)]
    if arch == 'arm':
        command = ['qemu-arm', '-L', str(ROOT / 'rootfs')] + command
    before = hashlib.sha256(binary.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        config, deploy = d / 'camera.conf', d / 'deploy.json'
        config.write_text('fps=30\n')
        settings = json.loads((ROOT / 'deploy.json').read_text())
        for ip in ['192.168.50.21', '192.168.50.22']:
            settings['network']['ip'] = ip
            deploy.write_text(json.dumps(settings))
            subprocess.run(command + ['-c', str(config), 'apply-deploy', str(deploy)], check=True, stdout=subprocess.PIPE)
            actual = subprocess.check_output(command + ['-c', str(config), 'get', 'ip'], text=True).strip()
            assert actual == ip
        original = config.read_bytes()
        for bad in ['{"network":{"ip":"1.2.3.4"}}', '{"network":{"ip":"1.2.3.4","ip":"5.6.7.8"}}', '{broken']:
            deploy.write_text(bad)
            result = subprocess.run(command + ['-c', str(config), 'apply-deploy', str(deploy)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert result.returncode and config.read_bytes() == original
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == before
    print(f'PASS runtime config {arch}: edit deploy.json, apply .21 -> .22 without compilation; reject invalid JSON without changing config')


def decoder_test(codec):
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg required for end-to-end decoder verification')
    with tempfile.TemporaryDirectory(prefix='cam-decode-') as d:
        d = Path(d)
        fixture = d / ('frame.' + codec)
        encoder = 'libx264' if codec == 'h264' else 'libx265'
        options = ['-x265-params', 'pools=1:frame-threads=1:log-level=error'] if codec == 'h265' else []
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=30', '-frames:v', '1',
                        '-c:v', encoder, '-preset', 'ultrafast', '-tune', 'zerolatency', *options,
                        '-f', 'hevc' if codec == 'h265' else 'h264', str(fixture)], check=True, timeout=20, stderr=subprocess.PIPE)
        p = port()
        config = d / 'camera.conf'
        config.write_text(f'rtsp_port={p}\ncodec={codec}\n')
        with (d / 'service.log').open('wb') as log:
            proc = subprocess.Popen([str(ROOT / 'build/host/camera_service'), '-c', str(config), '-s', str(d / 'control.sock'), '--fixture', str(fixture)], stderr=log)
            try:
                deadline = time.monotonic() + 10
                while not (d / 'control.sock').exists():
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(.02)
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-rtsp_transport', 'tcp', '-i', f'rtsp://127.0.0.1:{p}/live',
                                '-frames:v', '5', '-f', 'null', '-'], check=True, timeout=20, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
    print(f'PASS ffmpeg decode {codec}: receive/decode five RTSP frames from synthetic 320x240 fixture')


if __name__ == '__main__':
    os.chdir(ROOT)
    for architecture in ['host', 'arm']:
        runtime_config(architecture)
        for video_codec in ['h264', 'h265']:
            exercise(architecture, video_codec)
    for video_codec in ['h264', 'h265']:
        decoder_test(video_codec)
