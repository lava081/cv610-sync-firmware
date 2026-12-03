#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise actual supervisor control flow with a sandboxed camera process."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]

def wait_for(predicate):
    end=time.monotonic()+4
    while time.monotonic()<end:
        if predicate():return
        time.sleep(.02)
    raise AssertionError('supervisor transition timed out')

with tempfile.TemporaryDirectory(prefix='supervisor-hold-',dir=ROOT/'build') as directory:
    base=Path(directory);binary=base/'bin';binary.mkdir()
    log=base/'events';hold=base/'hold';hold.touch()
    for rel in ['camera.enabled','media.ready','camera.log']:(base/rel).touch()
    (base/'ot_venc').mkdir()
    script=(ROOT/'board/hi3516cv610/overlay/usr/sbin/camera-supervise').read_text()
    replacements={'/proc/1/root/run/rescue/hold':str(hold),'/run/camera/camera.enabled':str(base/'camera.enabled'),'/run/camera/media.ready':str(base/'media.ready'),'/sys/module/ot_venc':str(base/'ot_venc'),'/tmp/log/camera.log':str(base/'camera.log'),'/tmp/log/camera.old':str(base/'camera.old')}
    for old,new in replacements.items():script=script.replace(old,new)
    supervisor=base/'supervise';supervisor.write_text(script)
    programs={
        'camera_service':f'''#!/usr/bin/env python3
import signal,time,os,resource
from pathlib import Path
p=Path({str(log)!r})
def event(s):
    with p.open('a') as f:f.write(s+'\\n')
def stop(*args):event('stop');raise SystemExit(0)
signal.signal(signal.SIGTERM,stop)
event('start')
while True:
    if Path({str(base/'crash')!r}).exists():
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
        os.kill(os.getpid(),signal.SIGSEGV)
    time.sleep(.02)
''',
        'camera_ctl':'#!/bin/sh\nexit 0\n',
        'camera-media-ready':'#!/bin/sh\nexit 0\n',
        'camera_diagnostics':f'''#!/bin/sh
printf '%s\\n' "$*" >> {str(base/'diagnostic-events')}
''',
        'logger':'#!/bin/sh\nexit 0\n',
        'sleep':'#!/bin/sh\nexec /bin/sleep 0.05\n'}
    for name,data in programs.items():path=binary/name;path.write_text(data);path.chmod(0o755)
    process=subprocess.Popen(['/bin/sh',str(supervisor)],env={**os.environ,'PATH':str(binary)+':'+os.environ['PATH']},start_new_session=True)
    def events():return log.read_text().splitlines() if log.exists() else []
    try:
        time.sleep(.25);assert not events(),'hold must prevent initial spawn'
        hold.unlink();wait_for(lambda:events().count('start')==1)
        hold.touch();wait_for(lambda:events().count('stop')==1)
        time.sleep(.25);assert events().count('start')==1,'hold must prevent automatic restart'
        hold.unlink();wait_for(lambda:events().count('start')==2)
        (base/'crash').touch()
        wait_for(lambda:'_RC_139_SIGNAL_11_REASON_EXIT' in (base/'diagnostic-events').read_text())
        (base/'crash').unlink()
        wait_for(lambda:events().count('start')>=3)
        assert '_RC_0_SIGNAL_0_REASON_HOLD' in (base/'diagnostic-events').read_text()
    finally:
        process.terminate()
        try:process.wait(timeout=3)
        except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait()
print('PASS supervisor lifecycle: hold/start/resume, graceful exit0 and actual child SIGSEGV wait139 event')
