#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
early_initramfs=${EARLY_INITRAMFS:-$PWD/build/early-initramfs/initramfs.cpio}
factory_fit=${FACTORY_KERNEL_FIT:-}
board_dtb=${BOARD_DTB:-}
output_dir="$PWD/build/kernel-rt-built"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --early-initramfs) [ "$#" -ge 2 ] || exit 2; early_initramfs=$2; shift 2 ;;
        --factory-fit) [ "$#" -ge 2 ] || exit 2; factory_fit=$2; shift 2 ;;
        --board-dtb) [ "$#" -ge 2 ] || exit 2; board_dtb=$2; shift 2 ;;
        --output-dir) [ "$#" -ge 2 ] || exit 2; output_dir=$2; shift 2 ;;
        *) echo 'Usage: build-kernel.sh (--board-dtb FILE | --factory-fit FILE) [--early-initramfs FILE.cpio] [--output-dir DIR]' >&2; exit 2 ;;
    esac
done
if [ -n "$board_dtb" ] && [ -n "$factory_fit" ]; then
    echo 'Specify only one of --board-dtb or --factory-fit' >&2; exit 2
fi
if [ -n "$board_dtb" ]; then
    [ -f "$board_dtb" ] || { echo 'Board DTB file not found (--board-dtb or BOARD_DTB)' >&2; exit 2; }
    board_dtb=$(realpath "$board_dtb")
elif [ -n "$factory_fit" ]; then
    [ -f "$factory_fit" ] || { echo 'A private factory FIT is required (--factory-fit or FACTORY_KERNEL_FIT)' >&2; exit 2; }
    factory_fit=$(realpath "$factory_fit")
else
    echo 'A board DTB (--board-dtb / BOARD_DTB) or factory FIT (--factory-fit / FACTORY_KERNEL_FIT) is required' >&2; exit 2
fi
[ -f "$early_initramfs" ] || { echo 'Build the authenticated early initramfs first' >&2; exit 2; }
early_initramfs=$(realpath "$early_initramfs")
output_dir=$(realpath -m "$output_dir")
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export ARCH=arm LOCALVERSION= KBUILD_BUILD_VERSION=1
export CROSS_COMPILE="${CROSS_COMPILE:-$PWD/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
export SOURCE_DATE_EPOCH=1796227200
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=cv610 KBUILD_BUILD_TIMESTAMP='2026-12-03 00:00:00 UTC'
source_dir="$PWD/third_party/linux-cv610"
mkdir -p build
exec 9>build/kernel-build.lock
flock 9
test -f "$source_dir/Makefile" || { echo 'Run python3 scripts/fetch-deps.py --kernel first' >&2; exit 1; }
git -C "$source_dir" diff --exit-code HEAD >/dev/null || { echo 'Kernel input has unexpected tracked modifications' >&2; exit 1; }
expected_base=$(python3 -c 'import json;print(next(x["commit"] for x in json.load(open("configs/dependencies.lock.json"))["git"] if x["directory"]=="linux-cv610"))')
[ "$(git -C "$source_dir" rev-parse HEAD)" = "$expected_base" ] || { echo 'Kernel base differs from the dependency lock' >&2; exit 1; }
python3 - "$early_initramfs" "$factory_fit" "$board_dtb" "$PWD/build/kernel-rescue.fragment" <<'PYCONFIG'
import hashlib,importlib.util,json,pathlib,sys
sys.path.insert(0,'scripts')
spec=importlib.util.spec_from_file_location('board_kernel','scripts/repack-board-kernel.py');board=importlib.util.module_from_spec(spec);spec.loader.exec_module(board)
if sys.argv[3]:
    if 'hisilicon,hi3516cv610' not in board.prop(pathlib.Path(sys.argv[3]),'/','compatible').split():
        raise SystemExit('Board DTB does not identify Hi3516CV610')
else:
    board.fit_layout(pathlib.Path(sys.argv[2]))
