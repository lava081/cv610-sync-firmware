#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Repack a built kernel with the DTB from a privately supplied factory FIT.

No flash access or boot-environment changes. Device-derived inputs stay outside Git.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from kernel_abi import kernel_image_identity, validate_factory_modules


def run(*args):
    return subprocess.check_output([str(x) for x in args], stderr=subprocess.PIPE)


def prop(fit, node, name, kind='s'):
    return run('fdtget', '-t', kind, fit, node, name).decode().strip()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fit_layout(fit):
    expected = {'/images/fdt-1': {'type': 'flat_dt', 'arch': 'arm', 'compression': 'none', 'load': '40000000'},
                '/images/linux_kernel': {'type': 'kernel', 'arch': 'arm', 'compression': 'none',
                                         'os': 'linux', 'load': '40018000', 'entry': '40018000'}}
    for node, values in expected.items():
        for name, value in values.items():
            if prop(fit, node, name, 'x' if name in ('load', 'entry') else 's').lower() != value:
                raise ValueError(f'Unsupported FIT property {node}:{name}')
    if prop(fit, '/configurations', 'default') != 'config-1':
        raise ValueError('Unexpected FIT default configuration')
    for name, value in [('kernel', 'linux_kernel'), ('fdt', 'fdt-1')]:
        if prop(fit, '/configurations/config-1', name) != value:
            raise ValueError('Unexpected FIT configuration mapping')


def replace_appended_dtb(zimage, dtb):
    data = zimage.read_bytes()
    if len(data) < 0x30 or struct.unpack_from('<I', data, 0x24)[0] != 0x016f2818:
        raise ValueError('Not an ARM zImage')
    start, end = struct.unpack_from('<II', data, 0x28)
    extent = end - start
    if extent <= 0 or extent > len(data):
        raise ValueError('Invalid ARM zImage extent')
    tail = data[extent:]
    if not tail:
        return {'present': False, 'zimage_code_sha256': hashlib.sha256(data).hexdigest()}
    if len(tail) < 8 or tail[:4] != b'\xd0\x0d\xfe\xed':
        raise ValueError('Unrecognized zImage trailing data; refusing to discard it')
    size = struct.unpack_from('>I', tail, 4)[0]
    if size < 40 or size > len(tail) or any(tail[size:]):
        raise ValueError('Invalid or multiple appended DTBs')
    zimage.write_bytes(data[:extent] + dtb.read_bytes())
    return {'present': True, 'replaced': True, 'old_sha256': hashlib.sha256(tail[:size]).hexdigest(),
            'sha256': sha(dtb), 'zimage_code_sha256': hashlib.sha256(data[:extent]).hexdigest()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--factory-fit', type=Path, required=True)
    p.add_argument('--kernel-dir', type=Path, default=Path('build/kernel-built'))
    p.add_argument('--output-dir', type=Path, required=True)
    p.add_argument('--factory-modules', type=Path, default=Path('rootfs/komod'))
    p.add_argument('--module-list', type=Path, default=Path('board/hi3516cv610/modules.list'))
    args = p.parse_args()
    source = args.kernel_dir.resolve()
    output = args.output_dir.resolve()
    if source == output:
        p.error('Use a separate output directory to preserve the original kernel build')
    factory = args.factory_fit.resolve()
    fit = source / 'uImage'
    fit_layout(factory)
    fit_layout(fit)
    identity = kernel_image_identity(fit)
    validate_factory_modules(identity, args.factory_modules, args.module_list)
    if identity['kernel_release'] != '5.10.221':
        p.error('This board repack entry accepts the ordinary kernel only')
    with tempfile.TemporaryDirectory(prefix='cam-board-fit-') as scratch:
        work = Path(scratch)
        dtb = work / 'board.dtb'
        zimage = work / 'zImage'
        run('dumpimage', '-T', 'flat_dt', '-p', '0', '-o', dtb, factory)
        run('dumpimage', '-T', 'flat_dt', '-p', '1', '-o', zimage, fit)
        if 'hisilicon,hi3516cv610' not in prop(dtb, '/', 'compatible').split():
            p.error('Factory DTB does not identify Hi3516CV610')
        appended = replace_appended_dtb(zimage, dtb)
        its = Path('board/hi3516cv610/kernel.its').read_text()
        its = its.replace('arch/arm/boot/dts/hi3516cv610-demb.dtb', 'board.dtb').replace('arch/arm/boot/zImage', 'zImage')
        (work / 'kernel.its').write_text(its)
        subprocess.run(['mkimage', '-f', 'kernel.its', 'uImage'], cwd=work, check=True,
                       env={**os.environ, 'SOURCE_DATE_EPOCH': '1796227200'}, stdout=subprocess.DEVNULL)
        built = kernel_image_identity(work / 'uImage')
        validate_factory_modules(built, args.factory_modules, args.module_list)
        output.mkdir(parents=True, exist_ok=True)
        # Copy the existing effective build configuration and patch receipts;
        # only the supplied DTB and FIT envelope differ from that build.
        for name in ['.config', 'kernel-patches.SHA256SUMS', 'kernel-base-commit', 'initramfs-identity.json', 'rescue-busybox.config', 'initramfs.cpio']:
            if (source / name).is_file():
                shutil.copy2(source / name, output / name)
        target_dtb = output / 'arch/arm/boot/dts/hi3516cv610-demb.dtb'
        target_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dtb, target_dtb)
        shutil.copy2(dtb, output / 'factory-board.dtb')
        shutil.copy2(zimage, output / 'arch/arm/boot/zImage')
        shutil.copy2(work / 'uImage', output / 'uImage')
        (output / 'kernel.its').write_text(Path('board/hi3516cv610/kernel.its').read_text())
        (output / 'kernel-release').write_text(built['kernel_release'] + '\n')
        (output / 'module-vermagic').write_text(built['module_vermagic'] + '\n')
        (output / 'kernel-identity.json').write_text(json.dumps(built, indent=2) + '\n')
        receipt = {'source_kernel_fit_sha256': sha(fit), 'factory_fit_sha256': sha(factory),
                   'dtb_sha256': sha(dtb), 'kernel_config_sha256': sha(source / '.config'),
                   'kernel_patches_receipt_sha256': sha(source / 'kernel-patches.SHA256SUMS'),
                   'kernel_base_commit': (source / 'kernel-base-commit').read_text().strip(),
                   'dtb_source': 'private_factory_fit', 'kernel_identity': built,
                   'appended_dtb': appended, 'flash_written': False,
                   'reproduction': 'Run this entry with the recorded factory FIT and matching kernel build.'}
        (output / 'board-fit-identity.json').write_text(json.dumps(receipt, indent=2) + '\n')
        # Verify the packed payload, rather than only the input files.
        verify = work / 'verify.dtb'
        run('dumpimage', '-T', 'flat_dt', '-p', '0', '-o', verify, output / 'uImage')
        if sha(verify) != receipt['dtb_sha256']:
            raise ValueError('Repacked external DTB differs from the supplied factory DTB')
        if (output / 'initramfs-identity.json').is_file():
            subprocess.run(['python3', 'scripts/verify-early-initramfs.py', '--kernel', str(output / 'uImage'),
                            '--receipt', str(output / 'initramfs-identity.json'), '--output', str(output / 'initramfs-fit-verification.json')], check=True, stdout=subprocess.DEVNULL)
        print(json.dumps(receipt))


if __name__ == '__main__':
    main()
