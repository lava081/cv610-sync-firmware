#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check the public RT-only packaging interface without private inputs."""
from pathlib import Path
import subprocess
import sys
import unittest
ROOT = Path(__file__).resolve().parents[1]

class PackageCLI(unittest.TestCase):
    def invoke(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/package-firmware.py'), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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

if __name__ == '__main__':
    unittest.main()