archive=pathlib.Path(sys.argv[1]);receipt=json.loads((archive.parent/'initramfs-identity.json').read_text())
if hashlib.sha256(archive.read_bytes()).hexdigest()!=receipt['cpio_sha256']:raise SystemExit('Early initramfs receipt differs from archive')
pathlib.Path(sys.argv[4]).write_text('CONFIG_INITRAMFS_SOURCE='+json.dumps(str(archive))+'\n')
PYCONFIG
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
for patch_dir in "$PWD/board/hi3516cv610/patches/linux" "$PWD/board/hi3516cv610/patches/linux-rt"; do
    for patch in "$patch_dir"/*.patch; do
        [ -f "$patch" ] || continue
        git -C "$source_dir" apply --check "$patch"
        git -C "$source_dir" apply "$patch"
        applied_patches+=("$patch")
    done
done
make -C "$source_dir" hi3516cv610_defconfig
"$source_dir/scripts/kconfig/merge_config.sh" -m -O "$source_dir" "$source_dir/.config" "$PWD/configs/kernel-rt.fragment" "$PWD/build/kernel-rescue.fragment"
make -C "$source_dir" olddefconfig
grep -q '^CONFIG_PREEMPT_RT=y$' "$source_dir/.config" || { echo 'PREEMPT_RT was not selected' >&2; exit 1; }
make -C "$source_dir" -j"${JOBS:-8}" zImage dtbs
mkdir -p "$output_dir/arch/arm/boot/dts" "$output_dir/kernel-patches"
for patch in "${applied_patches[@]}"; do
    (cd "$(dirname "$patch")" && sha256sum "$(basename "$patch")")
    cp "$patch" "$output_dir/kernel-patches/"
done > "$output_dir/kernel-patches.SHA256SUMS"
cp "$source_dir/.config" "$source_dir/vmlinux" "$source_dir/System.map" "$output_dir/"
cp "$source_dir/vmlinux.symvers" "$output_dir/vmlinux.symvers"
cp "$source_dir/vmlinux.symvers" "$output_dir/Module.symvers"
cp "$source_dir/arch/arm/boot/zImage" "$output_dir/arch/arm/boot/"
cp "$(dirname "$early_initramfs")/initramfs-identity.json" "$(dirname "$early_initramfs")/rescue-busybox.config" "$output_dir/"
cp "$early_initramfs" "$output_dir/initramfs.cpio"
chmod 600 "$output_dir/initramfs.cpio"
git -C "$source_dir" rev-parse HEAD > "$output_dir/kernel-base-commit"
python3 - "$factory_fit" "$board_dtb" "$output_dir" <<'PYBOARD'
import importlib.util,json,pathlib,shutil,subprocess,sys
sys.path.insert(0,'scripts')
spec=importlib.util.spec_from_file_location('board_kernel','scripts/repack-board-kernel.py');board=importlib.util.module_from_spec(spec);spec.loader.exec_module(board)
factory_arg,board_dtb_arg,out_arg=sys.argv[1:4]
out=pathlib.Path(out_arg);dtb=out/'arch/arm/boot/dts/hi3516cv610-demb.dtb'
if board_dtb_arg:
    shutil.copy2(pathlib.Path(board_dtb_arg),dtb)
    input_meta={'dtb_source':'private_board_dtb','dtb_sha256':board.sha(dtb)}
else:
    factory=pathlib.Path(factory_arg)
    board.run('dumpimage','-T','flat_dt','-p','0','-o',dtb,factory)
    input_meta={'dtb_source':'private_factory_fit','factory_fit_sha256':board.sha(factory),'dtb_sha256':board.sha(dtb)}
if 'hisilicon,hi3516cv610' not in board.prop(dtb,'/','compatible').split():raise SystemExit('Board DTB does not identify Hi3516CV610')
appended=board.replace_appended_dtb(out/'arch/arm/boot/zImage',dtb)
input_meta['appended_dtb']=appended
(out/'kernel.its').write_text(pathlib.Path('board/hi3516cv610/kernel.its').read_text().replace('CV610 Linux kernel','CV610 PREEMPT_RT board kernel'))
(out/'factory-dtb-input.json').write_text(json.dumps(input_meta,indent=2)+'\n')
PYBOARD
(cd "$output_dir" && mkimage -f kernel.its uImage)
python3 scripts/kernel_abi.py --kernel "$output_dir/uImage" --output-dir "$output_dir" --expect-release 5.10.221-rt113
python3 - "$output_dir/kernel-identity.json" <<'PYABI'
import json,sys
if ' preempt_rt ' not in json.load(open(sys.argv[1]))['module_vermagic']:raise SystemExit('Actual kernel ABI is not PREEMPT_RT')
PYABI
python3 scripts/verify-early-initramfs.py --kernel "$output_dir/uImage" --receipt "$output_dir/initramfs-identity.json" --output "$output_dir/initramfs-fit-verification.json"

python3 - "$output_dir" <<'PYIDENTITY'
import hashlib,json,pathlib,sys
out=pathlib.Path(sys.argv[1]);sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
r={'release':(out/'kernel-release').read_text().strip(),'config_sha256':sha(out/'.config'),
   'vmlinux_sha256':sha(out/'vmlinux'),'module_symvers_sha256':sha(out/'Module.symvers'),
   'vmlinux_symvers_sha256':sha(out/'vmlinux.symvers'),'cpio_sha256':sha(out/'initramfs.cpio'),
   'base_commit':(out/'kernel-base-commit').read_text().strip()}
(out/'kernel-build-identity.json').write_text(json.dumps(r,indent=2)+'\n')
PYIDENTITY
