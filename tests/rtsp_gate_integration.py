#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify independent RTSP random-access admission over real TCP/UDP sockets.

NAL payloads are framing fixtures; decoder compatibility is checked separately
against complete streams and on the target camera.
"""
from collections import deque
from pathlib import Path
import re
import select
import socket
import struct
import subprocess
import tempfile
import time

from integration import ROOT, port


class Client:
    def __init__(self, server_port, transport):
        self.control = socket.create_connection(('127.0.0.1', server_port), timeout=3)
        self.control.settimeout(3)
        self.base = f'rtsp://127.0.0.1:{server_port}/live'
        self.sequence, self.session, self.buffer = 0, None, b''
        self.pending, self.media = deque(), []
        self.transport = transport
        if transport == 'udp':
            for _ in range(20):
                a, b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    a.bind(('127.0.0.1', 0))
                    number = a.getsockname()[1]
                    if number == 65535:
                        raise OSError('no consecutive RTCP port')
                    b.bind(('127.0.0.1', number + 1))
                    self.media = [a, b]
                    break
                except OSError:
                    a.close()
                    b.close()
            assert self.media

    def _fill(self, count):
        while len(self.buffer) < count:
            data = self.control.recv(8192)
            assert data
            self.buffer += data

    def _interleaved(self):
        self._fill(4)
        assert self.buffer[0] == 36
        length = struct.unpack('!H', self.buffer[2:4])[0]
        self._fill(length + 4)
        packet = self.buffer[1], self.buffer[4:length + 4]
        self.buffer = self.buffer[length + 4:]
        return packet

    def request(self, method, extra='', track=False):
        self.sequence += 1
        text = f'{method} {self.base}{"/trackID=0" if track else ""} RTSP/1.0\r\nCSeq: {self.sequence}\r\n'
        if self.session:
            text += f'Session: {self.session}\r\n'
        self.control.sendall((text + extra + '\r\n').encode())
        self._fill(1)
        while self.buffer.startswith(b'$'):
            self.pending.append(self._interleaved())
            self._fill(1)
        while b'\r\n\r\n' not in self.buffer:
            self._fill(len(self.buffer) + 1)
        header, self.buffer = self.buffer.split(b'\r\n\r\n', 1)
        assert header.startswith(b'RTSP/1.0 200 OK'), header
        length = int(re.search(rb'Content-Length: (\d+)', header)[1])
        self._fill(length)
        self.buffer = self.buffer[length:]
        session = re.search(rb'Session: ([^;\r]+)', header)
        if session:
            self.session = session[1].decode()

    def play(self):
        if self.transport == 'tcp':
            extra = 'Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n'
        else:
            number = self.media[0].getsockname()[1]
            extra = f'Transport: RTP/AVP;unicast;client_port={number}-{number + 1}\r\n'
        self.request('SETUP', extra, True)
        self.request('PLAY')

    def packet(self, timeout=3):
        if self.pending:
            return self.pending.popleft()
        if self.transport == 'tcp':
            if not self.buffer and not select.select([self.control], [], [], timeout)[0]:
                return None
            return self._interleaved()
        ready = select.select(self.media, [], [], timeout)[0]
        if not ready:
            return None
        chosen = ready[0]
        return self.media.index(chosen), chosen.recv(2048)

    def access_unit(self):
        packets = []
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            packet = self.packet()
            assert packet is not None
            channel, payload = packet
            if channel == 0:
                packets.append(payload)
                if payload[1] & 128:
                    return packets
        raise AssertionError('missing access-unit marker')

    def quiet(self):
        # No RTP or SR/SDES may be sent while this client awaits a key AU.
        assert self.packet(.10) is None

    def drain_reports(self):
        while True:
            packet = self.packet(.03)
            if packet is None:
                return
            assert packet[0] == 1 and packet[1][1] == 200

    def close(self):
        self.control.close()
        for stream in self.media:
            stream.close()


def exercise(architecture, codec, transport):
    prefix = [] if architecture == 'host' else ['qemu-arm', '-L', str(ROOT / 'rootfs')]
    binary = ROOT / f'build/{architecture}/rtsp_gate_server'
    server_port = port()
    clients = []
    with tempfile.TemporaryDirectory(prefix='cam-rtsp-gate-') as temporary:
        with (Path(temporary) / 'stderr').open('wb') as log:
            proc = subprocess.Popen(prefix + [str(binary), str(server_port), codec],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
            try:
                assert select.select([proc.stdout], [], [], 5)[0]
                assert proc.stdout.readline().strip() == 'READY'

                def command(value):
                    proc.stdin.write(value + '\n')
                    proc.stdin.flush()
                    assert select.select([proc.stdout], [], [], 3)[0]
                    return proc.stdout.readline().strip()

                def frame(value):
                    assert command(value) == f'FRAME {value}'

                first = Client(server_port, transport)
                clients.append(first)
                first.play()
                assert command('D') == 'IDR 1'
                frame('P')
                first.quiet()
                frame('S')
                first.quiet()
                frame('I')
                key = first.access_unit()
                types = [((p[12] >> 1) & 63) if codec == 'h265' else p[12] & 31 for p in key]
                assert types == ([32, 33, 34, 19] if codec == 'h265' else [7, 8, 5])
                first.drain_reports()
                first.request('GET_PARAMETER')  # Keepalive preserves active RTP admission.

                second = Client(server_port, transport)
                clients.append(second)
                second.play()
                assert command('D') == 'IDR 1'
                frame('P')
                predicted = first.access_unit()
                assert len(predicted) == 1
                assert struct.unpack('!I', predicted[0][4:8])[0] == 12000
                second.quiet()
                frame('S')
                first.access_unit()  # An existing client is not gated anew.
                second.quiet()
                frame('C' if codec == 'h265' else 'I')
                first.access_unit()
                admitted = second.access_unit()
                last_type = (admitted[-1][12] >> 1) & 63 if codec == 'h265' else admitted[-1][12] & 31
                assert last_type == (21 if codec == 'h265' else 5)
                second.drain_reports()

                # A resumed client must reacquire independently as well.
                second.request('PAUSE')
                frame('P')
                first.access_unit()
                second.quiet()
                second.request('PLAY')
                assert command('D') == 'IDR 1'
                frame('P')
                first.access_unit()
                second.quiet()
                frame('B' if codec == 'h265' else 'I')
                first.access_unit()
                resumed = second.access_unit()
                last_type = (resumed[-1][12] >> 1) & 63 if codec == 'h265' else resumed[-1][12] & 31
                assert last_type == (16 if codec == 'h265' else 5)
            finally:
                for client in clients:
                    client.close()
                if proc.poll() is None:
                    proc.stdin.close()
                proc.wait(timeout=5)
    print(f'PASS RTSP random-access admission {architecture} {codec} {transport}: '
          'no P/SR before key AU, IDR/CRA/BLA start, independent clients and PLAY resume')


if __name__ == '__main__':
    for architecture in ['host', 'arm']:
        for codec in ['h264', 'h265']:
            for transport in ['tcp', 'udp']:
                exercise(architecture, codec, transport)
