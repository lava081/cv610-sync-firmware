#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Stage the RT runtime and audit actual module metadata before copying."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from kernel_abi import kernel_image_identity

ROOT = Path(__file__).resolve().parents[1]
# Preserves the vendor initialization sequence; these two omitted normal modules
# have no RT replacements and are not dependencies of the selected capture stack.
LOAD_ORDER = [Path(line).stem for line in
              (ROOT / 'board/hi3516cv610/rt-modules.list').read_text().splitlines()
              if line and not line.startswith('#')]
PARAMS = {
    'open_sys_config': ['sensors', 'board', 'ir_auto'],
    'open_osal': ['proc_show'],
    'open_mmz': ['anony', 'mmz_allocator', 'mmz', 'mem_process_isolation'],
    'open_base': ['logmpp_show'], 'open_sys': ['profile'],
    'open_venc': ['g_venc_max_chn_num'], 'open_ive': ['save_power'],
    'open_wdt': ['nodeamon', 'default_margin'],
}


def info(path, field):
    return subprocess.check_output(['modinfo', '-F', field, str(path)], text=True).strip()


def stage_rt_media(module_dir, kernel_identity, rootfs):
    module_dir, rootfs = Path(module_dir), Path(rootfs)
    manifest = json.loads((module_dir / 'deployment-manifest.json').read_text())
    release, abi = kernel_identity['kernel_release'], kernel_identity['module_vermagic']
    if release != '5.10.221-rt113' or ' preempt_rt ' not in ' ' + abi + ' ':
        raise ValueError('RT overlay requires the exact 5.10.221-rt113 PREEMPT_RT kernel')
    if manifest['kernel_release'] != release or manifest['recommended_media_load_order'] != LOAD_ORDER:
        raise ValueError('unexpected RT release or initialization order')
    modules = manifest['modules']
    if len(modules) != 42 or manifest['module_count'] != 42:
        raise ValueError('expected the complete 42-module rebuilt RT kit')
    audited = {}
    for record in modules:
        name, filename = record['name'], record['file']
        if not re.fullmatch(r'open_[a-z0-9_]+', name) or filename != name + '.ko' or name in audited:
            raise ValueError('ambiguous or unsafe RT module name')
        source = module_dir / record['path']
        path = source.resolve()
        if not path.is_relative_to(module_dir.resolve()) or source.is_symlink():
            raise ValueError('RT module path escapes its kit')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        depends = [n for n in info(path, 'depends').split(',') if n]
        parameters = info(path, 'parm').splitlines()
        if (digest != record['sha256'] or path.stat().st_size != record['size_bytes'] or
                info(path, 'name') != name or info(path, 'vermagic') != abi or
                record['vermagic'] != abi or depends != record['depends'] or
                parameters != record['parameters']):
            raise ValueError(f'actual RT module metadata differs from manifest: {name}')
        param_names = {p.split(':', 1)[0] for p in parameters}
        if not set(PARAMS.get(name, [])).issubset(param_names):
            raise ValueError(f'unsupported loader parameters: {name}')
        audited[name] = (path, record)
    seen = set()
    for name in LOAD_ORDER:
        if name not in audited or not set(audited[name][1]['depends']).issubset(seen):
            raise ValueError(f'missing/out-of-order RT dependency for {name}')
        seen.add(name)
    for name, (_, record) in audited.items():
        if not set(record['depends']).issubset(audited):
            raise ValueError(f'unavailable RT module dependency: {name}')
    # Never retain a normal-module load directory in this independent variant.
    for directory in ('komod', 'komod-rt', 'lib/modules'):
        target = rootfs / directory
        if target.is_symlink():
            raise ValueError(f'unsafe staging destination: {target}')
        if target.exists():
            shutil.rmtree(target)
    destination = rootfs / 'komod-rt'
    destination.mkdir(parents=True)
    for path, record in audited.values():
        shutil.copy2(path, destination / record['file'])
    for relative in ('etc/init.d/S20media', 'usr/sbin/load-camera-media',
                     'usr/sbin/camera-media-ready', 'usr/sbin/camera-supervise'):
        destination = rootfs / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / 'board/hi3516cv610/overlay' / relative, destination)
    config = rootfs / 'etc/camera'
    config.mkdir(parents=True, exist_ok=True)
    (config / 'rt-media.conf').write_text(f"RT_KERNEL_RELEASE='{release}'\nRT_MODULE_DIR='/komod-rt'\n")
    lines = []
    for name in LOAD_ORDER:
        record = audited[name][1]
        lines.append(f"{name} {record['file']} {record['sha256']} {','.join(record['depends']) or '-'}")
    (config / 'rt-media.modules').write_text('\n'.join(lines) + '\n')
    identity = {'kernel': kernel_identity, 'modules': modules, 'load_order': LOAD_ORDER,
                'source_commit': manifest['source_commit'], 'runtime_validated': False}
    (config / 'rt-media.identity.json').write_text(json.dumps(identity, indent=2) + '\n')
    return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module-dir', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--rootfs', type=Path, required=True)
    args = parser.parse_args()
    identity = stage_rt_media(args.module_dir, kernel_image_identity(args.kernel), args.rootfs)
    print(json.dumps({'kernel_release': identity['kernel']['kernel_release'],
                      'staged_modules': len(identity['modules']), 'loaded_modules': len(LOAD_ORDER)}))


if __name__ == '__main__':
    main()
