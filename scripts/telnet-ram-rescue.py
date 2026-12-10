#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Stage and authenticate an independent RAM maintenance root over Telnet.

No Flash is programmed. Entering the RAM root re-executes BusyBox init and
briefly disconnects old sessions; it does not reboot the kernel. This protects
the maintenance transport during programming, not against a future kernel's
early boot failure.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import tarfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
REMOTE = '/run/cam-live-rescue'
SPEC = importlib.util.spec_from_file_location('camera_telnet', ROOT / 'scripts/telnet-deploy.py')
TELNET = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TELNET)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_bundle(factory_root, out, busybox=None):
    shadow = (factory_root / 'etc/shadow').read_text().splitlines()
    hashes = [line.split(':')[1] for line in shadow if line.startswith('root:') and ':' in line]
    passwd = [line.split(':') for line in (factory_root / 'etc/passwd').read_text().splitlines()
              if line.startswith('root:')]
    if (len(hashes) != 1 or not hashes[0] or hashes[0][0] in ('!', '*') or len(passwd) != 1 or
            len(passwd[0]) != 7 or passwd[0][2] != '0' or passwd[0][6] != '/bin/sh'):
        raise ValueError('a usable private root credential and UID 0 /bin/sh account are required')
    binary = Path(busybox) if busybox is not None else ROOT / 'build/rescue-busybox/busybox'
    if not binary.is_file():
        raise RuntimeError('run scripts/build-rescue-busybox.sh first')
    if b'INTERP' in subprocess.check_output(['readelf', '-l', str(binary)]):
        raise RuntimeError('rescue BusyBox must be static')
    applets = subprocess.check_output(['qemu-arm', str(binary), '--list'], text=True).split()
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)
    root = out / 'root'
    if root.exists():
        shutil.rmtree(root)
    for name in ['bin', 'sbin', 'etc', 'proc', 'sys', 'dev/pts', 'run', 'tmp',
                 'root', 'images', 'oldroot', 'system']:
        (root / name).mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, root / 'bin/busybox')
    for name in applets:
        if name != 'busybox':
            (root / 'bin' / name).symlink_to('busybox')
    (root / 'sbin/init').symlink_to('../bin/busybox')
    accounts = {}
    for name in ['passwd', 'shadow', 'group']:
        source = factory_root / 'etc' / name
        if not source.is_file() or source.is_symlink():
            raise RuntimeError('verified regular factory account input required: ' + name)
        shutil.copy2(source, root / 'etc' / name)
        accounts[name] = sha(source)
    (root / 'etc/shadow').chmod(0o600)
    (root / 'etc/camera-rescue-mode').write_text('camera RAM rescue\n')
    source = ROOT / 'board/hi3516cv610/rescue'
    shutil.copy2(source / 'inittab', root / 'etc/inittab')
    for name in ['rescue-start', 'rescue-telnet', 'rescue-enter', 'rescue-unmount-oldroot']:
        shutil.copy2(source / name, root / 'sbin' / name)
        (root / 'sbin' / name).chmod(0o755)
    bundle = out / 'rescue.tar.gz'
    with tarfile.open(bundle, 'w:gz') as archive:
        archive.add(root, arcname='.')
    bundle.chmod(0o600)
    receipt = {'busybox_sha256': sha(binary), 'bundle_sha256': sha(bundle),
               'bundle_bytes': bundle.stat().st_size, 'account_sha256': accounts,
               'unpacked_bytes': sum(p.stat().st_size for p in root.rglob('*')
                                     if p.is_file() and not p.is_symlink())}
    (out / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return bundle, receipt


def upload(t, source, destination):
    # Canonical PTYs have per-line limits. Bound each here-document and encode
    # into 76-byte lines instead of placing a large payload on one printf line.
    payload = source.read_bytes()
    t.run(': > ' + destination)
    t.run('stty -echo')
    try:
        for start in range(0, len(payload), 49152):
            token = '__RAM_' + uuid.uuid4().hex
            encoded = base64.encodebytes(payload[start:start + 49152]).decode()
            t.run('base64 -d >> ' + destination + " <<'" + token + "'\n" + encoded + token)
    finally:
        t.run('stty echo')
    if t.run('sha256sum ' + destination).split()[0] != sha(source):
        raise RuntimeError('RAM upload SHA256 mismatch')


def stage(t, bundle, receipt):
    available = int(t.run("awk '/MemAvailable:/ {print $2}' /proc/meminfo").strip())
    if available < (receipt['unpacked_bytes'] + receipt['bundle_bytes']) // 1024 + 4096:
        raise RuntimeError('insufficient RAM for independent rescue')
    t.run('set -e; [ ! -e ' + REMOTE + ' ]; mkdir -m 700 ' + REMOTE +
          '; mount -t tmpfs -o size=20m,mode=0700 tmpfs ' + REMOTE)
    upload(t, bundle, REMOTE + '/rescue.tar.gz')
    t.run('set -e; gzip -dc ' + REMOTE + '/rescue.tar.gz > ' + REMOTE + '/rescue.tar; '
          'tar -xf ' + REMOTE + '/rescue.tar -C ' + REMOTE + '; rm ' + REMOTE + '/rescue.tar'
          '; mount --bind /proc ' + REMOTE + '/proc; mount --bind /sys ' + REMOTE +
          '/sys; mount --bind /dev ' + REMOTE + '/dev; mount --bind /dev/pts ' +
          REMOTE + '/dev/pts; mount -t tmpfs -o size=4m,mode=0755 tmpfs ' + REMOTE + '/run')
    if t.run('chroot ' + REMOTE + ' /bin/busybox sha256sum /bin/busybox').split()[0] != receipt['busybox_sha256']:
        raise RuntimeError('RAM BusyBox identity mismatch')
    t.run('nohup chroot ' + REMOTE + ' /bin/busybox telnetd -F -p 2323 -l /bin/login ' +
          '</dev/null >' + REMOTE + '/stage-telnet.log 2>&1 & echo $! >' + REMOTE + '/stage-telnet.pid')


def inspect(t, expected, require_pid1=False):
    binary = t.run('sha256sum /bin/busybox').split()[0]
    marker = t.run('cat /etc/camera-rescue-mode').strip()
    if binary != expected or marker != 'camera RAM rescue':
        raise RuntimeError('not connected to the expected RAM rescue')
    if require_pid1 and t.run('sha256sum /proc/1/exe').split()[0] != expected:
        raise RuntimeError('PID 1 has not re-executed the RAM init')
    return {'authenticated': True, 'busybox_sha256': binary,
            'proof': t.run('id; pwd; cat /proc/self/maps; cat /proc/mounts; cat /proc/meminfo')}


def planned_shutdown(t, root='/newroot'):
    """Best-effort durable request before stopping the old-root recorder.

    An acknowledgement records an observed maintenance request, never the cause
    of a later reset. Older firmware and failed logging must remain maintainable.
    This command does not stop processes or touch watchdog ownership.
    """
    if not root.startswith('/') or '\x00' in root:
        raise ValueError('an absolute target root is required')
    executable = shlex.quote(root.rstrip('/') + '/usr/bin/camera_diagnostics')
    request = shlex.quote('/usr/bin/camera_diagnostics event PLANNED_FIRMWARE_UPGRADE_REQUEST && '
                          '/usr/bin/camera_diagnostics shutdown')
    command = (
        f'if [ ! -x {executable} ]; then echo CAM_PLANNED_UNSUPPORTED; '
        f'elif timeout 3 chroot {shlex.quote(root)} /bin/sh -c {request}; '
        'then echo CAM_PLANNED_ACK; '
        'else echo CAM_PLANNED_WARNING:$?; fi'
    )
    try:
        output = t.run(command, timeout=5)
        marker = output.strip().splitlines()[-1] if output.strip() else ''
        status = {'CAM_PLANNED_ACK': 'acknowledged',
                  'CAM_PLANNED_UNSUPPORTED': 'unsupported'}.get(marker, 'warning')
        return {'status': status, 'request_only': True, 'output': output[-2048:]}
    except (OSError, RuntimeError, TimeoutError) as error:
        return {'status': 'warning', 'request_only': True, 'error': str(error)[-2048:]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.168.1.168')
    parser.add_argument('--port', type=int, default=23)
    parser.add_argument('--output', type=Path, default=ROOT / 'build/ram-rescue')
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ['build', 'stage']:
        command = sub.add_parser(name)
        command.add_argument('--factory-root', type=Path, required=True)
    sub.add_parser('status')
    sub.add_parser('enter')
    sub.add_parser('unmount-oldroot')
    command = sub.add_parser('planned-shutdown', help='best-effort durable maintenance request before stopping the recorder')
    command.add_argument('--root', default='/newroot', help='root visible to this Telnet session; use / for the normal login')
    args = parser.parse_args()
    if args.action == 'planned-shutdown':
        t = TELNET.Telnet(args.host, args.port, 'root', TELNET.factory_password())
        try:
            print(json.dumps(planned_shutdown(t, args.root)))
        finally:
            t.close()
        return
    maintenance = {}
    if args.action in ['build', 'stage']:
        bundle, receipt = build_bundle(args.factory_root.resolve(), args.output)
        if args.action == 'build':
            print(bundle)
            return
    else:
        receipt = json.loads((args.output / 'receipt.json').read_text())
    password = TELNET.factory_password()
    if args.action == 'stage':
        t = TELNET.Telnet(args.host, args.port, 'root', password)
        try:
            stage(t, bundle, receipt)
        finally:
            t.close()
        port = 2323
    elif args.action == 'enter':
        check = TELNET.Telnet(args.host, 2323, 'root', password)
        try:
            inspect(check, receipt['busybox_sha256'])
        finally:
            check.close()
        t = TELNET.Telnet(args.host, args.port, 'root', password)
        try:
            maintenance['planned_shutdown'] = planned_shutdown(t, '/')
            if t.run('pidof camera_service || true').strip():
                raise RuntimeError('stop the camera service gracefully before takeover')
            t.run('nohup ' + REMOTE + '/bin/busybox sh ' + REMOTE +
                  '/sbin/rescue-enter ' + REMOTE + ' </dev/null >' + REMOTE + '/enter.log 2>&1 &')
        finally:
            t.close()
        port = 2323
    else:
        port = args.port
    deadline = time.monotonic() + 45
    while True:
        try:
            t = TELNET.Telnet(args.host, port, 'root', password)
            try:
                report = inspect(t, receipt['busybox_sha256'], args.action in ['enter', 'unmount-oldroot'])
                report.update(maintenance)
                if args.action == 'unmount-oldroot':
                    report['planned_shutdown'] = planned_shutdown(t, '/oldroot')
                    report['unmount'] = t.run('/sbin/rescue-unmount-oldroot')
                    report['mounts_after'] = t.run('cat /proc/mounts')
            finally:
                t.close()
            break
        except (OSError, RuntimeError, TimeoutError):
            if args.action != 'enter' or time.monotonic() >= deadline:
                raise
            time.sleep(1)
    (args.output / (args.action + '-report.json')).write_text(json.dumps(report, indent=2) + '\n')
    print('Authenticated independent RAM rescue verified on port', port)


if __name__ == '__main__':
    main()
