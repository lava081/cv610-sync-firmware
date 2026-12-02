#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export ARCH=arm
export CROSS_COMPILE="${CROSS_COMPILE:-$PWD/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
export SOURCE_DATE_EPOCH=1796227200
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=cv610 KBUILD_BUILD_TIMESTAMP='2026-12-03 00:00:00 UTC'
source_dir="$PWD/third_party/linux-cv610"
output_dir="$PWD/build/kernel-built"
test -f "$source_dir/Makefile" || { echo 'Run scripts/fetch-deps.py --kernel first' >&2; exit 1; }
# Vendor DTS files include generated/autoconf.h relative to the source tree.
# Build in the ignored dependency checkout to preserve that BSP convention.
make -C "$source_dir" hi3516cv610_defconfig
"$source_dir/scripts/kconfig/merge_config.sh" -m -O "$source_dir" "$source_dir/.config" configs/kernel.fragment
make -C "$source_dir" olddefconfig
make -C "$source_dir" -j"${JOBS:-8}" zImage dtbs
mkdir -p "$output_dir/arch/arm/boot/dts"
cp "$source_dir/.config" "$output_dir/.config"
cp "$source_dir/vmlinux" "$source_dir/System.map" "$output_dir/"
cp "$source_dir/arch/arm/boot/zImage" "$output_dir/arch/arm/boot/"
cp "$source_dir/arch/arm/boot/dts/hi3516cv610-demb.dtb" "$output_dir/arch/arm/boot/dts/"
cp board/hi3516cv610/kernel.its "$output_dir/kernel.its"
(cd "$output_dir" && mkimage -f kernel.its uImage)
