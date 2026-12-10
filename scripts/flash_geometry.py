#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""NAND/UBI image compatibility, independent of manufacturer part numbers."""
import base64
import binascii
import json
from pathlib import Path
import re
import struct

CAPACITY_LIMIT = 128 * 1024 * 1024

# Read sysfs and corrected MTD data only. No exports, attach, erase or writes.
# EC headers identify the actual VID/data offsets; capacity alone cannot do so.
PROBE_COMMAND = r'''for p in /sys/class/mtd/mtd[0-9]*; do
    case "$p" in *ro) continue;; esac
    [ -r "$p/size" ] || continue
    echo "MTD ${p##*/} $(cat "$p/type") $(cat "$p/size") $(cat "$p/writesize") $(cat "$p/erasesize") $(cat "$p/oobsize")"
done
for p in /sys/class/ubi/ubi[0-9]*; do
    [ -r "$p/mtd_num" ] || continue
    u=${p##*/}; m=$(cat "$p/mtd_num"); e=$(cat "/sys/class/mtd/mtd$m/erasesize")
    echo "UBI $u $m $(cat "$p/min_io_size") $(cat "$p/eraseblock_size") $(cat "$p/bad_peb_count") $(cat "$p/reserved_for_bad")"
    for i in 0 1 2 3 4 5 6 7; do
        h=$(dd if="/dev/mtd$m" bs=64 skip=$((i*e/64)) count=1 2>/dev/null | base64 | tr -d ' \n')
        echo "EC64 $u $i $h"
    done
done
for p in /sys/class/ubi/ubi[0-9]*_[0-9]*; do
    [ -r "$p/usable_eb_size" ] || continue
    echo "VOL ${p##*/} $(cat "$p/usable_eb_size") $(cat "$p/reserved_ebs") $(cat "$p/data_bytes") $(cat "$p/type") $(cat "$p/name")"
done
for p in /sys/class/block/ubiblock[0-9]*_[0-9]*; do
    [ -e "$p" ] && echo "BLOCK ${p##*/}"
done
true'''


def parse_probe(text):
    result = {'format': 1, 'mtd': [], 'ubi_devices': [], 'ubi_volumes': []}
    ec = {}
    blocks = set()
    for line in text.splitlines():
        row = line.split()
        if not row:
            continue
        if row[0] == 'MTD' and len(row) == 7 and re.fullmatch(r'mtd\d+', row[1]):
            result['mtd'].append(dict(zip(
                ['device', 'type', 'size', 'writesize', 'erasesize', 'oobsize'],
                row[1:3] + [int(x) for x in row[3:]])))
        elif row[0] == 'UBI' and len(row) == 7 and re.fullmatch(r'ubi\d+', row[1]):
            result['ubi_devices'].append(dict(zip(
                ['device', 'mtd_num', 'min_io_size', 'leb_size', 'bad_peb_count', 'reserved_for_bad'],
                row[1:2] + [int(x) for x in row[2:]])))
        elif row[0] == 'VOL' and len(row) >= 7 and re.fullmatch(r'ubi\d+_\d+', row[1]):
            result['ubi_volumes'].append({
                'device': row[1], 'leb_size': int(row[2]), 'reserved_ebs': int(row[3]),
                'data_bytes': int(row[4]), 'type': row[5], 'name': ' '.join(row[6:])})
        elif row[0] in ['EC', 'EC64'] and len(row) == 4:
            try:
                header = bytes.fromhex(row[3]) if row[0] == 'EC' else base64.b64decode(row[3], validate=True)
            except (ValueError, binascii.Error):
                continue
            if len(header) != 64 or header[:4] != b'UBI#' or header[4] != 1:
                continue
            if (binascii.crc32(header[:60]) ^ 0xffffffff) != struct.unpack_from('>I', header, 60)[0]:
                continue
            layout = struct.unpack_from('>II', header, 16)
            if row[1] in ec and ec[row[1]] != layout:
                raise ValueError('inconsistent UBI EC header geometry')
            ec[row[1]] = layout
        elif row[0] == 'BLOCK' and len(row) == 2 and re.fullmatch(r'ubiblock\d+_\d+', row[1]):
            blocks.add(row[1].replace('ubiblock', 'ubi', 1))
    for ubi in result['ubi_devices']:
        if ubi['device'] in ec:
            ubi['vid_offset'], ubi['data_offset'] = ec[ubi['device']]
    for volume in result['ubi_volumes']:
        volume['block_mapped'] = volume['device'] in blocks
    return result


