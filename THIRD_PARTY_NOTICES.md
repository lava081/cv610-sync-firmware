# Third-party notices

## Project scope

Original project work is MIT, copyright (c) 2026 cam contributors. The standard
license is in [MIT.txt](LICENSES/MIT.txt), with file and patch scopes in the
[license index](LICENSES/README.md). The RTSP/RTP/RTCP implementation in `src/`
is original project work. Third-party copyright notices and file-specific
licenses remain applicable to patches and external build inputs.

The source repository contains integration code and patches. External SDKs,
firmware, modules, toolchains and their source trees are fetched or supplied
separately. The project MIT license does not relicense those inputs.

## Linux and PREEMPT_RT patches

The Linux baseline is [OpenIPC/linux](https://github.com/OpenIPC/linux/tree/ba535e31a88eba1fca8907cd1735031d84fae688),
commit `ba535e31a88eba1fca8907cd1735031d84fae688`. The hleth timestamp and FMC
Flash identification patches are GPL-2.0-only Linux-derived changes by
lava081 and project contributors.

The CV610 RT patch adapts the kernel.org
[5.10.221-rt113 patch](https://cdn.kernel.org/pub/linux/kernel/projects/rt/5.10/older/patch-5.10.221-rt113.patch.xz)
to that baseline. Its header preserves upstream URL and input hashes. Linux
and PREEMPT_RT contributions retain their upstream authorship and per-file
notices. [GPL-2.0-only](LICENSES/GPL-2.0-only.txt) is supplied in full. UAPI
exceptions apply only where declared by the corresponding upstream files.

## RT media modules

The RT firmware uses media modules rebuilt from
[OpenIPC/openhisilicon](https://github.com/OpenIPC/openhisilicon/tree/9a71ac607d7f05d5486057887c3082a4b3c3fbfc),
commit `9a71ac607d7f05d5486057887c3082a4b3c3fbfc`, CV6xx generation,
`HI3516CV610_MPP_V1.0.2.0 B051 Release`.

That revision's root LICENSE contains GPL version 3 and its README declares
kernel modules GPL v3. The local public-spinlock-header patch modifies
`kernel/osal/hi3516cv6xx/osal_device.c` and `osal_rwlock.c`. Both source files
carry `Copyright (c), 2001-2025, Shenshu Tech. Co., Ltd.`. The patch is supplied
under GPL-3.0-only with [the full license](LICENSES/GPL-3.0-only.txt). The
source archive preserves the upstream copyright headers, license and README.

CV6xx also contains vendor media core objects and wrappers with `Proprietary`
module tags. Those tags are recorded as module metadata and do not replace
license grants. The upstream GPLv3 declaration does not establish a separate
redistribution grant for proprietary payloads. Combining GPL-3.0-only
components with GPL-2.0-only kernel code requires compatible permissions for
the actual components. These upstream declarations and payload permissions
remain separate from the MIT project code and the fact that a module builds
or runs. This repository supplies no additional vendor permissions.

## Other external components

Versions and source locations are pinned by build configuration and
`configs/dependencies.lock.json`. The following is a component index. The
exact release's license texts and file notices govern each component.

| Component | Source and license information |
| --- | --- |
| Buildroot | https://buildroot.org/ — GPL-2.0-or-later build system, packages have independent licenses |
| BusyBox | https://www.busybox.net/ — GPL-2.0, including bundled bzip2 notices |
| LinuxPTP | https://github.com/richardcochran/linuxptp — GPL-2.0-or-later, separate executables |
| ethtool, mtd-utils | Linux networking and MTD tools, GPL-2.0 family, separate executables with release-specific notices |
| Dropbear | https://matt.ucc.asn.au/dropbear/ — MIT/BSD and bundled third-party notices |
| iperf3 | https://github.com/esnet/iperf — BSD/MIT component notices |
| libpcap, tcpdump | https://www.tcpdump.org/ — BSD-3-Clause |
| CV610 SDK sample | https://gitee.com/e-hi3516cv610/Hi3516CV610_SDK_V1.0.2.1_MPP_Sample — commit `c31f40f5ef34aa188b9ae00bb52f3d7d9bd3d9d9`, root Apache-2.0, individual source and binary files retain their own notices and terms |
| Vendor MPP/ISP/Sensor libraries, core objects and modules | External vendor materials under their applicable terms. The SDK repository's root license does not by itself establish the license of each binary. |
| External toolchain and runtime | Supplied component licenses, including musl, GCC runtime exceptions and accompanying source/license materials |

## Package materials

`scripts/build-system.sh legal-info` collects effective package license texts,
source archives, patches, manifests and Buildroot configuration. The firmware
packager retains that directory when present, Buildroot source, effective
BusyBox configurations, Linux inputs and patches, RT media source inventory,
and the SDK repository license. RT media bundles retain the upstream LICENSE
and matching source archive. Project license texts and this notice accompany
both firmware and application archives.

For redistribution, supply the notices, source and build materials required
by each applicable license, together with any vendor permissions covering
binary payloads. Generated inventories record the selected build inputs and
do not change their licenses.
