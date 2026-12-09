#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Fetch pinned external inputs without incorporating their files into Git."""
import hashlib
from pathlib import Path
import subprocess
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main():
    import json
    import sys
    lock = json.loads((ROOT / 'configs/dependencies.lock.json').read_text())
    dest = ROOT / 'third_party'
    dest.mkdir(exist_ok=True)
    for item in lock['git']:
        if item.get('optional') == 'kernel' and '--kernel' not in sys.argv:
            continue
        path = dest / item['directory']
        if not path.exists():
            subprocess.run(['git', 'clone', '--no-checkout', item['url'], str(path)], check=True)
            subprocess.run(['git', '-C', str(path), 'checkout', '--detach', item['commit']], check=True)
        actual = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()
        if actual != item['commit']:
            raise SystemExit(f'{path}: wrong commit {actual}; expected {item["commit"]}')
        subprocess.run(['git', '-C', str(path), 'diff', '--exit-code', 'HEAD'], check=True)
    for item in lock['archives']:
        path = dest / item['filename']
        if not path.exists():
            with urllib.request.urlopen(item['url'], timeout=120) as source, path.open('wb') as out:
                while block := source.read(1024 * 1024):
                    out.write(block)
        if hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            raise SystemExit(f'{path}: SHA256 mismatch')
        target = dest / item['directory']
        if not target.exists():
            with tarfile.open(path) as archive:
                # Use tar filter to block path traversal while permitting target rootfs skeleton symlinks.
                archive.extractall(dest, filter='tar')
    print('Pinned SDK and Buildroot inputs verified')


if __name__ == '__main__':
    main()
