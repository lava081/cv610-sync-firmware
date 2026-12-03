#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Crash/CRC/boot classification, budget rotation and unavailable-storage tests.

Runs the real recorder as a host process in temporary directories. No target,
watchdog, host reboot, network configuration or flash operations occur.
"""
import argparse
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def wait_until(fn, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = fn()
        if result:
            return result
        time.sleep(.03)
    raise AssertionError('condition timed out')


def storage_fault_child(binary):
    subprocess.run(['mount', '--make-rprivate', '/'], check=True)
    with tempfile.TemporaryDirectory(prefix='cam-diag-storage-fault-') as directory:
        base = Path(directory)
        storage, runtime, proc = [base / n for n in ('data', 'run', 'proc')]
        for path in [storage, runtime, proc / 'sys/kernel/random']:
            path.mkdir(parents=True)
        (proc / 'sys/kernel/random/boot_id').write_text('12345678-1111-2222-3333-abcdef123456')
        (proc / 'meminfo').write_text('MemAvailable: 1000 kB\n')
        (proc / 'vmstat').write_text('oom_kill 0\n')
        config = base / 'config'
        config.write_text('flush_seconds=1\n')
        for failure in ['full', 'readonly']:
            subprocess.run(['mount', '-t', 'tmpfs', '-o', 'size=64k', 'tmpfs', str(storage)], check=True)
            try:
                if failure == 'full':
                    try:
                        with (storage / 'filler').open('wb') as stream:
                            while True:
                                stream.write(b'x' * 8192)
                    except OSError as error:
                        assert error.errno == 28
                else:
                    subprocess.run(['mount', '-o', 'remount,ro', str(storage)], check=True)
                process = subprocess.Popen([str(binary), 'run', '--config', str(config), '--storage', str(storage),
                                            '--runtime', str(runtime), '--proc', str(proc), '--dump-tool', '/bin/false',
                                            '--kmsg', '/nonexistent'], stderr=subprocess.DEVNULL)
                try:
                    wait_until(lambda: (runtime / 'diagnostics.event').exists())
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                        sender.sendto(b'ERROR', str(runtime / 'diagnostics.event'))
                    time.sleep(.1)
                    result = subprocess.run([str(binary), 'shutdown', '--runtime', str(runtime)], capture_output=True)
                    assert result.returncode != 0 and process.poll() is None
                    status = json.loads((runtime / 'diagnostics.status').read_text())
                    assert not status['last_flush_ok']
                finally:
                    process.terminate()
                    process.wait(timeout=3)
                    (runtime / 'diagnostics.event').unlink(missing_ok=True)
            finally:
                subprocess.run(['umount', str(storage)], check=True)
    print('PASS diagnostics real ENOSPC and read-only mounts: alive, no false durable shutdown ACK')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT / 'build/host/camera_diagnostics')
    parser.add_argument('--storage-fault-child', action='store_true')
    args = parser.parse_args()
    binary = args.binary.resolve()
    if args.storage_fault_child:
        storage_fault_child(binary)
        return
    with tempfile.TemporaryDirectory(prefix='cam-diagnostics-') as directory:
        base = Path(directory)
        storage, runtime, proc = [base / n for n in ('data', 'run', 'proc')]
        for p in [runtime, proc / 'sys/kernel/random']:
            p.mkdir(parents=True)
        (proc / 'meminfo').write_text('MemFree: 1200 kB\nMemAvailable: 2400 kB\n')
        (proc / 'vmstat').write_text('oom_kill 7\n')
        dump = base / 'dump'
        dump.write_text('#!/bin/sh\necho \'{"schema_version":1,"pid":41001,"latest_stage":"ENCODE","total_records":42,"records":[]}\'\n')
        dump.chmod(0o755)
        dump.write_text(dump.read_text().replace('"pid":41001,', '"pid":41001,"heartbeat_raw_ns":' + str(time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)) + ','))
        app_proc = proc / '41001'
        app_proc.mkdir()
        (app_proc / 'exe').symlink_to('/bin/ls')
        (app_proc / 'root').symlink_to('/')
        (app_proc / 'maps').write_text('00400000-00420000 r-xp 00000000 00:00 123 /bin/ls\n')
        config = base / 'diagnostics.conf'
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(('127.0.0.1', 0))
        receiver.settimeout(3)
        config.write_text('enabled=1\nbudget_kib=256\nretained_boots=2\nflush_seconds=1\nsample_seconds=1\nflight_enabled=1\nflight_capacity=256\nremote_host=127.0.0.1\nremote_port=' + str(receiver.getsockname()[1]) + '\n')
        fifo = base / 'kmsg'
        os.mkfifo(fifo)
        processes = []

        def boot_id(n):
            return f'{n:08x}-1111-2222-3333-abcdef123456'

        def start(n, target=storage):
            (proc / 'sys/kernel/random/boot_id').write_text(boot_id(n) + '\n')
            process = subprocess.Popen([str(binary), 'run', '--config', str(config), '--storage', str(target),
                                        '--runtime', str(runtime), '--proc', str(proc), '--dump-tool', str(dump),
                                        '--kmsg', str(fifo)], stderr=subprocess.DEVNULL)
            processes.append(process)
            wait_until(lambda: (runtime / 'diagnostics.event').exists() and process.poll() is None)
            return process

        def stop(process, killed=False):
            process.send_signal(signal.SIGKILL if killed else signal.SIGTERM)
            process.wait(timeout=3)
            (runtime / 'diagnostics.event').unlink(missing_ok=True)

        def event(token='ERROR'):
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.sendto(token.encode(), str(runtime / 'diagnostics.event'))

        def records(n, complete=True):
            result = []
            for path in sorted((storage / boot_id(n)).glob('*.log')):
                decoded = subprocess.run([str(binary), '--decode', str(path)], capture_output=True, text=True)
                if complete:
                    assert decoded.returncode == 0, decoded.stderr
                result += [json.loads(line) for line in decoded.stdout.splitlines()]
            return result

        try:
            p = start(1)
            packet = json.loads(receiver.recv(16384))
            assert packet['boot_id'] == boot_id(1) and packet['raw_ns'] > 0
            event()
            wait_until(lambda: any(r['kind'] == 'APP' for r in records(1)))
            assert any(r['kind'] == 'SYSTEM' and r['data']['oom_kill'] == 7 for r in records(1))
            assert any(r['kind'] == 'APP_OBSERVATION' and r['data']['proc_pid_present'] and r['data']['heartbeat_age_valid'] for r in records(1))
            wait_until(lambda: (storage / boot_id(1) / 'process.log').exists())
            identities = [r for r in records(1) if r['kind'] == 'APP_FILE']
            assert identities and any(r['data']['gnu_build_id'] for r in identities)
            identity_bytes = (storage / boot_id(1) / 'process.log').read_bytes()
            event()
            time.sleep(.05)
            assert (storage / boot_id(1) / 'process.log').read_bytes() == identity_bytes
            second_proc = proc / '41002'
            second_proc.mkdir()
            (second_proc / 'exe').symlink_to('/bin/ls')
            (second_proc / 'root').symlink_to('/')
            (second_proc / 'maps').write_text('00500000-00520000 r-xp 00000000 00:00 123 /bin/ls\n')
            dump.write_text(dump.read_text().replace('41001', '41002'))
            subprocess.run([str(binary), 'event', 'APP_START_PID_41002', '--runtime', str(runtime)], check=True)
            wait_until(lambda: (storage / boot_id(1) / 'process.previous.log').exists())
            assert (storage / boot_id(1) / 'process.previous.log').read_bytes() == identity_bytes
            current_identity = subprocess.check_output([str(binary), '--decode', str(storage / boot_id(1) / 'process.log')], text=True)
            assert '41002' in current_identity and '00500000' in current_identity
            # A fatal process death cannot accidentally mark the boot clean.
            stop(p, True)
            old = sorted(f for f in (storage / boot_id(1)).glob('*.log') if f.stem.isdigit())[-1]
            prefix = old.read_bytes()
            with old.open('ab') as f:
                f.write(b'CDG1\xff\xffpartial-power-loss')
            damaged = subprocess.run([str(binary), '--decode', str(old)], capture_output=True)
            assert damaged.returncode != 0 and damaged.stdout
            p = start(1)
            wait_until(lambda: old.read_bytes().startswith(prefix) and b'partial-power-loss' not in old.read_bytes())
            assert any(r['kind'] == 'BOOT' and r['data'] == 'same_boot_recorder_restart' for r in records(1))
            stop(p, True)
            # Seed valid historical segments using real recorder bytes; the next
            # actual boot/append must reclaim the excess, retaining its latest
            # unclean segment. This isolates rotation from log-storm limits.
            for number in range(1, 9):
                (storage / boot_id(1) / f'{number:06d}.log').write_bytes(prefix * max(1, 60000 // len(prefix)))
            p = start(2)
            wait_until(lambda: any(r['kind'] == 'BOOT' and r['data'] == 'unclean_cause_unknown' for r in records(2)))
            assert not (storage / boot_id(1) / 'planned-shutdown').exists()
            # Kernel WARN saves immediately; credentials-like text is redacted.
            writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.write(writer, b'4,1,100,-;WARNING test kernel event\n')
            event('FATAL')
            wait_until(lambda: any(r['kind'] == 'KERNEL' for r in records(2)))
            os.write(writer, b'3,2,110,-;password=NEVER_STORE_THIS_VALUE\n')
            event('bad credentials=NEVER_STORE_THIS_VALUE')
            wait_until(lambda: any(r['kind'] == 'EVENT' and r['data'] == 'REDACTED_EVENT' for r in records(2)))
            assert 'NEVER_STORE_THIS_VALUE' not in json.dumps(records(2))
            # Duplicate kernel traffic must remain bounded and coalesce, while
            # the real next-boot writer reclaims seeded historical segments.
            repeated = b'4,3,120,-;repeated-driver-warning-' + b'x' * 700 + b'\n'
            for _ in range(100):
                while True:
                    try:
                        os.write(writer, repeated)
                        break
                    except BlockingIOError:
                        select.select([], [writer], [], .02)
            os.close(writer)
            event()
            wait_until(lambda: len(list((storage / boot_id(1)).glob('[0-9]*.log'))) < 9)
            total = sum(f.stat().st_size for f in storage.rglob('*') if f.is_file())
            assert total <= 256 * 1024, total
            assert records(1), 'last unclean boot evidence was lost during budget rotation'
            assert all(r['boot_id'] == boot_id(2) and r['raw_ns'] > 0 for r in records(2))
            for _ in range(200):
                event()
            subprocess.run([str(binary), 'shutdown', '--runtime', str(runtime)], check=True)
            assert any(r['kind'] == 'REPEATED_EVENT' and r['data']['repeated_notifications'] >= 100 for r in records(2))
            assert sum(r['kind'] == 'EVENT' and r['data'] == 'ERROR' for r in records(2)) < 10
            assert (storage / boot_id(2) / 'planned-shutdown').is_file()
            stop(p)
            p = start(3)
            wait_until(lambda: any(r['kind'] == 'BOOT' and r['data'] == 'planned_shutdown_observed' for r in records(3)))
            stop(p)
            # A path under /proc cannot be created: recorder/event-loop stays alive,
            # but a shutdown request must not receive a false durable ACK.
            p = start(4, Path('/proc/camera-diagnostics-test-no-storage'))
            event()
            denied = subprocess.run([str(binary), 'shutdown', '--runtime', str(runtime)], capture_output=True)
            assert denied.returncode != 0 and p.poll() is None
            status = json.loads((runtime / 'diagnostics.status').read_text())
            assert not status['last_flush_ok']
            stop(p)
            # Unknown/duplicate config must fail closed without touching evidence.
            for bad in ['budget_kib=4097\n', 'budget_kib=16384\n',
                        'flight_capacity=63\n', 'remote_host=127.0.0.1\nremote_port=0\n']:
                config.write_text(bad)
                rejected = subprocess.run([str(binary), '--check-config', str(config)], capture_output=True)
                assert rejected.returncode == 2, bad
            config.write_text('budget_kib=4096\n')
            subprocess.run([str(binary), '--check-config', str(config)], check=True)
            config.write_text('enabled=1\nenabled=1\n')
            invalid = subprocess.run([str(binary), 'run', '--config', str(config)], capture_output=True)
            assert invalid.returncode == 2
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            receiver.close()
    subprocess.run(['unshare', '--mount', '--fork', sys.executable, str(Path(__file__).resolve()), '--binary', str(binary), '--storage-fault-child'], check=True)
    print('PASS diagnostics: SIGKILL/torn-tail recovery, RAW/boot classification, WARN/error flush, credential redaction, 256KiB rotation, previous unclean retention, UDP copy, durable shutdown ACK, unavailable storage')


if __name__ == '__main__':
    main()
