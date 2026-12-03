#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Bounded recovery of a factory sysinit waiting across the RAM pivot.

No flash operations. Only the authenticated caller may provide a process plan.
Unknown trees are refused; PID/starttime/executable/argv are rechecked at signal.
"""
import base64
import hashlib
import re
import shlex

FIELDS = ('stat', 'cmdline', 'exe', 'cwd', 'fd10', 'fd0', 'fd1')
SNAPSHOT = r'''for p in /proc/[0-9]*; do
[ -r "$p/stat" ] && [ -L "$p/exe" ] || continue
printf '%s' "${p##*/}"
for f in stat cmdline exe cwd fd10 fd0 fd1; do
printf '|'
case "$f" in
stat|cmdline) base64 "$p/$f" 2>/dev/null | tr -d '\n';;
fd*) readlink "$p/fd/${f#fd}" 2>/dev/null | base64 | tr -d '\n';;
*) readlink "$p/$f" 2>/dev/null | base64 | tr -d '\n';;
esac
done
printf '\n'
done'''


def parse_snapshot(output):
    rows = {}
    if len(output) > 512 * 1024:
        raise RuntimeError('factory process inventory exceeds bound')
    for line in output.splitlines():
        fields = line.split('|')
        if len(fields) != len(FIELDS) + 1 or not fields[0].isdigit():
            raise RuntimeError('malformed factory process inventory')
        values = {name: base64.b64decode(value, validate=True) for name, value in zip(FIELDS, fields[1:])}
        stat = values['stat'].decode()
        suffix = stat[stat.rfind(') ') + 2:].split()
        if len(suffix) < 20:
            continue  # A process can disappear while its /proc files are read.
        pid = int(fields[0])
        if not stat.startswith(str(pid) + ' (') or pid in rows:
            raise RuntimeError('ambiguous factory process inventory')
        rows[pid] = {'pid': pid, 'ppid': int(suffix[1]), 'starttime': int(suffix[19]),
                     'state': suffix[0], 'argv': values['cmdline'].rstrip(b'\0').split(b'\0'),
                     'cmdline_sha256': hashlib.sha256(values['cmdline']).hexdigest(),
                     **{name: values[name].decode().strip() for name in FIELDS[2:]}}
    return rows


def vendor_plan(rows):
    def unique(predicate):
        matches = [row for row in rows.values() if predicate(row)]
        if len(matches) != 1:
            raise RuntimeError('unrecognized factory sysinit/video process chain; keep RAM rescue')
        return matches[0]
    init = rows.get(1)
    if not init or init['exe'] != '/oldroot/bin/busybox':
        raise RuntimeError('PID1 is not the old-root factory init')
    rcs = unique(lambda p: p['ppid'] == 1 and p['argv'] == [b'/bin/sh', b'/etc/init.d/rcS']
                 and p['exe'] == init['exe'] and p['fd10'] == '/oldroot/etc/init.d/rcS')
    script = unique(lambda p: p['ppid'] == rcs['pid'] and p['argv'] in
                    ([b'ash', b'/etc/init.d/S99rtsp.sh'], [b'/bin/sh', b'/etc/init.d/S99rtsp.sh'])
                    and p['exe'] == init['exe'] and p['fd10'] == '/oldroot/etc/init.d/S99rtsp.sh'
                    and p['cwd'] == '/oldroot/root')
    cat = unique(lambda p: p['ppid'] == script['pid'] and p['argv'] == [b'cat']
                 and p['exe'] == init['exe'] and p['cwd'] == '/oldroot/root')
    video = unique(lambda p: p['ppid'] == script['pid'] and p['argv'] == [b'./sample_venc', b'0', b'1']
                   and p['exe'] == '/oldroot/root/sample_venc' and p['cwd'] == '/oldroot/root')
    if not re.fullmatch(r'pipe:\[\d+\]', cat['fd1']) or cat['fd1'] != video['fd0']:
        raise RuntimeError('factory video pipeline endpoints are not bound')
    if ({p['pid'] for p in rows.values() if p['ppid'] == rcs['pid']} != {script['pid']} or
            {p['pid'] for p in rows.values() if p['ppid'] == script['pid']} != {cat['pid'], video['pid']} or
            any(p['ppid'] in (cat['pid'], video['pid']) for p in rows.values())):
        raise RuntimeError('unrecognized children in factory video process chain')
    for row in (cat, video):
        row['ancestors'] = [script, rcs, init]
    return [cat, video]


def signal_command(row, signal, executable_sha256, *, dry_run=False):
    if signal not in ('TERM', 'KILL') or not re.fullmatch(r'[0-9a-f]{64}', executable_sha256):
        raise ValueError('invalid bounded factory signal request')
    pid = row['pid']
    if type(pid) is not int or pid <= 1 or row['starttime'] <= 0:
        raise ValueError('refusing to signal PID1 or an invalid identity')
    q = shlex.quote
    checks = [f'[ "${{20}}" = {row["starttime"]} ]', f'[ "$2" = {row["ppid"]} ]',
              f'[ "$(readlink "$p/exe")" = {q(row["exe"])} ]',
              f'[ "${{exehash%% *}}" = {executable_sha256} ]',
              f'[ "${{cmdhash%% *}}" = {row["cmdline_sha256"]} ]']
    if row['fd10']:
        checks.append(f'[ "$(readlink "$p/fd/10")" = {q(row["fd10"])} ]')
    ancestry = ''
    for parent in row.get('ancestors', []):
        ancestry += (f'a=/proc/{parent["pid"]}; s=$(cat "$a/stat"); r=${{s##*) }}; set -- $r; '
                     f'[ "${{20}}" = {parent["starttime"]} ] && '
                     f'[ "$(readlink "$a/exe")" = {q(parent["exe"])} ] || '
                     '{ echo ANCESTOR_IDENTITY_CHANGED >&2; exit 1; }; ')
    action = 'echo GUARD_OK' if dry_run else f'kill -{signal} {pid}; echo SENT'
    return (f'p=/proc/{pid}; if [ ! -d "$p" ]; then echo GONE; else ' +
            's=$(cat "$p/stat"); r=${s##*) }; set -- $r; '
            '[ "$1" = Z ] && { echo GONE; exit 0; }; ' + ancestry +
            's=$(cat "$p/stat"); r=${s##*) }; set -- $r; '
            'exehash=$(sha256sum "$p/exe") || exit 1; '
            'cmdhash=$(sha256sum "$p/cmdline") || exit 1; ' + ' && '.join(checks) +
            ' || { echo PROCESS_IDENTITY_CHANGED >&2; exit 1; }; ' + action + '; fi')
