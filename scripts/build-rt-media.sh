#!/bin/bash
# SPDX-License-Identifier: MIT
# Build and audit private RT media modules. Never accesses a target device.
set -euo pipefail
cd "$(dirname "$0")/.."
project=$PWD
work="$project/build/rt-media"
source_root="${RT_MEDIA_SOURCE:-$work/openhisilicon}"
kernel_root="${RT_KERNEL_ROOT:-$work/kernel}"
output="${RT_MEDIA_OUTPUT:-$project/build/rt-media-output}"
base_kernel="${RT_BASE_KERNEL_DIR:-$project/build/kernel-rt-built}"
pin=9a71ac607d7f05d5486057887c3082a4b3c3fbfc
export ARCH=arm LOCALVERSION= KBUILD_BUILD_VERSION=1
export CROSS_COMPILE="${CROSS_COMPILE:-$project/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
export SOURCE_DATE_EPOCH=1796227200
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=cv610 KBUILD_BUILD_TIMESTAMP='2026-12-03 00:00:00 UTC'
for directory in "$source_root" "$kernel_root" "$output" "$base_kernel"; do
    [[ "$directory" = /* ]] || { echo 'RT build directory overrides must be absolute' >&2; exit 2; }
done
mkdir -p "$work"
exec 9>"$work/build.lock"
flock 9
# Vendor inputs stay in the ignored private checkout, outside the public source.
if [ ! -e "$source_root/.git" ]; then
    git -c http.version=HTTP/1.1 clone --depth 1 --filter=blob:none --sparse https://github.com/OpenIPC/openhisilicon.git "$source_root"
fi
if [ "$(git -C "$source_root" rev-parse HEAD)" != "$pin" ]; then
    git -C "$source_root" diff --quiet || { echo 'Unexpected media source edits' >&2; exit 1; }
    git -C "$source_root" fetch --depth 1 origin "$pin"
    git -C "$source_root" checkout --detach "$pin"
fi
git -C "$source_root" sparse-checkout set --no-cone '/kernel/Kbuild' '/kernel/hi3516cv6xx.kbuild' '/kernel/compat/' '/kernel/**/hi3516cv6xx/' '/LICENSE' '/README.md'
patch="$project/board/hi3516cv610/patches/rt-media/0001-use-public-spinlock-header.patch"
if git -C "$source_root" apply --check "$patch" 2>/dev/null; then
    git -C "$source_root" apply "$patch"
else
    git -C "$source_root" apply --reverse --check "$patch"
fi
# Require exactly the reviewed two-header compatibility change.
git -C "$source_root" diff --binary > "$work/media-source.diff"
cmp "$work/media-source.diff" "$patch"
# A complete authenticated RT kernel build is the source of configuration and
# effective patches. Never create a generic configuration without the rescue CPIO.
for input in .config vmlinux vmlinux.symvers Module.symvers initramfs.cpio kernel-build-identity.json kernel-patches.SHA256SUMS; do
    test -f "$base_kernel/$input" || { echo "Missing RT base kernel input: $input" >&2; exit 1; }
done
python3 - "$base_kernel" <<'PYBASE'
import pathlib,sys
sys.path.insert(0,'scripts')
from rt_variant import sha,confined
base=pathlib.Path(sys.argv[1])
for row in (base/'kernel-patches.SHA256SUMS').read_text().splitlines():
    digest,name=row.split('  ',1)
    if sha(confined(base/'kernel-patches',name)) != digest:
        raise SystemExit('RT base effective patch hash mismatch')
PYBASE
if [ ! -e "$kernel_root/.git" ]; then
    test -f third_party/linux-cv610/Makefile || { echo 'Fetch the pinned kernel dependency first' >&2; exit 1; }
    git clone --shared --no-checkout "$project/third_party/linux-cv610" "$kernel_root"
    kernel_pin=$(python3 -c 'import json; print(next(x["commit"] for x in json.load(open("configs/dependencies.lock.json"))["git"] if x["directory"] == "linux-cv610"))')
    git -C "$kernel_root" checkout --detach "$kernel_pin"
    while IFS= read -r record; do
        patch_name=${record#*  }
        git -C "$kernel_root" apply "$base_kernel/kernel-patches/$patch_name"
    done < "$base_kernel/kernel-patches.SHA256SUMS"
    cp "$base_kernel/.config" "$kernel_root/.config"
    make -C "$kernel_root" olddefconfig
fi
# An override must be an isolated, prepared full RT tree, never the normal BSP.
[ "$(realpath "$kernel_root")" != "$(realpath third_party/linux-cv610)" ] || { echo 'Refusing the shared BSP tree' >&2; exit 1; }
expected_kernel=$(python3 -c 'import json; print(next(x["commit"] for x in json.load(open("configs/dependencies.lock.json"))["git"] if x["directory"] == "linux-cv610"))')
[ "$(git -C "$kernel_root" rev-parse HEAD)" = "$expected_kernel" ] || { echo 'RT kernel base differs from dependency lock' >&2; exit 1; }
grep -qx CONFIG_PREEMPT_RT=y "$kernel_root/.config"
# Refuse a stale override before make can refresh any generated files. Its
# configuration and the exact archive it references must match the RT base.
python3 - "$kernel_root" "$base_kernel" <<'PYCONFIG'
import json,pathlib,sys
sys.path.insert(0,'scripts')
from rt_variant import sha
kernel,base=map(pathlib.Path,sys.argv[1:])
receipt=json.loads((base/'kernel-build-identity.json').read_text())
if sha(kernel/'.config') != receipt['config_sha256'] or sha(base/'.config') != receipt['config_sha256']:
    raise SystemExit('RT media kernel configuration differs from the base build')
line=next(x for x in (kernel/'.config').read_text().splitlines() if x.startswith('CONFIG_INITRAMFS_SOURCE='))
archive=pathlib.Path(json.loads(line.split('=',1)[1]))
if not archive.is_absolute(): archive=kernel/archive
if not archive.is_file() or sha(archive) != receipt['cpio_sha256'] or sha(base/'initramfs.cpio') != receipt['cpio_sha256']:
    raise SystemExit('RT media kernel initramfs differs from the base build')
PYCONFIG
make -C "$kernel_root" -j"${JOBS:-8}" vmlinux modules_prepare
release=$(make -s -C "$kernel_root" kernelrelease)
[ "$release" = 5.10.221-rt113 ] || { echo "Unexpected kernel ABI: $release" >&2; exit 1; }
modules="$source_root/kernel"
# vmlinux builds produce this authoritative export table even without in-tree modules.
if [ ! -f "$kernel_root/Module.symvers" ]; then cp "$kernel_root/vmlinux.symvers" "$kernel_root/Module.symvers"; fi
cmp "$kernel_root/Module.symvers" "$kernel_root/vmlinux.symvers"
make -C "$kernel_root" M="$modules" CHIPARCH=hi3516cv6xx -j"${JOBS:-8}" modules
python3 scripts/export-rt-media.py --source "$source_root" --kernel "$kernel_root" \
    --kernel-build-dir "$base_kernel" --output "$output"
printf 'RT media modules and verified build metadata: %s\n' "$output"
