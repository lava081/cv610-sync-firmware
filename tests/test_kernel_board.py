#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('board_kernel', ROOT / 'scripts/repack-board-kernel.py')
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class BoardKernel(unittest.TestCase):
    def test_zimage_without_append_stays_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            image = bytearray(48)
            struct.pack_into('<III', image, 0x24, 0x016f2818, 0, 48)
            (p / 'z').write_bytes(image)
            (p / 'dtb').write_bytes(b'replacement')
            self.assertFalse(board.replace_appended_dtb(p / 'z', p / 'dtb')['present'])
            self.assertEqual((p / 'z').read_bytes(), image)

    def test_unrecognized_zimage_tail_is_not_silently_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            image = bytearray(48)
            struct.pack_into('<III', image, 0x24, 0x016f2818, 0, 48)
            (p / 'z').write_bytes(image + b'unknown board payload')
            (p / 'dtb').write_bytes(b'replacement')
            with self.assertRaisesRegex(ValueError, 'trailing data'):
                board.replace_appended_dtb(p / 'z', p / 'dtb')

    def test_same_rt_release_does_not_allow_wrong_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / '.config').write_text('CONFIG_PREEMPT_RT=y\n')
            (p / 'identity.json').write_text(json.dumps({'kernel_config_sha256': '0' * 64}))
            with self.assertRaisesRegex(ValueError, 'kernel_config_sha256'):
                board.validate_rt_drivers(p, {'kernel_release': '5.10.221-rt113', 'module_vermagic': '5.10.221-rt113 SMP preempt_rt mod_unload ARMv7 thumb2 p2v8'}, p)

    def test_non_rt_release_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'pinned RT kernel'):
                board.validate_rt_drivers(Path(tmp), {'kernel_release': '5.10.221'}, Path(tmp))


    def test_rt_label_without_compiled_preempt_rt_flag_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'missing preempt_rt'):
                board.validate_rt_drivers(Path(tmp), {'kernel_release': '5.10.221-rt113',
                    'module_vermagic': '5.10.221-rt113 SMP mod_unload ARMv7 thumb2 p2v8'}, Path(tmp))

    def test_repack_cli_requires_matching_rt_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'output'
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/repack-board-kernel.py'),
                '--factory-fit', 'not-read-before-argument-validation', '--output-dir', str(out)],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('--rt-drivers', result.stderr)
            self.assertFalse(out.exists())

    def test_build_cli_has_no_variant_switch(self):
        for option in ['--normal', '--rt']:
            result = subprocess.run(['bash', str(ROOT / 'scripts/build-kernel.sh'), option],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('Usage:', result.stderr)

    def test_build_requires_private_factory_fit_before_mutation(self):
        result = subprocess.run(['bash', str(ROOT / 'scripts/build-kernel.sh'), '--factory-fit',
            '/nonexistent-factory-fit-for-cli-test'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('private factory FIT is required', result.stderr)


if __name__ == '__main__':
    unittest.main()
