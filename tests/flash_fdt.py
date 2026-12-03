#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Synthetic FDT fixtures only; no camera data or board access."""
import copy
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from flash_fdt import (BOOTARGS, COMPATIBLE, RUNTIME_MEMORY, STATIC_MEMORY,
                       audit_runtime_fdt, parse_fdt)


def cell(number):
    return struct.pack('>I', number)


def fixture_tree():
    return {
        'reserved_memory_entries': [],
        'nodes': {
            '/': {'compatible': COMPATIBLE.hex(), '#address-cells': cell(1).hex(),
                  '#size-cells': cell(1).hex(), 'model': b'Synthetic test board\0'.hex()},
            '/chosen': {'bootargs': b'\0'.hex()},
            '/memory': {'device_type': b'memory\0'.hex(), 'reg': STATIC_MEMORY.hex()},
            '/soc': {'compatible': b'simple-bus\0'.hex()},
            '/soc/ethernet@10290000': {'status': b'okay\0'.hex(),
                                      'reg': (cell(0x10290000) + cell(0x10000)).hex()},
        },
    }


def encode(tree, *, padding=0, reverse=False):
    """Encode synthetic semantics with independent string/structure ordering."""
    strings = bytearray()
    offsets = {}
    for props in tree['nodes'].values():
        for name in sorted(props, reverse=reverse):
            if name not in offsets:
                offsets[name] = len(strings)
                strings.extend(name.encode() + b'\0')
    structure = bytearray()
    def word(value):
        structure.extend(cell(value))
    def pad():
        structure.extend(b'\0' * (-len(structure) % 4))
    def node(path):
        word(1)
        structure.extend((path.rsplit('/', 1)[-1] if path != '/' else '').encode() + b'\0')
        pad()
        for name, value in sorted(tree['nodes'][path].items(), reverse=reverse):
            data = bytes.fromhex(value)
            word(3); word(len(data)); word(offsets[name])
            structure.extend(data); pad()
        children = [name for name in tree['nodes'] if name != path and
                    (name.rsplit('/', 1)[0] or '/') == path]
        for child in sorted(children, reverse=reverse):
            node(child)
        word(2)
    node('/')
    word(9)
    reserves = b''.join(struct.pack('>QQ', *row) for row in tree['reserved_memory_entries']) + b'\0' * 16
    tree_offset = 40 + len(reserves)
    strings_offset = tree_offset + len(structure)
    total = strings_offset + len(strings) + padding
    header = struct.pack('>10I', 0xd00dfeed, total, tree_offset, strings_offset, 40,
                         17, 16, 0, len(strings), len(structure))
    return header + reserves + structure + strings + b'\0' * padding


