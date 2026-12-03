# Third-party dependencies

The project MIT license applies to original project code only. External components retain their own copyright and license notices. Download locations and versions are recorded by the build configuration and dependency lock.

| Component | Source / license information |
| --- | --- |
| Buildroot | https://buildroot.org/ — GPL-2.0-or-later build system; packages have independent licenses |
| Linux kernel and hleth patch | https://github.com/OpenIPC/linux — GPL-2.0; project kernel patches are GPL-2.0-only and are supplied with the matching base source and build configuration |
| BusyBox | https://www.busybox.net/ — GPL-2.0; included bzip2 code has its own notices |
| LinuxPTP | https://github.com/richardcochran/linuxptp — GPL-2.0-or-later; separate executables |
| ethtool, mtd-utils | Linux networking/MTD tools, GPL-2.0; separate executables |
| Dropbear | https://matt.ucc.asn.au/dropbear/ — MIT/BSD and bundled third-party notices |
| iperf3 | https://github.com/esnet/iperf — BSD/MIT component notices |
| libpcap, tcpdump | https://www.tcpdump.org/ — BSD-3-Clause |
| CV610 SDK sample | https://gitee.com/e-hi3516cv610/Hi3516CV610_SDK_V1.0.2.1_MPP_Sample — repository root contains Apache-2.0; preserve file notices |
| Optional OpenHi RT media experiment | [OpenIPC/openhisilicon](https://github.com/OpenIPC/openhisilicon/tree/9a71ac607d7f05d5486057887c3082a4b3c3fbfc) — root GPLv3, component notices and proprietary vendor payload tags require separate review; see [build and license boundaries](docs/rt-media.md). Not part of the default firmware build |
| Vendor MPP/ISP/Sensor binaries and kernel modules | External vendor materials, governed by the applicable vendor terms; project MIT license does not grant distribution rights |
| External toolchain runtime | Governed by the supplied toolchain components, including musl and any GCC runtime exceptions; retain matching source/license materials |

`scripts/build-system.sh legal-info` collects effective package license texts, source archives, patches, manifests and Buildroot configuration. The firmware packager also includes the Buildroot source archive and effective BusyBox configuration. Redistribution requires the applicable corresponding sources and notices; generated legal information is an aid to that work, not a replacement for each component's license.

The RTSP/RTP/RTCP implementation in `src/` is original project code under MIT.
