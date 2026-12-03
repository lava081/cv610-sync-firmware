#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Validate a private rebuilt RT driver bundle; no target access or loading."""
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
from kernel_abi import module_vermagic

EXPECTED_MODULE_COUNT = 42


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            h.update(block)
    return h.hexdigest()


def confined(root, relative):
    rel = Path(relative)
    if rel.is_absolute() or '..' in rel.parts:
        raise ValueError('RT bundle path escapes input directory')
    path = root / rel
    if path.is_symlink() or root.resolve() not in path.resolve().parents or not path.is_file():
        raise ValueError('RT bundle regular file missing or outside input: ' + str(relative))
    return path


def exported(path):
    result = set()
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) < 4:
            raise ValueError('invalid symbol export table')
        result.add(fields[1])
    return result


def strong_imports(path):
    rows = subprocess.check_output(['nm', '-u', str(path)], text=True).splitlines()
    return {fields[-1] for row in rows if len(fields := row.split()) >= 2 and fields[-2] == 'U'}


def metadata(path, field):
    return subprocess.check_output(['modinfo', '-F', field, str(path)], text=True).strip()


def validate_rt_bundle(bundle, kernel_dir, kernel_identity, metadata_reader=metadata, import_reader=strong_imports):
    bundle, kernel_dir = Path(bundle).resolve(), Path(kernel_dir).resolve()
    config = (kernel_dir / '.config').read_text().splitlines()
    if 'CONFIG_PREEMPT_RT=y' not in config or 'CONFIG_PREEMPT_RT=y' not in (bundle / 'kernel.config').read_text().splitlines():
        raise ValueError('RT package requires the actual PREEMPT_RT configuration')
    if ' preempt_rt ' not in ' ' + kernel_identity['module_vermagic'] + ' ':
        raise ValueError('FIT kernel ABI is not PREEMPT_RT')
    identity = json.loads((bundle / 'identity.json').read_text())
    deployment = json.loads((bundle / 'deployment-manifest.json').read_text())
    closure = json.loads((bundle / 'symbol-closure.json').read_text())
    build = json.loads((kernel_dir / 'kernel-build-identity.json').read_text())
    bundle_build = json.loads((bundle / 'kernel-build-identity.json').read_text())
    if sha(kernel_dir / 'vmlinux') != build.get('vmlinux_sha256'):
        raise ValueError('actual RT vmlinux differs from the build receipt')
    if sha(kernel_dir / 'vmlinux.symvers') != sha(bundle / 'vmlinux.symvers'):
        raise ValueError('actual RT kernel exports differ from the media bundle')
    config_hash = sha(kernel_dir / '.config')
    if sha(bundle / 'kernel.config') != config_hash:
        raise ValueError('RT media and FIT kernel configurations differ')
    exports_hash = sha(bundle / 'vmlinux.symvers')
    module_exports_hash = sha(bundle / 'modules.symvers')
    for record in [identity, deployment]:
        if record.get('kernel_release') != kernel_identity['kernel_release'] or record.get('kernel_config_sha256') != config_hash:
            raise ValueError('RT media/kernel identity mismatch')
        if record.get('kernel_exports_sha256') != exports_hash or record.get('kernel_vmlinux_sha256') != build.get('vmlinux_sha256'):
            raise ValueError('RT media/kernel export or vmlinux identity mismatch')
    for record in [build, bundle_build]:
        if record.get('config_sha256') != config_hash or record.get('release') != kernel_identity['kernel_release'] or record.get('vmlinux_symvers_sha256') != exports_hash:
            raise ValueError('RT kernel build receipt mismatch')
    if deployment.get('kernel_initramfs_sha256') != build.get('cpio_sha256'):
        raise ValueError('RT media and kernel initramfs build identities differ')
    if sha(kernel_dir / 'initramfs.cpio') != build.get('cpio_sha256'):
        raise ValueError('RT kernel private initramfs differs from its build receipt')
    for record in [identity, deployment]:
        if 'kernel_initramfs_sha256' in record and record['kernel_initramfs_sha256'] != build.get('cpio_sha256'):
            raise ValueError('RT media initramfs identity differs from the kernel build')
    if build != bundle_build:
        raise ValueError('RT media was built against a different kernel build')
    if closure.get('strict_modpost_exit') != 0 or closure.get('strict_modpost') is not True or closure.get('unresolved_strong_imports'):
        raise ValueError('RT strict symbol closure did not pass')
    if closure.get('kernel_exports_sha256') != exports_hash or closure.get('module_exports_sha256') != module_exports_hash:
        raise ValueError('RT symbol closure table hashes differ')
    patch_names = set()
    for row in (kernel_dir / 'kernel-patches.SHA256SUMS').read_text().splitlines():
        digest, name = row.split('  ', 1)
        if name in patch_names or sha(confined(kernel_dir / 'kernel-patches', name)) != digest:
            raise ValueError('RT effective kernel patches differ from their build receipt')
        patch_names.add(name)
    if not patch_names or {p.name for p in (kernel_dir / 'kernel-patches').iterdir()} != patch_names:
        raise ValueError('RT effective kernel patch set is incomplete or contains unlisted inputs')
    records = deployment.get('modules', [])
    if len(records) != EXPECTED_MODULE_COUNT or deployment.get('module_count') != len(records) or closure.get('module_count') != len(records):
        raise ValueError('RT candidate requires exactly 42 rebuilt modules')
    files, names, imports, module_paths = set(), set(), set(), set()
    declared_module_dir = (bundle / deployment['module_directory']).resolve()
    declared_identity = {row['file']: row for row in identity['modules']}
    for record in records:
        path = confined(bundle, record['path'])
        if path.parent != declared_module_dir:
            raise ValueError('RT module is outside the declared module directory')
        if path.name != record['file'] or record['file'] in files or record['name'] in names or not record['name'].startswith('open_'):
            raise ValueError('RT module file/name is duplicate or invalid')
        if sha(path) != record['sha256'] or path.stat().st_size != record['size_bytes']:
            raise ValueError('RT module payload hash/size differs: ' + path.name)
        if module_vermagic(path) != kernel_identity['module_vermagic'] or record['vermagic'] != kernel_identity['module_vermagic']:
            raise ValueError('RT module ABI differs: ' + path.name)
        if metadata_reader(path, 'name') != record['name'] or sorted(filter(None, metadata_reader(path, 'depends').split(','))) != sorted(record['depends']):
            raise ValueError('RT module internal name/dependencies differ: ' + path.name)
        original = declared_identity.get(record['file'], {})
        if original.get('sha256') != record['sha256'] or original.get('vermagic') != record['vermagic']:
            raise ValueError('RT module build/deployment identities differ')
        files.add(record['file']);names.add(record['name']);module_paths.add(path.resolve());imports.update(import_reader(path))
    if set(declared_identity) != files:
        raise ValueError('RT build manifest contains missing or additional modules')
    module_directory = confined(bundle, records[0]['path']).parent
    if {p.name for p in module_directory.glob('*.ko')} != files or {p.resolve() for p in bundle.rglob('*.ko')} != module_paths:
        raise ValueError('RT module directory contains unlisted modules')
    for record in records:
        if set(record['depends']) - names:
            raise ValueError('RT declared module dependency is missing')
    missing = imports - (exported(bundle / 'vmlinux.symvers') | exported(bundle / 'modules.symvers'))
    if missing:
        raise ValueError('RT strong imports have no matching export: ' + ','.join(sorted(missing)))
    for required in ['upstream-inputs-private.tar.gz', 'source-inputs.sha256.json', 'modpost-strict.log', 'LICENSE']:
        confined(bundle, required)
    source_inputs = json.loads((bundle / 'source-inputs.sha256.json').read_text())
    archived = {}
    with tarfile.open(bundle / 'upstream-inputs-private.tar.gz') as source_archive:
        for member in source_archive:
            if not member.isfile() or not member.name.startswith('openhisilicon/'):
                raise ValueError('RT source archive contains an unexpected entry')
            name = member.name[len('openhisilicon/'):]
            if name in archived or Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('RT source archive has duplicate or unsafe paths')
            archived[name] = hashlib.file_digest(source_archive.extractfile(member), 'sha256').hexdigest()
    if archived != source_inputs:
        raise ValueError('RT corresponding-source archive does not match its file inventory')
    return {'module_count': len(records), 'module_abi': kernel_identity['module_vermagic'],
            'source_repository': deployment['source_repository'], 'source_commit': deployment['source_commit'],
            'kernel_build_identity': build, 'deployment_manifest_sha256': sha(bundle / 'deployment-manifest.json'),
            'kernel_exports_sha256': exports_hash, 'module_exports_sha256': module_exports_hash,
            'strong_import_count': len(imports), 'strict_export_closure': True,
            'module_directory': str(module_directory), 'modules': records,
            'hardware_validation': 'NOT_ASSERTED',
            'commercial_redistribution_assessment': 'NOT_ESTABLISHED_FOR_VENDOR_BINARY_PAYLOADS',
            'distribution': 'PRIVATE_CANDIDATE'}


def normal_references(directory):
    directory = Path(directory)
    manifest_file = directory / 'manifest.json'
    manifest = json.loads(manifest_file.read_text())
    result = {'manifest_sha256': sha(manifest_file), 'source_commit': manifest['git_commit'],
              'firmware_build_commit': manifest.get('firmware_build_commit', manifest['git_commit']),
              'hardware_validation': 'NOT_ASSERTED_BY_PACKAGER', 'artifacts': {}}
    if manifest.get('variant', 'normal') != 'normal':
        raise ValueError('fallback reference must name the preserved normal package')
    for name in ['kernel-reference.uImage', 'rootfs.ubifs', 'rootfs.tar.gz']:
        path = directory / name
        digest = sha(path)
        if manifest['artifacts'][name]['sha256'] != digest:
            raise ValueError('normal rollback artifact changed: ' + name)
        result['artifacts'][name] = {'path': str(path.resolve()), 'sha256': digest, 'size': path.stat().st_size}
    return result
