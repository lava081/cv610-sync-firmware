#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the export script with the shipped ARM BusyBox in a private root.

Requires root, QEMU user mode and its ARM binfmt registration. Never accesses
target hardware or the host's /data, /run/camera, or /etc/camera directories.
"""
import argparse
import gzip
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rootfs', type=Path, default=ROOT / 'build/staging-rootfs-rt')
    args = parser.parse_args()
    assert os.geteuid() == 0, 'private chroot test requires root'
    staged = args.rootfs.resolve()
    busybox = staged / 'bin/busybox'
    assert busybox.is_file() and (staged / 'bin/gzip').exists()
    qemu = Path(shutil.which('qemu-arm') or '/missing-qemu-arm').resolve()
    chroot = shutil.which('chroot')
    assert chroot
    registration = Path('/proc/sys/fs/binfmt_misc/qemu-arm').read_text()
    interpreter = Path(re.search(r'^interpreter (.+)$', registration, re.M)[1])
    libraries = subprocess.check_output(['ldd', str(qemu)], text=True)
    dependencies = {Path(p) for p in re.findall(r'(/[^\s()]+)', libraries)}
    with tempfile.TemporaryDirectory(prefix='camera-export-arm-') as temporary:
        root = Path(temporary)

        def copy(source, destination):
            target = root / str(destination).lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

        copy(qemu, '/usr/bin/qemu-arm')
        copy(qemu, interpreter)
        for dependency in dependencies:
            copy(dependency, dependency)
        copy(busybox, '/bin/busybox')
        copy(staged / 'lib/ld-musl-arm.so.1', '/lib/ld-musl-arm.so.1')
        for applet in ['sh', 'tar', 'gzip']:
            (root / 'bin' / applet).symlink_to('busybox')
        script = '/usr/sbin/camera-diagnostics-export'
        copy(ROOT / 'board/hi3516cv610/overlay' / script.lstrip('/'), script)
        storage = root / 'data/diagnostics'
        storage.mkdir(parents=True, mode=0o700)
        evidence = storage / 'evidence.log'
        evidence.write_bytes(b'CRC fixture\n' * 100)
        evidence.chmod(0o600)
        runtime = root / 'run/camera'
        runtime.mkdir(parents=True)
        (runtime / 'flight-recorder.bin').write_bytes(b'CAMFR001')
        (root / 'secret').write_bytes(b'must not enter export')
        (storage / 'external-link').symlink_to('/secret')
        environment = {**os.environ, 'PATH': '/bin', 'QEMU_LD_PREFIX': '/'}

        def run(command, path='/bin'):
            return subprocess.run([chroot, str(root), '/usr/bin/qemu-arm', '/bin/sh', '-c', command],
                                  env={**environment, 'PATH': path}, capture_output=True, timeout=15)

        probe = run('set -o pipefail; false | true')
        assert probe.returncode != 0, probe
        unsupported = run('tar -C / -czf - data/diagnostics')
        assert unsupported.returncode != 0, 'staged tar capabilities changed; review export compatibility'
        result = run(script)
        assert result.returncode == 0, result.stderr

        def archive(data):
            return tarfile.open(fileobj=io.BytesIO(gzip.decompress(data)), mode='r:')

        with archive(result.stdout) as stream:
            names = stream.getnames()
            assert 'data/diagnostics/evidence.log' in names
            assert 'run/camera/flight-recorder.bin' in names
            assert 'etc/camera/install-receipt.json' not in names
            assert stream.getmember('data/diagnostics/evidence.log').mode == 0o600
            assert stream.getmember('data/diagnostics').mode == 0o700
            assert stream.getmember('data/diagnostics/external-link').issym()
            assert stream.extractfile('data/diagnostics/evidence.log').read() == evidence.read_bytes()
            assert 'secret' not in names
        receipt = root / 'etc/camera/install-receipt.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_text('{"fixture":true}\n')
        (runtime / 'diagnostics.status').write_text('fixture status\n')
        result = run(script)
        assert result.returncode == 0, result.stderr
        with archive(result.stdout) as stream:
            assert stream.extractfile('etc/camera/install-receipt.json').read() == receipt.read_bytes()
            assert 'run/camera/diagnostics.status' in stream.getnames()

        # Prove tar failure is not masked by a successful gzip stage.
        shutil.rmtree(storage)
        result = run(script)
        assert result.returncode != 0 and b'tar:' in result.stderr, result
        storage.mkdir(mode=0o700)
        faultbin = root / 'testbin'
        faultbin.mkdir()
        for applet, status in [('tar', 39), ('gzip', 41)]:
            fault = faultbin / applet
            fault.write_text(f'#!/bin/sh\nexit {status}\n')
            fault.chmod(0o755)
            result = run(script, '/testbin:/bin')
            assert result.returncode == status, (applet, result)
            fault.unlink()
    print('PASS ARM diagnostics export: shipped BusyBox tar+gzip, pipefail, fixed paths, '
          'receipt optional, private modes, symlink containment, tar/gzip failure propagation')


if __name__ == '__main__':
    main()
