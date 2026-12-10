#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""No-device installer guards and real static ARM BusyBox readback framing."""
import hashlib
import contextlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('flash_camera', ROOT / 'scripts/flash-camera.py')
flash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flash)
MAC = '02:00:00:00:00:23'


class Guards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='camera-flash-guards-')
        self.directory = Path(self.tmp.name)
        self.args = SimpleNamespace(work_dir=self.directory / 'work', interface='test0', host='192.168.1.169',
                                    address='192.168.50.22', mac=MAC, port=23)
        self.installer = flash.Installer(self.args)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pure_python_apply_deploy_matches_canonical_camera_conf(self):
        conf = self.directory / 'camera.conf'
        deploy = self.directory / 'deploy.json'
        template = (flash.ROOT / 'board/hi3516cv610/overlay/etc/camera/camera.conf').read_text()
        template = re.sub(r'^width=.*$', 'width=1280', template, flags=re.M)
        template = re.sub(r'^height=.*$', 'height=720', template, flags=re.M)
        template = re.sub(r'^fps=.*$', 'fps=30', template, flags=re.M)
        template = re.sub(r'^device_id=.*$', 'device_id=cv610-aabbccddeeff', template, flags=re.M)
        conf.write_text(template)
        data = json.loads((flash.ROOT / 'deploy.json').read_text())
        data['network']['ip'] = '192.168.50.23'
        deploy.write_text(json.dumps(data))
        flash.apply_deploy_to_config(conf, deploy)
        rendered = conf.read_text()
        self.assertIn('ip=192.168.50.23\n', rendered)
        self.assertIn('device_id=cv610-aabbccddeeff\n', rendered)
        self.assertIn('frame_sync=software\n', rendered)
        self.assertIn('ae_auto=0\n', rendered)
        ctl = flash.ROOT / 'build/host/camera_ctl'
        if ctl.is_file():
            ref = self.directory / 'ref.conf'
            ref.write_text(template)
            subprocess.run([str(ctl), '-c', str(ref), 'apply-deploy', str(deploy)], check=True, capture_output=True)
            self.assertEqual(rendered, ref.read_text())

    def test_repeated_phase_invalidates_dependents_even_on_failure(self):
        self.installer.state['phases'] = {p: {'status': 'verified'} for p in flash.PHASES}
        def fail():
            raise RuntimeError('validation failed')
        self.installer.phase_prepare = fail
        with self.assertRaisesRegex(RuntimeError, 'validation'):
            self.installer.execute('prepare')
        state = json.loads(self.installer.state_path.read_text())
        self.assertEqual(state['phases']['prepare']['status'], 'failed')
        self.assertEqual(state['phases']['collect']['status'], 'verified')
        self.assertFalse(any(p in state['phases'] for p in flash.PHASES[3:]))

    def test_arp_peer_matches_authenticated_telnet_and_real_password_required(self):
        class Connection:
            password_authenticated = True
            closed = False
            def __init__(self, *args, **kwargs):
                self.interface = kwargs['interface']
            def run(self, command):
                return MAC + '\nboot-one\n'
            def close(self):
                self.closed = True
        l2 = SimpleNamespace(verify=lambda *a, **k: {'mac': '00:11:22:33:44:55'})
        self.installer.l2 = l2
        self.installer.connector = Connection
        with patch.dict(os.environ, {'CAM_TELNET_PASSWORD': 'private-test-only'}):
            with self.assertRaisesRegex(RuntimeError, 'Ethernet MAC'):
                with self.installer.connect():
                    self.fail('mismatched peer admitted')
            l2.verify = lambda *a, **k: {'mac': MAC}
            Connection.password_authenticated = False
            with self.assertRaisesRegex(RuntimeError, 'password challenge'):
                with self.installer.connect('rescue'):
                    self.fail('bare rescue shell admitted')
            Connection.password_authenticated = True
            with self.installer.connect('rescue') as connection:
                self.assertEqual(connection.interface, 'test0')

    def test_postboot_new_mac_requires_matching_authenticated_peer_but_prewrite_stays_strict(self):
        old = {'mac': MAC, 'boot_id': 'original-boot'}
        new = {'mac': '02:00:00:00:00:24', 'boot_id': 'new-boot'}
        self.installer.state['identity'] = old
        target = SimpleNamespace(password_authenticated=True, close=lambda: None,
                                 run=lambda command: new['mac'] + '\n' + new['boot_id'] + '\n')
        expected_macs = []
        def peer(interface, host, mac=None):
            expected_macs.append(mac)
            return {'mac': new['mac']}
        self.installer.l2 = SimpleNamespace(verify=peer)
        self.installer.connector = lambda *a, **k: target
        with patch.dict(os.environ, {'CAM_TELNET_PASSWORD': 'private-test-only'}):
            with self.installer.connect('deployed', allow_new_boot=True):
                pass
            self.assertIsNone(expected_macs[-1])
            with self.assertRaisesRegex(RuntimeError, 'MAC changed'):
                with self.installer.connect('rescue', allow_new_boot=True):
                    self.fail('prewrite target changed')
            self.assertEqual(expected_macs[-1], old['mac'])
            self.installer.l2.verify = lambda *a, **k: {'mac': MAC}
            with self.assertRaisesRegex(RuntimeError, 'Ethernet MAC'):
                with self.installer.connect('deployed', allow_new_boot=True):
                    self.fail('wrong postboot peer')

    def legacy_proof_fixture(self):
        from factory_preserve import inventory
        own = {'mac': MAC, 'boot_id': 'original-boot'}
        self.installer.state.update(identity=own, image_hashes={'rootfs.ubifs': 'root',
                                    'kernel-reference.uImage': 'kernel', 'manifest.json': 'manifest'})
        config = self.installer.work / 'factory-config'
        (config / 'etc').mkdir(parents=True)
        (config / 'etc/own.cfg').write_text('target-only')
        proof = {'identity': own, 'files': [{'path': 'etc/own.cfg',
                 'sha256': flash.digest(config / 'etc/own.cfg')}]}
        proof_path = self.installer.work / 'configuration-proof.json'
        flash.atomic_json(proof_path, proof)
        inv_sha = hashlib.sha256(json.dumps(inventory(config), sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        manifest = {'factory_preservation': {'configuration_record': {'sha256': 'prepared-record'},
                    'source_inventory_sha256': inv_sha, 'account_sha256': {'shadow': 'standard'}},
                    'runtime_data_preservation': {'active_files': {'config/camera.conf': {'sha256': 'runtime'}}}}
        selection = {'identity': own, 'image_hashes': self.installer.state['image_hashes'],
                     'fresh_collection_proof_sha256': flash.digest(proof_path),
                     'configuration_record_sha256': 'prepared-record', 'configuration_inventory_sha256': inv_sha,
                     'accounts_sha256': {'shadow': 'standard'},
                     'runtime_files': manifest['runtime_data_preservation']['active_files']}
        flash.atomic_json(self.installer.work / 'package-selection.json', selection)
        return manifest, selection

    def test_legacy_proof_binds_original_target_configuration_and_image(self):
        manifest, selection = self.legacy_proof_fixture()
        self.assertEqual(self.installer.provisioning_proof(None, manifest),
                         'pre_nonce_private_package_selection')
        selection_path = self.installer.work / 'package-selection.json'
        for key, wrong in [('identity', {'mac': MAC, 'boot_id': 'wrong'}),
                           ('fresh_collection_proof_sha256', 'changed'),
                           ('configuration_record_sha256', 'wrong-target'),
                           ('configuration_inventory_sha256', 'changed'),
                           ('runtime_files', {}), ('accounts_sha256', {}), ('image_hashes', {})]:
            with self.subTest(key=key):
                flash.atomic_json(selection_path, {**selection, key: wrong})
                with self.assertRaisesRegex(RuntimeError, 'pre-write private receipt'):
                    self.installer.provisioning_proof(None, manifest)
        flash.atomic_json(selection_path, selection)
        (self.installer.work / 'factory-config/etc/own.cfg').write_text('another-target')
        with self.assertRaisesRegex(RuntimeError, 'pre-write private receipt'):
            self.installer.provisioning_proof(None, manifest)

    def verify_target_fixture(self):
        manifest, selection = self.legacy_proof_fixture()
        image = self.directory / 'verify-package'
        image.mkdir()
        manifest['debug_symbols'] = {'userspace': {'camera_service': {'deployed_sha256': 'program'}}}
        manifest['rt_media'] = {'modules': [{'file': 'module%d.ko' % n, 'sha256': 'module-hash-%d' % n}
                                          for n in range(42)]}
        (image / 'manifest.json').write_text(json.dumps(manifest))
        self.installer.state['phases'] = {'reboot': {'status': 'verified'}}
        self.installer.state['probe'] = {'protected_sha256': 'protected'}
        self.installer.state['source_host'] = self.args.host
        self.installer.state['kernel_scan'] = {'programmed': True}
        self.args.width, self.args.height, self.args.fps = 2560, 1440, 30
        self.args.mtd_helper = self.directory / 'helper'
        self.args.mtd_helper.write_bytes(b'fixture')
        self.installer.images = lambda: image
        self.installer.fresh_profile = lambda target: None
        self.installer.staging = lambda *a: None
        self.installer.scan = lambda target: {'programmed': True}
        self.installer.kernel_readback = lambda *a: None
        # Sanitized fields from the actual dev6 formal WAIT_CLOCK report.
        status = json.loads((ROOT / 'tests/fixtures/flash-camera-formal-status.json').read_text())
        new = {'mac': '02:00:00:00:00:24', 'boot_id': 'new-boot'}
        responses = {'uname -a': 'Linux unit-rt', 'cat /sys/kernel/realtime': '1',
            'cat /proc/modules': '\n'.join('open_unit%d 1 0 - Live 0' % n for n in range(26)),
            'ifconfig -a': 'inet 192.168.50.22  inet 192.168.1.168 ',
            'sha256sum /dev/mtd0 /dev/mtd1': 'protected',
            'cat /data/config/deploy.json': json.dumps({'network': {'ip': self.args.address},
                'capture': {'mode': 'synchronized', 'gate_unsynced': True}}),
            'sha256sum /usr/bin/camera_service': 'program file',
            'sha256sum /data/config/camera.conf': 'runtime file',
            'camera_ctl -c /data/config/camera.conf get device_id': 'cv610-' + MAC.replace(':', ''),
            'camera_ctl -c /data/config/camera.conf get frame_sync': 'software',
            'camera_ctl -c /data/config/camera.conf get frame_sync_gate': '1',
            'sha256sum /etc/own.cfg': flash.digest(self.installer.work / 'factory-config/etc/own.cfg') + ' file',
            'sha256sum /komod-rt/*.ko': '\n'.join('module-hash-%d /komod-rt/module%d.ko' % (n, n)
                                                  for n in range(42))}
        def run(command, **kwargs):
            if command.startswith('cat /sys/class/net/eth0/address;'):
                return new['mac'] + '\n' + new['boot_id'] + '\n'
            if command == 'camera_ctl status':
                return json.dumps(status)
            if command in responses:
                return responses[command]
            if command.startswith('pidof camera_diagnostics;'):
                return '123\nREADY'
            if command.startswith('chmod 700 ') or command.startswith('umount '):
                return ''
            raise AssertionError('unexpected target command: ' + command)
        target = SimpleNamespace(run=run)
        @contextlib.contextmanager
        def connect(*a, **k):
            yield target
        self.installer.connect = connect
        self.installer.l2_verify = lambda host, mac=None: {'mac': new['mac']}
        return status, responses, new

    def test_complete_postboot_proof_accepts_new_mac_and_rejects_wrong_config_or_private_mode(self):
        status, responses, new = self.verify_target_fixture()
        with patch.object(flash.TELNET, 'upload_bytes'):
            self.installer.phase_verify()
            report = json.loads((self.installer.work / 'installed.json').read_text())
            self.assertEqual(report['identity'], new)
            self.assertEqual(report['provisioning_proof_mode'], 'pre_nonce_private_package_selection')
            self.assertEqual(report['matched_module_count'], 42)
            self.assertTrue(report['kernel_readback_verified'])
            responses['sha256sum /data/config/camera.conf'] = 'wrong-config file'
            with self.assertRaisesRegex(RuntimeError, 'persistent configuration'):
                self.installer.phase_verify()
            responses['sha256sum /data/config/camera.conf'] = 'runtime file'
            status['capture_mode'] = 'off'
            with self.assertRaisesRegex(RuntimeError, 'formal synchronized'):
                self.installer.phase_verify()
            status['capture_mode'] = 'software'
            responses['camera_ctl -c /data/config/camera.conf get frame_sync_gate'] = '0'
            with self.assertRaisesRegex(RuntimeError, 'formal synchronized'):
                self.installer.phase_verify()

    def test_nonce_missing_or_wrong_never_falls_back_to_legacy_receipt(self):
        manifest, _ = self.legacy_proof_fixture()
        nonce = 'a' * 64
        self.installer.state['provisioning_nonce'] = nonce
        for response in ('', 'b' * 64):
            with self.assertRaisesRegex(RuntimeError, 'nonce does not match'):
                self.installer.provisioning_proof(SimpleNamespace(run=lambda c: response), manifest)
        self.assertEqual(self.installer.provisioning_proof(SimpleNamespace(run=lambda c: nonce), manifest),
                         'installation_nonce')

    def test_cold_prepare_automatically_audits_target_fdt_before_packaging(self):
        fixture_spec = importlib.util.spec_from_file_location('flash_fdt_fixtures', ROOT / 'tests/flash_fdt.py')
        fixtures = importlib.util.module_from_spec(fixture_spec)
        fixture_spec.loader.exec_module(fixtures)
        static, runtime = fixtures.fixture_tree(), fixtures.fixture_tree()
        runtime['nodes']['/chosen']['bootargs'] = (fixtures.BOOTARGS + '\0').encode().hex()
        runtime['nodes']['/memory']['reg'] = fixtures.RUNTIME_MEMORY.hex()
        kernel = self.directory / 'kernel'
        dtb = kernel / 'arch/arm/boot/dts/hi3516cv610-demb.dtb'
        dtb.parent.mkdir(parents=True)
        dtb.write_bytes(fixtures.encode(static))
        (kernel / 'uImage').write_bytes(b'synthetic-kernel')
        (self.installer.work / 'runtime.dtb').write_bytes(fixtures.encode(runtime))
        self.args.image = self.directory / 'new-target-image'
        self.args.kernel_dir, self.args.target_kernel_record = kernel, None
        self.args.width, self.args.height, self.args.fps = 2560, 1440, 30
        self.args.accounts_dir, self.args.rt_media_dir = self.directory, self.directory
        self.installer.state.update(identity={'mac': MAC, 'boot_id': 'original'},
                                    phases={'collect': {'status': 'verified'}})
        calls = []
        def stop_at_packager(command, **kwargs):
            calls.append(command)
            if command[1].endswith('package-firmware.py'):
                raise RuntimeError('stop before packaging synthetic fixture')
        with patch.object(flash.subprocess, 'run', side_effect=stop_at_packager):
            with self.assertRaisesRegex(RuntimeError, 'stop before packaging'):
                self.installer.phase_prepare()
        command = calls[-1]
        receipt_path = Path(command[command.index('--target-kernel-record') + 1])
        receipt = json.loads(receipt_path.read_text())
        audit_path = receipt_path.parent / 'dt-semantic-audit.json'
        audit = json.loads(audit_path.read_text())
        self.assertEqual(receipt['dt_semantic_receipt_sha256'], flash.digest(audit_path))
        self.assertEqual(receipt['selected_kernel']['sha256'], flash.digest(kernel / 'uImage'))
        self.assertEqual(audit['runtime_fdt']['sha256'], flash.digest(self.installer.work / 'runtime.dtb'))
        self.assertTrue(audit['all_other_nodes_and_properties_equal'])
        # An unreviewed hardware property must stop before even the packager.
        runtime['nodes']['/soc/ethernet@10290000']['status'] = b'disabled\0'.hex()
        (self.installer.work / 'runtime.dtb').write_bytes(fixtures.encode(runtime))
        with patch.object(flash.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                self.installer.phase_prepare()
            run.assert_not_called()

    def test_boot_change_and_changed_image_refused(self):
        with self.assertRaisesRegex(RuntimeError, 'rebooted'):
            flash.checked_identity({'mac': MAC, 'boot_id': 'old'}, {'mac': MAC, 'boot_id': 'new'})
        image = self.directory / 'images'
        image.mkdir()
        candidate = image / 'rootfs.ubifs'
        candidate.write_bytes(b'original')
        self.installer.state.update(image_dir=str(image), image_hashes={'rootfs.ubifs': flash.digest(candidate)},
                                    deployment_ip=self.args.address, phases={'prepare': {'status': 'verified'}})
        candidate.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'image changed'):
            self.installer.images()

    def test_handoff_resumes_partial_pivot_and_handles_new_pivot_without_reentering(self):
        for initially_pivoted in (True, False):
            with self.subTest(initially_pivoted=initially_pivoted):
                current = {'pivoted': initially_pivoted, 'reexec': False}
                commands, connections, recovered, inspections = [], [], [], []
                self.installer.state.update(phases={'stage': {'status': 'verified'}},
                                            rescue={'busybox_sha256': 'new-busybox'})
                self.installer.images = lambda: None
                self.installer.rescue = lambda t, **k: self.assertTrue(k['unmounted'])
                def run(command, **kwargs):
                    commands.append(command)
                    if command.startswith('awk '):
                        return 'tmpfs' if current['pivoted'] else 'ubifs'
                    if command == 'sha256sum /proc/1/exe':
                        return ('new-busybox' if current['reexec'] else 'old-busybox') + ' file'
                    if command == 'readlink /proc/1/exe':
                        return '/oldroot/bin/busybox' if current['pivoted'] else '/bin/busybox'
                    if command == 'readlink /proc/1/root':
                        return '/'
                    if command.startswith('[ ! -e /proc/1/root/sbin/'):
                        return 'factory'
                    if command.startswith('nohup '):
                        current['pivoted'] = True
                    if 'echo absent || echo registered' in command:
                        return 'absent'
                    if command == 'cat /proc/mounts':
                        return ''
                    return ''
                target = SimpleNamespace(run=run)
                @contextlib.contextmanager
                def connect(mode='factory', **kwargs):
                    connections.append(mode)
                    yield target
                self.installer.connect = connect
                def inspect(t, expected, require_pid1=False):
                    inspections.append(require_pid1)
                    if require_pid1 and not current['reexec']:
                        raise RuntimeError('old PID1')
                def recover(t):
                    recovered.append(True)
                    current['reexec'] = True
                self.installer.recover_factory_sysinit = recover
                with patch.object(flash.RESCUE, 'inspect', side_effect=inspect), \
                        patch.object(flash.RESCUE, 'planned_shutdown'):
                    self.installer.phase_handoff()
                self.assertEqual(len(recovered), 1)
                self.assertEqual(sum('rescue-enter ' in c for c in commands), int(not initially_pivoted))
                self.assertEqual(connections.count('factory'), int(not initially_pivoted))
                self.assertTrue(inspections[-1])
                self.assertFalse(any('nandwrite' in c or 'ubiupdatevol' in c for c in commands))

    def test_ram_requires_memory_and_separate_mount_free_space(self):
        calls = []
        class Target:
            available = 16384
            free = 4096
            def run(self, command):
                calls.append(command)
                if '/MemAvailable:/' in command:
                    return str(self.available)
                if command.startswith('df -k '):
                    return str(self.free)
                return ''
        target = Target()
        with self.assertRaisesRegex(RuntimeError, 'too small'):
            self.installer.staging(target, 8380416)
        self.assertTrue(any('mount -t tmpfs -o size=12m' in c for c in calls))
        target.free = 12288
        self.installer.staging(target, 8380416)
        target.available = 8192
        with self.assertRaisesRegex(RuntimeError, 'MemAvailable'):
            self.installer.staging(target, 8380416)

    def test_complete_kernel_scan_and_real_arm_exact_ecc_data_readback(self):
        erase, page = 131072, 2048
        scan = {'status': 'ok', 'expected_name_validated': True, 'name': 'kernel',
                'device': '/dev/mtd2', 'type': 4, 'size': erase * 5, 'erasesize': erase,
                'writesize': page, 'scan_offset': 0, 'scan_length': erase * 5,
                'good_blocks': 4, 'bad_blocks': 1,
                'blocks': [{'offset': i * erase, 'bad': i == 1} for i in range(5)]}
        payload = bytes(range(256)) * (erase * 3 // 256) + b'exact-tail' * 51 + b'xyz'
        image = self.directory / 'kernel.uImage'
        image.write_bytes(payload)
        physical = bytearray(b'\xff' * scan['size'])
        good = flash.validate_kernel_scan(scan, len(payload))
        for start, offset in zip(range(0, len(payload), erase), good):
            physical[offset:offset + len(payload[start:start + erase])] = payload[start:start + erase]
        source = self.directory / 'corrected-mtd-data'
        source.write_bytes(physical)
        busybox = ROOT / 'build/rescue-busybox/busybox'
        if not busybox.is_file():
            self.skipTest('static ARM rescue BusyBox not built locally')
        applets = self.directory / 'applets'
        applets.mkdir()
        for name in ('dd', 'sha256sum', 'wc', 'rm'):
            (applets / name).symlink_to(busybox)
        ram = self.directory / 'ram'
        ram.mkdir()
        class Target:
            def run(self, command, **kwargs):
                self_test.assertNotIn('head -c', command)
                self_test.assertNotIn('pipefail', command)
                self_test.assertNotIn('nanddump', command)
                completed = subprocess.run([shutil.which('qemu-arm'), str(busybox), 'sh', '-c',
                                            command.replace('if=/dev/mtd2', 'if=' + str(source)).replace(flash.RAM, str(ram))],
                                           env={**os.environ, 'PATH': str(applets)},
                                           capture_output=True, text=True, timeout=15)
                self_test.assertEqual(completed.returncode, 0, completed.stderr)
                return 'unrelated terminal diagnostic\n' + completed.stdout
        self_test = self
        self.installer.kernel_readback(Target(), image, scan)
        physical[good[2] + 30] ^= 1
        source.write_bytes(physical)
        with self.assertRaisesRegex(RuntimeError, 'readback mismatch'):
            self.installer.kernel_readback(Target(), image, scan)
        for change in ({'scan_length': erase}, {'good_blocks': 5}, {'expected_name_validated': False}):
            with self.assertRaises(ValueError):
                flash.validate_kernel_scan({**scan, **change}, len(payload))

    def test_full_dispatch_stops_before_reboot_on_any_failure(self):
        for failure in ('prepare', 'rootfs', 'kernel', 'verify'):
            calls = []
            def execute(phase):
                calls.append(phase)
                if phase == failure:
                    raise RuntimeError('unit failure')
            self.installer.execute = execute
            with self.assertRaises(RuntimeError):
                self.installer.run_all()
            self.assertEqual(calls, list(flash.PHASES[:flash.PHASES.index(failure) + 1]))
            if failure in ('rootfs', 'kernel'):
                self.assertNotIn('reboot', calls)
        calls = []
        self.installer.execute = calls.append
        self.installer.run_all()
        self.assertEqual(calls, list(flash.PHASES))

    def test_verified_existing_kernel_is_read_only_and_io_failure_never_erases(self):
        image = self.directory / 'package'
        image.mkdir()
        (image / 'kernel-reference.uImage').write_bytes(b'fixture')
        helper = self.directory / 'helper'
        helper.write_bytes(b'fixture helper')
        self.args.mtd_helper = helper
        self.installer.state.update(phases={'rootfs': {'status': 'verified'}},
                                    probe={'protected_sha256': 'protected'}, volume='/dev/ubi0_0')
        self.installer.images = lambda: image
        self.installer.rescue = lambda *a, **k: None
        self.installer.offline_verify = lambda *a: None
        self.installer.staging = lambda *a: None
        self.installer.scan = lambda *a: {'scan': 'unchanged'}
        self.installer.kernel_readback = lambda *a: None
        calls = []
        target = SimpleNamespace(run=lambda command, **kwargs: calls.append(command) or
                                 ('protected' if command.startswith('sha256sum /dev/mtd0') else ''))
        @contextlib.contextmanager
        def connect(*a, **k):
            yield target
        self.installer.connect = connect
        with patch.object(flash.TELNET, 'upload_bytes') as upload, patch.object(flash, 'validate_kernel_scan'):
            self.installer.phase_kernel()
            self.assertEqual(self.installer.state['kernel_programming'], 'verified_existing_image_no_erase')
            self.assertFalse(any('flash_erase' in c or 'nandwrite' in c for c in calls))
            self.assertFalse(any(call.args[2].endswith('kernel.uImage') for call in upload.call_args_list))
            def fail_io(*args):
                raise RuntimeError('read failure, not a verified mismatch')
            self.installer.kernel_readback = fail_io
            with self.assertRaisesRegex(RuntimeError, 'read failure'):
                self.installer.phase_kernel()
            self.assertFalse(any('flash_erase' in c or 'nandwrite' in c for c in calls))

    def test_early_root_upgrade_reuses_initramfs_and_holds_watchdog_without_pivoting(self):
        self.args.accounts_dir = self.directory / 'accounts'
        self.args.accounts_dir.mkdir()
        for name in ('passwd', 'shadow', 'group'):
            (self.args.accounts_dir / name).write_text(name + '\n')
        acc_hashes = {name: flash.digest(self.args.accounts_dir / name) for name in ('passwd', 'shadow', 'group')}
        bb_hash = 'b' * 64
        self.installer.state.update(
            target_mode='early_root', volume='/dev/ubi0_0',
            phases={'probe': {'status': 'verified'}, 'prepare': {'status': 'verified'}},
        )
        commands = []
        mounted = [True]

        class Session:
            def __init__(self, mode):
                self.mode = mode
            def run(self, cmd, **kw):
                commands.append((self.mode, cmd))
                if '[ -f /run/rescue/active ]' in cmd:
                    return 'ok\n'
                if cmd == 'sha256sum /bin/busybox' or cmd == 'sha256sum /proc/1/exe':
                    return bb_hash + '  /bin/busybox\n'
                if cmd.startswith('sha256sum /etc/'):
                    name = cmd.rsplit('/', 1)[1]
                    return acc_hashes[name] + '  /etc/' + name + '\n'
                if cmd == 'cat /proc/mounts':
                    if mounted[0]:
                        return 'rootfs / rootfs rw 0 0\nubi0:ubifs /newroot ubifs rw 0 0\nproc /newroot/proc proc rw 0 0\n'
                    return 'rootfs / rootfs rw 0 0\n'
                if cmd.startswith('umount '):
                    if cmd.endswith('/newroot'):
                        mounted[0] = False
                    return ''
                if '--wait-rescue' in cmd or '--recover' in cmd:
                    return ''
                if '--status' in cmd:
                    return 'RESCUE\n'
                if 'watchdog' in cmd:
                    return 'registered\n'
                if cmd == 'cat /proc/cmdline':
                    return 'console=ttyAMA0,115200 ubi.mtd=3\n'
                return ''

        @contextlib.contextmanager
        def connect(mode='factory', **kw):
            yield Session(mode)

        self.installer.connect = connect
        self.installer.fresh_profile = lambda t: {'ubi_volumes': [{'device': 'ubi0_0', 'name': 'ubifs'}]}
        self.installer.images = lambda: self.directory
        with patch.object(flash.RESCUE, 'planned_shutdown') as planned:
            self.installer.phase_stage()
            self.assertEqual(self.installer.state['rescue']['mode'], 'early_initramfs')
            self.installer.state['phases']['stage'] = {'status': 'verified'}
            self.installer.phase_handoff()
            planned.assert_called_once()
        self.assertFalse(mounted[0])
        self.assertTrue(any('/run/rescue/hold' in c for _, c in commands))
        self.assertFalse(any('rescue-enter' in c for _, c in commands))

    def test_quiet_initialization_failure_has_one_result_and_no_false_rescue(self):
        self.installer.state_path.write_text('corrupt private JSON')
        result_path = self.directory / 'result.json'
        argv = ['flash-camera.py', '--interface', 'test0', '--host', '192.168.1.169',
                '--work-dir', str(self.args.work_dir), '--quiet', '--result-json', str(result_path), 'run']
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), contextlib.redirect_stdout(output):
            code = flash.main()
        self.assertEqual(code, 1)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result['phase'], 'initialization')
        self.assertFalse(result['rescue_verified'])
        self.assertEqual(json.loads(result_path.read_text()), result)

    def test_quiet_run_failure_emits_one_final_result_and_stops_all_later_phases(self):
        calls = []
        def phase(name):
            def action():
                calls.append(name)
                print('private output ' + name)
                if name == 'rootfs':
                    raise RuntimeError('private simulated write failure')
            return action
        for name in flash.PHASES:
            setattr(self.installer, 'phase_' + name, phase(name))
        argv = ['flash-camera.py', '--interface', 'test0', '--host', '192.168.1.169',
                '--work-dir', str(self.args.work_dir), '--quiet', 'run']
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), patch.object(flash, 'Installer', return_value=self.installer), \
                contextlib.redirect_stdout(output):
            code = flash.main()
        self.assertEqual(code, 1)
        self.assertEqual(calls, list(flash.PHASES[:flash.PHASES.index('rootfs') + 1]))
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        result = json.loads(output.getvalue())
        self.assertEqual((result['status'], result['phase']), ('failed', 'rootfs'))
        self.assertNotIn('installed', result)
        self.assertNotIn('private simulated', output.getvalue())

    def test_quiet_run_outputs_only_final_json(self):
        self.installer.run_all = lambda: print('private phase output')
        (self.installer.work / 'installed.json').write_text(json.dumps({
            'identity': {'boot_id': 'unit-new-boot', 'mac': MAC}, 'kernel': 'unit-kernel', 'realtime': '1',
            'modules': 'open_unit 1 0 - Live 0\n', 'status': {'width': 2560, 'height': 1440,
                'fps_target': 30, 'watchdog_active': True, 'sync_state': 'UNSYNCED'}}))
        argv = ['flash-camera.py', '--interface', 'test0', '--host', '192.168.1.169',
                '--work-dir', str(self.args.work_dir), '--quiet', 'run']
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), patch.object(flash, 'Installer', return_value=self.installer), \
                contextlib.redirect_stdout(output):
            code = flash.main()
        self.assertEqual(code, 0)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(output.getvalue())['status'], 'verified')
        self.assertNotIn('control_token_file', json.loads(output.getvalue()))
        self.assertIn('private phase output', (self.installer.work / 'execution.log').read_text())

    def test_offline_dimensions_use_hashed_config_and_actual_parser_without_unsupported_ctl(self):
        self.installer.state['volume'] = '/dev/ubi0_0'
        self.args.width, self.args.height, self.args.fps = 2560, 1440, 30
        image = self.directory / 'offline-package'
        image.mkdir()
        config = 'width=2560\nheight=1440\nfps=30\n'
        deploy = json.dumps({'network': {'ip': self.args.address},
                             'capture': {'mode': 'synchronized', 'gate_unsynced': True}})
        files = {'config/camera.conf': config, 'config/deploy.json': deploy}
        manifest = {'debug_symbols': {'userspace': {}},
                    'runtime_data_preservation': {'active_files': {
                        name: {'sha256': hashlib.sha256(value.encode()).hexdigest()} for name, value in files.items()}},
                    'factory_preservation': {'account_sha256': {}}}
        (image / 'manifest.json').write_text(json.dumps(manifest))
        calls = []
        class Target:
            def run(self, command):
                calls.append(command)
                if command.startswith('sha256sum /system/data/'):
                    key = command.removeprefix('sha256sum /system/data/')
                    return hashlib.sha256(files[key].encode()).hexdigest() + '  file\n'
                if command.startswith('cat /system/data/'):
                    return files[command.removeprefix('cat /system/data/')]
                return 'configuration OK\n'
        self.installer.offline_verify(Target(), image)
        self.assertTrue(any('camera_service --check-config' in c for c in calls))
        self.assertFalse(any('camera_ctl' in c for c in calls))
        files['config/camera.conf'] = config.replace('2560', '1920')
        manifest['runtime_data_preservation']['active_files']['config/camera.conf']['sha256'] = hashlib.sha256(
            files['config/camera.conf'].encode()).hexdigest()
        (image / 'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaisesRegex(RuntimeError, 'dimensions'):
            self.installer.offline_verify(Target(), image)
        self.assertEqual(calls[-1], 'sync; umount /system')

    def test_select_ubi_layout_and_zero_repack_release_split_volumes(self):
        legacy = {'ubi_volumes': [{'device': 'ubi0_0', 'name': 'ubifs', 'type': 'dynamic'}]}
        self.assertEqual(flash.select_ubi_layout(legacy)['layout'], 'single_dynamic')
        split = {'ubi_volumes': [
            {'device': 'ubi0_0', 'name': 'rootfs', 'type': 'static'},
            {'device': 'ubi0_1', 'name': 'data', 'type': 'dynamic'},
        ]}
        self.assertEqual(flash.select_ubi_layout(split), {
            'layout': 'split_ro_rw', 'ubi_device': 'ubi0',
            'volume': '/dev/ubi0_0', 'data_volume': '/dev/ubi0_1',
        })
        with self.assertRaisesRegex(RuntimeError, 'static rootfs'):
            flash.select_ubi_layout({'ubi_volumes': [
                {'device': 'ubi0_0', 'name': 'a', 'type': 'dynamic'},
                {'device': 'ubi0_1', 'name': 'b', 'type': 'dynamic'},
            ]})

        # Zero-repack release preparation uses the release's rootfs.ubifs verbatim without mkfs.ubifs/fakeroot.
        geom_test_spec = importlib.util.spec_from_file_location('test_geom', ROOT / 'tests/test_flash_geometry.py')
        geom_test = importlib.util.module_from_spec(geom_test_spec)
        geom_test_spec.loader.exec_module(geom_test)
        fixture_spec = importlib.util.spec_from_file_location('flash_fdt_fixtures', ROOT / 'tests/flash_fdt.py')
        fixtures = importlib.util.module_from_spec(fixture_spec)
        fixture_spec.loader.exec_module(fixtures)

        rel = self.directory / 'release-dir'
        (rel / 'early-rescue').mkdir(parents=True)
        (rel / 'tools').mkdir(parents=True)
        (rel / 'tools/mtd-preflight').write_bytes(b'bundled-mtd-helper')
        static_tree = fixtures.fixture_tree()
        (rel / 'factory-board.dtb').write_bytes(fixtures.encode(static_tree))
        dtb_sha = flash.digest(rel / 'factory-board.dtb')
        (rel / 'board-fit-identity.json').write_text(json.dumps({'dtb_sha256': dtb_sha}))
        rootfs_img = geom_test.image(count=70, maximum=70)
        (rel / 'rootfs.ubifs').write_bytes(rootfs_img)
        (rel / 'kernel-reference.uImage').write_bytes(b'immutable-kernel-fit')
        cpio_stage = self.directory / 'cpio-stage'
        for sub in ('bin', 'sbin', 'etc'):
            (cpio_stage / sub).mkdir(parents=True)
        (cpio_stage / 'bin/busybox').write_bytes(b'static-rescue-bb')
        (cpio_stage / 'sbin/rescue-watchdog').write_bytes(b'static-wdt')
        accounts = {}
        for name in ('passwd', 'shadow', 'group'):
            p = cpio_stage / 'etc' / name
            p.write_text(name + ':x\n')
            accounts[name] = flash.digest(p)
        cpio_files = 'bin/busybox\nsbin/rescue-watchdog\netc/passwd\netc/shadow\netc/group\n'
        cpio_bytes = subprocess.check_output(
            ['cpio', '-o', '-H', 'newc', '--quiet'], input=cpio_files.encode(), cwd=str(cpio_stage))
        (rel / 'early-rescue/initramfs.cpio').write_bytes(cpio_bytes)
        rel_manifest = {
            'variant': 'rt', 'bootloader_image_included': False,
            'flash': {'rootfs_volume_type': 'static', 'rootfs_read_only': True,
                      'separate_data_volume': True, 'ubi_volume_template_mib': 32},
            'rt_media': {'modules': []},
            'debug_symbols': {'userspace': {}},
            'factory_preservation': {'account_sha256': accounts},
            'artifacts': {
                name: {'sha256': flash.digest(rel / name), 'size': (rel / name).stat().st_size}
                for name in ('rootfs.ubifs', 'kernel-reference.uImage')
            },
        }
        (rel / 'manifest.json').write_text(json.dumps(rel_manifest))

        args = SimpleNamespace(work_dir=self.directory / 'work-rel', interface='test0', host='192.168.50.23',
                               address='192.168.50.23', mac=MAC, port=23, release_bundle=rel, image=None,
                               kernel_dir=None, target_kernel_record=None, configuration_record=None,
                               runtime_data_root=None, dt_audit=None, width=1280, height=720, fps=30,
                               mtd_helper=None)
        inst = flash.Installer(args)
        self.assertEqual(inst.mtd_helper_path(), rel / 'tools/mtd-preflight')
        (inst.work / 'runtime.dtb').write_bytes(fixtures.encode(static_tree))
        (inst.work / 'factory-config/etc/ws73').mkdir(parents=True)
        (inst.work / 'factory-config/etc/ws73/wifi_cali.bin').write_bytes(b'cali-bytes')
        flash.atomic_json(inst.work / 'configuration-proof.json', {
            'identity': {'mac': MAC, 'boot_id': 'b1'},
            'files': [{'path': 'etc/ws73/wifi_cali.bin',
                       'sha256': flash.digest(inst.work / 'factory-config/etc/ws73/wifi_cali.bin')}],
        })
        legacy_prof = geom_test.profile()
        legacy_prof['ubi_volumes'][0]['reserved_ebs'] = 744
        inst.state.update(
            identity={'mac': MAC, 'boot_id': 'b1'},
            flash_profile=legacy_prof, ubi_layout='single_dynamic',
            volume='/dev/ubi0_0', data_volume=None,
            device_id='cv610-preserved',
            phases={'collect': {'status': 'verified'}},
        )
        inst.phase_prepare()
        prepared = Path(inst.state['image_dir'])
        self.assertEqual(flash.digest(prepared / 'rootfs.ubifs'), flash.digest(rel / 'rootfs.ubifs'))

        # Verify data-seed archive contains config/{camera.conf,deploy.json} and factory/etc/ws73/wifi_cali.bin
        seed_archive = inst._build_data_seed_archive()
        import tarfile as tf_mod
        with tf_mod.open(fileobj=io.BytesIO(seed_archive), mode='r:gz') as tar_check:
            names = set(tar_check.getnames())
            self.assertIn('config/camera.conf', names)
            self.assertIn('config/deploy.json', names)
            self.assertIn('factory/etc/ws73/wifi_cali.bin', names)
            self.assertEqual(tar_check.extractfile('factory/etc/ws73/wifi_cali.bin').read(), b'cali-bytes')

        # Verify _ensure_split_ubi_volumes uploads rescue_busybox when native ubimkvol is absent
        # and passes POSIX option-before-device arguments for musl BusyBox getopt.
        split_prof = geom_test.profile()
        split_prof['ubi_volumes'] = [
            {'device': 'ubi0_0', 'leb_size': 126976, 'reserved_ebs': 264,
             'data_bytes': len(rootfs_img), 'type': 'static', 'name': 'rootfs', 'block_mapped': False},
            {'device': 'ubi0_1', 'leb_size': 126976, 'reserved_ebs': 480,
             'data_bytes': 0, 'type': 'dynamic', 'name': 'data', 'block_mapped': False},
        ]
        executed = []
        inst.staging = lambda *a: None
        class SplitSession:
            def run(self, cmd, **kw):
                executed.append(cmd)
                if cmd.startswith('command -v ubimkvol'):
                    return 'no\n'
                if '--list | grep -qx ubimkvol' in cmd:
                    return 'ok\n'
                return ''
        with patch.object(flash.TELNET, 'upload_bytes') as up, \
                patch.object(flash, 'parse_probe', return_value=split_prof):
            updated = inst._ensure_split_ubi_volumes(
                SplitSession(), legacy_prof, json.loads((prepared / 'manifest.json').read_text()))
        self.assertEqual(updated, split_prof)
        self.assertEqual(inst.state['ubi_layout'], 'split_ro_rw')
        self.assertEqual(inst.state['data_volume'], '/dev/ubi0_1')
        self.assertTrue(any(call.args[2].endswith('/ubi-busybox') for call in up.call_args_list))
        mkvol_cmd = next(c for c in executed if 'ubirmvol -n' in c)
        self.assertIn('ubirmvol -n 0 /dev/ubi0', mkvol_cmd)
        self.assertIn('ubimkvol -n 0 -t static -N rootfs -s 33521664 /dev/ubi0', mkvol_cmd)
        self.assertIn('ubimkvol -n 1 -t dynamic -N data -m /dev/ubi0', mkvol_cmd)

        # Verify fetch_file accepts /data/factory/etc/{ws73,wireless}/... and normalizes proof path
        payload = b'factory-wireless-cfg'
        pay_sha = hashlib.sha256(payload).hexdigest()
        b64 = flash.base64.b64encode(payload).decode()
        rec = inst.fetch_file(
            SimpleNamespace(run=lambda c: f'{pay_sha}  /data/factory/etc/wireless/hostapd.conf\n{b64}\n'),
            '/data/factory/etc/wireless/hostapd.conf',
            self.directory / 'fetched-hostapd.conf', 65536)
        self.assertEqual(rec['path'], 'etc/wireless/hostapd.conf')

        # Verify phase_verify enforces static RO rootfs (RO_LOCKED) and persistent RW /data
        status, responses, _ = self.verify_target_fixture()
        self.installer.state['data_volume'] = '/dev/ubi0_1'
        storage_cmd = next(
            k for k in [
                'root_row=$(awk \'$2=="/"{print $1, $3, $4}\' /proc/mounts); '
                'data_row=$(awk \'$2=="/data"{print $1, $3, $4}\' /proc/mounts); '
                'r_type=$(cat /sys/class/ubi/ubi0_0/type 2>/dev/null || true); '
                'r_name=$(cat /sys/class/ubi/ubi0_0/name 2>/dev/null || true); '
                'd_type=$(cat /sys/class/ubi/ubi0_1/type 2>/dev/null || true); '
                'd_name=$(cat /sys/class/ubi/ubi0_1/name 2>/dev/null || true); '
                'cfg_state=$(head -n 1 /run/camera/config-storage 2>/dev/null || true); '
                'if mount -o remount,rw / 2>/dev/null; then remount=RW_ALLOWED; else remount=RO_LOCKED; fi; '
                'printf "%s\\n%s\\n%s:%s|%s:%s|%s|%s\\n" "$root_row" "$data_row" "$r_name" "$r_type" "$d_name" "$d_type" "$cfg_state" "$remount"'
            ])
        responses[storage_cmd] = (
            'ubi0:rootfs ubifs ro,relatime\n'
            'ubi0:data ubifs rw,noatime\n'
            'rootfs:static|data:dynamic|persistent|RO_LOCKED\n'
        )
        with patch.object(flash.TELNET, 'upload_bytes'):
            self.installer.phase_verify()
            installed = json.loads((self.installer.work / 'installed.json').read_text())
            self.assertTrue(installed['storage_layout']['rootfs_remount_rw_blocked'])
            responses[storage_cmd] = responses[storage_cmd].replace('RO_LOCKED', 'RW_ALLOWED')
            with self.assertRaisesRegex(RuntimeError, 'static read-only rootfs'):
                self.installer.phase_verify()


if __name__ == '__main__':
    unittest.main()
