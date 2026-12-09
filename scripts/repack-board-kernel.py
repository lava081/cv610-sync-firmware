#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Repack a built kernel with the DTB from a privately supplied factory FIT.

No flash access or boot-environment changes. Device-derived inputs stay outside Git.
"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from kernel_abi import kernel_image_identity, module_vermagic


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


def validate_rt_drivers(source, identity, drivers):
    """Require actual matching RT objects, kernel inputs and strong-symbol closure."""
    if identity['kernel_release'] != '5.10.221-rt113':
        raise ValueError('RT driver mode requires the pinned RT kernel release')
    if ' preempt_rt ' not in identity.get('module_vermagic', ''):
        raise ValueError('Actual kernel vermagic is missing preempt_rt')
    if 'CONFIG_PREEMPT_RT=y' not in (source / '.config').read_text().splitlines():
        raise ValueError('Effective kernel configuration does not select PREEMPT_RT')
    metadata = json.loads((drivers / 'identity.json').read_text())
    checks = {'kernel_config_sha256': source / '.config', 'kernel_vmlinux_sha256': source / 'vmlinux',
              'kernel_exports_sha256': source / 'vmlinux.symvers'}
    for field, path in checks.items():
        if metadata.get(field) != sha(path):
            raise ValueError('RT driver inputs do not match the actual kernel: ' + field)
    if metadata.get('kernel_release') != identity['kernel_release'] or not metadata.get('strict_modpost'):
        raise ValueError('RT driver release or strict modpost evidence is missing')
    if 'strict_modpost_exit=0' not in (drivers / 'modpost-strict.log').read_text().splitlines():
        raise ValueError('RT strict modpost did not pass')
    directory = drivers / 'staging/lib/modules' / identity['kernel_release'] / 'extra'
    listed = metadata.get('modules', [])
    names = [item['file'] for item in listed]
    if not names or len(names) != len(set(names)) or any(Path(n).name != n for n in names):
        raise ValueError('Invalid RT module manifest')
    if {p.name for p in directory.glob('*.ko')} != set(names):
        raise ValueError('RT module set differs from its manifest')
    exports = {line.split()[1] for line in (source / 'vmlinux.symvers').read_text().splitlines() if len(line.split()) >= 2}
    required = {}
    for item in listed:
        path = directory / item['file']
        if sha(path) != item['sha256'] or module_vermagic(path) != identity['module_vermagic']:
            raise ValueError('RT module bytes or actual vermagic mismatch: ' + item['file'])
        strings = run('readelf', '-p', '__ksymtab_strings', path).decode()
        exports.update(re.findall(r'^\s*\[\s*[0-9a-f]+\]\s+(\S+)\s*$', strings, re.M))
        undefined = run('nm', '-u', path).decode()
        required[item['file']] = {line.split()[-1] for line in undefined.splitlines() if line.split()[0] == 'U'}
    missing = {name: sorted(symbols - exports) for name, symbols in required.items() if symbols - exports}
    if missing:
        raise ValueError('RT module strong-symbol closure failed: ' + repr(missing))
    return {'module_count': len(listed), 'module_vermagic': identity['module_vermagic'],
            'driver_identity_sha256': sha(drivers / 'identity.json'), 'strong_symbol_closure': True}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    src_group = p.add_mutually_exclusive_group(required=True)
    src_group.add_argument('--factory-fit', type=Path)
    src_group.add_argument('--board-dtb', type=Path)
    p.add_argument('--kernel-dir', type=Path, default=Path('build/kernel-rt-built'))
    p.add_argument('--output-dir', type=Path, required=True)
    p.add_argument('--rt-drivers', type=Path, required=True, help='Matching RT driver artifact root, including identity and staging')
    args = p.parse_args()
    source = args.kernel_dir.resolve()
    output = args.output_dir.resolve()
    if source == output:
        p.error('Use a separate output directory to preserve the original kernel build')
    factory = args.factory_fit.resolve() if args.factory_fit else None
    board_dtb = args.board_dtb.resolve() if args.board_dtb else None
    fit = source / 'uImage'
    if factory is not None:
        fit_layout(factory)
    fit_layout(fit)
    identity = kernel_image_identity(fit)
    if not (source / 'initramfs-identity.json').is_file() or not (source / 'initramfs.cpio').is_file():
        p.error('Authenticated early-rescue input and receipt are required')
    driver_proof = validate_rt_drivers(source, identity, args.rt_drivers.resolve())
    with tempfile.TemporaryDirectory(prefix='cam-board-fit-') as scratch:
        work = Path(scratch)
        dtb = work / 'board.dtb'
        zimage = work / 'zImage'
        if board_dtb is not None:
            shutil.copy2(board_dtb, dtb)
        else:
            run('dumpimage', '-T', 'flat_dt', '-p', '0', '-o', dtb, factory)
        run('dumpimage', '-T', 'flat_dt', '-p', '1', '-o', zimage, fit)
        if 'hisilicon,hi3516cv610' not in prop(dtb, '/', 'compatible').split():
            p.error('Factory DTB does not identify Hi3516CV610')
        appended = replace_appended_dtb(zimage, dtb)
        template = Path('board/hi3516cv610/kernel.its').read_text()
        template = template.replace('CV610 Linux kernel', 'CV610 PREEMPT_RT board kernel')
        its = template
        its = its.replace('arch/arm/boot/dts/hi3516cv610-demb.dtb', 'board.dtb').replace('arch/arm/boot/zImage', 'zImage')
        (work / 'kernel.its').write_text(its)
        subprocess.run(['mkimage', '-f', 'kernel.its', 'uImage'], cwd=work, check=True,
                       env={**os.environ, 'SOURCE_DATE_EPOCH': '1796227200'}, stdout=subprocess.DEVNULL)
        built = kernel_image_identity(work / 'uImage')
        if built['module_vermagic'] != identity['module_vermagic']:
            raise ValueError('Repacking changed the actual kernel ABI')
        output.mkdir(parents=True, exist_ok=True)
        # Copy the existing effective build configuration and patch receipts;
        # only the supplied DTB and FIT envelope differ from that build.
        for name in ['.config', 'kernel-patches.SHA256SUMS', 'kernel-base-commit', 'initramfs-identity.json', 'rescue-busybox.config', 'initramfs.cpio', 'vmlinux', 'System.map', 'vmlinux.symvers', 'Module.symvers', 'kernel-build-identity.json']:
            if (source / name).is_file():
                shutil.copy2(source / name, output / name)
        if (source / 'kernel-patches').is_dir():
            shutil.copytree(source / 'kernel-patches', output / 'kernel-patches', dirs_exist_ok=True)
        target_dtb = output / 'arch/arm/boot/dts/hi3516cv610-demb.dtb'
        target_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dtb, target_dtb)
        shutil.copy2(dtb, output / 'factory-board.dtb')
        shutil.copy2(zimage, output / 'arch/arm/boot/zImage')
        shutil.copy2(work / 'uImage', output / 'uImage')
        (output / 'kernel.its').write_text(template)
        (output / 'kernel-release').write_text(built['kernel_release'] + '\n')
        (output / 'module-vermagic').write_text(built['module_vermagic'] + '\n')
        (output / 'kernel-identity.json').write_text(json.dumps(built, indent=2) + '\n')
        receipt = {'source_kernel_fit_sha256': sha(fit),
                   'dtb_sha256': sha(dtb), 'kernel_config_sha256': sha(source / '.config'),
                   'kernel_patches_receipt_sha256': sha(source / 'kernel-patches.SHA256SUMS'),
                   'kernel_base_commit': (source / 'kernel-base-commit').read_text().strip(),
                   'dtb_source': 'private_board_dtb' if board_dtb is not None else 'private_factory_fit',
                   'kernel_identity': built,
                   'appended_dtb': appended, 'flash_written': False,
                   'reproduction': 'Run this entry with the recorded board DTB or factory FIT and matching kernel build.'}
        if factory is not None:
            receipt['factory_fit_sha256'] = sha(factory)
        receipt['rt_driver_validation'] = driver_proof
        (output / 'board-fit-identity.json').write_text(json.dumps(receipt, indent=2) + '\n')
        # Verify the packed payload, rather than only the input files.
        verify = work / 'verify.dtb'
        run('dumpimage', '-T', 'flat_dt', '-p', '0', '-o', verify, output / 'uImage')
        if sha(verify) != receipt['dtb_sha256']:
            raise ValueError('Repacked external DTB differs from the supplied factory DTB')
        subprocess.run(['python3', 'scripts/verify-early-initramfs.py', '--kernel', str(output / 'uImage'),
                        '--receipt', str(output / 'initramfs-identity.json'), '--output', str(output / 'initramfs-fit-verification.json')], check=True, stdout=subprocess.DEVNULL)
        print(json.dumps(receipt))


if __name__ == '__main__':
    main()
