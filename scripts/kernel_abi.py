#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read the actual FIT kernel identity and validate preserved module vermagic."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zlib


def module_vermagic(path):
    matches = re.findall(rb'(?:^|\x00)vermagic=([^\x00]+)', Path(path).read_bytes())
    values = {m.decode('ascii').strip() for m in matches}
    if len(values) != 1:
        raise ValueError(f'{path}: missing or ambiguous module vermagic')
    return values.pop()


def kernel_image_identity(path):
    path = Path(path)
    with tempfile.TemporaryDirectory(prefix='cam-kernel-abi-') as tmp:
        zimage = Path(tmp) / 'zImage'
        subprocess.run(['dumpimage', '-T', 'flat_dt', '-p', '1', '-o', str(zimage), str(path)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        compressed = zimage.read_bytes()
    at = compressed.find(b'\x1f\x8b\x08')
    if at < 0:
        raise ValueError('expected the BSP gzip-compressed zImage in FIT image 1')
    decoder = zlib.decompressobj(31)
    image = decoder.decompress(compressed[at:], 64 * 1024 * 1024)
    if not decoder.eof:
        raise ValueError('truncated or oversized kernel gzip stream')
    releases = set(re.findall(rb'Linux version ([0-9][^\s\x00]*) \(', image))
    if len(releases) != 1:
        raise ValueError('missing or ambiguous kernel release in FIT payload')
    release = releases.pop().decode('ascii')
    pattern = rb'\x00(' + re.escape(release.encode()) + rb' (?:[A-Za-z0-9_-]+ ){1,20})\x00'
    abi = {v.decode('ascii').strip() for v in re.findall(pattern, image) if b'ARMv7 ' in v}
    if len(abi) != 1:
        raise ValueError('missing or ambiguous compiled kernel module vermagic')
    return {'kernel_release': release, 'module_vermagic': abi.pop(),
            'size': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path, required=True)
    p.add_argument('--output-dir', type=Path)
    p.add_argument('--expect-release')
    args = p.parse_args()
    identity = kernel_image_identity(args.kernel)
    if args.expect_release and identity['kernel_release'] != args.expect_release:
        p.error('actual FIT kernel release differs from the requested release')
    if args.output_dir:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / 'kernel-release').write_text(identity['kernel_release'] + '\n')
        (args.output_dir / 'module-vermagic').write_text(identity['module_vermagic'] + '\n')
        (args.output_dir / 'kernel-identity.json').write_text(json.dumps(identity, indent=2) + '\n')
    print(json.dumps(identity))


if __name__ == '__main__':
    main()
