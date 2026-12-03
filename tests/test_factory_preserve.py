#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Factory migration boundaries, with synthetic inputs and no private secrets."""
import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('factory_preserve', Path(__file__).resolve().parents[1] / 'scripts/factory_preserve.py')
factory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory)


class Preservation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.source, self.stage, self.modules = [base / name for name in ['source', 'stage', 'modules']]
        for path in [self.source, self.stage, self.modules]:
            path.mkdir()
        self.write(self.source, 'etc/passwd', b'root:x:0:0::/root:/bin/sh\n')
        self.write(self.source, 'etc/shadow', b'root:PRIVATE_SYNTHETIC:0:0:0:0:::\n')
        self.write(self.source, 'etc/group', b'root:x:0:\n')
        self.write(self.source, 'komod/test.ko', b'module')
        self.write(self.modules, 'test.ko', b'module')
        self.write(self.stage, 'bin/sh', b'shell')
        self.write(self.stage, 'etc/init.d/rcS', b'project startup')
        self.write(self.source, 'etc/init.d/rcS', b'factory startup')
        self.write(self.source, 'etc/nologin', b'blocked')
        self.write(self.source, 'etc/ws73/wifi_cali.bin', b'\0calibration')
        self.write(self.source, 'root/sensor.ini', b'gain=1')
        self.write(self.source, 'root/insmod.sh', b'#!/bin/sh\nfactory command\n')
        self.write(self.source, 'root/model.om', b'\0' * 1048577)

    def write(self, root, rel, data):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def apply(self, **kwargs):
        return factory.preserve(self.source, self.stage, self.modules, ['test.ko'], **kwargs)

    def test_configuration_accounts_and_large_exclusion(self):
        result = self.apply()
        snap = self.stage / result['snapshot'].lstrip('/')
        self.assertEqual((self.stage / 'etc/shadow').read_bytes(), (self.source / 'etc/shadow').read_bytes())
        self.assertEqual((snap / 'files/etc/init.d/rcS').read_bytes(), b'factory startup')
        self.assertEqual((snap / 'files/root/insmod.sh').stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.stage / 'etc/init.d/rcS').read_bytes(), b'project startup')
        self.assertFalse((self.stage / 'etc/nologin').exists())
        self.assertFalse((self.stage / 'root/insmod.sh').exists())
        self.assertFalse((snap / 'files/root/model.om').exists())
        self.assertEqual((self.stage / 'etc/ws73/wifi_cali.bin').read_bytes(), b'\0calibration')
        self.assertEqual((self.stage / 'root/sensor.ini').read_bytes(), b'gain=1')
        report = json.loads((snap / 'inventory.json').read_text())
        self.assertIn('root/model.om', report['omitted_paths'])

    def test_large_binary_tuning_explicit(self):
        self.apply(runtime_paths=['root/model.om'])
        self.assertEqual((self.stage / 'root/model.om').stat().st_size, 1048577)

    def test_module_mismatch_rejected(self):
        self.write(self.source, 'komod/test.ko', b'wrong')
        with self.assertRaisesRegex(ValueError, 'module differs'):
            self.apply()

    def test_symlinks_inventory_only(self):
        (self.source / 'etc/link').symlink_to('/etc/shadow')
        result = self.apply()
        snap = self.stage / result['snapshot'].lstrip('/')
        self.assertFalse((snap / 'files/etc/link').exists())
        report = json.loads((snap / 'inventory.json').read_text())
        self.assertEqual(next(r for r in report['inventory'] if r['path'] == 'etc/link')['target'], '/etc/shadow')

    def test_account_symlink_rejected(self):
        (self.source / 'etc/shadow').unlink()
        (self.source / 'etc/shadow').symlink_to('/etc/shadow')
        with self.assertRaisesRegex(ValueError, 'symlinks'):
            self.apply()

    def test_different_root_shell_rejected_without_rewrite(self):
        self.write(self.source, 'etc/passwd', b'root:x:0:0::/root:/bin/bash\n')
        with self.assertRaisesRegex(ValueError, 'refusing account rewrite'):
            self.apply()

    def test_runtime_escape_and_startup_rejected(self):
        for path in ['../escape', '/etc/shadow', 'etc/init.d/rcS', 'root/insmod.sh']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.apply(runtime_paths=[path])

    def test_source_identity_and_backup_record(self):
        record = self.write(self.source.parent, 'backup.json', b'{"backup":"complete"}\n')
        one = self.apply(backup_record=record)
        two = self.apply(backup_record=record)
        self.assertEqual(one, two)
        self.assertEqual(one['host_backup_record']['sha256'], factory.sha(record))
        self.write(self.source, 'root/version', b'new version')
        self.assertNotEqual(one['source_inventory_sha256'], self.apply()['source_inventory_sha256'])

    def test_selected_configuration_without_firmware_or_factory_accounts(self):
        selected = self.source.parent / 'selected'
        self.write(selected, 'etc/ws73/wifi_cali.bin', b'own calibration')
        self.write(selected, 'etc/wireless/hostapd.conf', b'own network')
        result = factory.preserve_configuration(selected, self.source / 'etc', self.stage)
        self.assertEqual(result['mode'], 'configuration_only')
        self.assertEqual(result['original_firmware_backup'], 'none_requested_by_user')
        self.assertIsNone(result['host_backup_record'])
        self.assertEqual((self.stage / 'etc/shadow').read_bytes(), (self.source / 'etc/shadow').read_bytes())
        self.assertEqual((self.stage / 'etc/ws73/wifi_cali.bin').read_bytes(), b'own calibration')
        self.assertNotIn('etc/shadow', (self.stage / result['inventory'].lstrip('/')).read_text())
        self.write(selected, 'komod/test.ko', b'not configuration')
        with self.assertRaisesRegex(ValueError, 'outside the explicit migration set'):
            factory.preserve_configuration(selected, self.source / 'etc', self.stage)

    def test_rescue_accounts_require_exact_verified_cpio(self):
        data = bytearray()
        def add(name, content):
            nonlocal data
            encoded = name.encode() + b'\0'
            fields = [1, 0o100600, 0, 0, 1, 0, len(content), 0, 0, 0, 0, len(encoded), 0]
            data.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode() + encoded)
            data.extend(b'\0' * (-len(data) % 4)); data.extend(content)
            data.extend(b'\0' * (-len(data) % 4))
        for name in ('passwd', 'shadow', 'group'):
            add('etc/' + name, (self.source / 'etc' / name).read_bytes())
        add('TRAILER!!!', b'')
        cpio = self.write(self.source.parent, 'rescue.cpio', data)
        receipt = self.write(self.source.parent, 'receipt.json', json.dumps({
            'cpio_bytes': len(data), 'cpio_sha256': hashlib.sha256(data).hexdigest()}).encode())
        self.assertTrue(factory.verify_rescue_accounts(self.source / 'etc', cpio, receipt))
        self.write(self.source, 'etc/shadow', b'different standard credential')
        with self.assertRaisesRegex(ValueError, 'differs from authenticated rescue CPIO'):
            factory.verify_rescue_accounts(self.source / 'etc', cpio, receipt)


if __name__ == '__main__':
    unittest.main()
