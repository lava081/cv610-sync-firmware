#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Authenticated, checkpointed CV610 RT installation without firmware backups.

Only explicit phase/run commands contact a target. Bootloader/environment are
never programmed. Configuration-only migration and image hashes are private.
"""
import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import time

from flash_geometry import (PROBE_COMMAND, parse_probe, geometry_from_probe,
                            ubifs_geometry, validate_volume_image, refuse_mounted_volume)

ROOT = Path(__file__).resolve().parents[1]
MAINTENANCE = '192.168.1.168'
PHASES = ('probe', 'collect', 'prepare', 'stage', 'handoff', 'rootfs', 'kernel', 'reboot', 'verify')
RAM = '/run/camera-flash'
STATIC_ROOTFS_TEMPLATE_MIB = 32


def select_ubi_layout(profile):
    if 'flash_profile' in profile:
        profile = profile['flash_profile']
    volumes = profile.get('ubi_volumes', [])
    if len(volumes) == 2:
        rootfs = [v for v in volumes if v['name'] == 'rootfs' and v['type'] == 'static']
        data = [v for v in volumes if v['name'] == 'data' and v['type'] == 'dynamic']
        if len(rootfs) == 1 and len(data) == 1:
            r_ubi = rootfs[0]['device'].split('_')[0]
            d_ubi = data[0]['device'].split('_')[0]
            if r_ubi == d_ubi:
                return {'layout': 'split_ro_rw', 'ubi_device': r_ubi,
                        'volume': '/dev/' + rootfs[0]['device'],
                        'data_volume': '/dev/' + data[0]['device']}
    dyn = [v for v in volumes if v['type'] == 'dynamic']
    if len(volumes) == 1 and len(dyn) == 1:
        ubi = dyn[0]['device'].split('_')[0]
        return {'layout': 'single_dynamic', 'ubi_device': ubi,
                'volume': '/dev/' + dyn[0]['device'], 'data_volume': None}
    raise RuntimeError('expected one legacy dynamic root UBI volume or static rootfs + dynamic data UBI volumes')


class KernelMismatch(RuntimeError):
    """A complete successful corrected-data read differs from the image."""


class DeadlineSession:
    def __init__(self, session, deadline):
        self.session, self.deadline = session, deadline

    def __getattr__(self, name):
        return getattr(self.session, name)

    def run(self, command, timeout=30):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('installation deadline exceeded; inspect the recorded rescue endpoint')
        return self.session.run(command, timeout=min(timeout, remaining))


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


TELNET = module('flash_telnet', 'telnet-deploy.py')
RESCUE = module('flash_rescue', 'telnet-ram-rescue.py')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for part in iter(lambda: stream.read(1048576), b''):
            h.update(part)
    return h.hexdigest()


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)


_EXPOSURE_LEVELS_US = (0, 1000, 3000, 10000, 20000, 30000)
_CAM_CONFIG_DEFAULTS = (
    ('device_id', 'cv610-camera'), ('sensor', 'sc4336p'), ('codec', 'h264'),
    ('interface', 'eth0'), ('ip', '192.168.1.168'), ('netmask', '255.255.255.0'), ('gateway', '192.168.1.1'),
    ('width', 1920), ('height', 1080), ('fps', 30), ('bitrate_kbps', 6000), ('gop', 30), ('rtsp_port', 554), ('ptp_domain', 0),
    ('freeze_timeout_ms', 5000), ('watchdog', 2), ('mirror', 0), ('flip', 0),
    ('ptp_mode', 'software'), ('rc_mode', 'cbr'),
    ('ae_auto', 0), ('exposure_us', 10000), ('exposure_level', 3), ('gain_auto', 1),
    ('gain_max_q10', 16384), ('digital_gain_max_q10', 1024), ('isp_gain_max_q10', 2048), ('gain_q10', 1024),
    ('awb_auto', 1), ('wb_r', 256), ('wb_g', 256), ('wb_b', 256),
    ('drc', 1), ('denoise', 1), ('sharpen', 1), ('dehaze', 0), ('brightness', 50), ('contrast', 50), ('saturation', 50),
    ('low_delay', 1), ('profile', 0), ('jpeg_quality', 80), ('capture_pts_assumed', 1),
    ('wdr', 0), ('gamma', 1), ('shading', 1), ('defect_pixel', 1), ('ldci', 1),
    ('frame_sync', 'off'), ('external_edge', 'rising'), ('frame_phase_us', 0), ('frame_tolerance_us', 50), ('frame_sync_gate', 1),
)
_CAM_STR_VALIDATORS = {
    'device_id': lambda v: bool(v) and len(v) < 64 and all(c.isalnum() or c in '_-.' for c in v),
    'sensor': lambda v: v in ('sc4336p', 'sc450ai', 'sc500ai', 'imx662'),
    'codec': lambda v: v in ('h264', 'h265'),
    'ptp_mode': lambda v: v in ('software', 'off'),
    'rc_mode': lambda v: v in ('cbr', 'vbr'),
    'frame_sync': lambda v: v in ('off', 'software', 'external'),
    'external_edge': lambda v: v in ('rising', 'falling'),
    'interface': lambda v: bool(v) and len(v) < 16 and all(c.isalnum() or c in '_-.' for c in v),
    'ip': lambda v: _is_ipv4(v),
    'netmask': lambda v: _is_ipv4(v),
    'gateway': lambda v: _is_ipv4(v),
}
_CAM_NUM_RANGES = {
    'width': (640, 2560), 'height': (360, 1440), 'fps': (1, 30), 'bitrate_kbps': (64, 20000),
    'gop': (1, 300), 'rtsp_port': (1, 65535), 'ptp_domain': (0, 127), 'freeze_timeout_ms': (1000, 60000),
    'watchdog': (0, 2), 'mirror': (0, 1), 'flip': (0, 1), 'gain_auto': (1, 1),
    'gain_max_q10': (1024, 16384), 'digital_gain_max_q10': (1024, 2048), 'isp_gain_max_q10': (1024, 4096),
    'ae_auto': (0, 1), 'gain_q10': (1024, 262144), 'awb_auto': (0, 1),
    'wb_r': (1, 4095), 'wb_g': (1, 4095), 'wb_b': (1, 4095),
    'drc': (0, 1), 'denoise': (0, 1), 'sharpen': (0, 1), 'dehaze': (0, 1),
    'brightness': (0, 100), 'contrast': (0, 100), 'saturation': (0, 100),
    'low_delay': (0, 1), 'profile': (0, 2), 'jpeg_quality': (1, 99), 'capture_pts_assumed': (0, 1),
    'wdr': (0, 1), 'gamma': (0, 1), 'shading': (0, 1), 'defect_pixel': (0, 1), 'ldci': (0, 1),
    'frame_phase_us': (0, 999999), 'frame_tolerance_us': (10, 2000), 'frame_sync_gate': (0, 1),
}


def _is_ipv4(value):
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _cam_config_set(cfg, key, value):
    text = str(value)
    if key in _CAM_STR_VALIDATORS:
        if not _CAM_STR_VALIDATORS[key](text):
            raise ValueError(f'invalid camera.conf value for {key}: {text!r}')
        cfg[key] = text
        return
    if not text or not text.isdigit():
        raise ValueError(f'invalid numeric camera.conf value for {key}: {text!r}')
    num = int(text, 10)
    if num > 10000000:
        raise ValueError(f'camera.conf value out of range for {key}: {num}')
    if key == 'exposure_level':
        if num > 5:
            raise ValueError(f'invalid exposure_level: {num}')
        cfg['exposure_level'] = num
        if num:
            cfg['exposure_us'] = _EXPOSURE_LEVELS_US[num]
        return
    if key == 'exposure_us':
        if not 1 <= num <= 1000000:
            raise ValueError(f'invalid exposure_us: {num}')
        cfg['exposure_us'] = num
        cfg['exposure_level'] = 0
        return
    if key not in _CAM_NUM_RANGES:
        raise ValueError(f'unknown camera.conf key: {key}')
    lo, hi = _CAM_NUM_RANGES[key]
    if not lo <= num <= hi:
        raise ValueError(f'camera.conf {key}={num} outside [{lo}, {hi}]')
    cfg[key] = num


def _cam_config_validate(cfg):
    if (not 1024 <= cfg['gain_max_q10'] <= 16384 or not 1024 <= cfg['digital_gain_max_q10'] <= 2048 or
            not 1024 <= cfg['isp_gain_max_q10'] <= 4096 or cfg['gain_auto'] != 1 or
            cfg['exposure_level'] > 5 or
            (cfg['exposure_level'] and cfg['exposure_us'] != _EXPOSURE_LEVELS_US[cfg['exposure_level']]) or
            not 1 <= cfg['fps'] <= 30 or (cfg['width'] & 1) or (cfg['height'] & 1) or
            cfg['external_edge'] not in ('rising', 'falling') or
            (not cfg['ae_auto'] and cfg['exposure_us'] > 1000000 // cfg['fps']) or
            (cfg['wdr'] and cfg['sensor'] not in ('sc450ai', 'sc500ai'))):
        raise ValueError('camera.conf failed validation')
    if cfg['frame_sync'] == 'off':
        return
    if (cfg['sensor'] != 'sc4336p' or cfg['wdr'] or cfg['ae_auto'] or cfg['fps'] < 3 or
            cfg['exposure_us'] + 500 >= 1000000 // cfg['fps'] or not cfg['capture_pts_assumed'] or
            cfg['frame_phase_us'] * cfg['fps'] >= 1000000 or
            cfg['frame_tolerance_us'] * cfg['fps'] >= 250000):
        raise ValueError('camera.conf failed frame_sync validation')
    if cfg['frame_sync'] == 'external':
        return
    if cfg['frame_sync'] != 'software' or cfg['ptp_mode'] != 'software':
        raise ValueError('camera.conf software frame_sync requires ptp_mode=software')


def apply_deploy_to_config(config_path, deploy_path):
    """Pure-Python equivalent of `camera_ctl -c camera.conf apply-deploy deploy.json`."""
    config_path = Path(config_path)
    deploy_path = Path(deploy_path)
    cfg = dict(_CAM_CONFIG_DEFAULTS)
    for row, raw in enumerate(config_path.read_text(encoding='ascii').splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            raise ValueError(f'invalid configuration at {config_path}:{row}')
        k, v = line.split('=', 1)
        _cam_config_set(cfg, k.strip(), v.strip())
    _cam_config_validate(cfg)
    deploy = json.loads(deploy_path.read_text(encoding='ascii'))
    if not isinstance(deploy, dict) or not set(deploy).issubset({'network', 'target', 'capture'}):
        raise ValueError('invalid deploy.json top-level groups')
    network = deploy.get('network')
    if not isinstance(network, dict) or set(network) != {'interface', 'ip', 'netmask', 'gateway'}:
        raise ValueError('deploy.json requires network.{interface,ip,netmask,gateway}')
    for key in ('interface', 'ip', 'netmask', 'gateway'):
        if not isinstance(network[key], str):
            raise ValueError(f'deploy.json network.{key} must be a string')
        _cam_config_set(cfg, key, network[key])
    mask_inv = (~int(ipaddress.IPv4Address(cfg['netmask']))) & 0xffffffff
    if mask_inv & (mask_inv + 1):
        raise ValueError('deploy.json netmask is not contiguous')
    if 'target' in deploy:
        target = deploy['target']
        if not isinstance(target, dict) or not set(target).issubset({'factory_ip', 'telnet_port'}):
            raise ValueError('invalid deploy.json target group')
        if 'factory_ip' in target and (not isinstance(target['factory_ip'], str) or not _is_ipv4(target['factory_ip'])):
            raise ValueError('invalid deploy.json target.factory_ip')
        if 'telnet_port' in target and (isinstance(target['telnet_port'], bool) or not isinstance(target['telnet_port'], int) or not 1 <= target['telnet_port'] <= 65535):
            raise ValueError('invalid deploy.json target.telnet_port')
    if 'capture' in deploy:
        capture = deploy['capture']
        capture_map = {
            'mode': 'frame_sync', 'phase_us': 'frame_phase_us', 'tolerance_us': 'frame_tolerance_us',
            'gate_unsynced': 'frame_sync_gate', 'exposure_us': 'exposure_us', 'trigger_edge': 'external_edge',
            'exposure_level': 'exposure_level', 'gain_auto': 'gain_auto',
            'gain_max_q10': 'gain_max_q10', 'digital_gain_max_q10': 'digital_gain_max_q10',
            'isp_gain_max_q10': 'isp_gain_max_q10', 'gop': 'gop',
        }
        if not isinstance(capture, dict) or 'mode' not in capture or not set(capture).issubset(capture_map):
            raise ValueError('invalid deploy.json capture group')
        if 'exposure_us' in capture and 'exposure_level' in capture:
            raise ValueError('deploy.json capture cannot set both exposure_us and exposure_level')
        mode_map = {'synchronized': 'software', 'external': 'external', 'free_running': 'off'}
        mode = mode_map.get(capture['mode']) if isinstance(capture['mode'], str) else None
        if not mode:
            raise ValueError(f"invalid deploy.json capture.mode: {capture['mode']!r}")
        _cam_config_set(cfg, 'frame_sync', mode)
        if mode != 'off':
            cfg['ae_auto'] = 0
        for key, value in capture.items():
            if key == 'mode':
                continue
            if key == 'trigger_edge':
                if not isinstance(value, str):
                    raise ValueError('deploy.json capture.trigger_edge must be a string')
                _cam_config_set(cfg, capture_map[key], value)
            elif key in ('gate_unsynced', 'gain_auto'):
                if isinstance(value, bool):
                    _cam_config_set(cfg, capture_map[key], '1' if value else '0')
                elif isinstance(value, int):
                    _cam_config_set(cfg, capture_map[key], str(value))
                else:
                    raise ValueError(f'invalid deploy.json capture.{key}')
            else:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f'invalid deploy.json capture.{key}')
                _cam_config_set(cfg, capture_map[key], str(value))
    _cam_config_validate(cfg)
    output = ''.join(f'{key}={cfg[key]}\n' for key, _ in _CAM_CONFIG_DEFAULTS)
    tmp = config_path.with_suffix(config_path.suffix + '.tmp')
    tmp.write_text(output, encoding='ascii')
    tmp.replace(config_path)


def private_directory(path):
    path = Path(path).resolve()
    if path == ROOT or ROOT in path.parents:
        result = subprocess.run(['git', 'check-ignore', '-q', str(path)], cwd=ROOT)
        if result.returncode:
            raise ValueError('work directory must be Git-ignored (for example build/flash/<target>)')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def identity(t):
    rows = t.run('cat /sys/class/net/eth0/address; cat /proc/sys/kernel/random/boot_id').split()
    if len(rows) != 2 or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', rows[0]):
        raise RuntimeError('target MAC/boot identity unavailable')
    return {'mac': rows[0].lower(), 'boot_id': rows[1]}


def checked_identity(expected, actual, allow_new_boot=False):
    if expected['mac'] != actual['mac']:
        raise RuntimeError('target MAC changed; refusing checkpoint reuse')
    if not allow_new_boot and expected['boot_id'] != actual['boot_id']:
        raise RuntimeError('target rebooted during maintenance; re-probe before continuing')


def checked_profile(expected, actual):
    if geometry_from_probe(expected) != geometry_from_probe(actual):
        raise RuntimeError('target NAND/UBI geometry changed since probe')
    for key in ('mtd', 'ubi_devices', 'ubi_volumes'):
        # data_bytes may change with a successful update; geometry, mapping,
        # names and volume allocation must not change across checkpoints.
        normalize = lambda rows: sorted(({k: v for k, v in row.items() if k != 'data_bytes'}
                                          for row in rows), key=lambda row: row['device'])
        if normalize(expected[key]) != normalize(actual[key]):
            raise RuntimeError('target partition/volume inventory changed since probe')


def validate_kernel_scan(scan, image_bytes):
    if scan.get('status') != 'ok' or not scan.get('expected_name_validated') or scan.get('name') != 'kernel':
        raise ValueError('kernel partition identity was not independently validated')
    if scan.get('device') != '/dev/mtd2' or scan.get('type') not in ('nand', 4):
        raise ValueError('only the independently identified NAND kernel mtd2 may be programmed')
    erase, size = scan['erasesize'], scan['size']
    blocks = scan['blocks']
    if (scan.get('scan_offset') != 0 or scan.get('scan_length') != size or
            erase <= 0 or size > 4 * 1024 * 1024 or size % erase or
            [b['offset'] for b in blocks] != list(range(0, size, erase)) or
            any(type(b['bad']) is not bool for b in blocks)):
        raise ValueError('incomplete or invalid kernel bad-block scan')
    good = [b['offset'] for b in blocks if not b['bad']]
    if scan['good_blocks'] != len(good) or scan['bad_blocks'] != len(blocks) - len(good):
        raise ValueError('inconsistent kernel bad-block counts')
    if not image_bytes or image_bytes > len(good) * erase:
        raise ValueError('kernel image does not fit actual good eraseblocks')
    return good


class Installer:
    def __init__(self, args, *, connector=None, l2=None):
        self.args = args
        self.work = private_directory(args.work_dir)
        self.state_path = self.work / 'state.json'
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {
            'format': 1, 'phases': {}, 'original_firmware_backup': 'none_requested_by_user'}
        self.connector = connector or TELNET.Telnet
        self.l2 = l2
        self.deadline = time.monotonic() + getattr(args, 'timeout', 1800)
        self.rescue_busybox = None
        self.release_dir = self._init_release_bundle() if getattr(args, 'release_bundle', None) else None

    def mtd_helper_path(self):
        explicit = getattr(self.args, 'mtd_helper', None)
        if explicit is not None:
            return Path(explicit)
        if self.release_dir and (self.release_dir / 'tools/mtd-preflight').is_file():
            return self.release_dir / 'tools/mtd-preflight'
        return ROOT / 'build/arm/mtd-preflight'

    def _init_release_bundle(self):
        bundle = Path(self.args.release_bundle).resolve()
        if bundle.is_file():
            unpacked = self.work / 'release-bundle'
            marker = unpacked / '.source.json'
            source_info = {'path': str(bundle), 'size': bundle.stat().st_size, 'mtime_ns': bundle.stat().st_mtime_ns}
            if not marker.is_file() or json.loads(marker.read_text()) != source_info:
                if unpacked.exists():
                    shutil.rmtree(unpacked)
                unpacked.mkdir(parents=True, exist_ok=True, mode=0o700)
                subprocess.run(
                    ['tar', '-xzf', str(bundle), '-C', str(unpacked),
                     '--exclude=*/legal-info/*', '--exclude=*/debug-symbols/*',
                     '--exclude=*/rootfs.tar.gz', '--exclude=*/rootfs.ubi',
                     '--exclude=*/rootfs.nand.jffs2', '--exclude=*/project-source.tar.gz'],
                    check=True, stdout=sys.stdout, stderr=sys.stdout)
                atomic_json(marker, source_info)
            search_root = unpacked
        elif bundle.is_dir():
            search_root = bundle
        else:
            raise ValueError('release bundle path does not exist: ' + str(bundle))
        candidates = [search_root] + sorted(search_root.glob('artifacts/cam-*-rt'))
        rel_dir = next((p for p in candidates if (p / 'manifest.json').is_file() and
                        (p / 'rootfs.ubifs').is_file() and (p / 'kernel-reference.uImage').is_file()), None)
        if rel_dir is None:
            raise ValueError('release bundle missing artifacts/cam-*-rt with manifest.json, rootfs.ubifs and kernel-reference.uImage')
        rel_manifest = json.loads((rel_dir / 'manifest.json').read_text())
        flash_meta = rel_manifest.get('flash', {})
        if flash_meta.get('rootfs_volume_type') != 'static' or not flash_meta.get('separate_data_volume'):
            raise ValueError('release bundle must provide a static read-only rootfs.ubifs with separate data volume')
        cpio_path = rel_dir / 'early-rescue/initramfs.cpio'
        if not cpio_path.is_file():
            raise ValueError('release bundle missing early-rescue/initramfs.cpio')
        rescue_dir = self.work / 'release-rescue'
        rescue_marker = rescue_dir / '.source.json'
        cpio_source = {'cpio_sha256': digest(cpio_path)}
        if not (rescue_dir / 'bin/busybox').is_file() or not rescue_marker.is_file() or json.loads(rescue_marker.read_text()) != cpio_source:
            if rescue_dir.exists():
                shutil.rmtree(rescue_dir)
            rescue_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with cpio_path.open('rb') as stream:
                subprocess.run(
                    ['cpio', '-idmu', '--quiet', 'bin/busybox', 'sbin/rescue-watchdog',
                     'etc/passwd', 'etc/shadow', 'etc/group'],
                    stdin=stream, cwd=str(rescue_dir), check=True)
            for name in ('passwd', 'shadow', 'group'):
                (rescue_dir / 'etc' / name).chmod(0o600)
            atomic_json(rescue_marker, cpio_source)
        self.args.accounts_dir = rescue_dir / 'etc'
        self.args.watchdog_binary = rescue_dir / 'sbin/rescue-watchdog'
        self.rescue_busybox = rescue_dir / 'bin/busybox'
        return rel_dir

    def _prepare_from_release(self, image, runtime, target_record, audit_file):
        rel_manifest = json.loads((self.release_dir / 'manifest.json').read_text())
        for name in ('rootfs.ubifs', 'kernel-reference.uImage'):
            expected = rel_manifest['artifacts'][name]
            src = self.release_dir / name
            if digest(src) != expected['sha256'] or src.stat().st_size != expected['size']:
                raise RuntimeError('release bundle artifact integrity mismatch: ' + name)
        accounts = {name: digest(self.args.accounts_dir / name) for name in ('passwd', 'shadow', 'group')}
        rel_accounts = rel_manifest.get('factory_preservation', {}).get('account_sha256')
        if rel_accounts and rel_accounts != accounts:
            raise RuntimeError('release bundle rootfs accounts differ from early-initramfs accounts')
        if image.exists():
            shutil.rmtree(image)
        image.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ('rootfs.ubifs', 'kernel-reference.uImage', 'board-fit-identity.json'):
            shutil.copy2(self.release_dir / name, image / name)
        shutil.copy2(audit_file, image / 'dt-semantic-audit.json')
        shutil.copy2(target_record, image / 'target-kernel-identity.json')
        from factory_preserve import inventory
        rows = inventory(self.work / 'factory-config')
        inventory_sha = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        manifest = {
            'format': 1,
            'variant': 'rt',
            'bootloader_image_included': False,
            'flash': rel_manifest['flash'],
            'source_release_manifest_sha256': digest(self.release_dir / 'manifest.json'),
            'rt_media': rel_manifest['rt_media'],
            'debug_symbols': rel_manifest['debug_symbols'],
            'factory_preservation': {
                'mode': 'configuration_only',
                'source_inventory_sha256': inventory_sha,
                'configuration_record': {'sha256': digest(self.work / 'configuration-proof.json')},
                'account_policy': 'standard_private_accounts',
                'account_sha256': accounts,
            },
            'runtime_data_preservation': {
                'active_files': {
                    'config/camera.conf': {'sha256': digest(runtime / 'camera.conf')},
                    'config/deploy.json': {'sha256': digest(runtime / 'deploy.json')},
                },
            },
            'target_kernel_compatibility': {'semantic_record': 'dt-semantic-audit.json'},
            'artifacts': {
                name: {'sha256': digest(image / name), 'size': (image / name).stat().st_size}
                for name in ('rootfs.ubifs', 'kernel-reference.uImage')
            },
        }
        atomic_json(image / 'manifest.json', manifest)

    def save(self):
        atomic_json(self.state_path, self.state)

    def require(self, phase):
        if self.state['phases'].get(phase, {}).get('status') != 'verified':
            raise RuntimeError('required phase not verified: ' + phase)

    def l2_verify(self, host, mac=None):
        if self.l2 is None:
            import flash_l2
            self.l2 = flash_l2
        return self.l2.verify(self.args.interface, host, mac=mac)

    @contextlib.contextmanager
    def connect(self, mode='factory', *, allow_new_boot=False):
        host = {'factory': self.state.get('source_host', self.args.host),
                'rescue': MAINTENANCE, 'deployed': self.args.address}[mode]
        expected = self.state.get('identity')
        transition = mode == 'deployed' and allow_new_boot
        peer = self.l2_verify(host, None if transition else expected['mac'] if expected else self.args.mac)
        t = self.connector(host, 2323 if mode == 'rescue' else self.args.port,
                           'root', TELNET.factory_password(), interface=self.args.interface)
        try:
            actual = identity(t)
            if peer['mac'] != actual['mac']:
                raise RuntimeError('authenticated Telnet peer differs from the verified Ethernet MAC')
            if mode in ('rescue', 'deployed') and not t.password_authenticated:
                raise RuntimeError('RAM rescue/installed root must complete an actual password challenge')
            if expected and not transition:
                checked_identity(expected, actual, allow_new_boot)
            yield DeadlineSession(t, self.deadline)
        finally:
            t.close()

    def fresh_profile(self, t):
        profile = parse_probe(t.run(PROBE_COMMAND))
        checked_profile(self.state['flash_profile'], profile)
        return profile

    def images(self):
        self.require('prepare')
        image = Path(self.state['image_dir'])
        if self.state.get('deployment_ip') != self.args.address:
            raise RuntimeError('deployment address differs from the prepared transaction')
        profile = self.state.get('video_profile')
        if profile and profile != {'width': self.args.width, 'height': self.args.height, 'fps': self.args.fps}:
            raise RuntimeError('video profile differs from the prepared transaction')
        for name, expected in self.state['image_hashes'].items():
            if not (image / name).is_file() or digest(image / name) != expected:
                raise RuntimeError('prepared image changed: ' + name)
        return image

    def _verify_early_rescue(self, t):
        expected = self.state['rescue']['busybox_sha256']
        busybox = t.run('sha256sum /bin/busybox').split()[0]
        pid1 = t.run('sha256sum /proc/1/exe').split()[0]
        markers = t.run('[ -f /run/rescue/active ] && [ -x /sbin/real-root-supervise ] && '
                        '[ -x /sbin/rescue-watchdog ] && echo ok || echo bad').strip()
        if busybox != expected or pid1 != expected or markers != 'ok':
            raise RuntimeError('not connected to the expected early-initramfs rescue')

    def rescue(self, t, *, unmounted=False):
        if self.state.get('rescue', {}).get('mode') == 'early_initramfs':
            self._verify_early_rescue(t)
        else:
            RESCUE.inspect(t, self.state['rescue']['busybox_sha256'], require_pid1=True)
        registered = t.run('[ ! -c /dev/watchdog ] && [ ! -e /sys/class/misc/watchdog/dev ] && '
                           '[ ! -e /sys/class/watchdog/watchdog0/dev ] && echo absent || echo registered').strip()
        if registered != 'absent' and t.run('/sbin/rescue-watchdog --status').strip() != 'RESCUE':
            raise RuntimeError('independent RAM watchdog ownership is not confirmed')
        profile = self.fresh_profile(t)
        if unmounted:
            mounts, cmdline = t.run('cat /proc/mounts'), t.run('cat /proc/cmdline')
            for vol_key in ('volume', 'data_volume'):
                volume = self.state.get(vol_key)
                if not volume:
                    continue
                target = next(v for v in profile['ubi_volumes'] if '/dev/' + v['device'] == volume)
                refuse_mounted_volume(volume, target['name'], mounts, cmdline)
        return profile

    def phase_probe(self):
        if self.args.host == 'auto':
            if self.l2 is None:
                import flash_l2
                self.l2 = flash_l2
            candidates = self.l2.discover(self.args.interface, '192.168.1.0/24')
            if self.args.mac:
                candidates = [c for c in candidates if c['mac'] == self.args.mac.lower()]
            if len(candidates) != 1:
                raise RuntimeError('discovery is ambiguous; select --host and --mac explicitly')
            self.state['source_host'] = candidates[0]['ip']
        else:
            self.state['source_host'] = self.args.host
        with self.connect(allow_new_boot=True) as t:
            actual = identity(t)
            profile = parse_probe(t.run(PROBE_COMMAND))
            geometry_from_probe(profile)
            layout = select_ubi_layout(profile)
            if 'identity' in self.state:
                checked_identity(self.state['identity'], actual, True)
                # A new probe invalidates destructive checkpoints, never authorizes
                # continuing an interrupted transaction on a different boot.
                self.state['phases'] = {}
            target_mode = t.run('[ -e /proc/1/root/sbin/real-root-supervise ] && '
                                '[ -e /proc/1/root/run/rescue/active ] && echo early_root || echo factory').strip()
            self.state.update(identity=actual, flash_profile=profile,
                              ubi_layout=layout['layout'],
                              volume=layout['volume'],
                              data_volume=layout['data_volume'],
                              target_mode=target_mode)
            self.state.pop('device_id', None)
            self.state['probe'] = {
                'kernel': t.run('uname -a; cat /proc/cmdline'),
                'mtd_names': t.run('cat /proc/mtd'),
                'protected_sha256': t.run('sha256sum /dev/mtd0 /dev/mtd1'),
                'mounts': t.run('cat /proc/mounts'),
                'read_only': True}
            atomic_json(self.work / 'probe.json', {'flash_profile': profile, **self.state['probe'], 'identity': actual})

    def fetch_file(self, t, remote, destination, maximum):
        if not re.fullmatch(r'/(?:data/factory/)?etc/(?:ws73|wireless)(?:/[A-Za-z0-9_.+-]+)+', remote):
            raise ValueError('configuration path is outside the migration allowlist')
        # Refuse symlink traversal on the device as well as when storing locally.
        parents = list(Path(remote).parents)[:-1]
        conditions = '; '.join('[ ! -L ' + shlex.quote(str(p)) + ' ]' for p in [Path(remote), *parents])
        q = shlex.quote(remote)
        result = t.run(f'set -e; {conditions}; [ -f {q} ]; n=$(wc -c < {q}); '
                       f'[ "$n" -le {maximum} ]; sha256sum {q}; base64 {q}')
        first, encoded = result.split('\n', 1)
        payload = base64.b64decode(''.join(encoded.split()), validate=True)
        if len(payload) > maximum or hashlib.sha256(payload).hexdigest() != first.split()[0]:
            raise RuntimeError('configuration transfer hash/size mismatch')
        canonical = remote.lstrip('/').removeprefix('data/factory/')
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(payload)
        destination.chmod(0o600)
        return {'path': canonical, 'size': len(payload), 'sha256': first.split()[0]}

    def phase_collect(self):
        self.require('probe')
        config = self.work / 'factory-config'
        if config.exists():
            shutil.rmtree(config)
        config.mkdir(mode=0o700, exist_ok=True)
        with self.connect() as t:
            self.fresh_profile(t)
            if self.state.get('target_mode') == 'early_root':
                existing_id = t.run(
                    'if [ -x /usr/bin/camera_ctl ] && [ -f /data/config/camera.conf ]; then '
                    'camera_ctl -c /data/config/camera.conf get device_id 2>/dev/null || true; fi').strip()
                if _CAM_STR_VALIDATORS['device_id'](existing_id):
                    self.state['device_id'] = existing_id
                    self.save()
            names = t.run(
                'for sub in ws73 wireless; do '
                'if [ -d "/data/factory/etc/$sub" ] && [ ! -L "/data/factory/etc/$sub" ]; then d="/data/factory/etc/$sub"; '
                'elif [ -d "/etc/$sub" ] && [ ! -L "/etc/$sub" ]; then d="/etc/$sub"; '
                'else continue; fi; '
                'find "$d" -type f; done; true'
            ).splitlines()
            if len(names) > 256:
                raise RuntimeError('configuration file count exceeds migration bound')
            records, total = [], 0
            for name in names:
                canonical = name.lstrip('/').removeprefix('data/factory/')
                record = self.fetch_file(t, name, config / canonical, 1048576)
                total += record['size']
                if total > 8 * 1024 * 1024:
                    raise RuntimeError('configuration migration exceeds 8 MiB bound')
                records.append(record)
            # Flattened device tree is a small hardware description, not firmware.
            result = t.run('set -e; [ -r /sys/firmware/fdt ]; '
                           '[ "$(wc -c < /sys/firmware/fdt)" -le 1048576 ]; '
                           'sha256sum /sys/firmware/fdt; base64 /sys/firmware/fdt')
            first, encoded = result.split('\n', 1)
            data = base64.b64decode(''.join(encoded.split()), validate=True)
            if len(data) > 1048576 or hashlib.sha256(data).hexdigest() != first.split()[0] or data[:4] != b'\xd0\x0d\xfe\xed':
                raise RuntimeError('runtime FDT integrity failure')
            (self.work / 'runtime.dtb').write_bytes(data)
            (self.work / 'runtime.dtb').chmod(0o600)
        proof = {'format': 1, 'mode': 'configuration_only', 'identity': self.state['identity'],
                 'original_firmware_backup': 'none_requested_by_user', 'files': records,
                 'runtime_fdt_sha256': digest(self.work / 'runtime.dtb'),
                 'accounts_migrated_from_target': False}
        atomic_json(self.work / 'configuration-proof.json', proof)

    def phase_prepare(self):
        self.require('collect')
        if not self.args.image:
            if self.release_dir:
                self.args.image = self.work / 'prepared-image'
            else:
                raise ValueError('--image must name the target-specific package directory')
        image = self.args.image.resolve()
        if self.release_dir and not getattr(self.args, 'configuration_record', None) and not getattr(self.args, 'runtime_data_root', None):
            if image.exists() and (image / 'manifest.json').is_file():
                shutil.rmtree(image)
        if not (image / 'manifest.json').is_file():
            if not self.args.kernel_dir and not self.release_dir:
                raise ValueError('building a target package requires --kernel-dir or --release-bundle')
            target_record = self.args.target_kernel_record
            audit_file = None
            if not target_record:
                from flash_fdt import audit_runtime_fdt
                static_dt = (self.release_dir / 'factory-board.dtb' if self.release_dir
                             else self.args.kernel_dir / 'arch/arm/boot/dts/hi3516cv610-demb.dtb')
                kernel_img = (self.release_dir / 'kernel-reference.uImage' if self.release_dir
                              else self.args.kernel_dir / 'uImage')
                audit = audit_runtime_fdt(self.work / 'runtime.dtb', static_dt)
                target_directory = self.work / 'target-kernel'
                target_directory.mkdir(mode=0o700, exist_ok=True)
                audit_file = target_directory / 'dt-semantic-audit.json'
                atomic_json(audit_file, audit)
                target_record = target_directory / 'target-kernel-identity.json'
                atomic_json(target_record, {
                    'format': 1, 'selected_kernel': {'sha256': digest(kernel_img)},
                    'selected_static_dt_sha256': digest(static_dt),
                    'dt_semantic_receipt_sha256': digest(audit_file)})
            runtime = self.work / 'runtime/config'
            runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
            template = (ROOT / 'board/hi3516cv610/overlay/etc/camera/camera.conf').read_text()
            expected_id = self.state.get('device_id') or ('cv610-' + self.state['identity']['mac'].replace(':', ''))
            settings = {'width': self.args.width, 'height': self.args.height, 'fps': self.args.fps,
                        'device_id': expected_id}
            for key, value in settings.items():
                template = re.sub(r'^' + key + r'=.*$', key + '=' + str(value), template, flags=re.M)
            (runtime / 'camera.conf').write_text(template)
            deploy = json.loads((ROOT / 'deploy.json').read_text())
            deploy['network']['ip'] = self.args.address
            atomic_json(runtime / 'deploy.json', deploy)
            # rcS applies deploy.json with the same schema on target boot.
            # Canonicalize in pure Python so the bound runtime hash stays
            # stable across startup without requiring a host-built camera_ctl.
            apply_deploy_to_config(runtime / 'camera.conf', runtime / 'deploy.json')
            if self.release_dir:
                self._prepare_from_release(image, runtime, target_record, audit_file)
            else:
                command = [sys.executable, str(ROOT / 'scripts/package-firmware.py'),
                           '--factory-config-dir', str(self.work / 'factory-config'),
                           '--factory-config-record', str(self.work / 'configuration-proof.json'),
                           '--accounts-dir', str(self.args.accounts_dir),
                           '--geometry-from', str(self.work / 'probe.json'),
                           '--runtime-data-root', str(runtime.parent), '--kernel-dir', str(self.args.kernel_dir),
                           '--rt-media-dir', str(self.args.rt_media_dir), '--output-dir', str(image)]
                command += ['--target-kernel-record', str(target_record)]
                subprocess.run(command, check=True, stdout=sys.stdout, stderr=sys.stdout)
        manifest = json.loads((image / 'manifest.json').read_text())
        if manifest['variant'] != 'rt' or manifest.get('bootloader_image_included'):
            raise RuntimeError('only an RT package without bootloader image is accepted')
        preservation = manifest['factory_preservation']
        if preservation.get('mode') != 'configuration_only':
            raise RuntimeError('package must use target-specific configuration-only migration')
        from factory_preserve import inventory
        rows = inventory(self.work / 'factory-config')
        inventory_sha = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if preservation['source_inventory_sha256'] != inventory_sha:
            raise RuntimeError('package factory calibration/configuration differs from this target')
        configuration_record = self.args.configuration_record or self.work / 'configuration-proof.json'
        if preservation['configuration_record']['sha256'] != digest(configuration_record):
            raise RuntimeError('package configuration provenance record differs from the selected proof')
        accounts = {name: digest(self.args.accounts_dir / name) for name in ('passwd', 'shadow', 'group')}
        if preservation.get('account_policy') != 'standard_private_accounts' or preservation.get('account_sha256') != accounts:
            raise RuntimeError('package does not use the selected standard private accounts')
        runtime_root = self.args.runtime_data_root or self.work / 'runtime'
        runtime = manifest['runtime_data_preservation']['active_files']
        for name in ('config/camera.conf', 'config/deploy.json'):
            if digest(runtime_root / name) != runtime[name]['sha256']:
                raise RuntimeError('package runtime configuration source hash differs: ' + name)
        settings = dict(line.split('=', 1) for line in (runtime_root / 'config/camera.conf').read_text().splitlines()
                        if '=' in line and not line.startswith('#'))
        expected_id = self.state.get('device_id') or ('cv610-' + self.state['identity']['mac'].replace(':', ''))
        for key, value in {'width': self.args.width, 'height': self.args.height, 'fps': self.args.fps,
                           'device_id': expected_id}.items():
            if settings.get(key) != str(value):
                raise RuntimeError('package runtime profile differs: ' + key)
        deploy = json.loads((runtime_root / 'config/deploy.json').read_text())
        if (deploy['network']['ip'] != self.args.address or deploy['capture']['mode'] != 'synchronized'
                or not deploy['capture']['gate_unsynced']):
            raise RuntimeError('package runtime profile is not the requested strict deployment')
        for name in ('rootfs.ubifs', 'kernel-reference.uImage'):
            entry = manifest['artifacts'][name]
            if digest(image / name) != entry['sha256'] or (image / name).stat().st_size != entry['size']:
                raise RuntimeError('package artifact integrity mismatch: ' + name)
        rootfs_bytes = (image / 'rootfs.ubifs').read_bytes()
        if manifest.get('flash', {}).get('separate_data_volume') and self.state.get('ubi_layout') != 'split_ro_rw':
            geom = geometry_from_probe(self.state['flash_profile'])
            leb = geom['ubi_leb_bytes']
            rootfs_mib = manifest['flash'].get('ubi_volume_template_mib', STATIC_ROOTFS_TEMPLATE_MIB)
            rootfs_lebs = (rootfs_mib * 1024 * 1024) // leb
            legacy_vol = self.state['flash_profile']['ubi_volumes'][0]
            if legacy_vol['reserved_ebs'] < rootfs_lebs + 64:
                raise RuntimeError('insufficient UBI LEBs for static rootfs plus writable data volume')
            ubi_dev = legacy_vol['device'].split('_')[0]
            planned_profile = {
                **self.state['flash_profile'],
                'ubi_volumes': [{
                    'device': ubi_dev + '_0', 'leb_size': leb, 'reserved_ebs': rootfs_lebs,
                    'data_bytes': 0, 'type': 'static', 'name': 'rootfs', 'block_mapped': False,
                }],
            }
            validate_volume_image(rootfs_bytes, planned_profile, '/dev/' + ubi_dev + '_0')
        else:
            validate_volume_image(rootfs_bytes, self.state['flash_profile'], self.state['volume'])
        # Runtime FDT may differ only in audited properties; require the matched
        # target build receipt to explicitly identify the collected DT source.
        board = json.loads((image / 'board-fit-identity.json').read_text())
        observed = digest(self.work / 'runtime.dtb')
        if observed not in (board.get('dtb_sha256'), board.get('runtime_fdt_sha256')):
            compatibility = manifest.get('target_kernel_compatibility', {})
            semantic = compatibility.get('semantic_record', '')
            audit_path = self.args.dt_audit or (image / semantic if semantic and Path(semantic).name == semantic else None)
            record_path = image / 'target-kernel-identity.json'
            if not audit_path or not record_path.is_file():
                raise RuntimeError('target FDT requires an explicit semantic audit and matched kernel receipt')
            audit = json.loads(audit_path.read_text())
            record = json.loads(record_path.read_text())
            if (record['dt_semantic_receipt_sha256'] != digest(audit_path) or
                    audit['runtime_fdt']['sha256'] != observed or
                    audit['selected_static_fdt']['sha256'] != board['dtb_sha256'] or
                    record['selected_kernel']['sha256'] != digest(image / 'kernel-reference.uImage') or
                    not audit.get('all_other_nodes_and_properties_equal') or
                    audit.get('unknown_hardware_differences_allowed') is not False):
                raise RuntimeError('semantic target DT audit/receipt is not bound to the actual images')
        self.state.update(image_dir=str(image), image_hashes={name: digest(image / name) for name in
                          ('rootfs.ubifs', 'kernel-reference.uImage', 'manifest.json')},
                          deployment_ip=self.args.address)
        self.state['video_profile'] = {'width': self.args.width, 'height': self.args.height, 'fps': self.args.fps}
        atomic_json(self.work / 'package-selection.json', {
            'identity': self.state['identity'], 'configuration_record_sha256': digest(configuration_record),
            'fresh_collection_proof_sha256': digest(self.work / 'configuration-proof.json'),
            'configuration_inventory_sha256': inventory_sha, 'accounts_sha256': accounts,
            'image_hashes': self.state['image_hashes'], 'runtime_files': runtime})

    def phase_stage(self):
        self.require('probe')
        if self.state.get('target_mode') == 'early_root':
            try:
                with self.connect() as t:
                    self.fresh_profile(t)
                    t.run('rm -f /proc/1/root/run/rescue/production-network-ready; '
                          'for p in /proc/[0-9]*; do '
                          'grep -q rescue-telnet "$p/cmdline" 2>/dev/null && kill -CONT "${p##*/}" 2>/dev/null || true; '
                          'done; '
                          "ifconfig | grep -q 'addr:" + MAINTENANCE.replace('.', r'\.') + " ' || "
                          'ifconfig eth0:rescue ' + MAINTENANCE + ' netmask 255.255.255.0 up')
            except (OSError, TimeoutError):
                pass
            deadline = time.monotonic() + 15
            while True:
                try:
                    with self.connect('rescue') as t:
                        if t.run('[ -f /run/rescue/active ] && [ -x /sbin/real-root-supervise ] && '
                                 '[ -x /sbin/rescue-watchdog ] && echo ok || echo bad').strip() != 'ok':
                            raise RuntimeError('port 2323 is not the authentic early-initramfs rescue')
                        busybox = t.run('sha256sum /bin/busybox').split()[0]
                        if t.run('sha256sum /proc/1/exe').split()[0] != busybox:
                            raise RuntimeError('early-initramfs PID 1 binary mismatch')
                        accounts = {}
                        for name in ('passwd', 'shadow', 'group'):
                            actual = t.run('sha256sum /etc/' + name).split()[0]
                            expected_file = self.args.accounts_dir / name
                            if (not getattr(self.args, 'release_bundle', None) and expected_file.is_file()
                                    and actual != digest(expected_file)):
                                raise RuntimeError('early-initramfs rescue does not use the standard private accounts')
                            accounts[name] = actual
                        self.state['rescue'] = {'mode': 'early_initramfs', 'busybox_sha256': busybox,
                                                'account_sha256': accounts}
                        self.save()
                        return
                except (OSError, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
        if self.args.adopt_staged_dir:
            directory = self.args.adopt_staged_dir
            receipt = json.loads((directory / 'receipt.json').read_text())
            if digest(directory / 'rescue.tar.gz') != receipt['bundle_sha256']:
                raise RuntimeError('adopted local rescue bundle hash mismatch')
            with self.connect() as t:
                if t.run('sha256sum ' + RESCUE.REMOTE + '/rescue.tar.gz').split()[0] != receipt['bundle_sha256']:
                    raise RuntimeError('adopted remote rescue bundle differs')
                if t.run('sha256sum ' + RESCUE.REMOTE + '/bin/busybox').split()[0] != receipt['busybox_sha256']:
                    raise RuntimeError('adopted static rescue binary differs')
            with self.connect('rescue') as t:
                RESCUE.inspect(t, receipt['busybox_sha256'])
                for name in ('passwd', 'shadow', 'group'):
                    if t.run('sha256sum /etc/' + name).split()[0] != digest(self.args.accounts_dir / name):
                        raise RuntimeError('staged rescue does not use the standard private accounts')
                receipt['adopted_account_sha256'] = {name: digest(self.args.accounts_dir / name)
                                                    for name in ('passwd', 'shadow', 'group')}
            self.state['rescue'] = receipt
            return
        accounts = self.work / 'rescue-accounts/etc'
        accounts.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ('passwd', 'shadow', 'group'):
            source = self.args.accounts_dir / name
            if not source.is_file() or source.is_symlink():
                raise ValueError('standard private account input must be a regular file: ' + name)
            shutil.copyfile(source, accounts / name)
            (accounts / name).chmod(0o600)
        bundle, receipt = RESCUE.build_bundle(accounts.parent, self.work / 'rescue', busybox=self.rescue_busybox)
        root = bundle.parent / 'root'
        watchdog = self.args.watchdog_binary
        if b'INTERP' in subprocess.check_output(['readelf', '-l', str(watchdog)]):
            raise RuntimeError('RAM watchdog helper must be static')
        shutil.copyfile(watchdog, root / 'sbin/rescue-watchdog')
        (root / 'sbin/rescue-watchdog').chmod(0o700)
        with (root / 'etc/inittab').open('a') as stream:
            stream.write('::respawn:/sbin/rescue-watchdog\n')
        with tarfile.open(bundle, 'w:gz') as archive:
            archive.add(root, arcname='.')
        receipt.update(bundle_sha256=digest(bundle), bundle_bytes=bundle.stat().st_size,
                       unpacked_bytes=sum(p.stat().st_size for p in root.rglob('*') if p.is_file() and not p.is_symlink()))
        atomic_json(bundle.parent / 'receipt.json', receipt)
        with self.connect() as t:
            self.fresh_profile(t)
            # Add a separate, fixed maintenance alias if not already bound
            # (e.g. when upgrading an existing RT camera with eth0:rescue);
            # do not rename the source host or rewrite factory network config.
            t.run("ifconfig | grep -q 'addr:" + MAINTENANCE.replace('.', r'\.') + " ' || "
                  'ifconfig eth0:maint ' + MAINTENANCE + ' netmask 255.255.255.0 up')
            RESCUE.stage(t, bundle, receipt)
        self.state['rescue'] = receipt
        self.save()
        with self.connect('rescue') as t:
            RESCUE.inspect(t, receipt['busybox_sha256'])

    def recover_factory_sysinit(self, t):
        """Recover only the authenticated, already-pivoted factory wait state."""
        from flash_handoff import SNAPSHOT, parse_snapshot, vendor_plan, signal_command
        receipt = self.state['rescue']
        RESCUE.inspect(t, receipt['busybox_sha256'])
        self.fresh_profile(t)
        mounts = [line.split() for line in t.run('cat /proc/mounts').splitlines()]
        volume = next(v for v in self.state['flash_profile']['ubi_volumes']
                      if '/dev/' + v['device'] == self.state['volume'])
        sources = (self.state['volume'], volume['device'].split('_')[0] + ':' + volume['name'])
        if (len([r for r in mounts if r[1] == '/' and r[2] == 'tmpfs']) != 1 or
                len([r for r in mounts if r[1] == '/oldroot' and r[2] == 'ubifs' and r[0] in sources]) != 1 or
                t.run('readlink /proc/1/exe').strip() != '/oldroot/bin/busybox'):
            raise RuntimeError('unrecognized partial RAM pivot; keep rescue powered')
        old_sha = t.run('sha256sum /oldroot/bin/busybox').split()[0]
        if old_sha == receipt['busybox_sha256'] or t.run('sha256sum /proc/1/exe').split()[0] != old_sha:
            raise RuntimeError('partial pivot factory init identity mismatch')
        bundle_dir = self.args.adopt_staged_dir or self.work / 'rescue'
        bundle = bundle_dir / 'rescue.tar.gz'
        if (digest(bundle) != receipt['bundle_sha256'] or
                t.run('sha256sum /rescue.tar.gz').split()[0] != receipt['bundle_sha256']):
            raise RuntimeError('partial pivot RAM bundle differs from this transaction')
        for name, expected in receipt['account_sha256'].items():
            if t.run('sha256sum /etc/' + shlex.quote(name)).split()[0] != expected:
                raise RuntimeError('partial pivot rescue account identity mismatch')
        # Open script fds and the process tree below prove what init awaits;
        # also refuse a later startup action that could run after this one.
        scripts = t.run('for f in /oldroot/etc/init.d/S[0-9][0-9]*; do '
                        '[ ! -x "$f" ] || printf "%s\\n" "$f"; done').splitlines()
        if not scripts or scripts[-1] != '/oldroot/etc/init.d/S99rtsp.sh':
            raise RuntimeError('factory video is not the final startup action')
        rows = parse_snapshot(t.run(SNAPSHOT))
        plan = vendor_plan(rows)
        for ancestor in plan[0]['ancestors'][:-1]:
            if t.run('sha256sum /proc/' + str(ancestor['pid']) + '/fd/10').split()[0] != t.run(
                    'sha256sum ' + shlex.quote(ancestor['fd10'])).split()[0]:
                raise RuntimeError('waiting factory shell script identity mismatch')
        hashes = {row['pid']: t.run('sha256sum ' + shlex.quote(row['exe'])).split()[0] for row in plan}
        atomic_json(self.work / 'handoff-recovery.json', {
            'identity': self.state['identity'], 'mode': 'pivoted_factory_sysinit_wait',
            'targets': [{key: row[key] for key in ('pid', 'ppid', 'starttime', 'exe', 'cmdline_sha256')}
                        for row in plan], 'completed': False})
        def signal(row, kind):
            try:
                if t.run('sha256sum /proc/1/exe').split()[0] == receipt['busybox_sha256']:
                    return False
                t.run(signal_command(row, kind, hashes[row['pid']]))
                return True
            except (OSError, TimeoutError):
                return False  # Re-exec can close transport; strict reconnect follows.
            except RuntimeError as error:
                if 'Telnet connection closed' in str(error):
                    return False
                if ('IDENTITY_CHANGED' in str(error) and
                        t.run('sha256sum /proc/1/exe').split()[0] == receipt['busybox_sha256']):
                    return False
                raise
        for row in plan:
            if not signal(row, 'TERM'):
                return
        end = min(self.deadline, time.monotonic() + 5)
        while time.monotonic() < end:
            try:
                if t.run('sha256sum /proc/1/exe').split()[0] == receipt['busybox_sha256']:
                    return
            except (OSError, TimeoutError):
                return
            except RuntimeError as error:
                if 'Telnet connection closed' in str(error):
                    return
                raise
            time.sleep(0.5)
        # Escalation is bounded to the same two leaves and original ancestors.
        for row in plan:
            if not signal(row, 'KILL'):
                return

    def phase_handoff(self):
        self.require('stage')
        self.images()
        if self.state.get('rescue', {}).get('mode') == 'early_initramfs':
            with self.connect('rescue') as t:
                self._verify_early_rescue(t)
                mounts = t.run('cat /proc/mounts')
                if any(row.split()[1] == '/newroot' for row in mounts.splitlines()):
                    RESCUE.planned_shutdown(t, '/newroot')
                    t.run(': > /run/rescue/hold; rm -f /run/rescue/production-network-ready')
                    registered = t.run('[ ! -c /dev/watchdog ] && [ ! -e /sys/class/misc/watchdog/dev ] && '
                                       '[ ! -e /sys/class/watchdog/watchdog0/dev ] && echo absent || echo registered').strip()
                    if registered != 'absent':
                        # --recover sets hold, signals the app owner with SIGTERM,
                        # and blocks until rescue-watchdog retakes /dev/watchdog.
                        t.run('/sbin/rescue-watchdog --recover', timeout=15)
                    # Stop recorder gracefully; never send catchable signals to child linuxrc.
                    t.run('for p in /proc/[0-9]*; do n=${p##*/}; [ "$n" != 1 ] || continue; '
                          '[ "$(readlink "$p/root" 2>/dev/null)" = /newroot ] || continue; '
                          'exe=$(readlink "$p/exe" 2>/dev/null || true); '
                          'case "$exe" in */camera_service|*/camera_diagnostics) kill -TERM "$n" 2>/dev/null || true;; esac; '
                          'done; sleep 1')
                    if registered != 'absent':
                        t.run('/sbin/rescue-watchdog --wait-rescue', timeout=15)
                    t.run('for p in /proc/[0-9]*; do n=${p##*/}; [ "$n" != 1 ] || continue; '
                          '[ "$(readlink "$p/root" 2>/dev/null)" = /newroot ] || continue; '
                          'kill -KILL "$n" 2>/dev/null || true; done; sleep 1')
                    # Reclaim ~6 MiB of RT media module memory on 40 MiB boards before staging
                    # rootfs.ubifs in tmpfs; keep open_wdt + open_osal active for watchdog feed.
                    # Must execute inside chroot /newroot so musl dynamic loader is resolvable.
                    t.run('if [ -x /newroot/sbin/rmmod ]; then '
                          'for pass in 1 2 3; do '
                          'for m in $(awk \'{print $1}\' /proc/modules); do '
                          'case "$m" in open_wdt|open_osal) continue;; '
                          'open_*) chroot /newroot /sbin/rmmod "$m" 2>/dev/null || true;; esac; '
                          'done; done; fi')
                    mounts = t.run('cat /proc/mounts')
                    paths = sorted((row.split()[1] for row in mounts.splitlines()
                                    if row.split()[1] == '/newroot' or row.split()[1].startswith('/newroot/')),
                                   key=len, reverse=True)
                    for path in paths:
                        t.run('umount ' + shlex.quote(path))
                    t.run('sync; echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true')
                else:
                    registered = t.run('[ ! -c /dev/watchdog ] && [ ! -e /sys/class/misc/watchdog/dev ] && '
                                       '[ ! -e /sys/class/watchdog/watchdog0/dev ] && echo absent || echo registered').strip()
                    if registered != 'absent':
                        t.run('/sbin/rescue-watchdog --recover', timeout=15)
                self.rescue(t, unmounted=True)
            return
        # Factory takeover only. Existing early PID1 upgrades must use their
        # watchdog hold protocol; never send init signals to a child linuxrc.
        ready = False
        pivoted = False
        recovery_attempted = False
        try:
            with self.connect('rescue') as t:
                RESCUE.inspect(t, self.state['rescue']['busybox_sha256'])
                if t.run('sha256sum /proc/1/exe').split()[0] == self.state['rescue']['busybox_sha256']:
                    ready = True
                    pivoted = True
                elif t.run('readlink /proc/1/exe').strip() == '/oldroot/bin/busybox':
                    pivoted = True
                    recovery_attempted = True
                    self.recover_factory_sysinit(t)
        except (OSError, TimeoutError):
            pass
        if not ready and not pivoted:
            with self.connect() as t:
                if t.run('readlink /proc/1/root').strip() != '/' or t.run(
                        '[ ! -e /proc/1/root/sbin/real-root-supervise ] && echo factory || echo early').strip() != 'factory':
                    raise RuntimeError('existing early-root upgrade requires its verified rescue handoff')
                RESCUE.planned_shutdown(t, '/')
                t.run('if pidof camera_service >/dev/null; then kill $(pidof camera_service); sleep 2; fi; '
                      '! pidof camera_service >/dev/null')
                t.run('nohup ' + RESCUE.REMOTE + '/bin/busybox sh ' + RESCUE.REMOTE +
                      '/sbin/rescue-enter ' + RESCUE.REMOTE + ' </dev/null >' + RESCUE.REMOTE + '/enter.log 2>&1 &')
        deadline = time.monotonic() + 45
        while not ready:
            try:
                with self.connect('rescue') as t:
                    RESCUE.inspect(t, self.state['rescue']['busybox_sha256'])
                    if (not recovery_attempted and t.run('readlink /proc/1/exe').strip() == '/oldroot/bin/busybox'):
                        recovery_attempted = True
                        try:
                            self.recover_factory_sysinit(t)
                        except RuntimeError as error:
                            raise ValueError('factory handoff recovery refused: ' + str(error)) from error
                    RESCUE.inspect(t, self.state['rescue']['busybox_sha256'], True)
                    ready = True
            except (OSError, TimeoutError, RuntimeError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        with self.connect('rescue') as t:
            RESCUE.inspect(t, self.state['rescue']['busybox_sha256'], True)
            # After PID1 re-execs static RAM init, terminate only old-root
            # processes. No command below may signal PID1 or lazily unmount.
            t.run('for p in /proc/[0-9]*; do n=${p##*/}; [ "$n" != 1 ] || continue; '
                  '[ "$(readlink "$p/root" 2>/dev/null)" != /oldroot ] || kill -KILL "$n"; done')
            registered = t.run('[ ! -e /sys/class/misc/watchdog/dev ] && '
                               '[ ! -e /sys/class/watchdog/watchdog0/dev ] && echo absent || echo registered').strip()
            if registered != 'absent':
                t.run('/sbin/rescue-watchdog --wait-rescue', timeout=15)
            mounts = t.run('cat /proc/mounts')
            paths = sorted((row.split()[1] for row in mounts.splitlines()
                            if row.split()[1] == '/oldroot' or row.split()[1].startswith('/oldroot/')), key=len, reverse=True)
            for path in paths:
                t.run('umount ' + shlex.quote(path))
            self.rescue(t, unmounted=True)

    def staging(self, t, payload_bytes):
        available = int(t.run("awk '/MemAvailable:/ {print $2}' /proc/meminfo").strip()) * 1024
        if available < payload_bytes + 4 * 1024 * 1024:
            raise RuntimeError('insufficient MemAvailable for one image plus 4 MiB operating margin')
        t.run('set -e; mkdir -p ' + RAM + '; if ! awk \'$2=="' + RAM +
              '"{found=1} END{exit !found}\' /proc/mounts; then '
              'mount -t tmpfs -o size=12m,mode=0700 tmpfs ' + RAM + '; fi; '
              'awk \'$2=="' + RAM + '" && $3=="tmpfs"{found=1} END{exit !found}\' /proc/mounts')
        # df reports actual statfs available blocks for this distinct mount.
        free = int(t.run('df -k ' + RAM + ' | tail -n 1 | awk \'{print $4}\'').strip()) * 1024
        if free < payload_bytes + 262144:
            raise RuntimeError('independent image tmpfs is too small or contains stale files; inspect it before retrying')

    def _ensure_split_ubi_volumes(self, t, profile, manifest):
        layout = select_ubi_layout(profile)
        if layout['layout'] == 'split_ro_rw':
            return profile
        old_vol = profile['ubi_volumes'][0]
        ubi_name, old_idx = old_vol['device'].split('_')
        ubi_dev = '/dev/' + ubi_name
        leb = old_vol['leb_size']
        rootfs_mib = manifest.get('flash', {}).get('ubi_volume_template_mib', STATIC_ROOTFS_TEMPLATE_MIB)
        rootfs_lebs = (rootfs_mib * 1024 * 1024) // leb
        if old_vol['reserved_ebs'] < rootfs_lebs + 64:
            raise RuntimeError('insufficient UBI LEBs for static rootfs plus writable data volume')
        rootfs_bytes = rootfs_lebs * leb
        has_native = t.run('command -v ubimkvol >/dev/null 2>&1 && command -v ubirmvol >/dev/null 2>&1 && echo yes || echo no').strip() == 'yes'
        prefix = ''
        uploaded_bb = False
        if not has_native:
            bb = self.rescue_busybox or (ROOT / 'build/rescue-busybox/busybox')
            if not bb or not Path(bb).is_file():
                raise RuntimeError('target rescue lacks ubimkvol/ubirmvol and no rescue BusyBox helper is available')
            bb = Path(bb)
            self.staging(t, bb.stat().st_size + 262144)
            t.run('rm -f ' + RAM + '/ubi-busybox ' + RAM + '/busybox')
            TELNET.upload_bytes(t, bb.read_bytes(), RAM + '/busybox')
            t.run('chmod 700 ' + RAM + '/busybox')
            if t.run(RAM + '/busybox --list | grep -qx ubimkvol && ' +
                     RAM + '/busybox --list | grep -qx ubirmvol && echo ok || echo bad').strip() != 'ok':
                raise RuntimeError('uploaded rescue BusyBox helper lacks ubimkvol/ubirmvol')
            prefix = RAM + '/busybox '
            uploaded_bb = True
        try:
            t.run(
                f'set -e; '
                f'{prefix}ubirmvol -n {int(old_idx)} {shlex.quote(ubi_dev)}; '
                f'{prefix}ubimkvol -n 0 -t static -N rootfs -s {rootfs_bytes} {shlex.quote(ubi_dev)}; '
                f'{prefix}ubimkvol -n 1 -t dynamic -N data -m {shlex.quote(ubi_dev)}; '
                f'mdev -s 2>/dev/null || true; '
                f'[ -c /dev/{ubi_name}_0 ] && [ -c /dev/{ubi_name}_1 ]',
                timeout=60,
            )
        finally:
            if uploaded_bb:
                t.run('rm -f ' + RAM + '/busybox ' + RAM + '/ubi-busybox')
        new_profile = parse_probe(t.run(PROBE_COMMAND))
        if (geometry_from_probe(new_profile) != geometry_from_probe(self.state['flash_profile']) or
                new_profile['mtd'] != self.state['flash_profile']['mtd']):
            raise RuntimeError('target MTD/UBI geometry changed unexpectedly during UBI volume split')
        new_layout = select_ubi_layout(new_profile)
        if new_layout['layout'] != 'split_ro_rw':
            raise RuntimeError('failed to verify split static rootfs + dynamic data UBI volumes')
        self.state.update(flash_profile=new_profile, ubi_layout='split_ro_rw',
                          volume=new_layout['volume'], data_volume=new_layout['data_volume'])
        self.save()
        return new_profile

    def _build_data_seed_archive(self):
        runtime_root = self.args.runtime_data_root or (self.work / 'runtime')
        factory_root = self.work / 'factory-config'
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as archive:
            def add_dir(rel_path, mode):
                info = tarfile.TarInfo(name=rel_path)
                info.type = tarfile.DIRTYPE
                info.mode = mode
                info.uid = info.gid = 0
                info.uname = info.gname = 'root'
                info.mtime = 0
                archive.addfile(info)

            def add_file(rel_path, src_path, mode=0o600):
                payload = src_path.read_bytes()
                info = tarfile.TarInfo(name=rel_path)
                info.size = len(payload)
                info.mode = mode
                info.uid = info.gid = 0
                info.uname = info.gname = 'root'
                info.mtime = 0
                archive.addfile(info, io.BytesIO(payload))

            add_dir('config', 0o700)
            for name in ('camera.conf', 'deploy.json'):
                add_file('config/' + name, runtime_root / 'config' / name, 0o600)
            add_dir('factory', 0o755)
            add_dir('factory/etc', 0o755)
            seen_dirs = {'config', 'factory', 'factory/etc'}
            if factory_root.is_dir():
                for path in sorted(factory_root.rglob('*')):
                    if not path.is_file() or path.is_symlink():
                        continue
                    rel = ('factory/' + path.relative_to(factory_root).as_posix())
                    parts = rel.split('/')
                    for idx in range(1, len(parts)):
                        parent = '/'.join(parts[:idx])
                        if parent not in seen_dirs:
                            add_dir(parent, 0o755)
                            seen_dirs.add(parent)
                    add_file(rel, path, 0o600)
        return buf.getvalue()

    def phase_rootfs(self):
        self.require('handoff')
        image = self.images() / 'rootfs.ubifs'
        manifest = json.loads((image.parent / 'manifest.json').read_text())
        separate_data = bool(manifest.get('flash', {}).get('separate_data_volume'))
        with self.connect('rescue') as t:
            profile = self.rescue(t, unmounted=True)
            if separate_data:
                profile = self._ensure_split_ubi_volumes(t, profile, manifest)
                self.rescue(t, unmounted=True)
            image_bytes = image.read_bytes()
            image_sha = hashlib.sha256(image_bytes).hexdigest()
            _, target_vol, img_geom = validate_volume_image(image_bytes, profile, self.state['volume'])
            already_written = False
            if target_vol['type'] == 'static' and target_vol.get('data_bytes') == len(image_bytes):
                readback = t.run(
                    f'dd if={shlex.quote(self.state["volume"])} bs={img_geom["ubi_leb_bytes"]} '
                    f'count={img_geom["leb_count"]} 2>/dev/null | sha256sum'
                ).split()[0]
                already_written = (readback == image_sha)
            if already_written:
                self.state['rootfs_programming'] = 'verified_existing_image_no_write'
            else:
                self.staging(t, len(image_bytes))
                TELNET.upload_bytes(t, image_bytes, RAM + '/rootfs.ubifs')
                TELNET.upload_bytes(t, (ROOT / 'scripts/telnet-flash-rootfs.sh').read_bytes(), RAM + '/flash-rootfs.sh')
                base = 'sh ' + RAM + '/flash-rootfs.sh ' + RAM + '/rootfs.ubifs ' + self.state['volume'] + ' ' + image_sha
                self.rescue(t, unmounted=True)
                t.run(base, timeout=30)
                t.run(base + ' --write', timeout=180)
                t.run('rm ' + RAM + '/rootfs.ubifs')
                self.state['rootfs_programming'] = 'programmed_and_readback_verified'
            if 'provisioning_nonce' not in self.state:
                self.state['provisioning_nonce'] = secrets.token_hex(32)
                self.save()
            self.offline_verify(t, image.parent, install_nonce=True,
                                seed_data=bool(self.state.get('data_volume')))
            self.rescue(t, unmounted=True)

    def offline_verify(self, t, image_dir, install_nonce=False, seed_data=False):
        # Mount only for offline program/config verification. Never start media
        # from this root, and normally unmount even when verification fails.
        data_vol = self.state.get('data_volume')
        if data_vol:
            if seed_data:
                seed_bytes = self._build_data_seed_archive()
                self.staging(t, len(seed_bytes) + 262144)
                TELNET.upload_bytes(t, seed_bytes, RAM + '/data-seed.tar.gz')
            t.run('set -e; mkdir -p /system; '
                  'mount -t ubifs -o ro ' + shlex.quote(self.state['volume']) + ' /system; '
                  'mount -t ubifs -o rw,noatime ' + shlex.quote(data_vol) + ' /system/data', timeout=60)
        else:
            t.run('mkdir -p /system; mount -t ubifs ' + self.state['volume'] + ' /system')
        try:
            if data_vol:
                if t.run('if mount -o remount,rw /system 2>/dev/null; then echo RW; else echo RO; fi').strip() != 'RO':
                    raise RuntimeError('static rootfs allowed read-write remount during offline verification')
                if seed_data:
                    t.run('set -e; mkdir -p /system/data/config /system/data/calibration '
                          '/system/data/diagnostics /system/data/version /system/data/factory/etc; '
                          'chmod 700 /system/data/config /system/data/diagnostics; '
                          'rm -rf /system/data/factory/etc/ws73 /system/data/factory/etc/wireless; '
                          'gzip -dc ' + RAM + '/data-seed.tar.gz > ' + RAM + '/data-seed.tar; '
                          'tar -xf ' + RAM + '/data-seed.tar -C /system/data; '
                          'rm -f ' + RAM + '/data-seed.tar ' + RAM + '/data-seed.tar.gz; sync')
                links = t.run('printf "%s|%s\\n" "$(readlink /system/etc/ws73)" "$(readlink /system/etc/wireless)"').strip()
                if links != '/data/factory/etc/ws73|/data/factory/etc/wireless':
                    raise RuntimeError('static rootfs factory calibration symlinks missing')
                proof_path = self.work / 'configuration-proof.json'
                if proof_path.is_file():
                    for record in json.loads(proof_path.read_text()).get('files', []):
                        actual_sha = t.run('sha256sum /system/data/factory/' + shlex.quote(record['path'])).split()[0]
                        if actual_sha != record['sha256']:
                            raise RuntimeError('offline persistent factory calibration differs from collected target')
            nonce = self.state.get('provisioning_nonce')
            if install_nonce and nonce:
                t.run('umask 077; printf "%s\\n" ' + nonce + ' > /system/data/config/provisioning-id; '
                      'chmod 600 /system/data/config/provisioning-id; sync')
            if nonce and t.run('cat /system/data/config/provisioning-id').strip() != nonce:
                raise RuntimeError('offline installation nonce does not match this transaction')
            t.run('chroot /system /usr/bin/camera_service --check-config -c /data/config/camera.conf '
                  '--deploy /data/config/deploy.json')
            manifest = json.loads((image_dir / 'manifest.json').read_text())
            for name, record in manifest['debug_symbols']['userspace'].items():
                actual_sha = t.run('sha256sum /system/usr/bin/' + shlex.quote(name)).split()[0]
                if actual_sha != record['deployed_sha256']:
                    raise RuntimeError('offline installed program differs from the selected package: ' + name)
            for name, record in manifest['runtime_data_preservation']['active_files'].items():
                actual_sha = t.run('sha256sum /system/data/' + shlex.quote(name)).split()[0]
                if actual_sha != record['sha256']:
                    raise RuntimeError('offline persistent configuration differs from the selected package')
            for name, expected in manifest['factory_preservation']['account_sha256'].items():
                if t.run('sha256sum /system/etc/' + shlex.quote(name)).split()[0] != expected:
                    raise RuntimeError('offline standard account file differs from the selected package')
            actual = json.loads(t.run('cat /system/data/config/deploy.json'))
            if actual['network']['ip'] != self.args.address or actual['capture']['mode'] != 'synchronized' or not actual['capture']['gate_unsynced']:
                raise RuntimeError('prepared root configuration is not the requested strict deployment')
            config_text = t.run('cat /system/data/config/camera.conf')
            settings = dict(line.split('=', 1) for line in config_text.splitlines()
                            if '=' in line and not line.startswith('#'))
            if any(settings.get(key) != str(value) for key, value in
                   {'width': self.args.width, 'height': self.args.height, 'fps': self.args.fps}.items()):
                raise RuntimeError('offline video dimensions/fps differ from the prepared profile')
        finally:
            if data_vol:
                t.run('sync; umount /system/data 2>/dev/null || true; umount /system')
            else:
                t.run('sync; umount /system')

    def scan(self, t):
        return json.loads(t.run(RAM + '/mtd-preflight /dev/mtd2 --name kernel'))

    def kernel_readback(self, t, image, scan):
        data = image.read_bytes()
        good = validate_kernel_scan(scan, len(data))
        erase = scan['erasesize']
        for start, offset in zip(range(0, len(data), erase), good):
            fragment = data[start:start + erase]
            page = scan['writesize']
            pages, tail = divmod(len(fragment), page)
            temporary = RAM + '/kernel-readback.block'
            command = ('set -e; dd if=/dev/mtd2 of=' + temporary + ' bs=' + str(page) + ' skip=' +
                       str(offset // page) + ' count=' + str(pages) + ' 2>/dev/null')
            if tail:
                command += '; dd if=/dev/mtd2 bs=1 skip=' + str(offset + pages * page) + ' count=' + str(tail) + ' 2>/dev/null >> ' + temporary
            command += ('; [ "$(wc -c < ' + temporary + ')" -eq ' + str(len(fragment)) + ' ]; '
                        'r=$(sha256sum ' + temporary + '); printf "__CAM_KREAD_SHA__ %s\\n" "${r%% *}"; rm ' + temporary)
            response = t.run(command, timeout=60)
            hashes = re.findall(r'^__CAM_KREAD_SHA__ ([0-9a-f]{64})$', response, re.M)
            if len(hashes) != 1:
                raise RuntimeError('kernel readback returned no unique valid SHA marker; do not reboot')
            actual = hashes[0]
            if actual != hashlib.sha256(fragment).hexdigest():
                raise KernelMismatch('kernel corrected-data readback mismatch; keep RAM rescue, do not reboot')

    def phase_kernel(self):
        self.require('rootfs')
        image = self.images() / 'kernel-reference.uImage'
        mtd_helper = self.mtd_helper_path()
        with self.connect('rescue') as t:
            self.rescue(t, unmounted=True)
            self.offline_verify(t, image.parent)
            self.staging(t, mtd_helper.stat().st_size + 131072)
            TELNET.upload_bytes(t, mtd_helper.read_bytes(), RAM + '/mtd-preflight')
            t.run('chmod 700 ' + RAM + '/mtd-preflight')
            before = self.scan(t)
            validate_kernel_scan(before, image.stat().st_size)
            self.rescue(t, unmounted=True)
            protected = t.run('sha256sum /dev/mtd0 /dev/mtd1')
            if protected != self.state['probe']['protected_sha256']:
                raise RuntimeError('protected boot/environment changed before kernel write')
            try:
                self.kernel_readback(t, image, before)
                already_written = True
            except KernelMismatch:
                already_written = False
            if already_written:
                self.state['kernel_scan'] = before
                self.state['kernel_programming'] = 'verified_existing_image_no_erase'
                return
            self.staging(t, image.stat().st_size + mtd_helper.stat().st_size)
            TELNET.upload_bytes(t, image.read_bytes(), RAM + '/kernel.uImage')
            self.rescue(t, unmounted=True)
            if t.run('sha256sum /dev/mtd0 /dev/mtd1') != protected:
                raise RuntimeError('protected boot/environment changed before kernel write')
            t.run('set -e; flash_eraseall /dev/mtd2; nandwrite -p /dev/mtd2 ' + RAM + '/kernel.uImage; sync', timeout=180)
            after = self.scan(t)
            if after != before:
                raise RuntimeError('kernel bad-block map changed during programming; do not reboot')
            self.kernel_readback(t, image, after)
            if t.run('sha256sum /dev/mtd0 /dev/mtd1') != protected:
                raise RuntimeError('protected boot/environment hash changed; do not reboot')
            self.state['kernel_scan'] = after
            self.state['kernel_programming'] = 'programmed_and_readback_verified'
            t.run('rm ' + RAM + '/kernel.uImage')

    def phase_reboot(self):
        self.require('kernel')
        image = self.images() / 'kernel-reference.uImage'
        with self.connect('rescue') as t:
            self.rescue(t, unmounted=True)
            self.offline_verify(t, image.parent)
            scan = self.scan(t)
            if scan != self.state['kernel_scan']:
                raise RuntimeError('kernel scan changed since verified write')
            self.kernel_readback(t, image, scan)
            if t.run('sha256sum /dev/mtd0 /dev/mtd1') != self.state['probe']['protected_sha256']:
                raise RuntimeError('protected partitions changed; do not reboot')
            t.run('sync; umount ' + RAM)
            # A framed shell ACK proves init's reboot request was actually
            # parsed before this authenticated maintenance session closes.
            t.run('nohup sh -c \'sleep 2; reboot\' </dev/null >/run/camera-reboot.log 2>&1 & echo REBOOT_QUEUED')

    def provisioning_proof(self, t, manifest):
        nonce = self.state.get('provisioning_nonce')
        if nonce is not None:
            if not re.fullmatch(r'[0-9a-f]{64}', nonce):
                raise RuntimeError('invalid private provisioning nonce')
            if t.run('cat /data/config/provisioning-id').strip() != nonce:
                raise RuntimeError('installed provisioning nonce does not match the RAM write transaction')
            return 'installation_nonce'
        # Only a real pre-write private selection can identify the pre-nonce
        # installation. Bind every target input, not just a common image hash.
        selection = json.loads((self.work / 'package-selection.json').read_text())
        proof_path = self.work / 'configuration-proof.json'
        proof = json.loads(proof_path.read_text())
        preservation = manifest['factory_preservation']
        from factory_preserve import inventory
        inventory_sha = hashlib.sha256(json.dumps(inventory(self.work / 'factory-config'),
                                                   sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if (selection['identity'] != self.state['identity'] or proof['identity'] != self.state['identity'] or
                selection['image_hashes'] != self.state['image_hashes'] or
                selection['fresh_collection_proof_sha256'] != digest(proof_path) or
                selection['configuration_record_sha256'] != preservation['configuration_record']['sha256'] or
                selection['configuration_inventory_sha256'] != inventory_sha or
                inventory_sha != preservation['source_inventory_sha256'] or
                selection['accounts_sha256'] != preservation['account_sha256'] or
                selection['runtime_files'] != manifest['runtime_data_preservation']['active_files']):
            raise RuntimeError('legacy installation has no matching pre-write private receipt')
        return 'pre_nonce_private_package_selection'

    def phase_verify(self):
        self.require('reboot')
        self.images()
        deadline = min(self.deadline, time.monotonic() + 120)
        while True:
            try:
                with self.connect('deployed', allow_new_boot=True) as probe:
                    if identity(probe)['boot_id'] == self.state['identity']['boot_id']:
                        raise RuntimeError('waiting for the requested new boot')
                    probe.run('camera_ctl status')
                break
            except (OSError, RuntimeError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
        with self.connect('deployed', allow_new_boot=True) as t:
            actual = identity(t)
            if actual['boot_id'] == self.state['identity']['boot_id']:
                raise RuntimeError('new boot identity not observed')
            self.fresh_profile(t)
            report = {'identity': actual, 'kernel': t.run('uname -a'),
                      'realtime': t.run('cat /sys/kernel/realtime').strip(),
                      'modules': t.run('cat /proc/modules'),
                      'status': json.loads(t.run('camera_ctl status')),
                      'addresses': t.run('ifconfig -a'),
                      'protected_sha256': t.run('sha256sum /dev/mtd0 /dev/mtd1'),
                      'diagnostics': t.run('pidof camera_diagnostics; test -d /data/diagnostics; '
                                           'test -x /usr/sbin/camera-diagnostics-export; echo READY')}
            names = [line.split()[0] for line in report['modules'].splitlines()]
            state = report['status']
            if report['realtime'] != '1' or len([n for n in names if n.startswith('open_')]) < 26 or any(n.startswith('ot_') for n in names):
                raise RuntimeError('RT kernel or matched open media stack validation failed')
            if (not state['watchdog_active'] or state['fps_target'] != self.args.fps or
                    state['width'] != self.args.width or state['height'] != self.args.height):
                raise RuntimeError('watchdog/30fps configuration validation failed')
            deployment = json.loads(t.run('cat /data/config/deploy.json'))
            if deployment['network']['ip'] != self.args.address or deployment['capture']['mode'] != 'synchronized' or not deployment['capture']['gate_unsynced']:
                raise RuntimeError('persistent strict deployment configuration differs')
            if report['protected_sha256'] != self.state['probe']['protected_sha256']:
                raise RuntimeError('boot/environment were changed')
            manifest = json.loads((self.images() / 'manifest.json').read_text())
            if manifest.get('flash', {}).get('separate_data_volume') or self.state.get('data_volume'):
                storage_check = t.run(
                    'root_row=$(awk \'$2=="/"{print $1, $3, $4}\' /proc/mounts); '
                    'data_row=$(awk \'$2=="/data"{print $1, $3, $4}\' /proc/mounts); '
                    'r_type=$(cat /sys/class/ubi/ubi0_0/type 2>/dev/null || true); '
                    'r_name=$(cat /sys/class/ubi/ubi0_0/name 2>/dev/null || true); '
                    'd_type=$(cat /sys/class/ubi/ubi0_1/type 2>/dev/null || true); '
                    'd_name=$(cat /sys/class/ubi/ubi0_1/name 2>/dev/null || true); '
                    'cfg_state=$(head -n 1 /run/camera/config-storage 2>/dev/null || true); '
                    'if mount -o remount,rw / 2>/dev/null; then remount=RW_ALLOWED; else remount=RO_LOCKED; fi; '
                    'printf "%s\\n%s\\n%s:%s|%s:%s|%s|%s\\n" "$root_row" "$data_row" "$r_name" "$r_type" "$d_name" "$d_type" "$cfg_state" "$remount"'
                ).splitlines()
                if len(storage_check) != 3:
                    raise RuntimeError('unable to inspect live rootfs/data mount state')
                root_fields = storage_check[0].split()
                data_fields = storage_check[1].split()
                if (len(root_fields) != 3 or root_fields[1] != 'ubifs' or
                        'ro' not in root_fields[2].split(',') or
                        len(data_fields) != 3 or data_fields[1] != 'ubifs' or
                        'rw' not in data_fields[2].split(',') or
                        storage_check[2] != 'rootfs:static|data:dynamic|persistent|RO_LOCKED'):
                    raise RuntimeError('live static read-only rootfs or persistent writable data verification failed')
                report['storage_layout'] = {
                    'rootfs_mount': storage_check[0], 'data_mount': storage_check[1],
                    'rootfs_volume_type': 'static', 'data_volume_type': 'dynamic',
                    'rootfs_remount_rw_blocked': True,
                }
            for name, record in manifest['debug_symbols']['userspace'].items():
                if t.run('sha256sum /usr/bin/' + shlex.quote(name)).split()[0] != record['deployed_sha256']:
                    raise RuntimeError('installed program differs from the written package')
            for name, record in manifest['runtime_data_preservation']['active_files'].items():
                if t.run('sha256sum /data/' + shlex.quote(name)).split()[0] != record['sha256']:
                    raise RuntimeError('installed persistent configuration differs from the written package')
            # deploy.json uses 'synchronized'; camera.conf and status use
            # the canonical frame-sync name 'software'. Keep both strict.
            configured_mode = t.run('camera_ctl -c /data/config/camera.conf get frame_sync').strip()
            configured_gate = t.run('camera_ctl -c /data/config/camera.conf get frame_sync_gate').strip()
            if (configured_mode != 'software' or configured_gate != '1' or
                    state.get('capture_mode') != configured_mode):
                raise RuntimeError('active capture service is not the formal synchronized deployment')
            expected_id = self.state.get('device_id') or ('cv610-' + self.state['identity']['mac'].replace(':', ''))
            if t.run('camera_ctl -c /data/config/camera.conf get device_id').strip() != expected_id:
                raise RuntimeError('installed device identity differs from the original target')
            proof = json.loads((self.work / 'configuration-proof.json').read_text())
            for record in proof['files']:
                if t.run('sha256sum /' + shlex.quote(record['path'])).split()[0] != record['sha256']:
                    raise RuntimeError('installed factory calibration/configuration differs from the original target')
            module_rows = t.run('sha256sum /komod-rt/*.ko').splitlines()
            module_hashes = {Path(row.split()[1]).name: row.split()[0] for row in module_rows}
            expected_modules = {row['file']: row['sha256'] for row in manifest['rt_media']['modules']}
            if module_hashes != expected_modules:
                raise RuntimeError('installed 42-module suite differs from the matched package')
            proof_mode = self.provisioning_proof(t, manifest)
            mtd_helper = self.mtd_helper_path()
            self.staging(t, mtd_helper.stat().st_size + 131072)
            try:
                TELNET.upload_bytes(t, mtd_helper.read_bytes(), RAM + '/mtd-preflight')
                t.run('chmod 700 ' + RAM + '/mtd-preflight')
                scan = self.scan(t)
                if scan != self.state['kernel_scan']:
                    raise RuntimeError('postboot kernel bad-block identity differs from the programmed map')
                self.kernel_readback(t, self.images() / 'kernel-reference.uImage', scan)
            finally:
                t.run('umount ' + RAM)
            report['provisioning_proof_mode'] = proof_mode
            report['kernel_readback_verified'] = True
            report['matched_module_count'] = len(module_hashes)
            report['mac_transition'] = {'before': self.state['identity']['mac'], 'after': actual['mac'],
                                        'proof_mode': proof_mode}
            if not re.search(r'inet (?:addr:)?' + re.escape(self.args.address) + r'(?:\s|$)', report['addresses']):
                raise RuntimeError('required deployment address is not configured')
            original_host = self.state.get('source_host')
            if original_host not in (MAINTENANCE, self.args.address) and re.search(
                    r'inet (?:addr:)?' + re.escape(original_host) + r'(?:\s|$)', report['addresses']):
                raise RuntimeError('temporary factory-entry address remains configured after installation')
            self.l2_verify(self.args.address, actual['mac'])
            atomic_json(self.work / 'installed.json', report)

    def execute(self, phase):
        if phase not in PHASES:
            raise ValueError('unknown phase')
        entry = {'status': 'running', 'started_ns': time.time_ns()}
        # A repeated earlier operation invalidates every dependent checkpoint.
        for dependent in PHASES[PHASES.index(phase) + 1:]:
            self.state['phases'].pop(dependent, None)
        self.state['phases'][phase] = entry
        self.save()
        try:
            getattr(self, 'phase_' + phase)()
        except Exception:
            entry.update(status='failed', finished_ns=time.time_ns())
            # No automatic rollback/reboot after any programming or verification
            # failure. Preserve RAM Telnet and publish only a non-secret marker.
            self.state['last_failure_phase'] = phase
            self.save()
            raise
        entry.update(status='verified', finished_ns=time.time_ns())
        self.state['phases'][phase] = entry
        self.state.pop('last_failure_phase', None)
        self.save()
        print(json.dumps({'phase': phase, 'status': 'verified', 'state': str(self.state_path)}), flush=True)

    def run_all(self):
        phases = list(PHASES)
        if getattr(self.args, 'resume', False):
            phases = [phase for phase in phases if self.state['phases'].get(phase, {}).get('status') != 'verified']
            # A complete run is still checked against live hardware, never
            # answered merely by reading an earlier success marker.
            if not phases:
                phases = ['verify']
        for phase in phases:
            self.execute(phase)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interface', required=True, help='physical host interface used for raw ARP identity verification')
    parser.add_argument('--host', required=True, help='factory entry IP or auto; maintenance always uses 192.168.1.168')
    parser.add_argument('--mac', help='optional expected target MAC; mandatory checkpoints bind the observed MAC')
    parser.add_argument('--port', type=int, default=23)
    parser.add_argument('--address', default='192.168.50.21', help='new deployment IP, separate from fixed maintenance IP')
    parser.add_argument('--image', type=Path, help='target-specific directory required by prepare/run; package generated if not present')
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--accounts-dir', type=Path, default=ROOT / 'build/early-initramfs/root/etc')
    parser.add_argument('--kernel-dir', type=Path, help='validated RT build for a new package; target FDT audit is automatic')
    parser.add_argument('--release-bundle', type=Path, help='published RT firmware release tarball or unpacked artifacts/cam-*-rt directory')
    parser.add_argument('--target-kernel-record', type=Path)
    parser.add_argument('--configuration-record', type=Path, help='exact configuration-only provenance record bound by the prepared package')
    parser.add_argument('--runtime-data-root', type=Path, help='exact private runtime config input bound by a prepared package')
    parser.add_argument('--dt-audit', type=Path, help='explicit reviewed runtime/static FDT semantic compatibility receipt')
    parser.add_argument('--adopt-staged-dir', type=Path, help='existing private rescue bundle/receipt directory; independently reauthenticated')
    parser.add_argument('--width', type=int, default=1280)
    parser.add_argument('--height', type=int, default=720)
    parser.add_argument('--fps', type=int, default=30)
    parser.add_argument('--rt-media-dir', type=Path, default=ROOT / 'build/rt-media-output')
    parser.add_argument('--watchdog-binary', type=Path, default=ROOT / 'build/early-initramfs/root/sbin/rescue-watchdog')
    parser.add_argument('--mtd-helper', type=Path, default=None,
                        help='ARM mtd-preflight helper (defaults to tools/mtd-preflight in --release-bundle or build/arm/mtd-preflight)')
    parser.add_argument('--timeout', type=float, default=1800, help='overall deadline in seconds (default 1800)')
    parser.add_argument('--resume', action='store_true', help='run from the first unverified checkpoint; live identity/image/mount guards still apply')
    parser.add_argument('--quiet', action='store_true', help='write phase output to private work-dir log; print only final result')
    parser.add_argument('--result-json', type=Path, help='write the same final JSON result to this private file')
    parser.add_argument('phase', choices=[*PHASES, 'run', 'status'])
    args = parser.parse_args()
    if args.timeout <= 0 or not 1 <= args.fps <= 30 or args.width <= 0 or args.height <= 0:
        parser.error('timeout, video size and supported fps must be positive')
    if args.host != 'auto':
        ipaddress.IPv4Address(args.host)
    address = ipaddress.IPv4Address(args.address)
    if address.is_multicast or address.is_unspecified or address.is_loopback or str(address) == MAINTENANCE:
        parser.error('--address must be a unicast deployment address distinct from maintenance')
    os.umask(0o077)
    installer = None
    code = 0
    try:
        installer = Installer(args)
        with (installer.work / 'execution.log').open('a') as log:
            with contextlib.redirect_stdout(log) if args.quiet else contextlib.nullcontext(), \
                    contextlib.redirect_stderr(log) if args.quiet else contextlib.nullcontext():
                if args.phase == 'status':
                    print(json.dumps(installer.state, indent=2))
                elif args.phase == 'run':
                    installer.run_all()
                else:
                    installer.execute(args.phase)
        result = {'status': 'verified', 'phase': args.phase, 'state': str(installer.state_path),
                  'deployment_ip': args.address, 'maintenance_ip': MAINTENANCE,
                  'original_firmware_backup': 'none_requested_by_user'}
        if args.phase in ('run', 'verify'):
            result['installed'] = str(installer.work / 'installed.json')
            installed = json.loads((installer.work / 'installed.json').read_text())
            state = installed['status']
            result.update(new_boot_id=installed['identity']['boot_id'], target_mac=installed['identity']['mac'],
                          kernel=installed['kernel'], realtime=installed['realtime'],
                          open_module_count=sum(line.split()[0].startswith('open_') for line in installed['modules'].splitlines()),
                          video={'width': state['width'], 'height': state['height'], 'fps_target': state['fps_target']},
                          watchdog_active=state['watchdog_active'], sync_state=state['sync_state'])
            if 'storage_layout' in installed:
                result['rootfs_read_only'] = bool(installed['storage_layout'].get('rootfs_remount_rw_blocked'))
    except Exception as error:
        code = 1
        # Remote shell errors can include private file text; the public result
        # deliberately reports the error class and phase rather than its body.
        result = {'status': 'failed', 'phase': installer.state.get('last_failure_phase', args.phase) if installer else 'initialization',
                  'state': str(installer.state_path) if installer else None, 'error_type': type(error).__name__,
                  'maintenance_ip': MAINTENANCE, 'maintenance_telnet_port': 2323,
                  'rescue_verified': bool(installer and installer.state['phases'].get('stage', {}).get('status') == 'verified'),
                  'error_log': str(installer.work / 'error.log') if installer else None,
                  'action': ('inspect private error log; keep RAM rescue powered; do not reboot after a write failure'
                             if installer else 'repair private work directory/state; no target action was attempted')}
        if installer:
            with (installer.work / 'error.log').open('a') as log:
                log.write(type(error).__name__ + ': ' + str(error) + '\n')
    if args.result_json:
        try:
            private_directory(args.result_json.parent)
            atomic_json(args.result_json, result)
        except Exception as error:
            code = 1
            result['result_write_error_type'] = type(error).__name__
    print(json.dumps(result), flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main())
