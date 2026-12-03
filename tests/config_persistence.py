#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Boot the actual rcS/config/network path in private mount namespaces.

Uses native production configuration binaries and real writable/read-only
mounts. Hardware services and network commands are intercepted; no target
device, host network configuration or host mount namespace is changed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'board/hi3516cv610/overlay'


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def copy_binary(source, destination, root):
    source = Path(source)
    target = root / destination.lstrip('/')
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    libraries = subprocess.check_output(['ldd', str(source)], text=True)
    for path in re.findall(r'(?:=>\s+|^\s*)(/[^\s]+)', libraries, re.MULTILINE):
        library = root / path.lstrip('/')
        library.parent.mkdir(parents=True, exist_ok=True)
        if not library.exists():
            shutil.copy2(path, library)


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def prepare(root, image=None):
    for directory in ['bin', 'sbin', 'usr/bin', 'usr/sbin', 'usr/libexec', 'etc/init.d',
                      'etc/camera', 'proc', 'sys', 'dev', 'run', 'tmp', 'data', 'var']:
        (root / directory).mkdir(parents=True, exist_ok=True)
    copy_binary('/bin/sh', '/bin/sh', root)
    for command in ['mkdir', 'cp', 'mv', 'rm', 'mktemp', 'readlink', 'sync', 'ln', 'mknod', 'cat']:
        copy_binary(shutil.which(command), '/bin/' + command, root)
    copy_binary(shutil.which('awk'), '/bin/awk', root)
    copy_binary(shutil.which('mount'), '/usr/libexec/real-mount', root)
    copy_binary(ROOT / 'build/host/camera_ctl', '/usr/bin/camera_ctl', root)
    copy_binary(ROOT / 'build/host/camera_service', '/usr/bin/camera_service', root)
    startup = ['etc/init.d/rcS', 'etc/init.d/S10network', 'usr/sbin/camera-config-init', 'etc/fstab',
               'etc/camera/camera.conf', 'etc/camera/deploy.json', 'etc/camera/diagnostics.conf']
    if image:
        with tarfile.open(image) as archive:
            members = {member.name.removeprefix('./'): member for member in archive}
            assert members['data/config'].isdir(), 'packaged /data/config directory missing'
            for relative in startup:
                member = members[relative]
                assert member.isfile(), f'packaged {relative} must be a regular file'
                data = archive.extractfile(member).read()
                (root / relative).write_bytes(data)
                (root / relative).chmod(member.mode)
                source = ROOT / 'deploy.json' if relative == 'etc/camera/deploy.json' else OVERLAY / relative
                assert data == source.read_bytes(), f'packaged startup/config stale: {relative}'
            assert members['usr/sbin/camera-config-init'].mode & 0o111
    else:
        for relative in startup:
            source = ROOT / 'deploy.json' if relative == 'etc/camera/deploy.json' else OVERLAY / relative
            shutil.copy2(source, root / relative)
    for relative in startup[:3]:
        (root / relative).chmod(0o755)
    # Keep all config/data mounts real. Other early-boot mount calls only
    # provide the minimum devices/paths needed for isolated host-side checks.
    executable(root / 'sbin/mount', '''#!/bin/sh
if [ "$1" = -t ]; then
    case "$2" in
        sysfs|devpts) exit 0;;
        devtmpfs)
            /usr/libexec/real-mount -t tmpfs tmpfs /dev || exit
            mknod /dev/null c 1 3
            exit;;
    esac
fi
exec /usr/libexec/real-mount "$@"
''')
    for command in ['ifconfig', 'route', 'hostname']:
        executable(root / 'sbin' / command,
                   '#!/bin/sh\nprintf \'%s\\n\' "$0 $*" >> /run/network-actions\n')
    for command in ['syslogd', 'klogd']:
        executable(root / 'sbin' / command, '#!/bin/sh\nexit 0\n')


