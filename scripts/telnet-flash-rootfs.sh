#!/bin/sh
# SPDX-License-Identifier: MIT
# Run from a Telnet session in a RAM rescue environment or against an UNMOUNTED
# inactive UBI volume. Never erase a live root, U-Boot, environment or calibration.
# Usage: telnet-flash-rootfs.sh IMAGE.ubifs /dev/ubiN_M SHA256 [--write]
set -eu
image=${1:?UBIFS image required}
volume=${2:?explicit UBI volume required}
expected=${3:?expected SHA256 required}
mode=${4:-}
case "$volume" in /dev/ubi[0-9]*_[0-9]*) ;; *) echo 'explicit /dev/ubiN_M required' >&2; exit 2;; esac
node=${volume#/dev/}
case "$node" in *[!a-z0-9_]*) exit 2;; esac
ubi=${node%_*}
index=${node#*_}
case "${ubi#ubi}:$index" in *[!0-9:]*) exit 2;; esac
[ "$mode" = '' ] || [ "$mode" = --write ] || exit 2
[ "$(id -u)" = 0 ] || { echo 'root required' >&2; exit 1; }
[ -c "$volume" ] || { echo 'target is not a UBI volume character device' >&2; exit 1; }
sys="/sys/class/ubi/$node"
[ -d "$sys" ] || { echo 'UBI sysfs metadata unavailable' >&2; exit 1; }
name=$(cat "$sys/name")
if awk -v dev="$volume" -v alias="$ubi:$name" -v block="/dev/ubiblock${ubi#ubi}_$index" '
    $1==dev || $1==alias || $1==block {busy=1} END {exit !busy}' /proc/mounts; then
    echo 'REFUSED: volume is mounted; live rootfs must never be overwritten' >&2
    exit 1
fi
# Refuse aliases in the root command line even if a mount listing uses rootfs.
if tr ' ' '\n' < /proc/cmdline | awk -v dev="root=$volume" -v alias="root=$ubi:$name" '$0==dev||$0==alias{found=1} END{exit !found}'; then
    root_type=$(awk '$2=="/"{print $3}' /proc/mounts)
    case "$root_type" in tmpfs|ramfs|rootfs) ;; *) echo 'REFUSED: target is the active boot root' >&2; exit 1;; esac
fi
leb=$(cat "$sys/usable_eb_size")
count=$(cat "$sys/reserved_ebs")
mtd=$(cat "/sys/class/ubi/$ubi/mtd_num")
page=$(cat "/sys/class/mtd/mtd$mtd/writesize")
erase=$(cat "/sys/class/mtd/mtd$mtd/erasesize")
flash=$(cat "/sys/class/mtd/mtd$mtd/size")
[ "$page" = 2048 ] && [ "$erase" = 131072 ] && [ "$leb" = 126976 ] || { echo 'NAND geometry mismatch' >&2; exit 1; }
[ "$flash" -le 134217728 ] || { echo 'target is outside this flash profile' >&2; exit 1; }
bytes=$(wc -c < "$image")
[ "$bytes" -gt 0 ] && [ "$bytes" -le $((leb*count)) ] && [ "$bytes" -le 134217728 ] || { echo 'image exceeds target volume' >&2; exit 1; }
[ $((bytes%leb)) = 0 ] || { echo 'UBIFS image must be LEB aligned' >&2; exit 1; }
magic=$(od -An -tx4 -N4 "$image" | tr -d ' \n')
[ "$magic" = 06101831 ] || { echo 'expected UBIFS volume content, not UBI/JFFS2/full-flash image' >&2; exit 1; }
actual=$(sha256sum "$image" | awk '{print $1}')
[ "$actual" = "$expected" ] || { echo 'SHA256 mismatch' >&2; exit 1; }
command -v ubiupdatevol >/dev/null || { echo 'ubiupdatevol missing' >&2; exit 1; }
echo "Target: $volume ($name), capacity: $((leb*count)) bytes, image: $bytes bytes, SHA256: $actual"
if [ "$mode" != --write ]; then
    echo 'Validated only. Add --write to program this explicit unmounted volume.'
    exit 0
fi
ubiupdatevol "$volume" "$image"
sync
blocks=$(((bytes+leb-1)/leb))
readback=$(dd if="$volume" bs="$leb" count="$blocks" 2>/dev/null | sha256sum | awk '{print $1}')
[ "$readback" = "$expected" ] || { echo 'programmed volume readback SHA256 mismatch' >&2; exit 1; }
echo 'Volume programmed. Boot parameters and factory configuration were not changed.'
echo 'Reboot/slot selection requires the verified board recovery procedure.'
