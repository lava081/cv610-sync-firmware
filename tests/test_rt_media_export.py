#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check the permanent exporter/package contract against real prepared RT inputs.

No build, target access, or original input modifications occur. Negative checks
only alter the newly exported temporary bundle.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from rt_variant import validate_rt_bundle

spec = importlib.util.spec_from_file_location('rt_media_export', ROOT / 'scripts/export-rt-media.py')
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ['source', 'kernel', 'kernel-build-dir']:
        parser.add_argument('--' + flag, required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='cam-rt-export-contract-') as directory:
        bundle = Path(directory)
        result = exporter.export_bundle(args.source, args.kernel, args.kernel_build_dir, bundle)
        assert (bundle / 'PROJECT-LICENSE').read_bytes() == (ROOT / 'LICENSE').read_bytes()
        assert (bundle / 'THIRD_PARTY_NOTICES.md').read_bytes() == (ROOT / 'THIRD_PARTY_NOTICES.md').read_bytes()
        for path in (ROOT / 'LICENSES').iterdir():
            assert (bundle / 'LICENSES' / path.name).read_bytes() == path.read_bytes()
        deployment = json.loads((bundle / 'deployment-manifest.json').read_text())
        identity = {'kernel_release': deployment['kernel_release'],
                    'module_vermagic': deployment['modules'][0]['vermagic']}

        def validate():
            return validate_rt_bundle(bundle, args.kernel_build_dir, identity)

        passed = validate()
        assert passed['module_count'] == result['module_count'] == 42
        assert passed['strong_import_count'] == result['strong_import_count']
        archive_hash = exporter.sha(bundle / 'upstream-inputs-private.tar.gz')
        exporter.archive_inputs(args.source.resolve(), bundle)
        assert exporter.sha(bundle / 'upstream-inputs-private.tar.gz') == archive_hash
        cases = ['kernel.config', 'source-inputs.sha256.json', 'deployment-manifest.json']
        for filename in cases:
            path = bundle / filename
            original = path.read_bytes()
            if filename == 'kernel.config':
                path.write_bytes(original + b'\n# different configuration\n')
            else:
                changed = json.loads(original)
                if filename == 'source-inputs.sha256.json':
                    changed[next(iter(changed))] = '0' * 64
                else:
                    changed['modules'][0]['size_bytes'] += 1
                path.write_text(json.dumps(changed))
            try:
                validate()
            except ValueError:
                pass
            else:
                raise AssertionError('accepted altered ' + filename)
            finally:
                path.write_bytes(original)
        print(json.dumps({'real_export_contract': 'PASS', 'module_count': 42,
                          'strong_import_count': result['strong_import_count'],
                          'rejected_mutations': cases}))


if __name__ == '__main__':
    main()
