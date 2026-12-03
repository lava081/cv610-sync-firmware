#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Import explicit current application settings without replacing factory inputs."""
import hashlib
import json
from pathlib import Path
from factory_preserve import inventory, regular_input, put, sha

SELECTED = ('config/camera.conf', 'config/deploy.json')


def preserve_runtime(data_root, stage, validate, backup_record=None, validate_diagnostics=None):
    root, stage = Path(data_root).resolve(), Path(stage)
    if not root.is_dir():
        raise ValueError('runtime data input must be a complete extracted data directory')
    sources = {name: regular_input(root, name) for name in SELECTED}
    diagnostics = root / 'config/diagnostics.conf'
    if diagnostics.exists() or diagnostics.is_symlink():
        sources['config/diagnostics.conf'] = regular_input(root, 'config/diagnostics.conf')
    if any(path.stat().st_size > 1048576 for path in sources.values()):
        raise ValueError('runtime configuration exceeds the import size bound')
    # This callback must use the exact candidate application parser before any
    # configuration is installed. It never executes the imported configuration.
    validate(sources['config/camera.conf'], sources['config/deploy.json'])
    if 'config/diagnostics.conf' in sources:
        if validate_diagnostics is None:
            raise ValueError('runtime diagnostics configuration requires the exact candidate parser')
        validate_diagnostics(sources['config/diagnostics.conf'])
    rows = inventory(root)
    encoded = json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()
    identity = hashlib.sha256(encoded).hexdigest()
    for name, source in sources.items():
        put(source, stage / 'data' / name, 0o600)
    record = None
    if backup_record:
        path = Path(backup_record)
        if not path.is_file():
            raise ValueError('runtime backup record missing')
        record = {'name': path.name, 'sha256': sha(path), 'bytes': path.stat().st_size}
    return {'source_inventory_sha256': identity, 'inventory': rows,
            'active_files': {name: {'sha256': sha(source), 'bytes': source.stat().st_size}
                             for name, source in sources.items()},
            'omitted_paths': [row['path'] for row in rows if row['type'] != 'directory' and row['path'] not in sources],
            'host_backup_record': record, 'factory_namespace_modified': False,
            'configuration_validation': 'exact_candidate_application_parser',
            'deployment_ip': json.loads(sources['config/deploy.json'].read_text())['network']['ip']}
