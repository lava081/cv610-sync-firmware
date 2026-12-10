#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
project_dir=$PWD
source_dir="$project_dir/build/rescue-busybox-source"
archive="$project_dir/third_party/buildroot-2025.02.9/dl/busybox/busybox-1.37.0.tar.bz2"
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export SOURCE_DATE_EPOCH=1796227200
cross="${CROSS_COMPILE:-$project_dir/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
test -f "$archive" || { echo 'Build the system first to fetch the pinned BusyBox source' >&2; exit 1; }
printf '%s  %s\n' '3311dff32e746499f4df0d5df04d7eb396382d7e108bb9250e7b519b837043a4' "$archive" | sha256sum -c -
if [ ! -f "$source_dir/Makefile" ]; then
    mkdir -p "$source_dir"
    tar -xf "$archive" -C "$source_dir" --strip-components=1
fi
make -C "$source_dir" ARCH=arm CROSS_COMPILE="$cross" allnoconfig > "$project_dir/build/rescue-busybox-config.log"
python3 - "$source_dir/.config" "$project_dir/configs/rescue_busybox.fragment" <<'PY'
from pathlib import Path
import re, sys
path=Path(sys.argv[1]); data=path.read_text()
for line in Path(sys.argv[2]).read_text().splitlines():
    if not line.startswith('CONFIG_'): continue
    key=line.split('=',1)[0]
    pattern=r'(?m)^(?:'+re.escape(key)+r'=.*|# '+re.escape(key)+r' is not set)$'
    data=re.sub(pattern,line,data) if re.search(pattern,data) else data+'\n'+line+'\n'
path.write_text(data)
PY
make -C "$source_dir" ARCH=arm CROSS_COMPILE="$cross" oldconfig < /dev/null >> "$project_dir/build/rescue-busybox-config.log"
make -C "$source_dir" ARCH=arm CROSS_COMPILE="$cross" -j"${JOBS:-8}" busybox
mkdir -p "$project_dir/build/rescue-busybox"
"${cross}strip" -o "$project_dir/build/rescue-busybox/busybox" "$source_dir/busybox"
cp "$source_dir/.config" "$project_dir/build/rescue-busybox/effective.config"
if "${cross}readelf" -l "$project_dir/build/rescue-busybox/busybox" | grep -q INTERP; then
    echo 'RAM rescue BusyBox must have no dynamic interpreter' >&2
    exit 1
fi
qemu-arm "$project_dir/build/rescue-busybox/busybox" --list > "$project_dir/build/rescue-busybox/applets.txt"
for applet in init telnetd login sh sha256sum mount umount pivot_root switch_root base64 chroot ubimkvol ubirmvol ubirsvol ubirename ubiupdatevol; do
    grep -qx "$applet" "$project_dir/build/rescue-busybox/applets.txt" || { echo "missing rescue applet: $applet" >&2; exit 1; }
done
python3 - "$project_dir" <<'PY'
import hashlib, json, sys
from pathlib import Path
root=Path(sys.argv[1]); out=root/'build/rescue-busybox'
paths={'busybox':'build/rescue-busybox/busybox',
       'effective_config':'build/rescue-busybox/effective.config',
       'source_archive':'third_party/buildroot-2025.02.9/dl/busybox/busybox-1.37.0.tar.bz2',
       'config_fragment':'configs/rescue_busybox.fragment'}
receipt={'busybox_version':'1.37.0','architecture':'arm-linux-musleabi',
         'static_no_interpreter':True,'files':{k:{'path':v,'bytes':(root/v).stat().st_size,
         'sha256':hashlib.sha256((root/v).read_bytes()).hexdigest()} for k,v in paths.items()}}
(out/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
PY
ls -l "$project_dir/build/rescue-busybox/busybox"
