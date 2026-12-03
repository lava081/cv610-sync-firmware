#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
variant=normal
early_initramfs=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --rt) [ "$variant" = normal ] || exit 2; variant=rt; shift ;;
        --early-initramfs) [ "$#" -ge 2 ] && [ -z "$early_initramfs" ] || exit 2; early_initramfs=$(realpath "$2"); test -f "$early_initramfs"; shift 2 ;;
        *) echo 'Usage: build-kernel.sh [--rt] [--early-initramfs FILE.cpio]' >&2; exit 2 ;;
    esac
done
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export ARCH=arm
export CROSS_COMPILE="${CROSS_COMPILE:-$PWD/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
export SOURCE_DATE_EPOCH=1796227200
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=cv610 KBUILD_BUILD_TIMESTAMP='2026-12-03 00:00:00 UTC'
# An explicitly set empty LOCALVERSION disables setlocalversion's dirty '+'
# fallback; CONFIG_LOCALVERSION_AUTO is disabled by the common fragment too.
export LOCALVERSION=
export KBUILD_BUILD_VERSION=1
source_dir="$PWD/third_party/linux-cv610"
output_dir="$PWD/build/kernel-built"
[ "$variant" != rt ] || output_dir="$PWD/build/kernel-rt"
if [ -n "$early_initramfs" ]; then
    output_dir="$PWD/build/kernel-early"
    [ "$variant" != rt ] || output_dir="$PWD/build/kernel-rt-early"
fi
mkdir -p build
# Both variants use the BSP's in-tree generated-header convention.
exec 9>build/kernel-build.lock
flock 9
test -f "$source_dir/Makefile" || { echo 'Run scripts/fetch-deps.py --kernel first' >&2; exit 1; }
git -C "$source_dir" diff --exit-code HEAD >/dev/null || {
    echo 'Kernel input has unexpected tracked modifications' >&2
    exit 1
}
applied_patches=()
cleanup_patches() {
    local result=$? patch_index
    trap - EXIT
    for ((patch_index=${#applied_patches[@]}-1; patch_index>=0; patch_index--)); do
        git -C "$source_dir" apply --reverse "${applied_patches[patch_index]}" || result=1
    done
    exit "$result"
}
trap cleanup_patches EXIT
patch_dirs=("$PWD/board/hi3516cv610/patches/linux")
config_fragments=("$PWD/configs/kernel.fragment")
if [ "$variant" = rt ]; then
    patch_dirs+=("$PWD/board/hi3516cv610/patches/linux-rt")
    config_fragments+=("$PWD/configs/kernel-rt.fragment")
fi
if [ -n "$early_initramfs" ]; then
    python3 - "$early_initramfs" "$PWD/build/kernel-early.fragment" <<'PYCONFIG'
import hashlib,json,pathlib,sys
archive=pathlib.Path(sys.argv[1]);receipt=json.loads((archive.parent/'initramfs-identity.json').read_text())
if hashlib.sha256(archive.read_bytes()).hexdigest()!=receipt['cpio_sha256']:raise SystemExit('Early initramfs receipt differs from archive')
pathlib.Path(sys.argv[2]).write_text('CONFIG_BLK_DEV_INITRD=y\nCONFIG_INITRAMFS_SOURCE='+json.dumps(str(archive))+'\nCONFIG_INITRAMFS_COMPRESSION_GZIP=y\nCONFIG_RD_GZIP=y\n')
PYCONFIG
    config_fragments+=("$PWD/build/kernel-early.fragment")
fi
for patch_dir in "${patch_dirs[@]}"; do
    for patch in "$patch_dir"/*.patch; do
        [ -f "$patch" ] || continue
        git -C "$source_dir" apply --check "$patch"
        git -C "$source_dir" apply "$patch"
        applied_patches+=("$patch")
    done
done
# Vendor DTS files include generated/autoconf.h relative to the source tree.
# Build in the ignored dependency checkout to preserve that BSP convention.
make -C "$source_dir" hi3516cv610_defconfig
"$source_dir/scripts/kconfig/merge_config.sh" -m -O "$source_dir" "$source_dir/.config" "${config_fragments[@]}"
make -C "$source_dir" olddefconfig
if [ "$variant" = rt ] && ! grep -q '^CONFIG_PREEMPT_RT=y$' "$source_dir/.config"; then
    echo 'RT configuration was not selected; refusing to label the result RT' >&2
    exit 1
fi
make -C "$source_dir" -j"${JOBS:-8}" zImage dtbs
mkdir -p "$output_dir/arch/arm/boot/dts"
for patch in "${applied_patches[@]}"; do
    (cd "$(dirname "$patch")" && sha256sum "$(basename "$patch")")
done > "$output_dir/kernel-patches.SHA256SUMS"
cp "$source_dir/.config" "$output_dir/.config"
if [ -n "$early_initramfs" ]; then
    cp "$(dirname "$early_initramfs")/initramfs-identity.json" "$output_dir/initramfs-identity.json"
    cp "$(dirname "$early_initramfs")/rescue-busybox.config" "$output_dir/rescue-busybox.config"
    cp "$early_initramfs" "$output_dir/initramfs.cpio"
    chmod 600 "$output_dir/initramfs.cpio"
fi
cp "$source_dir/vmlinux" "$source_dir/System.map" "$output_dir/"
cp "$source_dir/vmlinux.symvers" "$output_dir/vmlinux.symvers"
cp "$source_dir/vmlinux.symvers" "$output_dir/Module.symvers"
cp "$source_dir/arch/arm/boot/zImage" "$output_dir/arch/arm/boot/"
cp "$source_dir/arch/arm/boot/dts/hi3516cv610-demb.dtb" "$output_dir/arch/arm/boot/dts/"
cp board/hi3516cv610/kernel.its "$output_dir/kernel.its"
git -C "$source_dir" rev-parse HEAD > "$output_dir/kernel-base-commit"
if [ "$variant" = rt ]; then
    sed -i 's/CV610 Linux kernel/CV610 PREEMPT_RT kernel/' "$output_dir/kernel.its"
    mkdir -p "$output_dir/kernel-patches"
    for patch in "${applied_patches[@]}"; do cp "$patch" "$output_dir/kernel-patches/"; done
fi
(cd "$output_dir" && mkimage -f kernel.its uImage)
expected_release=$(make -s -C "$source_dir" kernelrelease)
abi_args=(--kernel "$output_dir/uImage" --output-dir "$output_dir" --expect-release "$expected_release")
if [ "$variant" = normal ]; then
    # Fail instead of modifying factory module strings or forcing their load.
    abi_args+=(--factory-modules "$PWD/rootfs/komod" --module-list "$PWD/board/hi3516cv610/modules.list")
fi
python3 scripts/kernel_abi.py "${abi_args[@]}"

if [ -n "$early_initramfs" ]; then
    python3 scripts/verify-early-initramfs.py --kernel "$output_dir/uImage" --receipt "$output_dir/initramfs-identity.json" --output "$output_dir/initramfs-fit-verification.json"
fi
