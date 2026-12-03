#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real app producer + real dump + real durable recorder, native and ARM/QEMU.
No board, hardware watchdog, host clock or network configuration changes.
"""
import binascii
import json
from pathlib import Path
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
from integration import ROOT,port,control


def wait_for(check,timeout=10):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        try:
            value=check()
            if value:return value
        except (OSError,ValueError,AssertionError):pass
        time.sleep(.025)
    raise AssertionError('real producer/recorder transition timed out')


def records(storage):
    result=[]
    for path in sorted(storage.rglob('*.log')):
        data=path.read_bytes();offset=0
        while offset+12<=len(data):
            magic,size,crc=struct.unpack_from('<4sII',data,offset)
            assert magic==b'CDG1'
            if offset+12+size>len(data):break
            payload=data[offset+12:offset+12+size]
            assert binascii.crc32(payload)==crc
            result.append(json.loads(payload));offset+=12+size
    return result


def exercise(architecture):
    prefix=[] if architecture=='host' else ['qemu-arm','-L',str(ROOT/'rootfs')]
    service=ROOT/f'build/{architecture}/camera_service'
    if architecture=='arm':service=ROOT/'build/arm/camera_service-sim'
    recorder=ROOT/f'build/{architecture}/camera_diagnostics';dump=ROOT/f'build/{architecture}/camera_flight_dump'
    with tempfile.TemporaryDirectory(prefix='cam-flight-joint-',dir='/dev/shm') as directory, tempfile.TemporaryDirectory(prefix='cam-flight-store-',dir=ROOT/'build') as persistent_directory:
        base=Path(directory);runtime=base/'run';runtime.mkdir();storage=Path(persistent_directory)/'data'
        config=base/'diagnostics.conf';config.write_text('enabled=1\nbudget_kib=4096\nretained_boots=4\nflush_seconds=1\nsample_seconds=1\nflight_enabled=1\nflight_capacity=256\n')
        tool=dump
        if prefix:
            tool=base/'dump-arm';tool.write_text('#!/bin/sh\nexec '+shlex.join(prefix+[str(dump)])+' "$@"\n');tool.chmod(0o755)
        (base/'fixture').write_bytes(b'\0\0\0\1\x65'+b'x'*64)
        service_config=base/'camera.conf';service_config.write_text(f'rtsp_port={port()}\nfps=30\nwatchdog=0\nframe_sync=off\n')
        stderr=(base/'stderr').open('wb')
        daemon=subprocess.Popen(prefix+[str(recorder),'run','--config',str(config),'--storage',str(storage),'--runtime',str(runtime),'--dump-tool',str(tool),'--kmsg','/nonexistent-camera-flight-kmsg'],stderr=stderr)
        app=None;ctl=runtime/'control.sock';ring=runtime/'flight-recorder.bin'
        def launch(diagnostics=config):
            return subprocess.Popen(prefix+[str(service),'-c',str(service_config),'-s',str(ctl),'--fixture',str(base/'fixture'),'--diagnostics-config',str(diagnostics)],stderr=stderr)
        try:
            wait_for(lambda:(runtime/'diagnostics.event').exists())
            app=launch();wait_for(lambda:control(ctl,'status')['frames_encoded']>10)
            observed=wait_for(lambda:[x['data'] for x in records(storage) if x['kind']=='APP' and x['data'].get('frame_seq',0)>10])
            assert observed[-1]['heartbeat_mono_ns']>0 and observed[-1]['watchdog_active'] is False
            assert len(subprocess.check_output(prefix+[str(dump),'--summary',str(ring)]))<1500
            full=json.loads(subprocess.check_output(prefix+[str(dump),str(ring)]));assert full['records'] and len(full['records'])<=16
            app.terminate();assert app.wait(timeout=5)==0;app=None
            wait_for(lambda:any(x['kind']=='APP' and any(r['stage']=='APP_EXIT' and r['kind']==5 for r in x['data'].get('records',[])) for x in records(storage)))
            assert json.loads(subprocess.check_output(prefix+[str(dump),'--summary',str(ring)]))['writer_closed']
            # Genuine fatal signal on the real producer, captured by the real daemon.
            if architecture=='arm':(base/'fixture.fault').write_text('ABRT\n')
            app=launch();wait_for(lambda:control(ctl,'status')['frames_encoded']>5)
            if architecture=='host':app.send_signal(signal.SIGABRT)
            assert app.wait(timeout=5)==-signal.SIGABRT;app=None
            wait_for(lambda:any(x['kind']=='APP' and (x['data'].get('fatal') or {}).get('signal')==signal.SIGABRT for x in records(storage)))
            if architecture=='arm':
                (base/'fixture.fault').write_text('SEGV\n');app=launch()
                assert app.wait(timeout=5)==-signal.SIGSEGV;app=None
                wait_for(lambda:any(x['kind']=='APP' and (x['data'].get('fatal') or {}).get('signal')==signal.SIGSEGV and x['data']['fatal']['si_code']>0 and x['data']['fatal']['pc']>0 for x in records(storage)))
                (base/'fixture.fault').unlink()
            # Recorder, socket and flight configuration failure cannot stop capture.
            daemon.terminate();assert daemon.wait(timeout=5)==0
            config.write_text('flight_capacity=63\n')
            app=launch();before=wait_for(lambda:control(ctl,'status') if control(ctl,'status')['frames_encoded']>5 else None)['frames_encoded']
            time.sleep(.2);assert control(ctl,'status')['frames_encoded']>before and app.poll() is None
            app.terminate();assert app.wait(timeout=5)==0;app=None
            print('PASS real flight integration '+architecture+': app phases/heartbeat -> real dump -> CRC durable recorder, normal exit, fatal signal, diagnostics failure leaves capture running')
        except Exception:
            shutil.copytree(base,ROOT/'build'/('flight-joint-failed-'+architecture),dirs_exist_ok=True,ignore=lambda directory,names:[name for name in names if (Path(directory)/name).is_socket()])
            raise
        finally:
            if app and app.poll() is None:app.terminate();app.wait(timeout=5)
            if daemon.poll() is None:daemon.terminate();daemon.wait(timeout=5)
            stderr.close()


if __name__=='__main__':
    exercise('host');exercise('arm')
