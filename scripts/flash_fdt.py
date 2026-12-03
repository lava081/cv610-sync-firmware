#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Reject unreviewed CV610 device-tree changes before selecting an RT image.

Only the four bootloader fixups observed and audited on these boards may differ.
This module reads local FDT files; it never contacts a camera or writes flash.
The caller binds the returned receipt to its authenticated target and verified
FIT, kernel build and module manifest using the existing package checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import struct

MAX_DTB_BYTES = 1024 * 1024
COMPATIBLE = b'hisilicon,hi3516cv610\0'
STATIC_MEMORY = bytes.fromhex('40000000c0000000')
RUNTIME_MEMORY = bytes.fromhex('4000000004000000')
BOOTARGS = ('mem=40m console=ttyAMA0,115200 clk_ignore_unused root=ubi0:ubifs '
            'rootfstype=ubifs rw ubi.mtd=3 '
            'mtdparts=nand:512K(boot),512K(env),4M(kernel),96M(rootfs)')
FIXUPS = frozenset({('/chosen', 'bootargs'), ('/chosen', 'u-boot,bootconf'),
                    ('/chosen', 'u-boot,version'), ('/memory', 'reg')})


def _fail(message: str) -> None:
    raise ValueError('FDT compatibility: ' + message)


def parse_fdt(data: bytes) -> dict:
    """Parse bounded FDT v17 semantics without requiring dtc or Python addons."""
    if not 40 <= len(data) <= MAX_DTB_BYTES:
        _fail('DTB size is outside the supported bound')
    header = struct.unpack_from('>10I', data)
    magic, total, off_tree, off_strings, off_reserve, version, last, _, str_len, tree_len = header
    if magic != 0xd00dfeed or not 40 <= total <= len(data):
        _fail('invalid header or total size')
    if version != 17 or last > 17:
        _fail('unsupported FDT version')
    if (off_tree % 4 or off_reserve % 8 or off_tree < 40 or off_strings < 40
            or off_reserve < 40 or tree_len < 4 or off_tree + tree_len > total
            or off_strings + str_len > total or off_reserve + 16 > total):
        _fail('invalid block bounds or alignment')
    if max(off_tree, off_strings) < min(off_tree + tree_len, off_strings + str_len):
        _fail('overlapping structure and strings blocks')
    strings = data[off_strings:off_strings + str_len]
    reserved = []
    pos = off_reserve
    while True:
        if pos + 16 > total or len(reserved) >= 128:
            _fail('unterminated or oversized memory reservation table')
        if (max(pos, off_tree) < min(pos + 16, off_tree + tree_len)
                or max(pos, off_strings) < min(pos + 16, off_strings + str_len)):
            _fail('memory reservation table overlaps another block')
        address, size = struct.unpack_from('>QQ', data, pos)
        pos += 16
        if address == size == 0:
            break
        if size == 0 or address + size > 1 << 64:
            _fail('invalid memory reservation')
        reserved.append([address, size])

    nodes: dict[str, dict[str, str]] = {}
    stack: list[str] = []
    pos, end = off_tree, off_tree + tree_len
    ended = False
    while pos + 4 <= end:
        token = struct.unpack_from('>I', data, pos)[0]
        pos += 4
        if token == 1:  # FDT_BEGIN_NODE
            zero = data.find(b'\0', pos, end)
            if zero < 0:
                _fail('unterminated node name')
            try:
                name = data[pos:zero].decode('ascii')
            except UnicodeDecodeError:
                _fail('invalid node name')
            if '/' in name or (not stack and (name or nodes)) or (stack and not name):
                _fail('invalid root or child node name')
            stack.append(name)
            if len(stack) > 64 or len(nodes) >= 2048:
                _fail('device-tree nesting or node count exceeds limit')
            path = '/' + '/'.join(stack[1:])
            if path in nodes:
                _fail('duplicate node')
            nodes[path] = {}
            pos = (zero + 4) & ~3
        elif token == 2:  # FDT_END_NODE
            if not stack:
                _fail('unbalanced node end')
            stack.pop()
        elif token == 3:  # FDT_PROP
            if not stack or pos + 8 > end:
                _fail('property outside a node or truncated property')
            length, name_offset = struct.unpack_from('>II', data, pos)
            pos += 8
            if name_offset >= len(strings) or length > MAX_DTB_BYTES or pos + length > end:
                _fail('property exceeds block bounds')
            zero = strings.find(b'\0', name_offset)
            if zero < 0:
                _fail('unterminated property name')
            try:
                name = strings[name_offset:zero].decode('ascii')
            except UnicodeDecodeError:
                _fail('invalid property name')
            props = nodes['/' + '/'.join(stack[1:])]
            if not name or '/' in name or name in props:
                _fail('empty, invalid or duplicate property name')
            props[name] = data[pos:pos + length].hex()
            pos = (pos + length + 3) & ~3
        elif token == 4:  # FDT_NOP
            continue
        elif token == 9:  # FDT_END
            if stack or '/' not in nodes:
                _fail('unclosed or missing root node')
            ended = True
            break
        else:
            _fail('unknown structure token')
    if not ended:
        _fail('missing structure end')
    return {'reserved_memory_entries': reserved, 'nodes': nodes}


def _bytes(tree: dict, node: str, prop: str) -> bytes:
    try:
        return bytes.fromhex(tree['nodes'][node][prop])
    except KeyError:
        _fail('missing required node/property: ' + node + '/' + prop)


def _string(value: bytes, label: str) -> str:
    if not value.endswith(b'\0') or b'\0' in value[:-1]:
        _fail(label + ' must be one terminated string')
    try:
        return value[:-1].decode('ascii')
    except UnicodeDecodeError:
        _fail(label + ' must be ASCII')


