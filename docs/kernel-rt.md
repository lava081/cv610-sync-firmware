# RT 内核与配套驱动构建

工程仅构建固定 CV610 BSP 的 Linux `5.10.221-rt113`，使用 `CONFIG_PREEMPT_RT`、IRQ 线程化、高分辨率定时器、1000 Hz 和 idle tick 抑制。有效配置集中在 `configs/kernel-rt.fragment`；厂商 BSP defconfig 是硬件基线输入。

## 内核、设备树与维护环境

先取得锁定源码和交叉编译器，再提供私有原厂 FIT 及原厂账户目录：

```sh
python3 scripts/fetch-deps.py --kernel
bash scripts/build-rescue-busybox.sh
python3 scripts/build-early-initramfs.py \
  --accounts-dir /absolute/private-backup/rootfs/etc
bash scripts/build-kernel.sh \
  --factory-fit /absolute/private-backup/factory-kernel.bin
```

内核默认使用 `build/early-initramfs/initramfs.cpio`，可通过 `--early-initramfs` 或 `EARLY_INITRAMFS` 指定另一份已核验输入。原厂 FIT 必须通过 `--factory-fit` 或 `FACTORY_KERNEL_FIT` 提供。工具读取该 FIT 的板级 DTB，核对 SoC、加载地址和格式，处理实际存在的附加 DTB；不会用通用 DEMO 板的外围设备启停配置替代实机配置。

输出 `build/kernel-rt-built/` 包含 RT FIT、有效配置、vmlinux、真实导出表、CPIO、设备树、补丁及 SHA256 身份。构建串行保护共享 BSP，退出时恢复自身应用的源码补丁。此共享源码退出后的状态不能当作已准备好的外置模块编译树。

## 配套媒体模块与最终封装

```sh
bash scripts/build-rt-media.sh
python3 scripts/repack-board-kernel.py \
  --factory-fit /absolute/private-backup/factory-kernel.bin \
  --rt-drivers build/rt-media-output \
  --output-dir build/kernel-rt-board
```

模块构建在独立源码树中使用内核的有效配置、源码基线和补丁。`RT_BASE_KERNEL_DIR` 可指定内核输出目录；显式 `RT_KERNEL_ROOT` 必须指向仍保留全部补丁、生成头与真实导出表的匹配 RT 树。`RT_MEDIA_OUTPUT` 可配置模块输出，默认 `build/rt-media-output`，不会与最终固件目录重叠。源码与组件边界见[媒体驱动说明](rt-media.md)。

最终重封装强制提供配套驱动，校验实际模块 SHA256、完整 vermagic、内核配置、vmlinux、导出表和严格 modpost 证据，并重新检查 ELF 强符号闭包。它拒绝没有编译出 `preempt_rt` 标记的内核。版本字符串相同不能代替这些检查。

## 完整 RT 制品

```sh
python3 scripts/package-firmware.py \
  --kernel-dir build/kernel-rt-board \
  --rt-media-dir build/rt-media-output \
  --factory-root /absolute/private-backup/rootfs \
  --factory-backup-record /absolute/private-backup/rootfs.tar.gz \
  --geometry-from /absolute/private-backup/mtd-ubi-probe.json --ubi-device ubi0
```

几何必须来自目标设备，不能仅按 Flash 商品型号推断 OOB/ECC。有效配置、全部补丁、固定基线源码及构建入口应随对应制品保留；认证账户和设备派生输入单独私有保存。内核与 RT 补丁按其 GPL-2.0 条款提供。构建工具不执行设备刷写；维护、容量及恢复约束见[板级内核说明](kernel-board.md)和[部署说明](deployment.md)。

PREEMPT_RT 能降低部分调度尾延迟，但不会增加 MAC/PHY 硬件时间戳，也不能消除 Sensor 扫描时间、帧周期量化或 PTP 链路不对称。调度延迟、视频连续性和多机采集时差需要分别测量。[Linux 实时语义](https://docs.kernel.org/core-api/real-time/differences.html)、[锁类型说明](https://docs.kernel.org/locking/locktypes.html)
