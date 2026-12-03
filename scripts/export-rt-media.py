#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Export rebuilt private RT media inputs and their kernel/package contract.

This does not build, insert modules, access a target, or grant redistribution
rights to the third-party payloads. Strict modpost is repeated against the
prepared tree before any deployment identity is issued.
"""
import argparse
import gzip
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

from rt_variant import exported, metadata, sha, strong_imports
from stage_rt_media import LOAD_ORDER

ROOT = Path(__file__).resolve().parents[1]
PIN = '9a71ac607d7f05d5486057887c3082a4b3c3fbfc'
RELEASE = '5.10.221-rt113'


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def check_kernel(kernel, build):
    receipt = json.loads((build / 'kernel-build-identity.json').read_text())
    if receipt['release'] != RELEASE or 'CONFIG_PREEMPT_RT=y' not in (kernel / '.config').read_text().splitlines():
        raise ValueError('prepared kernel is not the expected PREEMPT_RT kernel')
    checks = {'.config': 'config_sha256', 'vmlinux': 'vmlinux_sha256',
              'vmlinux.symvers': 'vmlinux_symvers_sha256', 'Module.symvers': 'module_symvers_sha256'}
    for filename, key in checks.items():
        if sha(kernel / filename) != receipt[key] or sha(build / filename) != receipt[key]:
            raise ValueError('prepared kernel differs from its build receipt: ' + filename)
    if sha(build / 'initramfs.cpio') != receipt['cpio_sha256']:
        raise ValueError('kernel initramfs differs from its build receipt')
    # Check the archive actually referenced by this configuration, not merely
    # an unrelated saved archive with the expected name.
    line = next((x for x in (kernel / '.config').read_text().splitlines()
                 if x.startswith('CONFIG_INITRAMFS_SOURCE=')), '')
    archive = Path(json.loads(line.split('=', 1)[1])) if line else Path()
    if not archive.is_absolute():
        archive = kernel / archive
    if not archive.is_file() or sha(archive) != receipt['cpio_sha256']:
        raise ValueError('prepared kernel does not reference the authenticated initramfs')
    return receipt


def archive_inputs(source, output):
    paths = subprocess.check_output(['git', '-C', str(source), 'ls-files', '-z']).decode().split('\0')
    inputs = {}
    with (output / 'upstream-inputs-private.tar.gz').open('wb') as raw:
        with gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w') as archive:
                for name in sorted(filter(None, paths)):
                    path = source / name
                    if not path.exists():  # Sparse checkout: absent generations are not inputs.
                        continue
                    if path.is_symlink() or not path.is_file():
                        raise ValueError('unexpected tracked source input: ' + name)
                    inputs[name] = sha(path)
                    info = tarfile.TarInfo('openhisilicon/' + name)
                    info.size = path.stat().st_size
                    info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                    with path.open('rb') as stream:
                        archive.addfile(info, stream)
    write_json(output / 'source-inputs.sha256.json', inputs)


def export_bundle(source, kernel, build, output):
    source, kernel, build, output = (Path(p).resolve() for p in (source, kernel, build, output))
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    if commit != PIN:
        raise ValueError('media source differs from the pinned SDK')
    patch = ROOT / 'board/hi3516cv610/patches/rt-media/0001-use-public-spinlock-header.patch'
    if subprocess.check_output(['git', '-C', str(source), 'diff', '--binary']) != patch.read_bytes():
        raise ValueError('media source changes differ from the reviewed RT compatibility patch')
    receipt = check_kernel(kernel, build)
    modules = source / 'kernel'
    payloads = sorted(modules.glob('*.ko'))
    if len(payloads) != 42:
        raise ValueError('expected exactly 42 rebuilt CV6xx modules')
    order = [Path(line) for line in (modules / 'modules.order').read_text().splitlines()]
    if {p.resolve() for p in order} != {p.resolve() for p in payloads}:
        raise ValueError('modules.order does not cover exactly the rebuilt payloads')
    output.mkdir(parents=True, exist_ok=True)
    strict = output / 'modules.symvers'
    objects = ''.join(str(p.with_suffix('.o')) + '\n' for p in order)
    command = [str(kernel / 'scripts/mod/modpost'), '-e', '-i', str(kernel / 'vmlinux.symvers'),
               '-o', str(strict), '-T', '-']
    with (output / 'modpost-strict.log').open('w') as log:
        subprocess.run(command, cwd=kernel, input=objects, text=True, stdout=log, stderr=log, check=True)
        log.write('strict_modpost_exit=0\n')
    kernel_exports, module_exports = exported(kernel / 'vmlinux.symvers'), exported(strict)
    records, imports = [], set()
    relative = Path('staging/lib/modules') / RELEASE / 'extra'
    destination = output / relative
    destination.mkdir(parents=True, exist_ok=True)
    if {p.name for p in destination.glob('*.ko')} - {p.name for p in payloads}:
        raise ValueError('output contains stale, unlisted modules')
    for path in payloads:
        name, abi = metadata(path, 'name'), metadata(path, 'vermagic')
        if name + '.ko' != path.name or not name.startswith('open_') or not abi.startswith(RELEASE + ' SMP preempt_rt '):
            raise ValueError('rebuilt module name/ABI differs: ' + path.name)
        used = strong_imports(path)
        imports.update(used)
        shutil.copy2(path, destination / path.name)
        records.append({'file': path.name, 'path': str(relative / path.name), 'name': name,
                        'vermagic': abi, 'sha256': sha(path), 'size_bytes': path.stat().st_size,
                        'depends': list(filter(None, metadata(path, 'depends').split(','))),
                        'parameters': metadata(path, 'parm').splitlines(),
                        'license_tag': metadata(path, 'license'), 'strong_import_count': len(used)})
    missing = imports - kernel_exports - module_exports
    if missing:
        raise ValueError('strong imports missing exports: ' + ','.join(sorted(missing)))
    by_name = {r['name']: r for r in records}
    seen = set()
    for name in LOAD_ORDER:
        if name not in by_name or set(by_name[name]['depends']) - seen:
            raise ValueError('missing or out-of-order media dependency: ' + name)
        seen.add(name)
    if any(set(r['depends']) - by_name.keys() for r in records):
        raise ValueError('module dependency is missing from the kit')
    common = {'kernel_release': RELEASE, 'kernel_config_sha256': receipt['config_sha256'],
              'kernel_vmlinux_sha256': receipt['vmlinux_sha256'],
              'kernel_exports_sha256': receipt['vmlinux_symvers_sha256'],
              'kernel_initramfs_sha256': receipt['cpio_sha256']}
    repository = 'https://github.com/OpenIPC/openhisilicon'
    write_json(output / 'identity.json', dict(common, upstream=repository, commit=commit,
               kernel_commit=receipt['base_commit'], strict_modpost=True, modules=records,
               runtime_validated=False, commercial_redistribution_assessment='NOT_ESTABLISHED_FOR_VENDOR_BINARY_PAYLOADS'))
    write_json(output / 'deployment-manifest.json', dict(common, schema_version=1, variant='rt',
               source_repository=repository, source_commit=commit, module_count=42,
               module_directory=str(relative), modules=records, recommended_media_load_order=LOAD_ORDER,
               module_exports_sha256=sha(strict), runtime_validated=False))
    write_json(output / 'symbol-closure.json', dict(strict_modpost=True, strict_modpost_exit=0,
               module_count=42, unique_strong_imports=len(imports), kernel_export_count=len(kernel_exports),
               module_export_count=len(module_exports), unresolved_strong_imports={},
               kernel_exports_sha256=common['kernel_exports_sha256'], module_exports_sha256=sha(strict)))
    write_json(output / 'kernel-build-identity.json', receipt)
    raw_imports = {p.name: sorted(strong_imports(p)) for p in sorted((modules / 'obj/hi3516cv6xx').glob('*.o'))}
    write_json(output / 'raw-object-imports.json', raw_imports)
    for original, target in [(kernel / '.config', 'kernel.config'), (kernel / 'vmlinux.symvers', 'vmlinux.symvers'),
                             (source / 'LICENSE', 'LICENSE')]:
        shutil.copy2(original, output / target)
    archive_inputs(source, output)
    (destination.parent / 'modules.order').write_text(''.join('extra/' + p.name + '\n' for p in payloads))
    for name in ['modules.builtin', 'modules.builtin.modinfo']:
        (destination.parent / name).touch()
    subprocess.run(['depmod', '-b', str(output / 'staging'), '-F', str(kernel / 'System.map'), RELEASE], check=True)
    shutil.copy2(destination.parent / 'modules.dep', output / 'modules.dep')
    shutil.copy2(modules / 'modules.order', output / 'modules.order')
    shutil.copy2(patch, output / patch.name)
    write_json(output / 'variant.json', {'variant': 'rt', 'module_source': repository,
               'source_commit': commit, 'kernel_abi': RELEASE,
               'deployment_manifest': 'deployment-manifest.json', 'runtime_validated': False})
    (output / 'RESEARCH-ONLY.txt').write_text(
        'Private RT driver candidate; runtime validation and commercial redistribution rights are not asserted.\n'
        'Vendor Proprietary payloads and GPL source wrappers retain their distinct licenses.\n')
    (output / 'SHA256SUMS').write_text(''.join(sha(p) + '  ' + str(p.relative_to(output)) + '\n'
        for p in sorted(output.rglob('*')) if p.is_file() and p.name != 'SHA256SUMS'))
    return {'module_count': 42, 'strong_import_count': len(imports), 'output': str(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ['source', 'kernel', 'kernel-build-dir', 'output']:
        parser.add_argument('--' + flag, required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(export_bundle(args.source, args.kernel, args.kernel_build_dir, args.output)))


if __name__ == '__main__':
    main()
