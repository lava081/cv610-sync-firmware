#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check the public RT-only packaging interface without private inputs."""
from pathlib import Path
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import tarfile
import unittest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('package_firmware', ROOT / 'scripts/package-firmware.py')
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)

class PackageCLI(unittest.TestCase):
    def invoke(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/package-firmware.py'), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    def test_project_licenses_retained_in_application_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory) / 'application'
            package.copy_project_licenses(stage)
            archive = Path(directory) / 'camera-app.tar.gz'
            package.archive(stage, archive)
            expected = {'PROJECT-LICENSE': ROOT / 'LICENSE',
                        'THIRD_PARTY_NOTICES.md': ROOT / 'THIRD_PARTY_NOTICES.md'}
            expected.update({'LICENSES/' + path.name: path for path in (ROOT / 'LICENSES').iterdir()})
            with tarfile.open(archive) as bundle:
                for name, source in expected.items():
                    self.assertEqual(bundle.extractfile('./' + name).read(), source.read_bytes())

    def test_help_describes_only_rt_inputs(self):
        p = self.invoke('--help')
        self.assertEqual(p.returncode, 0)
        self.assertIn('RT-only', p.stdout)
        self.assertIn('--rt-media-dir', p.stdout)
        self.assertNotIn('--normal-artifacts', p.stdout)
        self.assertNotIn('--variant', p.stdout)
    def test_removed_variant_selector_rejected(self):
        p = self.invoke('--variant', 'normal')
        self.assertEqual(p.returncode, 2)
        self.assertIn('unrecognized arguments', p.stderr)
    def test_removed_fallback_input_rejected(self):
        p = self.invoke('--normal-artifacts', '/does-not-exist')
        self.assertEqual(p.returncode, 2)
        self.assertIn('unrecognized arguments', p.stderr)
    def test_configuration_only_requires_explicit_standard_accounts(self):
        p = self.invoke('--factory-config-dir', '/configuration-only')
        self.assertEqual(p.returncode, 2)
        self.assertIn('requires --accounts-dir', p.stderr)
    def test_configuration_only_cannot_claim_full_backup(self):
        p = self.invoke('--factory-config-dir', '/configuration-only', '--accounts-dir', '/standard-accounts',
                        '--factory-backup-record', '/original-firmware')
        self.assertEqual(p.returncode, 2)
        self.assertIn('cannot claim --factory-backup-record', p.stderr)
    def test_target_semantic_receipt_hash_and_hardware_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audit = {'selected_static_fdt': {'sha256': 'STATIC'},
                     'all_other_nodes_and_properties_equal': True,
                     'unknown_hardware_differences_allowed': False,
                     'expected_static_tree_fingerprint': 'MATCH',
                     'normalized_runtime_tree_fingerprint': 'MATCH'}
            audit_path = root / 'dt-semantic-audit.json'
            record_path = root / 'target-kernel-identity.json'
            def save():
                audit_path.write_text(json.dumps(audit))
                record = {'selected_kernel': {'sha256': 'FIT'}, 'selected_static_dt_sha256': 'STATIC',
                          'dt_semantic_receipt_sha256': hashlib.sha256(audit_path.read_bytes()).hexdigest()}
                record_path.write_text(json.dumps(record))
            save()
            self.assertEqual(package.target_compatibility(record_path, {'sha256': 'FIT'}, 'STATIC')[1], audit_path)
            with self.assertRaisesRegex(ValueError, 'actual FIT'):
                package.target_compatibility(record_path, {'sha256': 'OTHER'}, 'STATIC')
            audit_path.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'differs from the kernel'):
                package.target_compatibility(record_path, {'sha256': 'FIT'}, 'STATIC')
            audit['unknown_hardware_differences_allowed'] = True
            save()
            with self.assertRaisesRegex(ValueError, 'matching hardware'):
                package.target_compatibility(record_path, {'sha256': 'FIT'}, 'STATIC')

if __name__ == '__main__':
    unittest.main()
