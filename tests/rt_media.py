#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Audit real RT payloads and exercise the actual loader in a host-only chroot.

No target, host module insertion, hardware or mount changes occur. The real
sha256sum checks run on the supplied rebuilt modules; insmod only records calls
and creates simulated module sysfs entries inside the temporary filesystem.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from stage_rt_media import stage_rt_media
from config_persistence import copy_binary, executable


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module-dir', type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads((args.module_dir / 'deployment-manifest.json').read_text())
    identity = {'kernel_release': manifest['kernel_release'],
                'module_vermagic': manifest['modules'][0]['vermagic']}
    with tempfile.TemporaryDirectory(prefix='cam-rt-loader-') as directory:
        root = Path(directory)
        (root / 'komod').mkdir()
        (root / 'komod/old.ko').write_bytes(b'old normal payload')
        result = stage_rt_media(args.module_dir, identity, root)
        assert len(result['modules']) == 42 and len(result['load_order']) == 26
        assert not (root / 'komod').exists()
        assert len(list((root / 'komod-rt').glob('*.ko'))) == 42
        for name in ['sh', 'sha256sum', 'cut', 'cat', 'rm', 'mkdir']:
            copy_binary(shutil.which(name), '/bin/' + name, root)
        for name in ['run/camera', 'sys/module', 'dev']:
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / 'dev/null').touch()
        (root / 'release').write_text(identity['kernel_release'])
        executable(root / 'bin/uname', '#!/bin/sh\ncat /release\n')
        executable(root / 'bin/insmod', '''#!/bin/sh
name=${1##*/}
name=${name%.ko}
echo "$*" >> /insertions
[ ! -e /fail-insertion ] || exit 1
mkdir "/sys/module/$name"
''')

        def run(command, success=True):
            proc = subprocess.run(['chroot', str(root), '/usr/sbin/' + command, 'sc4336p'],
                                  env={'PATH': '/bin:/usr/sbin'}, capture_output=True, text=True)
            assert (proc.returncode == 0) == success, (command, proc.stdout, proc.stderr)

        def clear():
            shutil.rmtree(root / 'sys/module')
            (root / 'sys/module').mkdir()
            for name in ['run/camera/rt-media.verified', 'insertions']:
                (root / name).unlink(missing_ok=True)

        run('camera-media-ready', False)
        run('load-camera-media')
        run('camera-media-ready')
        calls = (root / 'insertions').read_text().splitlines()
        assert len(calls) == 26
        assert any('mmz=anonymous,0,0x42800000,88M' in line for line in calls)
        assert calls[-1].endswith('nodeamon=1 default_margin=60')
        run('load-camera-media')  # authenticated existing initialization is idempotent
        assert len((root / 'insertions').read_text().splitlines()) == 26
        (root / 'sys/module/ot_venc').mkdir()
        run('camera-media-ready', False)
        clear()
        (root / 'release').write_text('5.10.221')
        run('load-camera-media', False)
        assert not (root / 'insertions').exists()
        (root / 'release').write_text(identity['kernel_release'])
        (root / 'sys/module/open_venc').mkdir()
        run('load-camera-media', False)
        assert not (root / 'insertions').exists()
        clear()
        payload = root / 'komod-rt/open_venc.ko'
        original = payload.read_bytes()
        payload.write_bytes(original + b'tamper')
        run('load-camera-media', False)
        assert not (root / 'insertions').exists()
        payload.write_bytes(original)
        (root / 'fail-insertion').touch()
        run('load-camera-media', False)
        assert not (root / 'run/camera/rt-media.verified').exists()
        # ABI mismatch must be rejected before touching the staged root.
        bad = dict(identity, module_vermagic='5.10.221 SMP preempt mod_unload ARMv7')
        try:
            stage_rt_media(args.module_dir, bad, root)
        except ValueError:
            pass
        else:
            raise AssertionError('normal/nonRT ABI was accepted')
    print('PASS: actual 42-module identity, 26-module load/parameters, ABI/hash/mixed/preloaded/failure gates')


if __name__ == '__main__':
    main()