def _validate_tree(tree: dict, *, static: bool) -> None:
    if _bytes(tree, '/', 'compatible') != COMPATIBLE:
        _fail('unsupported SoC compatible')
    for name in ('#address-cells', '#size-cells'):
        if _bytes(tree, '/', name) != struct.pack('>I', 1):
            _fail('unsupported root address/size cell format')
    if _bytes(tree, '/memory', 'device_type') != b'memory\0':
        _fail('unexpected memory device type')
    memory = _bytes(tree, '/memory', 'reg')
    if static and memory != STATIC_MEMORY:
        _fail('selected static memory is not the audited bootloader placeholder')
    if not static and memory not in (STATIC_MEMORY, RUNTIME_MEMORY):
        _fail('runtime memory base or size is outside the audited board range')
    args = _bytes(tree, '/chosen', 'bootargs')
    chosen = tree['nodes']['/chosen']
    if static:
        if args != b'\0' or any(name in chosen for name in ('u-boot,bootconf', 'u-boot,version')):
            _fail('selected static tree contains runtime chosen values')
    elif args != b'\0':
        text = _string(args, 'bootargs')
        tokens = text.split(' ')
        # Reject duplicates, unknown options and alternate memory/partition maps.
        if len(tokens) != len(BOOTARGS.split(' ')) or set(tokens) != set(BOOTARGS.split(' ')):
            _fail('runtime bootargs differ from audited memory/root/partition configuration')
    for name in ('u-boot,bootconf', 'u-boot,version'):
        if name not in chosen:
            continue
        text = _string(bytes.fromhex(chosen[name]), name)
        if name == 'u-boot,bootconf' and text != 'config-1':
            _fail('unexpected bootloader FIT configuration')
        if name == 'u-boot,version' and not re.fullmatch(r'20[0-9]{2}\.[0-9]{2}(?:[-+._A-Za-z0-9]{1,64})?', text):
            _fail('invalid bootloader version shape')


def _fingerprint(tree: dict) -> str:
    canonical = json.dumps(tree, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(canonical).hexdigest()


def audit_runtime_fdt(runtime_dtb: Path, static_dtb: Path) -> dict:
    """Return a fresh receipt, or raise ValueError on any unaudited difference."""
    runtime_dtb, static_dtb = Path(runtime_dtb), Path(static_dtb)
    for path in (runtime_dtb, static_dtb):
        if not 40 <= path.stat().st_size <= MAX_DTB_BYTES:
            _fail('DTB size is outside the supported bound')
    runtime_data, static_data = runtime_dtb.read_bytes(), static_dtb.read_bytes()
    runtime, static = parse_fdt(runtime_data), parse_fdt(static_data)
    _validate_tree(static, static=True)
    _validate_tree(runtime, static=False)
    if runtime['reserved_memory_entries'] != static['reserved_memory_entries']:
        _fail('memory reservation map changed')
    if runtime['nodes'].keys() != static['nodes'].keys():
        _fail('hardware node set changed')
    differences = []
    for node in sorted(static['nodes']):
        old, new = static['nodes'][node], runtime['nodes'][node]
        for name in sorted(old.keys() | new.keys()):
            before, after = old.get(name), new.get(name)
            if before == after:
                continue
            if (node, name) not in FIXUPS:
                _fail('unaudited hardware property changed: ' + node + '/' + name)
            differences.append({'node': node, 'property': name,
                                'static_hex': before, 'runtime_hex': after})
    # Reconstruct only from the observed tree; never substitute unrelated nodes.
    normalized = json.loads(json.dumps(runtime))
    for difference in differences:
        props = normalized['nodes'][difference['node']]
        name, value = difference['property'], difference['static_hex']
        if value is None:
            props.pop(name)
        else:
            props[name] = value
    if normalized != static:
        _fail('normalization did not reproduce selected static hardware tree')
    memory = _bytes(runtime, '/memory', 'reg')
    base, size = struct.unpack('>II', memory)
    bootargs = _string(_bytes(runtime, '/chosen', 'bootargs'), 'bootargs')
    return {
        'format': 1, 'decision': 'REUSE_VERIFIED_STATIC_FDT_AND_RT_KERNEL',
        'runtime_fdt': {'path': str(runtime_dtb), 'sha256': hashlib.sha256(runtime_data).hexdigest(),
                        'bytes': len(runtime_data)},
        'selected_static_fdt': {'path': str(static_dtb), 'sha256': hashlib.sha256(static_data).hexdigest(),
                               'bytes': len(static_data)},
        'differences': differences, 'runtime_bootargs': bootargs,
        'runtime_memory_base': base, 'runtime_memory_bytes': size,
        'hardware_fingerprint_algorithm': 'SHA256 canonical JSON {reserved_memory_entries,nodes}; '
            'properties are hex bytes; sorted keys compact separators; restore only four '
            'audited bootloader fixups to selected static values',
        'expected_static_tree_fingerprint': _fingerprint(static),
        'normalized_runtime_tree_fingerprint': _fingerprint(normalized),
        'all_other_nodes_and_properties_equal': True,
        'unknown_hardware_differences_allowed': False,
        'boot_env_modified': False, 'runtime_fdt_embedded_in_firmware': False,
        'mac_or_rng_properties_added_or_changed': False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dtb', type=Path, required=True)
    parser.add_argument('--static-dtb', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = audit_runtime_fdt(args.runtime_dtb, args.static_dtb)
    except (OSError, ValueError) as error:
        parser.exit(1, str(error) + '\n')
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')


if __name__ == '__main__':
    main()
