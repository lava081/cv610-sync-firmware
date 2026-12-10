#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build private development application/rootfs artifacts; never touch a target device.

NAND images contain no OOB and follow geometry, not manufacturer identities.
Partition offsets are absent: the target must be selected explicitly at flashing.
"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
from flash_geometry import CAPACITY_LIMIT, load_geometry
from factory_preserve import preserve, preserve_configuration, verify_rescue_accounts
from runtime_data_preserve import preserve_runtime
from rt_variant import validate_rt_bundle
from kernel_abi import kernel_image_identity

ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1796227200
VERSION = re.search(r'^#define CAM_VERSION "([^"]+)"$',
                    (ROOT / 'include/camera.h').read_text(), re.M).group(1)
DIAGNOSTIC_MAX_BYTES = 4 * 1024 * 1024
PROGRAMS = ('camera_service', 'camera_ctl', 'camera_latency', 'camera_netprobe',
            'camera_diagnostics', 'camera_flight_dump')


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def copy_project_licenses(destination):
    copy(ROOT / 'LICENSE', destination / 'PROJECT-LICENSE')
    copy(ROOT / 'THIRD_PARTY_NOTICES.md', destination / 'THIRD_PARTY_NOTICES.md')
    shutil.copytree(ROOT / 'LICENSES', destination / 'LICENSES', dirs_exist_ok=True)


def target_compatibility(path, kernel_identity, static_dt_sha256):
    record = json.loads(path.read_text())
    if record.get('selected_kernel', {}).get('sha256') != kernel_identity['sha256']:
        raise ValueError('target kernel compatibility record does not match the actual FIT')
    if record.get('selected_static_dt_sha256') != static_dt_sha256:
        raise ValueError('target compatibility record does not match the selected static DT')
    audit_path = path.parent / 'dt-semantic-audit.json'
    if sha(audit_path) != record.get('dt_semantic_receipt_sha256'):
        raise ValueError('target semantic audit differs from the kernel compatibility receipt')
    audit = json.loads(audit_path.read_text())
    if (audit.get('selected_static_fdt', {}).get('sha256') != static_dt_sha256 or
            audit.get('all_other_nodes_and_properties_equal') is not True or
            audit.get('unknown_hardware_differences_allowed') is not False or
            not audit.get('expected_static_tree_fingerprint') or
            audit.get('expected_static_tree_fingerprint') != audit.get('normalized_runtime_tree_fingerprint')):
        raise ValueError('target semantic audit does not prove matching hardware properties')
    return record, audit_path


def run(*cmd):
    subprocess.run([str(c) for c in cmd], check=True, env={**os.environ, 'SOURCE_DATE_EPOCH': str(EPOCH)})


def copy(src, dst, mode=None):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if mode is not None:
        dst.chmod(mode)


def archive(src, dst):
    # GNU tar normalizes owner, ordering and timestamps. gzip -n removes wall time.
    with dst.open('wb') as out:
        tar = subprocess.Popen(['tar', '--sort=name', '--mtime=@'+str(EPOCH), '--owner=0', '--group=0',
                                '--numeric-owner', '-C', str(src), '-cf', '-', '.'], stdout=subprocess.PIPE)
        gzip = subprocess.run(['gzip', '-n', '-9'], stdin=tar.stdout, stdout=out)
        tar.stdout.close()
        if tar.wait() or gzip.returncode:
            raise RuntimeError('archive failed')



def elf_debug_status(path):
    sections = subprocess.check_output(['readelf', '-SW', str(path)], text=True)
    notes = subprocess.check_output(['readelf', '-n', str(path)], text=True)
    match = re.search(r'Build ID:\s*([0-9a-fA-F]+)', notes)
    return {'symtab': bool(re.search(r'\]\s+\.symtab\s', sections)),
            'DWARF_debug_info': bool(re.search(r'\]\s+\.debug_info\s', sections)),
            'DWARF_debug_line': bool(re.search(r'\]\s+\.debug_line\s', sections)),
            'build_id': match.group(1).lower() if match else None}


