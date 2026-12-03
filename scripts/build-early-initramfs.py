#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build a private authenticated early-rescue initramfs; no target access."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess

ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1796227200


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def archive(root):
    data = bytearray()
    ino = 1
    def add(name, mode, content=b'', major=0, minor=0):
        nonlocal ino
        n = name.encode() + b'\0'
        fields = [ino, mode, 0, 0, 1, EPOCH, len(content), 0, 0, major, minor, len(n), 0]
        data.extend(b'070701' + ''.join(f'{x:08x}' for x in fields).encode() + n)
        data.extend(b'\0' * (-len(data) % 4))
        data.extend(content)
        data.extend(b'\0' * (-len(data) % 4))
        ino += 1
    for p in sorted(root.rglob('*')):
        name = str(p.relative_to(root))
        if p.is_symlink():
            add(name, stat.S_IFLNK | 0o777, os.readlink(p).encode())
        elif p.is_dir():
            add(name, stat.S_IFDIR | stat.S_IMODE(p.stat().st_mode))
        else:
            add(name, stat.S_IFREG | stat.S_IMODE(p.stat().st_mode), p.read_bytes())
    add('dev/console', stat.S_IFCHR | 0o600, major=5, minor=1)
    add('dev/null', stat.S_IFCHR | 0o666, major=1, minor=3)
    add('TRAILER!!!', 0)
    data.extend(b'\0' * (-len(data) % 512))
    return bytes(data)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--busybox-dir', type=Path, default=ROOT / 'build/rescue-busybox')
    p.add_argument('--accounts-dir', type=Path, required=True)
    p.add_argument('--output-dir', type=Path, default=ROOT / 'build/early-initramfs')
    p.add_argument('--cross-compile', default=os.environ.get('CROSS_COMPILE', str(ROOT / 'gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-')))
    args = p.parse_args()
    busybox = args.busybox_dir / 'busybox'
    dynamic = subprocess.check_output(['readelf', '-l', str(busybox)], text=True)
    if 'INTERP' in dynamic:
        p.error('Rescue BusyBox must be static')
    applets = set(subprocess.check_output(['qemu-arm', str(busybox), '--list'], text=True).splitlines())
    required = {'sh', 'init', 'login', 'telnetd', 'ifconfig', 'mount', 'umount', 'chroot', 'grep', 'sleep', 'mkdir', 'chmod', 'sync', 'reboot', 'ubiattach'}
    if required - applets:
        p.error('Missing rescue applets: ' + ','.join(sorted(required - applets)))
    # Reject an absent, locked or empty root password; never print its value.
    shadow = (args.accounts_dir / 'shadow').read_text()
    root_hashes = [line.split(':')[1] for line in shadow.splitlines() if line.startswith('root:')]
    if len(root_hashes) != 1 or not root_hashes[0] or root_hashes[0][0] in ('!', '*'):
        p.error('A usable private root shadow credential is required')
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    tree = output / 'root'
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(mode=0o700)
    for name in ['init', 'etc/inittab', 'sbin/rescue-telnet', 'sbin/real-root-supervise', 'sbin/rescue-diagnostics-shutdown']:
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / 'board/hi3516cv610/rescue' / name, target)
    for name in ['bin', 'sbin', 'usr/sbin', 'dev/pts', 'proc', 'sys', 'run/rescue', 'tmp', 'newroot', 'root']:
        (tree / name).mkdir(parents=True, exist_ok=True)
    shutil.copy2(busybox, tree / 'bin/busybox')
    (tree / 'bin/busybox').chmod(0o755)
    for name in sorted(applets):
        # Put the applet links in /bin, with /bin in every early-script PATH.
        link = tree / 'bin' / name
        if name != 'busybox' and not link.exists():
            link.symlink_to('busybox')
    for name in ['passwd', 'shadow', 'group']:
        shutil.copy2(args.accounts_dir / name, tree / 'etc' / name)
        (tree / 'etc' / name).chmod(0o600 if name == 'shadow' else 0o644)
    (tree / 'etc/securetty').write_text('console\nttyAMA0\n' + ''.join(f'pts/{i}\n' for i in range(64)))
    (tree / 'etc/issue').write_text('Authenticated maintenance environment\n')
    feeder = tree / 'sbin/rescue-watchdog'
    subprocess.run([args.cross_compile + 'gcc', '-std=c11', '-Os', '-static', '-mcpu=cortex-a7', '-mthumb', '-mfloat-abi=softfp', '-mfpu=neon-vfpv4', '-Wall', '-Wextra', '-Werror', '-Wno-misleading-indentation', '-ffunction-sections', '-fdata-sections', '-Wl,--gc-sections', '-s', str(ROOT / 'tools/rescue-watchdog.c'), '-o', str(feeder)], check=True)
    cpio = output / 'initramfs.cpio'
    cpio.write_bytes(archive(tree))
    packed = output / 'initramfs.cpio.gz'
    packed.write_bytes(gzip.compress(cpio.read_bytes(), compresslevel=9, mtime=0))
    cpio.chmod(0o600)
    packed.chmod(0o600)
    logical = sum(f.stat().st_size for f in tree.rglob('*') if f.is_file() and not f.is_symlink())
    receipt = {'kind': 'private_authenticated_early_rescue', 'cpio_sha256': sha(cpio), 'cpio_bytes': cpio.stat().st_size,
               'gzip_sha256': sha(packed), 'gzip_bytes': packed.stat().st_size,
               'regular_file_bytes': logical, 'busybox_sha256': sha(busybox),
               'busybox_config_sha256': sha(args.busybox_dir / 'effective.config'),
               'watchdog_helper_sha256': sha(feeder), 'credentials': 'private_accounts_input',
               'pid1': 'independent_static_busybox_init', 'real_root_init': 'chroot_busybox_linuxrc',
               'maintenance_address': '192.168.1.168:2323', 'target_accessed': False}
    (output / 'initramfs-identity.json').write_text(json.dumps(receipt, indent=2) + '\n')
    shutil.copy2(args.busybox_dir / 'effective.config', output / 'rescue-busybox.config')
    print(json.dumps(receipt))


if __name__ == '__main__':
    main()
