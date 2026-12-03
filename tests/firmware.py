#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Validate generated SPI-NAND artifacts without accessing a device."""
import binascii
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / 'artifacts/cam-0.1.0-dev5-rt'
CAPACITY = 128 * 1024 * 1024


def crc(data):
    return binascii.crc32(data) ^ 0xffffffff


manifest = json.loads((OUT / 'manifest.json').read_text())
variant = manifest['variant']
assert variant == 'rt'
for name in ['rootfs.ubi', 'rootfs.ubifs', 'rootfs.nand.jffs2', 'kernel-reference.uImage']:
    assert 0 < (OUT / name).stat().st_size <= CAPACITY, name
assert manifest['flash_capacity_check']['minimum_ubi_partition_bytes'] <= CAPACITY
assert manifest['flash_capacity_check']['persistent_diagnostics_budget_bytes'] == 4 * 1024 * 1024
assert manifest['flash_capacity_check']['image_plus_diagnostics_bytes'] == (OUT/'rootfs.ubifs').stat().st_size + 4 * 1024 * 1024
geometry = manifest['flash']
erase = geometry['erase_bytes']
minimum = geometry.get('min_io_bytes', geometry['page_bytes'])
vid_offset = geometry['ubi_vid_offset']
data_offset = geometry.get('ubi_data_offset', erase - geometry['ubi_leb_bytes'])
leb = geometry['ubi_leb_bytes']
ubi = (OUT / 'rootfs.ubi').read_bytes()
assert len(ubi) % erase == 0
for offset in range(0, len(ubi), erase):
    peb = ubi[offset:offset+erase]
    assert peb[:4] == b'UBI#'
    assert struct.unpack_from('>I', peb, 16)[0] == vid_offset
    assert struct.unpack_from('>I', peb, 20)[0] == data_offset
    assert crc(peb[:60]) == struct.unpack_from('>I', peb, 60)[0]
    vid = peb[vid_offset:vid_offset+64]
    assert vid[:4] == b'UBI!' and crc(vid[:60]) == struct.unpack_from('>I', vid, 60)[0]