def preserve_debug_symbols(out, stage, kernel_dir, kernel_identity, rt_identity):
    directory = out / 'debug-symbols'
    directory.mkdir(mode=0o700)
    report = {'host_only': True, 'included_in_flash_images': False, 'userspace': {},
              'module_symbols': 'rt-drivers contains the exact module payloads; SHA and source receipts identify modules without build IDs'}
    for name in ['camera_service', 'camera_diagnostics', 'camera_flight_dump']:
        source = ROOT / 'build/arm' / name
        target = directory / (name + '.unstripped')
        copy(source, target, 0o600)
        original = elf_debug_status(source)
        deployed = elf_debug_status(stage / 'usr/bin' / name)
        if original['build_id'] != deployed['build_id']:
            raise SystemExit('debug symbol build ID differs from deployed program: ' + name)
        report['userspace'][name] = {'file': str(target.relative_to(out)),
                                    'unstripped_sha256': sha(target),
                                    'deployed_sha256': sha(stage / 'usr/bin' / name),
                                    **original}
    vmlinux = kernel_dir / 'vmlinux'
    system_map = kernel_dir / 'System.map'
    if not vmlinux.is_file() or not system_map.is_file():
        raise SystemExit('RT kernel symbol materials missing')
    copy(vmlinux, directory / 'vmlinux', 0o600)
    copy(system_map, directory / 'System.map', 0o600)
    report['kernel'] = {'file': 'debug-symbols/vmlinux', 'sha256': sha(vmlinux),
                        'System_map_sha256': sha(system_map),
                        'FIT_sha256': kernel_identity['sha256'], **elf_debug_status(vmlinux)}
    report['kernel']['source_line_resolution_available'] = report['kernel']['DWARF_debug_info'] and report['kernel']['DWARF_debug_line']
    report['kernel']['fallback'] = 'System.map and function+offset when DWARF is absent; no source-line resolution assertion'
    report['modules'] = {}
    for module in rt_identity['modules']:
        path = out / 'rt-drivers' / module['path']
        report['modules'][module['file']] = {'file': str(path.relative_to(out)),
            'sha256': sha(path), 'source_repository': rt_identity['source_repository'],
            'source_commit': rt_identity['source_commit'], **elf_debug_status(path)}
    (directory / 'identity.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description='Build the RT-only CV610 firmware from matched private kernel, module and factory inputs.')
    parser.add_argument('--volume-mib', type=int, default=16, help='UBI logical volume template only; not a partition claim')
    parser.add_argument('--geometry-from', type=Path, help='MTD/UBI JSON produced by telnet-deploy.py probe')
    parser.add_argument('--ubi-device', help='select ubiN when a probe contains several UBI devices')
    factory_inputs = parser.add_mutually_exclusive_group()
    factory_inputs.add_argument('--factory-root', type=Path, help='private extracted complete factory rootfs; never committed')
    factory_inputs.add_argument('--factory-config-dir', type=Path, help='target-specific selected configuration only; no original firmware backup')
    parser.add_argument('--factory-config-record', type=Path, help='configuration-only collection inventory/proof, not an original firmware backup')
    parser.add_argument('--accounts-dir', type=Path, help='private standard passwd/shadow/group, required with --factory-config-dir')
    parser.add_argument('--output-dir', type=Path, help='explicit isolated output directory for this target')
    parser.add_argument('--target-kernel-record', type=Path, help='target DT/ECC compatibility receipt for the selected existing kernel')
    parser.add_argument('--factory-backup-record', type=Path, help='host full-backup file or inventory: its actual SHA256 is recorded')
    parser.add_argument('--runtime-data-root', type=Path, help='explicit current application data backup; imports validated camera/deployment settings and optional diagnostics.conf')
    parser.add_argument('--runtime-backup-record', type=Path, help='current data backup file or proof: its actual SHA256 is recorded')
    parser.add_argument('--factory-runtime-path', action='append', default=[], help='additional relative factory tuning/calibration file needed at its original runtime path')
    parser.add_argument('--kernel-dir', type=Path, default=ROOT / 'build/kernel-rt-board', help='validated RT factory-DTB build directory')
    parser.add_argument('--rt-media-dir', type=Path, default=ROOT / 'build/rt-media-output', help='strictly matched rebuilt RT media bundle')
    args = parser.parse_args()
    if args.factory_config_dir:
        if not args.accounts_dir or args.factory_backup_record:
            parser.error('--factory-config-dir requires --accounts-dir and cannot claim --factory-backup-record')
    elif args.accounts_dir or args.factory_config_record:
        parser.error('--accounts-dir and --factory-config-record require --factory-config-dir')
    else:
        args.factory_root = args.factory_root or ROOT / 'rootfs'
    if args.runtime_backup_record and not args.runtime_data_root:
        parser.error('--runtime-backup-record requires --runtime-data-root')
    kernel_dir = args.kernel_dir.resolve()
    kernel = kernel_dir / 'uImage'
    if not kernel.is_file():
        parser.error('RT-only firmware requires a complete actual FIT kernel build')
    kernel_identity = None
    if kernel.is_file():
        kernel_identity = kernel_image_identity(kernel)
        release_file = kernel_dir / 'kernel-release'
        if not release_file.is_file() or release_file.read_text().strip() != kernel_identity['kernel_release']:
            raise SystemExit('kernel-release metadata does not match the actual FIT kernel')
        abi_file = kernel_dir / 'module-vermagic'
        identity_file = kernel_dir / 'kernel-identity.json'
        if not abi_file.is_file() or abi_file.read_text().strip() != kernel_identity['module_vermagic']:
            raise SystemExit('module-vermagic metadata does not match the actual FIT kernel')
        if not identity_file.is_file() or json.loads(identity_file.read_text()) != kernel_identity:
            raise SystemExit('kernel identity record does not match the actual FIT kernel')
    if not kernel_identity:
        parser.error('RT variant requires a complete actual FIT kernel build')
    target_kernel_record = target_semantic_path = None
    if args.target_kernel_record:
        selected_dt = kernel_dir / 'arch/arm/boot/dts/hi3516cv610-demb.dtb'
        try:
            target_kernel_record, target_semantic_path = target_compatibility(
                args.target_kernel_record, kernel_identity, sha(selected_dt))
        except (ValueError, KeyError, OSError) as error:
            parser.error(str(error))
    try:
        rt_identity = validate_rt_bundle(args.rt_media_dir, kernel_dir, kernel_identity)
        run('python3', ROOT / 'scripts/verify-early-initramfs.py', '--kernel', kernel,
            '--receipt', kernel_dir / 'initramfs-identity.json')
        if args.factory_config_dir:
            verify_rescue_accounts(args.accounts_dir, kernel_dir / 'initramfs.cpio',
                                   kernel_dir / 'initramfs-identity.json')
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    module_abi = rt_identity['module_abi']
    if not (ROOT / 'build/system/legal-info').is_dir():
        parser.error('RT package requires the system corresponding-source/legal-info tree')
    kernel_source_commit = subprocess.check_output(['git', '-C', str(ROOT / 'third_party/linux-cv610'), 'rev-parse', 'HEAD'], text=True).strip()
    if kernel_source_commit != rt_identity['kernel_build_identity']['base_commit']:
        parser.error('kernel source archive base differs from the RT build receipt')
    if not 16 <= args.volume_mib <= 112:
        parser.error('volume template must fit NAND with room for existing firmware')
    try:
        geometry = load_geometry(args.geometry_from, args.ubi_device)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    flash_bytes = CAPACITY_LIMIT
    page, minimum, erase = geometry['page_bytes'], geometry['min_io_bytes'], geometry['erase_bytes']
    leb, vid = geometry['ubi_leb_bytes'], geometry['ubi_vid_offset']
    bad_block_pebs = ((flash_bytes // erase) * 2 + 99) // 100
    # This is the UBIFS resize ceiling, not a physical volume allocation. UBI
    # itself owns metadata/bad-block reservations; do not bake one device's
    # current reserve count into the reusable filesystem image.
    max_leb_count = flash_bytes // erase
    volume_lebs = (args.volume_mib * 1024 * 1024 + leb - 1) // leb
    minimum_ubi_partition_bytes = (volume_lebs + bad_block_pebs + 4) * erase
    if minimum_ubi_partition_bytes > min(flash_bytes, geometry.get('partition_bytes', flash_bytes)):
        parser.error('UBI volume plus metadata/bad-block reserve exceeds physical flash')
    for path in [*('build/arm/' + name for name in PROGRAMS), 'build/system/images/rootfs.tar']:
        if not (ROOT / path).is_file():
            raise SystemExit(f'missing {path}; run make arm and scripts/build-system.sh')
    out = args.output_dir.resolve() if args.output_dir else ROOT / 'artifacts' / ('cam-' + VERSION + '-rt')
    if out == ROOT or ROOT not in out.parents or out in (ROOT / 'build', ROOT / 'artifacts'):
        parser.error('output must be an isolated child directory inside the ignored build/ or artifacts/ tree')
    if not any(parent in out.parents for parent in (ROOT / 'build', ROOT / 'artifacts')):
        parser.error('output must be inside the ignored build/ or artifacts/ tree')
    protected = [args.factory_config_dir, args.factory_root, args.accounts_dir,
                 args.runtime_data_root, args.kernel_dir, args.rt_media_dir,
                 ROOT / 'build/arm', ROOT / 'build/system', ROOT / 'build/staging-rootfs-rt']
    if any(path and (out == path.resolve() or out in path.resolve().parents)
           for path in protected):
        parser.error('output must not contain any packaging input directory')
    if args.output_dir and out.exists():
        parser.error('explicit output directory already exists; select a new target generation')
    if out.resolve() == args.rt_media_dir.resolve() or out.resolve() in args.rt_media_dir.resolve().parents:
        parser.error('RT media input must be outside the generated firmware output directory')
    if out.exists():
        shutil.rmtree(out)  # Never retain stale modules/evidence in the independent RT output.
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)  # images contain private vendor account hashes and SDK blobs
    stage = ROOT / 'build/staging-rootfs-rt'
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    # Buildroot owns this generated archive. Do not copy the supplied rootfs wholesale.
    run('tar', '-xf', ROOT / 'build/system/images/rootfs.tar', '-C', stage)
    shutil.copytree(ROOT / 'board/hi3516cv610/overlay', stage, dirs_exist_ok=True, symlinks=True)
    copy(ROOT / 'deploy.json', stage / 'etc/camera/deploy.json', 0o644)
    # Disable generated duplicate daemons; project scripts own the service order.
    keep = {'S10network', 'S15diagnostics', 'S20media', 'S30ptp', 'S40camera', 'S50monitor', 'rcS'}
    for path in (stage / 'etc/init.d').iterdir():
        if path.name not in keep:
            path.unlink()
    for path in (stage / 'etc/init.d').iterdir():
        path.chmod(0o755)
    for name in ['phc2sys', 'phc_ctl', 'ts2phc', 'timemaster', 'nsm', 'tz2alt']:
        path = stage / 'usr/sbin' / name
        if path.exists():
            path.unlink()
    if (stage / 'linuxrc').is_symlink():
        (stage / 'linuxrc').unlink()
    (stage / 'linuxrc').write_text('#!/bin/sh\nexec /sbin/init "$@"\n')
    (stage / 'linuxrc').chmod(0o755)
    # This SDK installs its libc in /usr/lib while its ELF interpreter is /lib.
    # Keep one runtime copy and make the loader path explicit.
    if not (stage / 'lib/ld-musl-arm.so.1').exists():
        if not (stage / 'usr/lib/libc.so').is_file():
            raise SystemExit('toolchain musl runtime missing')
        (stage / 'lib/ld-musl-arm.so.1').symlink_to('../usr/lib/libc.so')
    if not (stage / 'lib/libc.so').exists():
        (stage / 'lib/libc.so').symlink_to('../usr/lib/libc.so')
    for directory in ['usr/bin', 'usr/sbin']:
        for path in (stage / directory).glob('*'):
            if path.is_file() and path.read_bytes()[:2] == b'#!':
                path.chmod(0o755)
    for program in PROGRAMS:
        copy(ROOT / 'build/arm' / program, stage / 'usr/bin' / program, 0o755)
        run(ROOT / 'gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-strip', stage / 'usr/bin' / program)
    # Factory services never replace the controlled startup tree. Preserve their
    # files privately, while migrating only accounts and selected runtime data.
    module_names = [name for name in (ROOT / 'board/hi3516cv610/modules.list').read_text().splitlines()
                    if name and not name.startswith('#')]
    try:
        if args.factory_config_dir:
            factory_preservation = preserve_configuration(args.factory_config_dir, args.accounts_dir,
                stage, args.factory_config_record, args.factory_runtime_path)
        else:
            factory_preservation = preserve(args.factory_root, stage, ROOT / 'rootfs/komod', module_names,
                                            args.factory_backup_record, args.factory_runtime_path)
    except (ValueError, OSError) as error:
        raise SystemExit('factory preservation: ' + str(error))
    # Original modules are always provenance-checked by preserve(), but the
    # active RT filesystem contains only the rebuilt RT module set.
    from stage_rt_media import stage_rt_media
    rt_staged = stage_rt_media(args.rt_media_dir, kernel_identity, stage)
    rt_identity['rootfs_module_identity'] = rt_staged
    runtime_data = None
    if args.runtime_data_root:
        def validate_runtime(camera_conf, deploy_json):
            run('qemu-arm', '-L', stage, stage / 'usr/bin/camera_service', '-c', camera_conf,
                '--deploy', deploy_json, '--check-config')
        def validate_diagnostics(path):
            run('qemu-arm', '-L', stage, stage / 'usr/bin/camera_diagnostics', '--check-config', path)
        try:
            runtime_data = preserve_runtime(args.runtime_data_root, stage, validate_runtime,
                                            args.runtime_backup_record, validate_diagnostics)
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            raise SystemExit('runtime configuration preservation: ' + str(error))
        (out / 'runtime-data-inventory.json').write_text(json.dumps(runtime_data, indent=2) + '\n')
        (out / 'runtime-data-inventory.json').chmod(0o600)
    for d in ['data', 'data/config', 'data/calibration', 'data/version', 'run', 'proc', 'sys', 'tmp', 'dev', 'var/log']:
        (stage / d).mkdir(parents=True, exist_ok=True)
    generic_readonly_rootfs = not args.runtime_data_root and not args.factory_config_dir
    if generic_readonly_rootfs:
        factory_preservation['account_sha256'] = {
            n: sha(stage / 'etc' / n) for n in ('passwd', 'shadow', 'group')
        }
        shutil.rmtree(stage / 'data')
        (stage / 'data').mkdir(mode=0o755)
        for rel in ('etc/ws73', 'etc/wireless'):
            link = stage / rel
            if link.is_symlink() or link.is_file():
                link.unlink()
            elif link.is_dir():
                shutil.rmtree(link)
            link.symlink_to('/data/factory/' + rel)
    (stage / 'etc/camera/VERSION').write_text(VERSION + '\n')
    (stage / 'etc/camera/VARIANT').write_text('rt\n')
    if not (stage / 'usr/sbin/telnetd').exists():
        raise SystemExit('Telnet is mandatory: rebuild BusyBox with configs/busybox.fragment')
    # Ensure the required applet is actually available, not just a dangling link.
    busybox = subprocess.check_output(['qemu-arm', '-L', str(stage), str(stage / 'bin/busybox'), '--list'], text=True).split()
    for applet in ['telnetd', 'login', 'sha256sum', 'mount', 'pivot_root', 'base64', 'ntpd', 'timeout',
                   'awk', 'sed', 'cut', 'wc', 'tail', 'logger', 'syslogd', 'klogd', 'ifconfig', 'route',
                   'hostname', 'du', 'df', 'cp', 'mv', 'sync', 'stty', 'pidof', 'tar', 'zcat', 'logread',
                   'od', 'dd', 'tr', 'cat', 'mktemp', 'readlink', 'rm', 'gzip', 'chroot', 'sleep', 'mkdir', 'kill']:
        if applet not in busybox:
            raise SystemExit(f'required BusyBox applet missing: {applet}')
    # Exercise the preserved root login shell against this exact staged loader.
    run('qemu-arm', '-L', stage, stage / 'bin/sh', '-c', 'exit 0')
    for p in stage.rglob('*'):
        if not p.is_symlink():
            os.utime(p, (EPOCH, EPOCH))
    os.utime(stage, (EPOCH, EPOCH))
    archive(stage, out / 'rootfs.tar.gz')
    run('mkfs.jffs2', '-U', '-l', '-n', '-e', erase, '-s', page, '-r', stage, '-o', out / 'rootfs.nand.jffs2')
    # EC headers from the probe supply actual VID/data offsets. OOB and ECC
    # remain the NAND driver's responsibility and are never copied into images.
    ubifs_max_lebs = max_leb_count
    vol_type = 'static' if generic_readonly_rootfs else 'dynamic'
    vol_name = 'rootfs' if generic_readonly_rootfs else 'ubifs'
    if generic_readonly_rootfs:
        # Lock static-volume UBIFS superblock max_leb_cnt to exact image LEB count
        # so fs/ubifs/sb.c never auto-resizes beyond UBI_STATIC_VOLUME used_ebs.
        limit = min(max_leb_count, (32 * 1024 * 1024) // leb)
        for _ in range(4):
            run('mkfs.ubifs', '-U', '-m', minimum, '-e', leb, '-c', limit, '-r', stage, '-o', out / 'rootfs.ubifs')
            actual_lebs = (out / 'rootfs.ubifs').stat().st_size // leb
            if actual_lebs == limit:
                break
            limit = actual_lebs
        ubifs_max_lebs = limit
    else:
        run('mkfs.ubifs', '-U', '-m', minimum, '-e', leb, '-c', max_leb_count, '-r', stage, '-o', out / 'rootfs.ubifs')
    cfg = out / 'ubinize-template.cfg'
    if generic_readonly_rootfs:
        cfg.write_text('[rootfs]\nmode=ubi\nimage=' + str(out / 'rootfs.ubifs') +
                       '\nvol_id=0\nvol_type=static\nvol_name=rootfs\nvol_size=32MiB\n')
    else:
        cfg.write_text('[rootfs]\nmode=ubi\nimage=' + str(out / 'rootfs.ubifs') +
                       '\nvol_id=0\nvol_type=dynamic\nvol_name=ubifs\nvol_size=' +
                       str(args.volume_mib) + 'MiB\nvol_flags=autoresize\n')
    subpage = min(minimum, vid & -vid)
    run('ubinize', '-o', out / 'rootfs.ubi', '-m', minimum, '-p', erase, '-s', subpage, '-O', vid, cfg)
    for name in ['rootfs.nand.jffs2', 'rootfs.ubifs', 'rootfs.ubi']:
        size = (out / name).stat().st_size
        if size > flash_bytes:
            raise SystemExit(f'{name} is {size} bytes: exceeds 128 MiB firmware capacity')
    if (out / 'rootfs.ubifs').stat().st_size + DIAGNOSTIC_MAX_BYTES > volume_lebs * leb:
        raise SystemExit('UBIFS image plus bounded persistent diagnostics exceeds the UBI logical volume')
    # Make the shipped recipe relocatable after ubinize has consumed the path.
    cfg.write_text(cfg.read_text().replace(str(out / 'rootfs.ubifs'), 'rootfs.ubifs'))
    app = ROOT / 'build/staging-app-rt'
    if app.exists():
        shutil.rmtree(app)
    (app / 'bin').mkdir(parents=True)
    for name in PROGRAMS:
        copy(stage / 'usr/bin' / name, app / 'bin' / name, 0o755)
    copy(ROOT / 'board/hi3516cv610/overlay/etc/camera/camera.conf', app / 'camera.conf', 0o644)
    copy(ROOT / 'deploy.json', app / 'deploy.json', 0o644)
    copy(ROOT / 'board/hi3516cv610/overlay/etc/camera/diagnostics.conf', app / 'diagnostics.conf', 0o644)
    copy(ROOT / 'board/hi3516cv610/overlay/usr/bin/camera_diag', app / 'bin/camera_diag', 0o755)
    for name in ['board-run.sh', 'telnet-install-app.sh', 'configure-runtime.sh']:
        copy(ROOT / 'scripts' / name, app / name, 0o755)
    guide = ROOT / 'md/bringup.md'
    if not guide.is_file():
        guide = ROOT / 'docs/deployment.md'
    copy(guide, app / 'BRINGUP.md', 0o644)
    copy_project_licenses(app)
    archive(app, out / 'camera-app.tar.gz')
    for name in ['bringup.md', 'requirements.md', 'hardware-audit.md']:
        if (ROOT / 'md' / name).is_file():
            copy(ROOT / 'md' / name, out / name)
    copy(ROOT / 'docs/interfaces.md', out / 'interfaces.md')
    if (ROOT / 'build/arm/mtd-preflight').is_file():
        copy(ROOT / 'build/arm/mtd-preflight', out / 'tools/mtd-preflight', 0o755)
    copy_project_licenses(out)
    if kernel.is_file():
        if kernel.stat().st_size > 4 * 1024 * 1024:
            raise SystemExit('reference kernel exceeds the 4 MiB reference-board kernel budget')
        if minimum_ubi_partition_bytes + kernel.stat().st_size + 1024 * 1024 > flash_bytes:
            raise SystemExit('root volume + reference kernel + 1 MiB boot reserve exceed flash capacity')
        copy(kernel, out / 'kernel-reference.uImage')
        copy(kernel_dir / '.config', out / 'kernel-reference.config')
        copy(kernel_dir / 'kernel-release', out / 'kernel-reference.release')
        copy(kernel_dir / 'module-vermagic', out / 'kernel-reference.module-vermagic')
        run('dtc', '-I', 'dtb', '-O', 'dts', '-o', out / 'kernel-reference.dts', kernel_dir / 'arch/arm/boot/dts/hi3516cv610-demb.dtb')
    if (ROOT / 'build/system/legal-info').is_dir():
        shutil.copytree(ROOT / 'build/system/legal-info', out / 'legal-info', dirs_exist_ok=True)
        copy(ROOT / 'third_party/buildroot-2025.02.9.tar.xz', out / 'legal-info/buildroot-2025.02.9.tar.xz')
        copy(ROOT / 'build/system/build/busybox-1.37.0/.config', out / 'legal-info/busybox-effective.config')
        if kernel.is_file():
            with (out / 'legal-info/kernel-source.tar.gz').open('wb') as archive_file:
                subprocess.run(['git', '-C', str(ROOT / 'third_party/linux-cv610'), 'archive', '--format=tar.gz', 'HEAD'], stdout=archive_file, check=True)
            shutil.copytree(ROOT / 'board/hi3516cv610/patches/linux', out / 'legal-info/kernel-patches', dirs_exist_ok=True)
            copy(kernel_dir / 'kernel-patches.SHA256SUMS', out / 'legal-info/kernel-patches.SHA256SUMS')
    shutil.copytree(kernel_dir / 'kernel-patches', out / 'legal-info/kernel-effective-patches', dirs_exist_ok=True)
    copy(kernel_dir / 'initramfs.cpio', out / 'early-rescue/initramfs.cpio', 0o600)
    copy(kernel_dir / 'rescue-busybox.config', out / 'legal-info/early-initramfs/rescue-busybox.config', 0o600)
    shutil.copytree(ROOT / 'board/hi3516cv610/patches/linux-rt', out / 'legal-info/kernel-rt-patches', dirs_exist_ok=True)
    shutil.copytree(ROOT / 'board/hi3516cv610/patches/rt-media', out / 'legal-info/rt-media-patches', dirs_exist_ok=True)
    shutil.copytree(args.rt_media_dir, out / 'rt-drivers', dirs_exist_ok=True)
    copy(ROOT / 'scripts/build-rt-media.sh', out / 'legal-info/build-rt-media.sh', 0o600)
    copy(ROOT / 'scripts/stage_rt_media.py', out / 'legal-info/stage_rt_media.py', 0o600)
    shutil.copytree(ROOT / 'board/hi3516cv610/overlay', out / 'legal-info/rt-startup', dirs_exist_ok=True)
    rescue_config = ROOT / 'build/rescue-busybox/effective.config'
    if rescue_config.is_file():
        rescue_legal = out / 'legal-info/rescue-busybox'
        rescue_inputs = {
            'effective.config': rescue_config,
            'build-rescue-busybox.sh': ROOT / 'scripts/build-rescue-busybox.sh',
            'rescue_busybox.fragment': ROOT / 'configs/rescue_busybox.fragment',
            'busybox-1.37.0.tar.bz2': ROOT / 'third_party/buildroot-2025.02.9/dl/busybox/busybox-1.37.0.tar.bz2',
        }
        for name, source in rescue_inputs.items():
            if not source.is_file():
                raise SystemExit('rescue BusyBox corresponding-source input missing: ' + str(source))
            copy(source, rescue_legal / name, 0o600)
        for name in ['receipt.json', 'applets.txt']:
            source = ROOT / 'build/rescue-busybox' / name
            if source.is_file():
                copy(source, rescue_legal / name, 0o600)
        if (ROOT / 'scripts/telnet-ram-rescue.py').is_file():
            copy(ROOT / 'scripts/telnet-ram-rescue.py', out / 'legal-info/ram-rescue/telnet-ram-rescue.py', 0o600)
        if (ROOT / 'build/ram-rescue/receipt.json').is_file():
            copy(ROOT / 'build/ram-rescue/receipt.json', out / 'ram-rescue-receipt.json', 0o600)
        (rescue_legal / 'sources.json').write_text(json.dumps({
            'version': '1.37.0', 'license_file': 'busybox-1.37.0.tar.bz2:busybox-1.37.0/LICENSE',
            'inputs': {name: {'sha256': sha(source), 'size': source.stat().st_size}
                       for name, source in rescue_inputs.items()}
        }, indent=2) + '\n')
    early_identity = kernel_dir / 'initramfs-identity.json'
    if early_identity.is_file():
        copy(early_identity, out / 'initramfs-identity.json', 0o600)
        early_verification = kernel_dir / 'initramfs-fit-verification.json'
        if early_verification.is_file():
            copy(early_verification, out / 'initramfs-fit-verification.json', 0o600)
        copy(ROOT / 'scripts/build-early-initramfs.py', out / 'legal-info/early-initramfs/build-early-initramfs.py', 0o600)
        copy(ROOT / 'scripts/verify-early-initramfs.py', out / 'legal-info/early-initramfs/verify-early-initramfs.py', 0o600)
        copy(ROOT / 'tools/rescue-watchdog.c', out / 'legal-info/early-initramfs/rescue-watchdog.c', 0o600)
        copy(ROOT / 'include/watchdog_abi.h', out / 'legal-info/include/watchdog_abi.h', 0o600)
        shutil.copytree(ROOT / 'board/hi3516cv610/rescue', out / 'legal-info/early-initramfs/rescue', dirs_exist_ok=True)
    copy(ROOT / 'third_party/mpp-sdk/LICENSE', out / 'license-evidence/SDK-repository-LICENSE')
    if (ROOT / 'build/reports/elf-evidence.json').is_file():
        copy(ROOT / 'build/reports/elf-evidence.json', out / 'elf-evidence.json')
    board_identity = kernel_dir / 'board-fit-identity.json'
    if board_identity.is_file():
        board_record = json.loads(board_identity.read_text())
        factory_dtb = kernel_dir / 'arch/arm/boot/dts/hi3516cv610-demb.dtb'
        if board_record.get('kernel_identity') != kernel_identity or board_record.get('kernel_config_sha256') != sha(kernel_dir / '.config'):
            raise SystemExit('board FIT identity does not match the selected kernel/configuration')
        if board_record.get('kernel_patches_receipt_sha256') != sha(kernel_dir / 'kernel-patches.SHA256SUMS'):
            raise SystemExit('board FIT patch receipt differs from the packaged kernel build')
        if board_record.get('dtb_sha256') != sha(factory_dtb):
            raise SystemExit('board FIT identity does not match the packaged factory DTB')
        copy(board_identity, out / 'board-fit-identity.json', 0o600)
        copy(factory_dtb, out / 'factory-board.dtb', 0o600)
    if target_kernel_record:
        copy(args.target_kernel_record, out / 'target-kernel-identity.json', 0o600)
        copy(target_semantic_path, out / 'dt-semantic-audit.json', 0o600)
    debug_symbols = preserve_debug_symbols(out, stage, kernel_dir, kernel_identity, rt_identity)
    with (out / 'project-source.tar.gz').open('wb') as source_archive:
        subprocess.run(['git', 'archive', '--format=tar.gz', 'HEAD'], cwd=ROOT,
                       stdout=source_archive, check=True)
    source_files = subprocess.check_output(['git', 'ls-files'], cwd=ROOT, text=True).splitlines()
    manifest = {'version': VERSION, 'variant': 'rt', 'hardware_validation': 'NOT_ASSERTED_BY_PACKAGER', 'kind': 'PRIVATE_BOARD_BRINGUP_CANDIDATE',
                'git_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                'git_dirty': bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)),
                'factory_ip': '192.168.1.168', 'telnet_port': 23, 'factory_configuration_modified': False,
                'deployment_template_ip_default': json.loads((ROOT / 'deploy.json').read_text())['network']['ip'],
                'deployment_ip_default': (runtime_data['deployment_ip'] if runtime_data else
                                          json.loads((ROOT / 'deploy.json').read_text())['network']['ip']),
                'deployment_config_runtime': True,
                'flash': {**geometry, 'model_policy': 'read-mtd-ubi-geometry', 'capacity_bytes': flash_bytes,
                          'image_contains_oob': False, 'nand_ecc_owner': 'target-kernel-driver',
                          'ubifs_max_leb_count': ubifs_max_lebs,
                          'rootfs_volume_type': vol_type, 'rootfs_volume_name': vol_name,
                          'rootfs_read_only': generic_readonly_rootfs,
                          'separate_data_volume': generic_readonly_rootfs,
                          'ubi_volume_template_mib': 32 if generic_readonly_rootfs else args.volume_mib,
                          'partition_layout_verified': False},
                'flash_capacity_check': {'passed': True, 'capacity_bytes': flash_bytes,
                                        'minimum_ubi_partition_bytes': minimum_ubi_partition_bytes,
                                        'bad_block_reserve_pebs': bad_block_pebs,
                                        'persistent_diagnostics_budget_bytes': DIAGNOSTIC_MAX_BYTES,
                                        'image_plus_diagnostics_bytes': (out / 'rootfs.ubifs').stat().st_size + DIAGNOSTIC_MAX_BYTES,
                                        'whole_flash_layout_check': 'PENDING_REAL_BOARD_PROFILE'},
                'kernel_image_included': kernel.is_file(), 'bootloader_image_included': False,
                'module_kernel_abi': module_abi,
                'debug_symbols': debug_symbols,
                'factory_preservation': factory_preservation,
                'runtime_data_preservation': ({key: value for key, value in runtime_data.items()
                                              if key not in ['inventory', 'omitted_paths']} if runtime_data else None),
                'sdk_dependency': json.loads((ROOT / 'configs/dependencies.lock.json').read_text())['git'][0],
                'source_sha256': {p: sha(ROOT / p) for p in source_files if (ROOT / p).is_file()},
                'artifacts': {p.name: {'sha256': sha(p), 'size': p.stat().st_size}
                              for p in out.iterdir() if p.is_file() and p.name not in ['manifest.json', 'SHA256SUMS']}}
    if board_identity.is_file():
        manifest['board_fit_identity'] = json.loads(board_identity.read_text())
    if target_kernel_record:
        manifest['target_kernel_compatibility'] = {'record': 'target-kernel-identity.json',
            'sha256': sha(out / 'target-kernel-identity.json'), 'identity': target_kernel_record,
            'semantic_record': 'dt-semantic-audit.json', 'semantic_sha256': sha(out / 'dt-semantic-audit.json')}
    manifest['rt_media'] = rt_identity
    manifest['kernel_variants'] = {'rt': {
        'image': 'kernel-reference.uImage', 'default': True, 'preempt_model': 'PREEMPT_RT',
        'kernel_release': kernel_identity['kernel_release'], 'module_vermagic': kernel_identity['module_vermagic'],
        'size': kernel.stat().st_size, 'sha256': sha(kernel)}}
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    files = sorted(p for p in out.rglob('*') if p.is_file() and p != out / 'SHA256SUMS')
    (out / 'SHA256SUMS').write_text(''.join(sha(p)+'  '+str(p.relative_to(out))+'\n' for p in files))
    print(out)
    for p in sorted(out.iterdir()):
        if p.is_file() and p.suffix in ['.gz', '.ubi', '.ubifs', '.jffs2']:
            print(f'{p.name}: {p.stat().st_size} bytes')


if __name__ == '__main__':
    main()
