#!/bin/bash
# SPDX-License-Identifier: MIT
# Optional host-only experiment. Does not package a rootfs or access a board.
set -euo pipefail
cd "$(dirname "$0")/.."
project=$PWD
work="$project/build/rt-media"
source_root="${RT_MEDIA_SOURCE:-$work/openhisilicon}"
kernel_root="${RT_KERNEL_ROOT:-$work/kernel}"
output="${RT_MEDIA_OUTPUT:-$project/artifacts/cam-0.1.0-dev2/rt-drivers}"
pin=9a71ac607d7f05d5486057887c3082a4b3c3fbfc
export ARCH=arm LOCALVERSION= KBUILD_BUILD_VERSION=1
export CROSS_COMPILE="${CROSS_COMPILE:-$project/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc/bin/arm-linux-musleabi-}"
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=cv610 KBUILD_BUILD_TIMESTAMP='2026-12-03 00:00:00 UTC'
for directory in "$source_root" "$kernel_root" "$output"; do
    [[ "$directory" = /* ]] || { echo 'RT build directory overrides must be absolute' >&2; exit 2; }
done
mkdir -p "$work"
exec 9>"$work/build.lock"
flock 9
# This opt-in fetch is separate from all default firmware dependencies.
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
if [ ! -e "$kernel_root/.git" ]; then
    test -f third_party/linux-cv610/Makefile || { echo 'Fetch the pinned kernel dependency first' >&2; exit 1; }
    git clone --shared --no-checkout "$project/third_party/linux-cv610" "$kernel_root"
    kernel_pin=$(python3 -c 'import json; print(next(x["commit"] for x in json.load(open("configs/dependencies.lock.json"))["git"] if x["directory"] == "linux-cv610"))')
    git -C "$kernel_root" checkout --detach "$kernel_pin"
    for patch in "$project"/board/hi3516cv610/patches/linux/*.patch "$project"/board/hi3516cv610/patches/linux-rt/*.patch; do
        git -C "$kernel_root" apply "$patch"
    done
    make -C "$kernel_root" hi3516cv610_defconfig
    "$kernel_root/scripts/kconfig/merge_config.sh" -m -O "$kernel_root" "$kernel_root/.config" "$project/configs/kernel.fragment" "$project/configs/kernel-rt.fragment"
    make -C "$kernel_root" olddefconfig
fi
# An override must be an isolated, prepared full RT tree, never the normal BSP.
[ "$(realpath "$kernel_root")" != "$(realpath third_party/linux-cv610)" ] || { echo 'Refusing the shared BSP tree' >&2; exit 1; }
expected_kernel=$(python3 -c 'import json; print(next(x["commit"] for x in json.load(open("configs/dependencies.lock.json"))["git"] if x["directory"] == "linux-cv610"))')
[ "$(git -C "$kernel_root" rev-parse HEAD)" = "$expected_kernel" ] || { echo 'RT kernel base differs from dependency lock' >&2; exit 1; }
grep -qx CONFIG_PREEMPT_RT=y "$kernel_root/.config"
make -C "$kernel_root" -j"${JOBS:-8}" vmlinux modules_prepare
release=$(make -s -C "$kernel_root" kernelrelease)
[ "$release" = 5.10.221-rt113 ] || { echo "Unexpected kernel ABI: $release" >&2; exit 1; }
modules="$source_root/kernel"
# vmlinux builds produce this authoritative export table even without in-tree modules.
if [ ! -f "$kernel_root/Module.symvers" ]; then cp "$kernel_root/vmlinux.symvers" "$kernel_root/Module.symvers"; fi
make -C "$kernel_root" M="$modules" CHIPARCH=hi3516cv6xx -j"${JOBS:-8}" modules
mkdir -p "$output"
# The BSP defaults to permissive modpost (-w); explicitly validate without it.
(cd "$kernel_root"; sed 's/ko$/o/' "$modules/modules.order" | scripts/mod/modpost -e -i "$kernel_root/vmlinux.symvers" -o "$modules/Module.symvers.strict" -T -) > "$output/modpost-strict.log" 2>&1
printf 'strict_modpost_exit=0\n' >> "$output/modpost-strict.log"
staging="$output/staging"
mkdir -p "$staging/lib/modules/$release/extra"
cp "$modules"/*.ko "$staging/lib/modules/$release/extra/"
cp "$modules/modules.order" "$output/modules.order"
# Audit the real .ko metadata before writing an identity report.
python3 - "$modules" "$output" "$pin" "$release" "$kernel_root" <<'PY'
import hashlib,json,pathlib,subprocess,sys
src,out,pin,release,kernel=sys.argv[1:]; result=[]
for p in sorted(pathlib.Path(src).glob('*.ko')):
    abi=subprocess.check_output(['modinfo','-F','vermagic',str(p)],text=True).strip()
    if not abi.startswith(release+' SMP preempt_rt '): raise SystemExit('Unexpected module ABI: '+str(p))
    result.append({'file':p.name,'vermagic':abi,'license_tag':subprocess.check_output(['modinfo','-F','license',str(p)],text=True).strip(),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
imports={}
for p in sorted(pathlib.Path(src,'obj/hi3516cv6xx').glob('*.o')):
    syms=[line.split()[-1] for line in subprocess.check_output(['nm','-u',str(p)],text=True).splitlines()]
    imports[p.name]=syms
pathlib.Path(out,'raw-object-imports.json').write_text(json.dumps(imports,indent=2)+'\n')
pathlib.Path(out,'identity.json').write_text(json.dumps({'default':False,'host_only':True,'runtime_validated':False,'commercial_redistribution_assessment':'not_performed_by_build','upstream':'https://github.com/OpenIPC/openhisilicon','commit':pin,'kernel_release':release,'kernel_commit':subprocess.check_output(['git','-C',kernel,'rev-parse','HEAD'],text=True).strip(),'kernel_config_sha256':hashlib.sha256(pathlib.Path(kernel,'.config').read_bytes()).hexdigest(),'kernel_vmlinux_sha256':hashlib.sha256(pathlib.Path(kernel,'vmlinux').read_bytes()).hexdigest(),'kernel_exports_sha256':hashlib.sha256(pathlib.Path(kernel,'vmlinux.symvers').read_bytes()).hexdigest(),'strict_modpost':True,'modules':result},indent=2)+'\n')
pathlib.Path(out,'variant.json').write_text(json.dumps({'variant':'rt-media-experimental','default':False,'module_source':{'repository':'https://github.com/OpenIPC/openhisilicon','commit':pin,'sdk_version':'HI3516CV610_MPP_V1.0.2.0 B051'},'kernel_abi':release,'artifact_paths':{'modules':'staging/lib/modules/'+release+'/extra','dependencies':'modules.dep','identity':'identity.json','export_closure':'modpost-strict.log','source_inputs':'upstream-inputs-private.tar.gz','compatibility_patch':'0001-use-public-spinlock-header.patch'}},indent=2)+'\n')
PY
for module in "$modules"/*.ko; do printf 'extra/%s\n' "$(basename "$module")"; done > "$staging/lib/modules/$release/modules.order"
: > "$staging/lib/modules/$release/modules.builtin"
: > "$staging/lib/modules/$release/modules.builtin.modinfo"
depmod -b "$staging" -F "$kernel_root/System.map" "$release"
cp "$staging/lib/modules/$release/modules.dep" "$output/modules.dep"
cp "$kernel_root/.config" "$kernel_root/vmlinux.symvers" "$output/"
cp "$project/board/hi3516cv610/patches/rt-media/0001-use-public-spinlock-header.patch" "$source_root/LICENSE" "$output/"
# Include exactly the tracked source inputs present in this sparse checkout;
# this archive is private research, not an assertion of redistribution rights.
python3 - "$source_root" "$output" <<'PY'
import pathlib,subprocess,sys,tarfile
src=pathlib.Path(sys.argv[1]);out=pathlib.Path(sys.argv[2])
paths=subprocess.check_output(['git','-C',str(src),'ls-files','-z']).decode().split('\0')
with tarfile.open(out/'upstream-inputs-private.tar.gz','w:gz') as t:
    for p in paths:
        if p and (src/p).is_file(): t.add(src/p,arcname='openhisilicon/'+p,recursive=False)
PY
cat > "$output/RESEARCH-ONLY.txt" <<EOF2
Host-only RT driver experiment, default=false; NOT runtime validated.
OpenIPC/openhisilicon commit $pin, original SDK 1.0.2.0 B051.
Strict modpost against the real RT kernel exports passed without -w.
GPL source wrappers and proprietary raw payloads have different license tags.
Root GPLv3 does not establish commercial redistribution rights to vendor .o.
This build does not assess any commercial authorization held by its user.
Review vendor grants and GPLv3/GPL-2.0-only compatibility before distribution.
Installation and runtime validation are separate from this build.
EOF2
printf 'Host-only RT modules: %s\n' "$output"
