#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build private dev1 application/rootfs artifacts; never touch a target device.

SPI NAND geometry is fixed to W25N01GV. Partition offsets are intentionally
absent: images are candidates until a real board profile identifies the target.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1796227200
VERSION = '0.1.0-dev1'


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--volume-mib', type=int, default=16, help='UBI logical volume template only; not a partition claim')
    args = parser.parse_args()
    if not 16 <= args.volume_mib <= 112:
        parser.error('volume template must fit NAND with room for existing firmware')
    flash_bytes = 128 * 1024 * 1024
    bad_block_pebs = 21  # ceil(1024 * 2%), conservative offline allowance
    volume_lebs = (args.volume_mib * 1024 * 1024 + 126975) // 126976
    minimum_ubi_partition_bytes = (volume_lebs + bad_block_pebs + 4) * 131072
    if minimum_ubi_partition_bytes > flash_bytes:
        parser.error('UBI volume plus metadata/bad-block reserve exceeds physical flash')
    for path in ['build/arm/camera_service', 'build/arm/camera_ctl', 'build/system/images/rootfs.tar']:
        if not (ROOT / path).is_file():
            raise SystemExit(f'missing {path}; run make arm and scripts/build-system.sh')
    out = ROOT / 'artifacts' / ('cam-' + VERSION)
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)  # images contain private vendor account hashes and SDK blobs
    stage = ROOT / 'build/staging-rootfs'
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    # Buildroot owns this generated archive. Do not copy the supplied rootfs wholesale.
    run('tar', '-xf', ROOT / 'build/system/images/rootfs.tar', '-C', stage)
    shutil.copytree(ROOT / 'board/hi3516cv610/overlay', stage, dirs_exist_ok=True, symlinks=True)
    copy(ROOT / 'deploy.json', stage / 'etc/camera/deploy.json', 0o644)
    # Disable generated duplicate daemons; project scripts own the service order.
    keep = {'S10network', 'S20media', 'S30ptp', 'S40camera', 'S50monitor', 'rcS'}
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
    for program in ['camera_service', 'camera_ctl', 'camera_latency', 'camera_netprobe']:
        copy(ROOT / 'build/arm' / program, stage / 'usr/bin' / program, 0o755)
        run(ROOT / 'gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-strip', stage / 'usr/bin' / program)
    # Preserve private account data verbatim. Never synthesize/reset a password.
    for name in ['passwd', 'shadow', 'group']:
        source = ROOT / 'rootfs/etc' / name
        if not source.is_file():
            raise SystemExit(f'private factory account input missing: {source}')
        copy(source, stage / 'etc' / name, 0o600 if name == 'shadow' else 0o644)
    # Keep exact original kernel modules and loader as private inputs. Do not
    # relabel them as open source or change their vermagic to force a match.
    for name in (ROOT / 'board/hi3516cv610/modules.list').read_text().splitlines():
        if name and not name.startswith('#'):
            copy(ROOT / 'rootfs/komod' / name, stage / 'komod' / name, 0o644)
    for d in ['data', 'data/config', 'data/calibration', 'data/version', 'run', 'proc', 'sys', 'tmp', 'dev', 'var/log']:
        (stage / d).mkdir(parents=True, exist_ok=True)
    (stage / 'etc/camera/VERSION').write_text(VERSION + '\n')
    if not (stage / 'usr/sbin/telnetd').exists():
        raise SystemExit('Telnet is mandatory: rebuild BusyBox with configs/busybox.fragment')
    # Ensure the required applet is actually available, not just a dangling link.
    busybox = subprocess.check_output(['qemu-arm', '-L', str(stage), str(stage / 'bin/busybox'), '--list'], text=True).split()
    for applet in ['telnetd', 'login', 'sha256sum', 'mount', 'pivot_root', 'base64', 'ntpd', 'timeout',
                   'awk', 'sed', 'cut', 'wc', 'tail', 'logger', 'syslogd', 'klogd', 'ifconfig', 'route',
                   'hostname', 'du', 'df', 'cp', 'mv', 'sync', 'stty', 'pidof', 'tar', 'zcat', 'logread']:
        if applet not in busybox:
            raise SystemExit(f'required BusyBox applet missing: {applet}')
    for p in stage.rglob('*'):
        if not p.is_symlink():
            os.utime(p, (EPOCH, EPOCH))
    os.utime(stage, (EPOCH, EPOCH))
    archive(stage, out / 'rootfs.tar.gz')
    run('mkfs.jffs2', '-l', '-n', '-e', '131072', '-s', '2048', '-r', stage, '-o', out / 'rootfs.nand.jffs2')
    # 2 KiB pages and no subpage writes => VID at 2 KiB, data at 4 KiB.
    # max_leb_cnt is a ceiling, not a declaration of the actual root partition.
    run('mkfs.ubifs', '-m', '2048', '-e', '126976', '-c', '1000', '-r', stage, '-o', out / 'rootfs.ubifs')
    cfg = out / 'ubinize-template.cfg'
    cfg.write_text('[rootfs]\nmode=ubi\nimage='+str(out / 'rootfs.ubifs')+'\nvol_id=0\nvol_type=dynamic\nvol_name=ubifs\nvol_size='+str(args.volume_mib)+'MiB\nvol_flags=autoresize\n')
    run('ubinize', '-o', out / 'rootfs.ubi', '-m', '2048', '-p', '131072', '-s', '2048', '-O', '2048', cfg)
    for name in ['rootfs.nand.jffs2', 'rootfs.ubifs', 'rootfs.ubi']:
        size = (out / name).stat().st_size
        if size > flash_bytes:
            raise SystemExit(f'{name} is {size} bytes: exceeds W25N01GV capacity')
    if (out / 'rootfs.ubifs').stat().st_size > volume_lebs * 126976:
        raise SystemExit('UBIFS image exceeds the configured UBI logical volume')
    # Make the shipped recipe relocatable after ubinize has consumed the path.
    cfg.write_text(cfg.read_text().replace(str(out / 'rootfs.ubifs'), 'rootfs.ubifs'))
    app = ROOT / 'build/staging-app'
    if app.exists():
        shutil.rmtree(app)
    (app / 'bin').mkdir(parents=True)
    for name in ['camera_service', 'camera_ctl', 'camera_latency', 'camera_netprobe']:
        copy(stage / 'usr/bin' / name, app / 'bin' / name, 0o755)
    copy(ROOT / 'board/hi3516cv610/overlay/etc/camera/camera.conf', app / 'camera.conf', 0o644)
    copy(ROOT / 'deploy.json', app / 'deploy.json', 0o644)
    copy(ROOT / 'board/hi3516cv610/overlay/usr/bin/camera_diag', app / 'bin/camera_diag', 0o755)
    for name in ['board-run.sh', 'telnet-install-app.sh', 'configure-runtime.sh']:
        copy(ROOT / 'scripts' / name, app / name, 0o755)
    guide = ROOT / 'md/bringup.md'
    if not guide.is_file():
        guide = ROOT / 'docs/deployment.md'
    copy(guide, app / 'BRINGUP.md', 0o644)
    archive(app, out / 'camera-app.tar.gz')
    for name in ['bringup.md', 'commercial-licensing.md', 'requirements.md', 'hardware-audit.md']:
        if (ROOT / 'md' / name).is_file():
            copy(ROOT / 'md' / name, out / name)
    copy(ROOT / 'docs/interfaces.md', out / 'interfaces.md')
    copy(ROOT / 'LICENSE', out / 'PROJECT-LICENSE')
    kernel = ROOT / 'build/kernel-built/uImage'
    if kernel.is_file():
        if kernel.stat().st_size > 4 * 1024 * 1024:
            raise SystemExit('reference kernel exceeds the 4 MiB reference-board kernel budget')
        if minimum_ubi_partition_bytes + kernel.stat().st_size + 1024 * 1024 > flash_bytes:
            raise SystemExit('root volume + reference kernel + 1 MiB boot reserve exceed flash capacity')
        copy(kernel, out / 'kernel-reference.uImage')
        copy(ROOT / 'build/kernel-built/.config', out / 'kernel-reference.config')
        run('dtc', '-I', 'dtb', '-O', 'dts', '-o', out / 'kernel-reference.dts', ROOT / 'build/kernel-built/arch/arm/boot/dts/hi3516cv610-demb.dtb')
    if (ROOT / 'build/system/legal-info').is_dir():
        shutil.copytree(ROOT / 'build/system/legal-info', out / 'legal-info', dirs_exist_ok=True)
        copy(ROOT / 'third_party/buildroot-2025.02.9.tar.xz', out / 'legal-info/buildroot-2025.02.9.tar.xz')
        copy(ROOT / 'build/system/build/busybox-1.37.0/.config', out / 'legal-info/busybox-effective.config')
        if kernel.is_file():
            with (out / 'legal-info/kernel-source.tar.gz').open('wb') as archive_file:
                subprocess.run(['git', '-C', str(ROOT / 'third_party/linux-cv610'), 'archive', '--format=tar.gz', 'HEAD'], stdout=archive_file, check=True)
    copy(ROOT / 'third_party/mpp-sdk/LICENSE', out / 'license-evidence/SDK-repository-LICENSE')
    if (ROOT / 'build/reports/elf-evidence.json').is_file():
        copy(ROOT / 'build/reports/elf-evidence.json', out / 'elf-evidence.json')
    source_files = subprocess.check_output(['git', 'ls-files'], cwd=ROOT, text=True).splitlines()
    manifest = {'version': VERSION, 'kind': 'PRIVATE_BOARD_BRINGUP_CANDIDATE',
                'git_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                'git_dirty': bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)),
                'factory_ip': '192.168.1.168', 'telnet_port': 23, 'factory_configuration_modified': False,
                'deployment_ip_default': json.loads((ROOT / 'deploy.json').read_text())['network']['ip'],
                'deployment_config_runtime': True,
                'flash': {'model': 'W25N01GVZEIG', 'capacity_bytes': 134217728, 'page_bytes': 2048,
                          'oob_bytes': 64, 'erase_bytes': 131072, 'ubi_vid_offset': 2048, 'ubi_leb_bytes': 126976,
                          'ubi_volume_template_mib': args.volume_mib, 'partition_layout_verified': False},
                'flash_capacity_check': {'passed': True, 'capacity_bytes': flash_bytes,
                                        'minimum_ubi_partition_bytes': minimum_ubi_partition_bytes,
                                        'bad_block_reserve_pebs': bad_block_pebs,
                                        'whole_flash_layout_check': 'PENDING_REAL_BOARD_PROFILE'},
                'kernel_image_included': kernel.is_file(), 'bootloader_image_included': False,
                'module_kernel_abi': '5.10.221',
                'sdk_dependency': json.loads((ROOT / 'configs/dependencies.lock.json').read_text())['git'][0],
                'source_sha256': {p: sha(ROOT / p) for p in source_files if (ROOT / p).is_file()},
                'artifacts': {p.name: {'sha256': sha(p), 'size': p.stat().st_size}
                              for p in out.iterdir() if p.is_file() and p.name not in ['manifest.json', 'SHA256SUMS']}}
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    files = sorted(p for p in out.rglob('*') if p.is_file() and p.name != 'SHA256SUMS')
    (out / 'SHA256SUMS').write_text(''.join(sha(p)+'  '+str(p.relative_to(out))+'\n' for p in files))
    print(out)
    for p in sorted(out.iterdir()):
        if p.is_file() and p.suffix in ['.gz', '.ubi', '.ubifs', '.jffs2']:
            print(f'{p.name}: {p.stat().st_size} bytes')


if __name__ == '__main__':
    main()