def validate_geometry(g):
    """Validate a no-OOB image recipe, not a particular chip identity."""
    for key in ['page_bytes', 'min_io_bytes', 'erase_bytes', 'ubi_vid_offset',
                'ubi_data_offset', 'ubi_leb_bytes']:
        if type(g.get(key)) is not int or g[key] <= 0:
            raise ValueError('missing/invalid geometry: ' + key)
    page, minimum, erase = g['page_bytes'], g['min_io_bytes'], g['erase_bytes']
    if page < 512 or page > 16384 or page & (page - 1):
        raise ValueError('unsupported NAND page geometry')
    if minimum < page or minimum & (minimum - 1) or erase % minimum or erase <= 2 * minimum:
        raise ValueError('invalid NAND/UBI minimum I/O geometry')
    vid, data, leb = g['ubi_vid_offset'], g['ubi_data_offset'], g['ubi_leb_bytes']
    if vid < 64 or vid % 64 or data % minimum or data < vid + 64 or data + leb != erase:
        raise ValueError('inconsistent UBI VID/data/LEB geometry')
    # ubinize derives data offset from VID offset and the minimum I/O size.
    if ((vid + 64 + minimum - 1) // minimum) * minimum != data:
        raise ValueError('UBI layout cannot be reproduced by this image recipe')
    partition = g.get('partition_bytes', CAPACITY_LIMIT)
    if type(partition) is not int or partition <= 0 or partition > CAPACITY_LIMIT or partition % erase:
        raise ValueError('target partition is unaligned or exceeds the 128 MiB firmware capacity limit')
    return g


def default_geometry():
    return validate_geometry({'page_bytes': 2048, 'min_io_bytes': 2048, 'erase_bytes': 131072,
                              'ubi_vid_offset': 2048, 'ubi_data_offset': 4096,
                              'ubi_leb_bytes': 126976, 'source': 'default-template'})


def geometry_from_probe(profile, ubi_device=None):
    if 'flash_profile' in profile:
        profile = profile['flash_profile']
    devices = profile.get('ubi_devices', [])
    if ubi_device:
        devices = [d for d in devices if d['device'] == ubi_device]
    if len(devices) != 1:
        raise ValueError('select one probed attached UBI device with --ubi-device ubiN')
    ubi = devices[0]
    mtds = [m for m in profile.get('mtd', []) if m['device'] == 'mtd' + str(ubi['mtd_num'])]
    if len(mtds) != 1 or mtds[0]['type'] not in ['nand', 'mlc-nand']:
        raise ValueError('attached UBI device must refer to a probed NAND MTD partition')
    mtd = mtds[0]
    if 'vid_offset' not in ubi or 'data_offset' not in ubi:
        raise ValueError('no valid UBI EC header found: VID/data offsets are unverified')
    return validate_geometry({
        'page_bytes': mtd['writesize'], 'min_io_bytes': ubi['min_io_size'],
        'erase_bytes': mtd['erasesize'], 'ubi_vid_offset': ubi['vid_offset'],
        'ubi_data_offset': ubi['data_offset'], 'ubi_leb_bytes': ubi['leb_size'],
        'observed_oob_bytes': mtd['oobsize'], 'partition_bytes': mtd['size'],
        'source': 'mtd-ubi-probe', 'ubi_device': ubi['device'], 'mtd_device': mtd['device']})


def load_geometry(path=None, ubi_device=None):
    return geometry_from_probe(json.loads(Path(path).read_text()), ubi_device) if path else default_geometry()


def ubifs_geometry(data):
    if len(data) < 48 or data[:4] != bytes.fromhex('31181006') or data[20] != 6:
        raise ValueError('expected UBIFS volume content, not UBI/JFFS2/full-flash data')
    length = struct.unpack_from('<I', data, 16)[0]
    if length < 48 or length > len(data) or (binascii.crc32(data[8:length]) ^ 0xffffffff) != struct.unpack_from('<I', data, 4)[0]:
        raise ValueError('invalid UBIFS superblock length/CRC')
    minimum, leb, count, maximum = struct.unpack_from('<IIII', data, 32)
    if not minimum or not leb or not count or maximum < count or leb % minimum:
        raise ValueError('invalid UBIFS superblock geometry')
    if len(data) % leb or len(data) != count * leb or len(data) > CAPACITY_LIMIT:
        raise ValueError('UBIFS image size does not match its declared LEB count')
    return {'min_io_bytes': minimum, 'ubi_leb_bytes': leb, 'leb_count': count, 'max_leb_count': maximum}


def validate_volume_image(data, profile, volume):
    if not re.fullmatch(r'/dev/ubi\d+_\d+', volume):
        raise ValueError('explicit /dev/ubiN_M required')
    device = volume.removeprefix('/dev/').split('_')[0]
    geometry = geometry_from_probe(profile, device)
    if 'flash_profile' in profile:
        profile = profile['flash_profile']
    volumes = [v for v in profile['ubi_volumes'] if '/dev/' + v['device'] == volume]
    if len(volumes) != 1 or volumes[0]['type'] not in ('dynamic', 'static'):
        raise ValueError('target must be a probed dynamic or static UBI volume')
    target = volumes[0]
    if target.get('block_mapped'):
        raise ValueError('REFUSED: target has a UBI block mapping')
    image = ubifs_geometry(data)
    if image['min_io_bytes'] != geometry['min_io_bytes'] or image['ubi_leb_bytes'] != target['leb_size']:
        raise ValueError('image/target geometry mismatch; regenerate with --geometry-from before flashing')
    if target['type'] == 'static':
        if image['leb_count'] != image['max_leb_count'] or image['leb_count'] > target['reserved_ebs']:
            raise ValueError('static UBI volume requires immutable UBIFS LEB count matching max_leb_count')
    elif image['leb_count'] > target['reserved_ebs'] or target['reserved_ebs'] > image['max_leb_count']:
        raise ValueError('target volume LEB count is outside the UBIFS image range')
    if target['reserved_ebs'] * target['leb_size'] > geometry['partition_bytes']:
        raise ValueError('UBI volume exceeds its actual MTD partition')
    return geometry, target, image


def refuse_mounted_volume(volume, name, mounts, cmdline):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
        raise ValueError('volume name cannot be safely matched to mount aliases')
    node = volume.removeprefix('/dev/')
    device, index = node.split('_')
    aliases = {volume, node, device + ':' + name, '/dev/' + device + ':' + name,
               '/dev/ubiblock' + device[3:] + '_' + index}
    root_type = ''
    for row in mounts.splitlines():
        fields = row.split()
        if len(fields) >= 3:
            if fields[0] in aliases:
                raise ValueError('REFUSED: target UBI volume is mounted')
            if fields[2] == 'ubifs' and not re.fullmatch(r'(?:/dev/)?ubi\d+(?:_\d+|:[A-Za-z0-9_.-]+)', fields[0]):
                raise ValueError('REFUSED: mounted UBIFS volume cannot be identified unambiguously')
            if fields[1] == '/':
                root_type = fields[2]
    if not root_type:
        raise ValueError('REFUSED: root mount information unavailable')
    if any(word.removeprefix('root=') in aliases for word in cmdline.split() if word.startswith('root=')):
        if root_type not in ['tmpfs', 'ramfs', 'rootfs']:
            raise ValueError('REFUSED: target is the active boot root')
