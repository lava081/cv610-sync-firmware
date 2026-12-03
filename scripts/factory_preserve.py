#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Private factory input migration. Never execute or print factory file contents."""
import hashlib
import json
from pathlib import Path
import shutil
import stat

CONFIG_SUFFIXES = {'.cfg', '.conf', '.ini', '.json', '.xml', '.yaml', '.yml'}


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1048576), b''):
            h.update(chunk)
    return h.hexdigest()


def inventory(root):
    rows = []
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        row = {'path': rel, 'mode': stat.S_IMODE(mode)}
        if stat.S_ISLNK(mode):
            row.update(type='symlink', target=path.readlink().as_posix())
        elif stat.S_ISREG(mode):
            row.update(type='file', size=path.stat().st_size, sha256=sha(path))
        elif stat.S_ISDIR(mode):
            row.update(type='directory')
        else:
            row.update(type='special')
        rows.append(row)
    return rows


def regular_input(root, rel):
    path = root / rel
    # An extracted backup is untrusted path data: no symlink traversal, including parents.
    if Path(rel).is_absolute() or '..' in Path(rel).parts:
        raise ValueError('factory path must be relative and confined to its input root')
    if any(p.is_symlink() for p in [path, *path.parents] if p != root and root in p.parents):
        raise ValueError('factory runtime input must not traverse symlinks: ' + rel)
    if not path.is_file():
        raise ValueError('factory regular file missing: ' + rel)
    return path


def put(source, destination, mode):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        destination.unlink()
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def preserve(factory, stage, module_root, module_names, backup_record=None, runtime_paths=(), accounts_dir=None):
    factory = factory.resolve()
    if not factory.is_dir():
        raise ValueError('factory input must be an extracted root filesystem directory')
    for name in module_names:
        source = regular_input(factory, 'komod/' + name)
        if sha(source) != sha(module_root / name):
            raise ValueError('factory module differs from validated SDK input: ' + name)
    rows = inventory(factory)
    encoded = json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()
    source_id = hashlib.sha256(encoded).hexdigest()
    destination = stage / 'data/factory' / source_id
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    selected, omitted, runtime = [], [], set(runtime_paths)
    for row in rows:
        rel = row['path']
        if row['type'] == 'file' and (rel.startswith('etc/ws73/') or rel.startswith('etc/wireless/')):
            runtime.add(rel)
        # Retain configuration formats at their original path for Sensor/ISP loaders.
        if row['type'] == 'file' and rel.startswith('root/') and Path(rel).suffix.lower() in CONFIG_SUFFIXES:
            runtime.add(rel)
        keep = rel.startswith('etc/') or (row['type'] == 'file' and Path(rel).suffix.lower() in CONFIG_SUFFIXES)
        if row['type'] == 'file' and any(word in rel.lower() for word in ['calibration', 'wifi_cali', 'btc_cali', '/sensor/', '/isp/']):
            keep = True
        if row['type'] == 'file' and rel.startswith('root/'):
            source = factory / rel
            keep = keep or (source.stat().st_size <= 1048576 and b'\0' not in source.read_bytes()[:8192])
        if keep:
            selected.append(rel)
            if row['type'] == 'file':
                put(regular_input(factory, rel), destination / 'files' / rel, 0o600)
            # Symlink and special-file provenance is in inventory only: never create
            # an executable link or device node inside the inactive factory snapshot.
        elif row['type'] != 'directory':
            omitted.append(rel)
    for rel in sorted(runtime):
        if not (rel.startswith('root/') or rel.startswith('etc/ws73/') or rel.startswith('etc/wireless/')):
            raise ValueError('runtime dependency must be under root/, etc/ws73/ or etc/wireless/: ' + rel)
        if Path(rel).suffix.lower() in {'.sh', '.py', '.pl'}:
            raise ValueError('factory scripts are snapshot-only: ' + rel)
        source = regular_input(factory, rel)
        # Explicit dependencies may be large binary tuning/calibration inputs; do
        # not apply the small-text snapshot filter to runtime dependencies.
        put(source, stage / rel, 0o600)
    account_root = Path(accounts_dir).resolve() if accounts_dir else factory / 'etc'
    for name in ['passwd', 'shadow', 'group']:
        put(regular_input(account_root, name), stage / 'etc' / name,
            0o600 if name == 'shadow' else 0o644)
    accounts = (stage / 'etc/passwd').read_text().splitlines()
    roots = [line.split(':') for line in accounts if line.split(':', 1)[0] == 'root']
    if len(roots) != 1 or len(roots[0]) != 7 or roots[0][2] != '0' or roots[0][6] != '/bin/sh':
        raise ValueError('preserved root account must be UID 0 with working /bin/sh; refusing account rewrite')
    if not (stage / 'bin/sh').exists():
        raise ValueError('target /bin/sh is missing')
    record = None
    if backup_record:
        backup_record = Path(backup_record)
        if not backup_record.is_file():
            raise ValueError('host backup record is missing')
        record = {'name': backup_record.name, 'sha256': sha(backup_record), 'bytes': backup_record.stat().st_size}
    report = {'source_inventory_sha256': source_id, 'inventory': rows,
              'snapshot_paths': selected, 'runtime_paths': sorted(runtime), 'omitted_paths': omitted,
              'host_backup_record': record,
              'omitted_policy': 'retained in host factory-root input; not migrated into NAND; separate backup record supplied when available',
              'snapshot_policy': 'inactive private regular files mode 0600; links and special nodes recorded only'}
    (destination / 'inventory.json').write_text(json.dumps(report, indent=2) + '\n')
    for path in destination.rglob('*'):
        path.chmod(0o700 if path.is_dir() else 0o600)
    return {'source_inventory_sha256': source_id, 'snapshot': '/data/factory/' + source_id,
            'runtime_paths': sorted(runtime), 'snapshot_file_count': len(selected),
            'omitted_path_count': len(omitted), 'host_backup_record': record,
            'inventory': '/data/factory/' + source_id + '/inventory.json'}


