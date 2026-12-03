#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify the actual FIT contains the private initramfs named by its receipt."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zlib


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path, required=True)
    p.add_argument('--receipt', type=Path, required=True)
    p.add_argument('--output', type=Path)
    args = p.parse_args()
    receipt = json.loads(args.receipt.read_text())
    with tempfile.TemporaryDirectory(prefix='cam-early-fit-') as tmp:
        zimage = Path(tmp) / 'zImage'
        subprocess.run(['dumpimage', '-T', 'flat_dt', '-p', '1', '-o', str(zimage), str(args.kernel)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        raw = zimage.read_bytes()
    compressed = raw.find(b'\x1f\x8b\x08')
    if compressed < 0:
        p.error('FIT does not contain the expected gzip zImage')
    dec = zlib.decompressobj(31)
    image = dec.decompress(raw[compressed:], 64 * 1024 * 1024)
    if not dec.eof:
        p.error('Truncated or oversized kernel payload')
    matches = []
    offset = 0
    while True:
        offset = image.find(b'\x1f\x8b\x08', offset)
        if offset < 0:
            break
        try:
            dec = zlib.decompressobj(31)
            cpio = dec.decompress(image[offset:], 4 * 1024 * 1024)
            if dec.eof and hashlib.sha256(cpio).hexdigest() == receipt['cpio_sha256'] and len(cpio) == receipt['cpio_bytes']:
                matches.append(offset)
        except zlib.error:
            pass
        offset += 3
    if len(matches) != 1:
        p.error('FIT does not contain exactly one matching private initramfs')
    result = {'fit_sha256': hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
              'embedded_cpio_sha256': receipt['cpio_sha256'], 'embedded_cpio_bytes': receipt['cpio_bytes'],
              'kernel_image_offset': matches[0], 'verified_from_actual_fit': True}
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
