#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check no-OOB image portability and mandatory geometry/mount rejection."""
import binascii
import base64
import copy
import importlib.util
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import flash_geometry as flash


def image(minimum=2048, leb=126976, count=17, maximum=1000):
    data = bytearray(leb * count)
    struct.pack_into('<I', data, 0, 0x06101831)
    struct.pack_into('<I', data, 16, 4096)
    data[20] = 6
    struct.pack_into('<IIII', data, 32, minimum, leb, count, maximum)
    struct.pack_into('<I', data, 4, binascii.crc32(data[8:4096]) ^ 0xffffffff)
    return bytes(data)


def profile(oob=64):
    return {'mtd': [{'device': 'mtd3', 'type': 'nand', 'size': 96 * 1024 * 1024,
                     'writesize': 2048, 'erasesize': 131072, 'oobsize': oob}],
            'ubi_devices': [{'device': 'ubi0', 'mtd_num': 3, 'min_io_size': 2048,
                             'leb_size': 126976, 'vid_offset': 2048, 'data_offset': 4096}],
            'ubi_volumes': [{'device': 'ubi0_0', 'name': 'ubifs', 'type': 'dynamic',
                             'leb_size': 126976, 'reserved_ebs': 744, 'data_bytes': 94470144}]}


class GeometryTests(unittest.TestCase):
    def test_manufacturer_independent_no_oob_image(self):
        payload = image()
        for oob in [64, 128, 256]:
            geometry, _, actual = flash.validate_volume_image(payload, profile(oob), '/dev/ubi0_0')
            self.assertEqual(geometry['observed_oob_bytes'], oob)
            self.assertEqual(actual['ubi_leb_bytes'], 126976)

    def test_equal_capacity_does_not_accept_other_geometry(self):
        wrong = profile()
        wrong['mtd'][0]['writesize'] = 4096
        wrong['ubi_devices'][0].update(min_io_size=4096, vid_offset=4096,
                                      data_offset=8192, leb_size=122880)
        wrong['ubi_volumes'][0]['leb_size'] = 122880
        with self.assertRaisesRegex(ValueError, 'geometry mismatch'):
            flash.validate_volume_image(image(), wrong, '/dev/ubi0_0')
        # Repacking for the new geometry is valid; no application recompilation.
        self.assertEqual(flash.validate_volume_image(image(4096, 122880), wrong,
                                                    '/dev/ubi0_0')[0]['page_bytes'], 4096)

    def test_superblock_crc_and_bounds(self):
        corrupt = bytearray(image())
        corrupt[40] ^= 1
        with self.assertRaisesRegex(ValueError, 'CRC'):
            flash.ubifs_geometry(corrupt)
        with self.assertRaisesRegex(ValueError, 'size'):
            flash.ubifs_geometry(image()[:-1])
        with self.assertRaisesRegex(ValueError, 'LEB count'):
            flash.validate_volume_image(image(maximum=100), profile(), '/dev/ubi0_0')
        static_prof = profile()
        static_prof['ubi_volumes'][0].update(name='rootfs', type='static', reserved_ebs=264)
        self.assertEqual(flash.validate_volume_image(image(count=71, maximum=71), static_prof, '/dev/ubi0_0')[1]['type'], 'static')
        with self.assertRaisesRegex(ValueError, 'immutable UBIFS'):
            flash.validate_volume_image(image(count=71, maximum=264), static_prof, '/dev/ubi0_0')

    def test_partition_and_layout_must_be_verified(self):
        missing = profile()
        del missing['ubi_devices'][0]['vid_offset']
        with self.assertRaisesRegex(ValueError, 'unverified'):
            flash.geometry_from_probe(missing)
        huge = profile()
        huge['mtd'][0]['size'] = 256 * 1024 * 1024
        with self.assertRaisesRegex(ValueError, 'capacity'):
            flash.geometry_from_probe(huge)

    def test_mount_and_boot_aliases(self):
        for alias in ['/dev/ubi0_0', 'ubi0_0', 'ubi0:ubifs', '/dev/ubi0:ubifs', '/dev/ubiblock0_0']:
            with self.assertRaisesRegex(ValueError, 'mounted'):
                flash.refuse_mounted_volume('/dev/ubi0_0', 'ubifs',
                    f'{alias} / ubifs rw 0 0\n', 'root=ubi0:ubifs')
            with self.assertRaisesRegex(ValueError, 'boot root'):
                flash.refuse_mounted_volume('/dev/ubi0_0', 'ubifs',
                    '/dev/root / ext4 rw 0 0\n', 'root=' + alias)
        with self.assertRaisesRegex(ValueError, 'unambiguously'):
            flash.refuse_mounted_volume('/dev/ubi0_0', 'ubifs',
                '/dev/root / ubifs rw 0 0\n', 'root=UUID=unknown')
        with self.assertRaisesRegex(ValueError, 'unambiguously'):
            flash.refuse_mounted_volume('/dev/ubi0_0', 'ubifs',
                'ubi1:system / ubifs rw 0 0\n/dev/custom-alias /data ubifs rw 0 0\n', '')
        mapped = profile()
        mapped['ubi_volumes'][0]['block_mapped'] = True
        with self.assertRaisesRegex(ValueError, 'block mapping'):
            flash.validate_volume_image(image(), mapped, '/dev/ubi0_0')
        flash.refuse_mounted_volume('/dev/ubi0_0', 'ubifs',
            'tmpfs / tmpfs rw 0 0\n', 'root=ubi0:ubifs')

    def test_ec_header_crc_and_probe_shape(self):
        header = bytearray(64)
        header[:5] = b'UBI#\x01'
        struct.pack_into('>II', header, 16, 2048, 4096)
        struct.pack_into('>I', header, 60, binascii.crc32(header[:60]) ^ 0xffffffff)
        text = ('MTD mtd3 nand 100663296 2048 131072 128\n'
                'MTD mtd3ro nand 100663296 2048 131072 128\n'
                'UBI ubi0 3 2048 126976 0 20\n'
                f'EC ubi0 0 {header.hex()}\n'
                'VOL ubi0_0 126976 744 94470144 dynamic ubifs\n')
        parsed = flash.parse_probe(text)
        self.assertEqual(len(parsed['mtd']), 1)
        self.assertEqual(flash.geometry_from_probe(parsed)['ubi_vid_offset'], 2048)
        encoded = text.replace('EC ubi0 0 ' + header.hex(), 'EC64 ubi0 0 ' + base64.b64encode(header).decode())
        self.assertEqual(flash.geometry_from_probe(flash.parse_probe(encoded))['ubi_vid_offset'], 2048)
        corrupt = bytearray(header)
        corrupt[16] ^= 1
        parsed = flash.parse_probe(text.replace(header.hex(), corrupt.hex()))
        with self.assertRaisesRegex(ValueError, 'unverified'):
            flash.geometry_from_probe(parsed)

    def test_telnet_live_root_refused_before_upload(self):
        spec = importlib.util.spec_from_file_location('camera_telnet', ROOT / 'scripts/telnet-deploy.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # A valid existing release image can be used when available. Synthetic
        # data above only tests format compatibility, never programs a device.
        import tempfile
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rootfs.ubifs'
            path.write_bytes(image())
            calls = []
            class Telnet:
                def run(self, command, **kwargs):
                    calls.append(command)
                    if command == flash.PROBE_COMMAND:
                        return ''
                    raise AssertionError('unexpected staging/write command')
            # Inject a structured probe to isolate the early active-root guard.
            original = module.parse_probe
            module.parse_probe = lambda text: copy.deepcopy(profile())
            class MountedTelnet(Telnet):
                def run(self, command, **kwargs):
                    if command == 'cat /proc/mounts':
                        calls.append(command)
                        return 'ubi0:ubifs / ubifs rw 0 0\n'
                    if command == 'cat /proc/cmdline':
                        calls.append(command)
                        return 'root=ubi0:ubifs'
                    return super().run(command, **kwargs)
            try:
                with self.assertRaisesRegex(SystemExit, 'mounted'):
                    module.flash_rootfs(MountedTelnet(), SimpleNamespace(image=path, volume='/dev/ubi0_0'))
                self.assertFalse(any('mount -t' in c or 'base64 -d' in c or 'ubiupdatevol' in c for c in calls))
            finally:
                module.parse_probe = original


if __name__ == '__main__':
    unittest.main()