def child_boot(root, read_only, separate, volatile):
    run('mount', '--bind', root, root)
    if read_only:
        run('mount', '-o', 'remount,bind,ro', root)
    if separate:
        run('mount', '--bind', separate, root / 'data')
    if volatile:
        run('mount', '-t', 'tmpfs', '-o', 'size=2m', 'tmpfs', root / 'data')
    result = subprocess.run(['chroot', str(root), '/etc/init.d/rcS'],
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode == 0, result.stdout + result.stderr
    storage = (root / 'run/camera/config-storage').read_text().splitlines()[0]
    # Resolve any absolute configuration symlinks in the same root as init.
    config_bytes = subprocess.check_output(['chroot', str(root), '/bin/cat', '/data/config/deploy.json'])
    diagnostics_bytes = subprocess.check_output(['chroot', str(root), '/bin/cat', '/data/config/diagnostics.conf'])
    settings = json.loads(config_bytes)
    ctl = ['chroot', str(root), '/usr/bin/camera_ctl', '-c', '/data/config/camera.conf', 'get']
    mode = subprocess.check_output(ctl + ['frame_sync'], text=True).strip()
    address = subprocess.check_output(ctl + ['ip'], text=True).strip()
    actions = (root / 'run/network-actions').read_text()
    assert f'eth0 {settings["network"]["ip"]} netmask' in actions, actions
    assert 'eth0:factory 192.168.1.168 netmask 255.255.255.0 up' in actions, actions
    expected = {'synchronized': 'software', 'external': 'external', 'free_running': 'off'}
    assert mode == expected[settings['capture']['mode']]
    assert address == settings['network']['ip']
    assert ('W_CONFIG_VOLATILE' in result.stderr) == (storage == 'volatile')
    print(json.dumps({'storage': storage, 'settings': settings, 'mode': mode,
                      'diagnostics_sha256': hashlib.sha256(diagnostics_bytes).hexdigest(),
                      'config_sha256': hashlib.sha256(config_bytes).hexdigest()}))


def boot(root, read_only=False, separate=None, volatile=False):
    command = ['unshare', '--mount', '--propagation', 'private',
               'python3', str(Path(__file__).resolve()), '--child', str(root)]
    if read_only:
        command.append('--read-only')
    if separate:
        command += ['--separate', str(separate)]
    if volatile:
        command.append('--volatile')
    return json.loads(subprocess.check_output(command, text=True))


def populate(root, destination):
    config = destination / 'config'
    config.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / 'etc/camera/camera.conf', config / 'camera.conf')
    settings = json.loads((ROOT / 'deploy.json').read_text())
    settings['network']['ip'] = '192.168.50.22'
    settings['capture']['mode'] = 'free_running'
    settings['capture']['trigger_edge'] = 'falling'
    (config / 'diagnostics.conf').write_text('enabled=1\nbudget_kib=512\nflush_seconds=7\n')
    (config / 'deploy.json').write_text(json.dumps(settings))
    return hashlib.sha256((config / 'deploy.json').read_bytes()).hexdigest()


def main(image=None):
    if os.geteuid() != 0:
        print('SKIP config persistence: private mount/chroot test needs root')
        return
    capability = subprocess.run(['unshare', '--mount', '--propagation', 'private', 'true'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if capability.returncode:
        print('SKIP config persistence: private mount namespaces unavailable')
        return
    with tempfile.TemporaryDirectory(prefix='cam-persistence-') as temporary:
        root = Path(temporary) / 'root'
        prepare(root, image)
        first = boot(root)
        assert first['storage'] == 'persistent'
        edited_sha = populate(root, root / 'data')
        diagnostics_sha = hashlib.sha256((root / 'data/config/diagnostics.conf').read_bytes()).hexdigest()
        second = boot(root)
        third = boot(root)
        for result in [second, third]:
            assert result['storage'] == 'persistent' and result['mode'] == 'off'
            assert result['config_sha256'] == edited_sha
            assert result['settings']['capture']['trigger_edge'] == 'falling'
            assert result['diagnostics_sha256'] == diagnostics_sha
        # The writable root directory is sufficient: no dedicated data mount.
        assert (root / 'etc/camera/deploy.json').read_bytes() == (ROOT / 'deploy.json').read_bytes()
        readonly = boot(root, read_only=True)
        assert readonly['storage'] == 'volatile' and readonly['config_sha256'] == edited_sha
        assert readonly['diagnostics_sha256'] == diagnostics_sha
        assert hashlib.sha256((root / 'data/config/deploy.json').read_bytes()).hexdigest() == edited_sha
        store = Path(temporary) / 'data-store'
        store.mkdir()
        separate_sha = populate(root, store)
        for _ in range(2):
            result = boot(root, read_only=True, separate=store)
            assert result['storage'] == 'persistent' and result['config_sha256'] == separate_sha
            assert result['diagnostics_sha256'] == diagnostics_sha
        ram = boot(root, volatile=True)
        assert ram['storage'] == 'volatile'
        assert ram['settings']['capture']['mode'] == 'synchronized'
        # A config directory symlink into RAM must never be labelled persistent
        # merely because the containing /data directory lives on the disk root.
        (root / 'data/config').rename(root / 'data/saved-config')
        (root / 'data/config').symlink_to('/tmp/log')
        symlink = boot(root)
        assert symlink['storage'] == 'volatile'
    print('PASS config persistence: actual rcS/config parser, writable-root reboot retention, '
          'read-only fallback preserving settings, independent data mount, explicit RAM warning, '
          'deployment IP and factory maintenance alias')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--child', type=Path)
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--separate', type=Path)
    parser.add_argument('--volatile', action='store_true')
    parser.add_argument('--rootfs-tar', '--image', dest='rootfs_tar', type=Path)
    args = parser.parse_args()
    if args.child:
        child_boot(args.child, args.read_only, args.separate, args.volatile)
    else:
        main(args.rootfs_tar)
