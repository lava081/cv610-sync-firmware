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
vol_type=$(cat "$sys/type")
[ "$vol_type" = dynamic ] || [ "$vol_type" = static ] || { echo 'UBIFS requires a dynamic or static UBI volume' >&2; exit 1; }
[ ! -e "/sys/class/block/ubiblock${ubi#ubi}_$index" ] || { echo 'REFUSED: target has a UBI block mapping' >&2; exit 1; }
case "$name" in *[!a-zA-Z0-9_.-]*|'') echo 'volume name cannot be safely matched to mount aliases' >&2; exit 1;; esac
if awk -v dev="$volume" -v node="$node" -v alias="$ubi:$name" -v alias_dev="/dev/$ubi:$name" -v block="/dev/ubiblock${ubi#ubi}_$index" '
    $1==dev || $1==node || $1==alias || $1==alias_dev || $1==block {busy=1}
    $3=="ubifs" && $1 !~ /^(\/dev\/)?ubi[0-9]+(_[0-9]+|:[A-Za-z0-9_.-]+)$/ {busy=1}
    END {exit !busy}' /proc/mounts; then
    echo 'REFUSED: volume is mounted; live rootfs must never be overwritten' >&2
    exit 1
fi
# Refuse aliases in the root command line even if a mount listing uses rootfs.
root_type=$(awk '$2=="/"{print $3}' /proc/mounts)
[ -n "$root_type" ] || { echo 'REFUSED: root mount information unavailable' >&2; exit 1; }
if tr ' ' '\n' < /proc/cmdline | awk -v dev="root=$volume" -v node="root=$node" -v alias="root=$ubi:$name" -v alias_dev="root=/dev/$ubi:$name" -v block="root=/dev/ubiblock${ubi#ubi}_$index" '$0==dev||$0==node||$0==alias||$0==alias_dev||$0==block{found=1} END{exit !found}'; then
    case "$root_type" in tmpfs|ramfs|rootfs) ;; *) echo 'REFUSED: target is the active boot root' >&2; exit 1;; esac
fi
leb=$(cat "$sys/usable_eb_size")
count=$(cat "$sys/reserved_ebs")
mtd=$(cat "/sys/class/ubi/$ubi/mtd_num")
case "$mtd" in *[!0-9]*|'') exit 1;; esac
page=$(cat "/sys/class/mtd/mtd$mtd/writesize")
erase=$(cat "/sys/class/mtd/mtd$mtd/erasesize")
flash=$(cat "/sys/class/mtd/mtd$mtd/size")
minimum=$(cat "/sys/class/ubi/$ubi/min_io_size")
type=$(cat "/sys/class/mtd/mtd$mtd/type")
case "$type" in nand|mlc-nand) ;; *) echo 'target MTD is not NAND' >&2; exit 1;; esac
case "$page:$erase:$flash:$leb:$count:$minimum" in *[!0-9:]*) echo 'invalid sysfs geometry' >&2; exit 1;; esac
[ "$page" -gt 0 ] && [ "$minimum" -ge "$page" ] && [ "$erase" -gt "$leb" ] &&
    [ "$leb" -gt 0 ] && [ "$count" -gt 0 ] && [ "$flash" -le 134217728 ] &&
    [ $((erase%minimum)) = 0 ] && [ $((leb%minimum)) = 0 ] &&
    [ $((leb*count)) -le "$flash" ] || { echo 'invalid target NAND/UBI geometry or capacity' >&2; exit 1; }
bytes=$(wc -c < "$image")
[ "$bytes" -gt 0 ] && [ "$bytes" -le $((leb*count)) ] && [ "$bytes" -le 134217728 ] || { echo 'image exceeds target volume' >&2; exit 1; }
[ $((bytes%leb)) = 0 ] || { echo 'UBIFS image must be LEB aligned' >&2; exit 1; }
magic=$(dd if="$image" bs=4 count=1 2>/dev/null | od -x | awk 'NR==1{print $2 $3}')
[ "$magic" = 18310610 ] || { echo 'expected UBIFS volume content, not UBI/JFFS2/full-flash image' >&2; exit 1; }
[ "$(dd if="$image" bs=1 skip=20 count=1 2>/dev/null | od -b | awk 'NR==1{print $2}')" = 006 ] || { echo 'expected UBIFS superblock node' >&2; exit 1; }
# UBIFS superblock is little-endian on this ARM platform. Compare the image's
# own geometry, rather than accepting/rejecting a manufacturer/model name.
set -- $(dd if="$image" bs=1 skip=32 count=16 2>/dev/null | od -i | awk 'NR==1{for(i=2;i<=NF;i++)print $i}')
[ "$#" = 4 ] || { echo 'truncated UBIFS superblock' >&2; exit 1; }
if [ "$vol_type" = static ]; then
    [ "$1" = "$minimum" ] && [ "$2" = "$leb" ] && [ "$3" -gt 0 ] &&
        [ "$3" = "$4" ] && [ "$3" -le "$count" ] && [ "$bytes" = $((leb*$3)) ] || {
        echo 'static UBI volume requires immutable UBIFS (leb_count == max_leb_count <= reserved_ebs)' >&2
        exit 1
    }
else
    [ "$1" = "$minimum" ] && [ "$2" = "$leb" ] && [ "$3" -gt 0 ] &&
        [ "$3" -le "$count" ] && [ "$count" -le "$4" ] && [ "$bytes" = $((leb*$3)) ] || {
        echo 'UBIFS image geometry/volume range differs from current MTD/UBI; regenerate the image from a fresh probe' >&2
        exit 1
    }
fi
actual=$(sha256sum "$image" | awk '{print $1}')
[ "$actual" = "$expected" ] || { echo 'SHA256 mismatch' >&2; exit 1; }
command -v ubiupdatevol >/dev/null || { echo 'ubiupdatevol missing' >&2; exit 1; }
echo "Target: $volume ($name), MTD: mtd$mtd, page: $page, erase: $erase, min I/O: $minimum, LEB: $leb"
echo "Capacity: $((leb*count)) bytes, image: $bytes bytes, SHA256: $actual; OOB/ECC handled by the target NAND driver"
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
