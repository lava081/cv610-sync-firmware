#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
import importlib.util
import json
from pathlib import Path
import struct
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
                board.validate_rt_drivers(p, {'kernel_release': '5.10.221-rt113'}, p)

    def test_ordinary_kernel_cannot_enter_rt_driver_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'pinned RT kernel'):
                board.validate_rt_drivers(Path(tmp), {'kernel_release': '5.10.221'}, Path(tmp))


if __name__ == '__main__':
    unittest.main()