fs = (OUT / 'rootfs.ubifs').read_bytes()
assert len(fs) % leb == 0
magic, checksum, _, length = struct.unpack_from('<IIQI', fs)
assert magic == 0x06101831 and length <= len(fs)
assert crc(fs[8:length]) == checksum
assert struct.unpack_from('<II', fs, 32) == (minimum, leb)
with tarfile.open(OUT / 'rootfs.tar.gz') as archive:
    names = {m.name.lstrip('./') for m in archive}
    assert 'usr/bin/camera_service-sim' not in names
    assert 'usr/sbin/telnet-supervise' in names
    assert 'data/config' in names
    assert archive.getmember('./usr/sbin/camera-config-init').mode & 0o111
    assert 'usr/sbin/ptp4l' in names and 'usr/sbin/phc2sys' not in names
    assert 'usr/bin/camera_diagnostics' in names and 'usr/bin/camera_flight_dump' in names
    assert 'etc/camera/diagnostics.conf' in names
    assert archive.getmember('./etc/init.d/S15diagnostics').mode & 0o111
    assert b'diagnostics-supervise' in archive.extractfile('./etc/inittab').read()
    assert not any(name.startswith('data/diagnostics/') and archive.getmember('./'+name).isfile() for name in names)
    for name in ['passwd', 'shadow', 'group']:
        member = archive.extractfile('./etc/' + name)
        data = member.read()
        provenance = manifest['factory_preservation']
        inventory = json.load(archive.extractfile('.' + provenance['inventory']))
        if provenance.get('mode') == 'configuration_only':
            assert provenance['account_policy'] == 'standard_private_accounts'
            assert hashlib.sha256(data).hexdigest() == provenance['account_sha256'][name]
            # Configuration-only migration must not fabricate original account backups.
            assert not any(row['path'] == 'etc/' + name for row in inventory['inventory'])
        else:
            source = next(row for row in inventory['inventory'] if row['path'] == 'etc/' + name)
            assert hashlib.sha256(data).hexdigest() == source['sha256']
            preserved = archive.extractfile('.' + provenance['snapshot'] + '/files/etc/' + name).read()
            assert preserved == data
    for rel in manifest['factory_preservation']['runtime_paths']:
        data = archive.extractfile('./' + rel).read()
        source = next(row for row in inventory['inventory'] if row['path'] == rel)
        assert hashlib.sha256(data).hexdigest() == source['sha256']
    runtime_data = manifest.get('runtime_data_preservation')
    if runtime_data:
        assert runtime_data['factory_namespace_modified'] is False
        for rel, record in runtime_data['active_files'].items():
            member = archive.getmember('./data/' + rel)
            assert member.mode & 0o111 == 0
            assert hashlib.sha256(archive.extractfile(member).read()).hexdigest() == record['sha256']
        imported_deploy = json.load(archive.extractfile('./data/config/deploy.json'))
        assert imported_deploy['network']['ip'] == runtime_data['deployment_ip']
    assert archive.extractfile('./etc/camera/VARIANT').read() == b'rt\n'
    assert not any(name == 'komod' or name.startswith('komod/') for name in names)
    rt = manifest['rt_media']
    staged = json.load(archive.extractfile('./etc/camera/rt-media.identity.json'))
    assert len(staged['modules']) == rt['module_count'] == 42
    assert staged['kernel']['module_vermagic'] == manifest['module_kernel_abi']
    active = {name for name in names if name.startswith('komod-rt/') and name.endswith('.ko')}
    assert len(active) == 42
    for record in rt['modules']:
        payload = archive.extractfile('./komod-rt/' + record['file']).read()
        assert hashlib.sha256(payload).hexdigest() == record['sha256']
        assert b'vermagic=' + manifest['module_kernel_abi'].encode() + b' ' in payload or b'vermagic=' + manifest['module_kernel_abi'].encode() + b'\0' in payload
    assert len(staged['load_order']) == 26
    assert manifest['kernel_variants']['rt']['preempt_model'] == 'PREEMPT_RT'
    assert manifest['hardware_validation'] == 'NOT_ASSERTED_BY_PACKAGER'
    assert manifest['distribution'].startswith('PRIVATE_RT_CANDIDATE')
    assert 'CONFIG_PREEMPT_RT=y' in (OUT / 'kernel-reference.config').read_text().splitlines()
    assert (OUT / 'rt-drivers/upstream-inputs-private.tar.gz').is_file()
    assert (OUT / 'legal-info/kernel-rt-patches').is_dir()
    deploy = json.load(archive.extractfile('./etc/camera/deploy.json'))
    assert deploy['network']['ip'] == json.loads((ROOT / 'deploy.json').read_text())['network']['ip']
checksum_rows = (OUT / 'SHA256SUMS').read_text().splitlines()
checksum_paths = [row.split('  ', 1)[1] for row in checksum_rows]
expected_paths = {str(path.relative_to(OUT)) for path in OUT.rglob('*')
                  if path.is_file() and path != OUT / 'SHA256SUMS'}
assert len(checksum_paths) == len(set(checksum_paths)), 'duplicate checksum paths'
assert set(checksum_paths) == expected_paths, 'checksum list must cover every other regular file'
for row in checksum_rows:
    expected, name = row.split('  ', 1)
    assert hashlib.sha256((OUT / name).read_bytes()).hexdigest() == expected, name
subprocess.run(['dumpimage', '-l', str(OUT / 'kernel-reference.uImage')], check=True, stdout=subprocess.DEVNULL)
print('PASS firmware (' + variant + '): capacity, UBI EC/VID geometry and CRC, UBIFS superblock CRC, account preservation, Telnet/PTP payload, SHA256 and kernel FIT')
