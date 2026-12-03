#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Telnet-only probe and isolated application deployment.

No networking occurs unless the user invokes a subcommand. This tool never
erases raw MTD, changes U-Boot, resets accounts or programs a mounted rootfs.
"""
import argparse
import base64
import hashlib
import ipaddress
import io
import json
import os
from pathlib import Path
import re
import shlex
import socket
import tarfile
import time
import uuid
from flash_geometry import PROBE_COMMAND, parse_probe, refuse_mounted_volume, ubifs_geometry, validate_volume_image

ROOT = Path(__file__).resolve().parents[1]
IAC, WILL, WONT, DO, DONT, SB, SE = 255, 251, 252, 253, 254, 250, 240


class Telnet:
    def __init__(self, host, port, username, password, interface=None):
        self.password_authenticated = False
        if interface:
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', interface):
                raise ValueError('invalid bound network interface')
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b'\0')
                self.sock.settimeout(8)
                self.sock.connect((host, port))
            except Exception:
                self.sock.close()
                raise
        else:
            self.sock = socket.create_connection((host, port), timeout=8)
        self.sock.settimeout(1)
        self.state = 'data'
        self.command = 0
        self.buf = b''
        greeting = self.until(rb'(?im)(?:login:|username:|[#\$] ?$)', 10)
        if re.search(rb'(?i)(?:login:|username:)', greeting):
            self.sock.sendall(username.encode() + b'\r\n')
            answer = self.until(rb'(?im)(?:password:|[#\$] ?$)', 10)
            if re.search(rb'(?i)password:', answer):
                self.sock.sendall(password.encode() + b'\r\n')
                result = self.until(rb'(?im)(?:login incorrect|login:|[#\$] ?$)', 10)
                if re.search(rb'(?i)(?:login incorrect|login:)', result):
                    raise RuntimeError('Telnet authentication failed; set CAM_TELNET_PASSWORD locally')
                self.password_authenticated = True

    def feed(self, raw):
        output = bytearray()
        for byte in raw:
            if self.state == 'data':
                if byte == IAC:
                    self.state = 'iac'
                else:
                    output.append(byte)
            elif self.state == 'iac':
                if byte == IAC:
                    output.append(IAC)
                    self.state = 'data'
                elif byte in (WILL, WONT, DO, DONT):
                    self.command = byte
                    self.state = 'option'
                elif byte == SB:
                    self.state = 'sub'
                else:
                    self.state = 'data'
            elif self.state == 'option':
                if self.command in (WILL, DO):
                    self.sock.sendall(bytes((IAC, DONT if self.command == WILL else WONT, byte)))
                self.state = 'data'
            elif self.state == 'sub':
                if byte == IAC:
                    self.state = 'sub_iac'
            elif self.state == 'sub_iac':
                self.state = 'data' if byte == SE else 'sub'
        return bytes(output)

    def until(self, pattern, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            match = re.search(pattern, self.buf)
            if match:
                data, self.buf = self.buf[:match.end()], self.buf[match.end():]
                return data
            try:
                raw = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not raw:
                raise RuntimeError('Telnet connection closed')
            self.buf += self.feed(raw)
            if len(self.buf) > 4 * 1024 * 1024:
                raise RuntimeError('Telnet response exceeds bound')
        raise TimeoutError('Telnet response timed out')

    def run(self, command, timeout=30):
        token = uuid.uuid4().hex
        begin, end = '__CAM_BEGIN_' + token, '__CAM_END_' + token
        wrapped = f"printf '\\n{begin}\\n'; (\n{command}\n); cam_rc=$?; printf '\\n{end}:%s\\n' \"$cam_rc\"\n"
        self.sock.settimeout(10)
        self.sock.sendall(wrapped.encode())
        self.sock.settimeout(1)
        data = self.until(('(?m)^' + end + r':\d+\r?$').encode(), timeout)
        clean = data.replace(b'\r', b'')
        marker = ('\n' + begin + '\n').encode()
        if marker not in clean:
            raise RuntimeError('shell response framing failed')
        clean = clean.split(marker, 1)[1]
        body, code = clean.rsplit(('\n' + end + ':').encode(), 1)
        if int(code.strip()):
            raise RuntimeError(f'remote command failed ({int(code.strip())}): ' + body.decode(errors='replace')[-2000:])
        return body.decode(errors='replace')

    def close(self):
        self.sock.close()


def factory_password():
    # Kept in the private input. Never print, serialize or commit credentials.
    if 'CAM_TELNET_PASSWORD' in os.environ:
        return os.environ['CAM_TELNET_PASSWORD']
    source = ROOT / 'rootfs/etc/init.d/S90autorun'
    if source.exists():
        match = re.search(r'echo\s+root:([^\s]+)\s*\|\s*chpasswd', source.read_text())
        if match:
            return match[1]
    raise SystemExit('Set CAM_TELNET_PASSWORD in the local environment')


def upload_bytes(t, payload, destination):
    """Bound target shell memory and canonical PTY line lengths."""
    target = shlex.quote(destination)
    t.run(': > ' + target)
    t.run('stty -echo')
    try:
        for start in range(0, len(payload), 49152):
            token = '__CAM_EOF_' + uuid.uuid4().hex
            encoded = base64.encodebytes(payload[start:start + 49152]).decode()
            t.run('base64 -d >> ' + target + " <<'" + token + "'\n" + encoded + token, timeout=60)
    finally:
        t.run('stty echo')
    if t.run('sha256sum ' + target).split()[0] != hashlib.sha256(payload).hexdigest():
        raise RuntimeError('uploaded file SHA256 mismatch')


def probe(t, args):
    commands = {
        'kernel': 'uname -a; cat /proc/cmdline',
        'mtd': 'cat /proc/mtd; for p in /sys/class/mtd/mtd[0-9]*; do case "$p" in *ro) continue;; esac; [ -r "$p/size" ] || continue; echo "$p"; for f in name type size erasesize writesize oobsize; do echo "$f=$(cat "$p/$f")"; done; done',
        'mounts': 'cat /proc/mounts; df -k; ls -l /dev/ubi* 2>/dev/null || true',
        'ubi': 'command -v ubinfo >/dev/null && ubinfo -a || true',
        'network': 'ifconfig eth0; route -n',
        'memory': 'cat /proc/meminfo; cat /proc/modules',
        'time_support': 'ls -l /sys/class/ptp /dev/ptp* /dev/watchdog* 2>/dev/null || true',
        'tools': 'for t in base64 sha256sum ubiupdatevol ubiformat nanddump nandwrite flash_erase pivot_root wget; do command -v "$t" || true; done',
    }
    evidence = {'host': args.host, 'telnet_port': args.port, 'read_only': True,
                'factory_configuration_modified': False, 'evidence': {k: t.run(v) for k, v in commands.items()}}
    evidence['flash_profile'] = parse_probe(t.run(PROBE_COMMAND))
    dest = ROOT / 'build/board/target.json'
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest.write_text(json.dumps(evidence, indent=2) + '\n')
    dest.chmod(0o600)
    print(dest)


def deploy(t, args):
    path = Path(args.archive).resolve()
    data = path.read_bytes()
    if len(data) > 8 * 1024 * 1024:
        raise SystemExit('application bundle exceeds 8 MiB transfer bound')
    allowed = {'bin', 'camera.conf', 'deploy.json', 'board-run.sh', 'telnet-install-app.sh', 'configure-runtime.sh', 'BRINGUP.md'}
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        total = 0
        for entry in archive:
            total += entry.size
            if total > 16 * 1024 * 1024 or entry.size > 8 * 1024 * 1024:
                raise SystemExit('expanded application archive exceeds transfer budget')
            pieces = [x for x in entry.name.split('/') if x not in ('', '.')]
            if entry.name.startswith('/') or '..' in pieces or (pieces and pieces[0] not in allowed) or not (entry.isfile() or entry.isdir()):
                raise SystemExit('unsafe application archive; factory files must not be overwritten')
    local_sha = hashlib.sha256(data).hexdigest()
    dest = '/tmp/cam-dev1-upload'
    required_kib = (len(data) + total + 1023) // 1024 + 4096
    available = int(t.run("awk '/MemAvailable:/ {print $2}' /proc/meminfo").strip())
    if available < required_kib:
        raise SystemExit('insufficient RAM for application staging')
    # The factory /tmp may be on persistent flash. Prove our staging directory
    # is RAM-backed instead of relying on its name or on the new rootfs layout.
    t.run('set -e; mkdir -p '+dest+"; if awk '$2==\""+dest+"\" {found=1} END{exit !found}' /proc/mounts; then "
          "awk '$2==\""+dest+"\" && $3==\"tmpfs\" {found=1} END{exit !found}' /proc/mounts; "
          'else mount -t tmpfs -o size=28m,mode=0700 tmpfs '+dest+'; fi; command -v base64; command -v sha256sum')
    upload_bytes(t, data, dest + '/app.tar.gz')
    remote_sha = t.run('sha256sum ' + dest + '/app.tar.gz').split()[0]
    if remote_sha != local_sha:
        raise RuntimeError('uploaded image SHA256 mismatch; nothing installed')
    t.run(f'mkdir -p {dest}/app; tar -xzf {dest}/app.tar.gz -C {dest}/app')
    # Send the CURRENT external JSON separately. Changing it requires neither
    # rebuilding nor repacking the application archive.
    encoded_config = base64.b64encode(Path(args.config).read_bytes()).decode()
    t.run("printf '%s' " + shlex.quote(encoded_config) + ' | base64 -d > ' + dest + '/app/deploy.json')
    print('Verified application staged in ' + dest + '/app; factory files unchanged')
    if args.destination:
        if not re.fullmatch(r'/[A-Za-z0-9/_.-]+', args.destination):
            raise SystemExit('invalid persistent destination')
        result = t.run('sh ' + dest + '/app/telnet-install-app.sh ' + shlex.quote(args.destination) + ' 0.1.0-dev5')
        print(result)


def flash_rootfs(t, args):
    path = Path(args.image).resolve()
    data = path.read_bytes()
    if len(data) > 16 * 1024 * 1024 or data[:4] != bytes.fromhex('31181006'):
        raise SystemExit('expected a UBIFS volume image of at most 16 MiB')
    if not re.fullmatch(r'/dev/ubi\d+_\d+', args.volume):
        raise SystemExit('explicit /dev/ubiN_M required; partition numbers are never inferred')
    try:
        ubifs_geometry(data)
        # Check the concrete current target before allocating RAM or uploading.
        # The board-side validator repeats these checks immediately before write.
        profile = parse_probe(t.run(PROBE_COMMAND))
        geometry, volume, image = validate_volume_image(data, profile, args.volume)
        refuse_mounted_volume(args.volume, volume['name'], t.run('cat /proc/mounts'), t.run('cat /proc/cmdline'))
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error)) from error
    print(f"MTD/UBI preflight: {geometry['mtd_device']}, page {geometry['page_bytes']}, "
          f"erase {geometry['erase_bytes']}, min I/O {geometry['min_io_bytes']}, "
          f"LEB {geometry['ubi_leb_bytes']}; image {image['leb_count']} LEBs")
    required_kib = (len(data)+1023)//1024 + 4096
    available = int(t.run("awk '/MemAvailable:/ {print $2}' /proc/meminfo").strip())
    if available < required_kib:
        raise SystemExit('insufficient RAM for a safe staging buffer')
    dest = '/run/cam-rootfs-flash'
    t.run('mkdir -p '+dest+"; awk '$2==\""+dest+"\" && $3==\"tmpfs\" {found=1} END{exit !found}' /proc/mounts || mount -t tmpfs -o size=20m,mode=0700 tmpfs "+dest)
    t.run('command -v base64; command -v sha256sum; command -v ubiupdatevol')
    for name, payload in [('rootfs.ubifs', data), ('flash.sh', (ROOT / 'scripts/telnet-flash-rootfs.sh').read_bytes())]:
        upload_bytes(t, payload, dest + '/' + name)
    expected = hashlib.sha256(data).hexdigest()
    command = 'sh '+dest+'/flash.sh '+dest+'/rootfs.ubifs '+shlex.quote(args.volume)+' '+expected
    # First obtain the concrete checked target/capacity/hash. --write only runs
    # after the same on-device validator has rejected all live mounts.
    print(t.run(command))
    if args.write:
        print(t.run(command+' --write', timeout=180))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'deploy.json'))
    parser.add_argument('--host', default=None)
    parser.add_argument('--port', default=None, type=int)
    parser.add_argument('--user', default='root')
    sub = parser.add_subparsers(dest='operation', required=True)
    sub.add_parser('probe', help='read-only board evidence, no persistent writes')
    p = sub.add_parser('deploy', help='stage an application through the Telnet connection')
    p.add_argument('archive')
    p.add_argument('--destination', help='existing mounted persistent directory; install under camera/releases only')
    p = sub.add_parser('flash-rootfs', help='validate/program an explicit UNMOUNTED UBI volume through Telnet')
    p.add_argument('image')
    p.add_argument('--volume', required=True)
    p.add_argument('--write', action='store_true')
    args = parser.parse_args()
    settings = json.loads(Path(args.config).read_text())
    ipaddress.IPv4Address(settings['network']['ip'])
    ipaddress.IPv4Network('0.0.0.0/' + settings['network']['netmask'])
    args.host = args.host or settings['target']['factory_ip']
    args.port = args.port or settings['target']['telnet_port']
    session = Telnet(args.host, args.port, args.user, factory_password())
    try:
        {'probe': probe, 'deploy': deploy, 'flash-rootfs': flash_rootfs}[args.operation](session, args)
    finally:
        session.close()


if __name__ == '__main__':
    main()
