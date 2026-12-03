#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Camera runtime controls over RTSP (Python standard library, Linux/Windows)."""
import argparse
import json
import os
import socket
import sys
import urllib.parse


class ControlError(Exception):
    pass


def exchange(url, method, body, timeout=5, token=None):
    target = urllib.parse.urlsplit(url)
    if target.scheme != 'rtsp' or not target.hostname or target.username or target.password:
        raise ControlError('expected rtsp://host[:port]/live without embedded credentials')
    if target.path not in ('/live', '/live/') or target.query or target.fragment:
        raise ControlError('control endpoint must be /live')
    payload = body.encode('utf-8')
    if len(payload) > 1024:
        raise ControlError('request exceeds 1024 bytes')
    headers = [f'{method} {url} RTSP/1.0', 'CSeq: 1',
               'Content-Type: text/parameters', f'Content-Length: {len(payload)}']
    if token:
        if '\r' in token or '\n' in token:
            raise ControlError('invalid token')
        headers.append('Authorization: Bearer ' + token)
    request = ('\r\n'.join(headers) + '\r\n\r\n').encode('ascii') + payload
    with socket.create_connection((target.hostname, target.port or 554), timeout) as sock:
        sock.settimeout(timeout)
        # Never retry a write: a timeout can occur after the device applied it.
        sock.sendall(request)
        received = bytearray()
        while b'\r\n\r\n' not in received:
            data = sock.recv(4096)
            if not data:
                raise ControlError('connection closed before response')
            received.extend(data)
            if len(received) > 65536:
                raise ControlError('response headers too large')
        raw, remaining = bytes(received).split(b'\r\n\r\n', 1)
        lines = raw.decode('ascii').split('\r\n')
        version, code, _ = lines[0].split(' ', 2)
        if version != 'RTSP/1.0':
            raise ControlError('unexpected response protocol')
        fields = {}
        for line in lines[1:]:
            key, value = line.split(':', 1)
            key = key.lower()
            if key in fields:
                raise ControlError('duplicate response header')
            fields[key] = value.strip()
        if fields.get('cseq') != '1':
            raise ControlError('response CSeq mismatch')
        length = int(fields.get('content-length', '0'))
        if length < 0 or length > 65536:
            raise ControlError('invalid response length')
        while len(remaining) < length:
            data = sock.recv(min(4096, length - len(remaining)))
            if not data:
                raise ControlError('connection closed during response')
            remaining += data
        try:
            result = json.loads(remaining[:length].decode('utf-8')) if length else {}
        except (ValueError, UnicodeError):
            raise ControlError(f'RTSP {code}: invalid JSON response') from None
        if int(code) != 200:
            raise ControlError(f'RTSP {code}: {json.dumps(result, ensure_ascii=False)}')
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', help='rtsp://192.168.50.22:554/live')
    parser.add_argument('--timeout', type=float, default=5)
    parser.add_argument('--token-file', help='private file containing control token (otherwise CAMERA_CONTROL_TOKEN)')
    commands = parser.add_subparsers(dest='command', required=True)
    get = commands.add_parser('get')
    get.add_argument('queries', nargs='*', default=['status', 'config', 'capabilities'])
    get.add_argument('--after-seq', type=int, default=0, help='frames pagination: exclusive sequence cursor')
    get.add_argument('--limit', type=int, default=16, help='frames pagination: 1..64 entries')
    setter = commands.add_parser('set')
    setter.add_argument('fields', nargs='+', metavar='KEY=VALUE')
    action = commands.add_parser('action')
    action.add_argument('name', choices=['restart', 'reload', 'idr', 'snapshot', 'raw'])
    args = parser.parse_args()
    try:
        if args.command == 'get':
            if any(not q.isidentifier() for q in args.queries):
                raise ControlError('invalid query')
            if args.after_seq < 0 or args.after_seq > 18446744073709551615 or not 1 <= args.limit <= 64:
                raise ControlError('invalid frames pagination')
            if (args.after_seq or args.limit != 16) and 'frames' not in args.queries:
                raise ControlError('frames pagination requires frames query')
            method, body = 'GET_PARAMETER', ''.join(
                (f'frames: {args.after_seq},{args.limit}' if q == 'frames' else q) + '\r\n'
                for q in args.queries)
        elif args.command == 'action':
            method, body = 'SET_PARAMETER', f'action: {args.name}\r\n'
        else:
            values = {}
            for field in args.fields:
                key, value = field.split('=', 1)
                if not key.isidentifier() or key in values or any(c in value for c in '\r\n\0'):
                    raise ControlError('invalid or duplicate field')
                values[key] = value
            method, body = 'SET_PARAMETER', ''.join(f'{k}: {v}\r\n' for k, v in values.items())
        token = os.environ.get('CAMERA_CONTROL_TOKEN')
        if args.token_file:
            with open(args.token_file, encoding='ascii') as source:
                token = source.read(257).strip()
            if len(token) > 256:
                raise ControlError('token too long')
        print(json.dumps(exchange(args.url, method, body, args.timeout, token), ensure_ascii=False))
        return 0
    except (ControlError, OSError, ValueError, UnicodeError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