def preserve_configuration(factory, accounts_dir, stage, record=None, runtime_paths=()):
    """Migrate selected configuration only; no original firmware backup claim."""
    factory = Path(factory).resolve()
    allowed = ('etc/ws73/', 'etc/wireless/')
    for row in inventory(factory):
        if row['type'] == 'directory':
            continue
        rel = row['path']
        if row['type'] != 'file' or not (rel.startswith(allowed) or rel in runtime_paths):
            raise ValueError('configuration-only input is outside the explicit migration set: ' + rel)
        regular_input(factory, rel)
    result = preserve(factory, stage, None, (), runtime_paths=runtime_paths,
                      accounts_dir=accounts_dir)
    proof = None
    if record:
        path = Path(record)
        if not path.is_file():
            raise ValueError('configuration migration record missing')
        proof = {'name': path.name, 'sha256': sha(path), 'bytes': path.stat().st_size}
    result.update(mode='configuration_only', original_firmware_backup='none_requested_by_user',
                  configuration_record=proof, account_policy='standard_private_accounts',
                  account_sha256={n: sha(regular_input(Path(accounts_dir).resolve(), n))
                                  for n in ('passwd', 'shadow', 'group')})
    report_path = stage / result['inventory'].lstrip('/')
    report = json.loads(report_path.read_text())
    report.update(mode=result['mode'], original_firmware_backup=result['original_firmware_backup'],
                  configuration_record=proof, account_policy=result['account_policy'],
                  account_sha256=result['account_sha256'],
                  omitted_policy='Only explicitly collected configuration inputs were supplied; no original firmware archive was collected.')
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    return result


def verify_rescue_accounts(accounts_dir, cpio, receipt):
    """Compare private accounts with the exact CPIO already verified in the FIT."""
    data = Path(cpio).read_bytes()
    expected = json.loads(Path(receipt).read_text())
    if sha(Path(cpio)) != expected['cpio_sha256'] or len(data) != expected['cpio_bytes']:
        raise ValueError('rescue CPIO differs from the verified kernel receipt')
    offset, entries = 0, {}
    while data[offset:offset + 6] in (b'070701', b'070702'):
        header = data[offset:offset + 110]
        if len(header) != 110:
            raise ValueError('truncated rescue CPIO header')
        size, namesize = int(header[54:62], 16), int(header[94:102], 16)
        name = data[offset + 110:offset + 110 + namesize - 1].decode('ascii')
        offset = (offset + 110 + namesize + 3) & ~3
        entries[name] = data[offset:offset + size]
        offset = (offset + size + 3) & ~3
        if name == 'TRAILER!!!':
            break
    for name in ('passwd', 'shadow', 'group'):
        if regular_input(Path(accounts_dir).resolve(), name).read_bytes() != entries.get('etc/' + name):
            raise ValueError('standard account differs from authenticated rescue CPIO: ' + name)
    return True