class Guards(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='flash-fdt-synthetic-')
        self.directory = Path(self.temporary.name)
        self.static, self.runtime = fixture_tree(), fixture_tree()
        chosen = self.runtime['nodes']['/chosen']
        chosen['bootargs'] = (BOOTARGS.encode() + b'\0').hex()
        chosen['u-boot,bootconf'] = b'config-1\0'.hex()
        chosen['u-boot,version'] = b'2022.07\0'.hex()
        self.runtime['nodes']['/memory']['reg'] = RUNTIME_MEMORY.hex()

    def tearDown(self):
        self.temporary.cleanup()

    def audit(self):
        static, runtime = self.directory / 'static.dtb', self.directory / 'runtime.dtb'
        static.write_bytes(encode(self.static))
        runtime.write_bytes(encode(self.runtime, padding=128, reverse=True))
        return audit_runtime_fdt(runtime, static)

    def test_four_bootloader_fixups_are_bound_to_actual_files(self):
        receipt = self.audit()
        self.assertEqual(len(receipt['differences']), 4)
        self.assertEqual(receipt['runtime_memory_bytes'], 64 * 1024 * 1024)
        self.assertEqual(receipt['expected_static_tree_fingerprint'],
                         receipt['normalized_runtime_tree_fingerprint'])
        self.assertEqual(receipt['runtime_fdt']['sha256'],
                         hashlib.sha256((self.directory / 'runtime.dtb').read_bytes()).hexdigest())
        self.assertTrue(receipt['all_other_nodes_and_properties_equal'])
        self.assertFalse(receipt['unknown_hardware_differences_allowed'])

    def test_identical_semantics_and_different_padding_order_pass(self):
        self.runtime = copy.deepcopy(self.static)
        receipt = self.audit()
        self.assertEqual(receipt['differences'], [])
        self.assertNotEqual(receipt['runtime_fdt']['sha256'], receipt['selected_static_fdt']['sha256'])

    def test_byte_identical_tree_passes(self):
        path = self.directory / 'same.dtb'
        path.write_bytes(encode(self.static))
        self.assertEqual(audit_runtime_fdt(path, path)['differences'], [])

    def test_unknown_hardware_node_rejected(self):
        self.runtime['nodes']['/soc/extra'] = {'status': b'okay\0'.hex()}
        with self.assertRaisesRegex(ValueError, 'node set'):
            self.audit()

    def test_immutable_property_change_rejected(self):
        self.runtime['nodes']['/soc/ethernet@10290000']['status'] = b'disabled\0'.hex()
        with self.assertRaisesRegex(ValueError, 'hardware property'):
            self.audit()

    def test_added_mac_rejected(self):
        self.runtime['nodes']['/soc/ethernet@10290000']['local-mac-address'] = bytes.fromhex('020000000001').hex()
        with self.assertRaisesRegex(ValueError, 'hardware property'):
            self.audit()

    def test_rng_seed_is_not_a_general_bootloader_exception(self):
        self.runtime['nodes']['/chosen']['rng-seed'] = b'synthetic-seed'.hex()
        with self.assertRaisesRegex(ValueError, 'hardware property'):
            self.audit()

    def test_reserved_memory_change_rejected(self):
        self.runtime['reserved_memory_entries'] = [[0x427f0000, 0x10000]]
        with self.assertRaisesRegex(ValueError, 'reservation map'):
            self.audit()

    def test_malicious_or_wrong_bootargs_rejected(self):
        for args in (BOOTARGS + ' init=/bin/sh', BOOTARGS.replace('40m', '128m'),
                     BOOTARGS.replace('96M(rootfs)', '64M(rootfs)'), BOOTARGS + ' rw',
                     BOOTARGS.replace('ubi.mtd=3', 'ubi.mtd=2'), BOOTARGS + '\n'):
            with self.subTest(args=args):
                self.runtime['nodes']['/chosen']['bootargs'] = (args.encode() + b'\0').hex()
                with self.assertRaisesRegex(ValueError, 'bootargs'):
                    self.audit()

    def test_bootargs_reordering_without_changes_passes(self):
        self.runtime['nodes']['/chosen']['bootargs'] = (' '.join(reversed(BOOTARGS.split())).encode() + b'\0').hex()
        self.audit()

    def test_memory_base_size_and_multiple_ranges_rejected(self):
        for value in (cell(0x41000000) + cell(0x4000000), cell(0x40000000) + cell(0x8000000),
                      RUNTIME_MEMORY * 2):
            self.runtime['nodes']['/memory']['reg'] = value.hex()
            with self.assertRaisesRegex(ValueError, 'memory base or size'):
                self.audit()

    def test_non_cv610_and_multi_compatible_rejected(self):
        for value in (b'hisilicon,hi3516cv608\0', COMPATIBLE + b'unknown-board\0'):
            self.runtime['nodes']['/']['compatible'] = value.hex()
            with self.assertRaisesRegex(ValueError, 'compatible'):
                self.audit()

    def test_address_cell_format_change_rejected(self):
        self.runtime['nodes']['/']['#address-cells'] = cell(2).hex()
        with self.assertRaisesRegex(ValueError, 'cell format'):
            self.audit()

    def test_bootloader_strings_have_strict_shape(self):
        for key, value in (('u-boot,bootconf', b'other\0'),
                           ('u-boot,version', b'2022.07\0extra\0'),
                           ('u-boot,version', b'2022.07\n\0')):
            with self.subTest(key=key, value=value):
                saved = self.runtime['nodes']['/chosen'][key]
                self.runtime['nodes']['/chosen'][key] = value.hex()
                with self.assertRaises(ValueError):
                    self.audit()
                self.runtime['nodes']['/chosen'][key] = saved

    def test_static_tree_must_not_embed_runtime_chosen(self):
        self.static['nodes']['/chosen']['bootargs'] = (BOOTARGS.encode() + b'\0').hex()
        with self.assertRaisesRegex(ValueError, 'static tree contains runtime'):
            self.audit()

    def test_missing_required_property_fails_closed(self):
        del self.runtime['nodes']['/memory']['reg']
        with self.assertRaisesRegex(ValueError, 'missing required'):
            self.audit()

    def test_truncated_header_and_properties_fail_closed(self):
        valid = encode(self.runtime)
        for data in (valid[:30], valid[:-1], b'\0' * 100):
            with self.subTest(length=len(data)):
                with self.assertRaises(ValueError):
                    parse_fdt(data)

    def test_duplicate_nodes_rejected(self):
        self.runtime['nodes']['/soc/ethernet@10290001'] = {'status': b'okay\0'.hex()}
        data = encode(self.runtime).replace(b'ethernet@10290001', b'ethernet@10290000')
        with self.assertRaisesRegex(ValueError, 'duplicate node'):
            parse_fdt(data)

    def test_duplicate_properties_rejected(self):
        data = bytearray(encode(self.static))
        tree_offset = struct.unpack_from('>I', data, 8)[0]
        # Empty root name occupies four bytes; first two properties are each
        # a 12-byte header followed by a four-byte address/size cell.
        first_property = tree_offset + 8
        first_name = struct.unpack_from('>I', data, first_property + 8)[0]
        struct.pack_into('>I', data, first_property + 16 + 8, first_name)
        with self.assertRaisesRegex(ValueError, 'duplicate property'):
            parse_fdt(bytes(data))

    def test_overlap_and_unbalanced_structure_rejected(self):
        data = bytearray(encode(self.runtime))
        struct.pack_into('>I', data, 12, 56)  # strings overlaps structure
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            parse_fdt(bytes(data))
        data = bytearray(encode(self.runtime))
        struct.pack_into('>I', data, 56, 2)  # root begins with END_NODE
        with self.assertRaisesRegex(ValueError, 'unbalanced'):
            parse_fdt(bytes(data))


if __name__ == '__main__':
    unittest.main(verbosity=2)
