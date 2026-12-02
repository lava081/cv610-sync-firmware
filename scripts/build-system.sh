#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
export CAM_TOOLCHAIN="${CAM_TOOLCHAIN:-$PWD/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc}"
export CAM_PROJECT="$PWD"
export SOURCE_DATE_EPOCH=1796227200
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
BR="$PWD/third_party/buildroot-2025.02.9"
test -f "$BR/Makefile" || { echo 'Run scripts/fetch-deps.py first' >&2; exit 1; }
mkdir -p build/system
make -C "$BR" O="$PWD/build/system" BR2_DEFCONFIG="$PWD/configs/cv610_defconfig" defconfig
make -C "$BR" O="$PWD/build/system" -j"${JOBS:-8}" "$@"
