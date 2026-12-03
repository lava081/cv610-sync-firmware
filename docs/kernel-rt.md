# PREEMPT_RT 内核构建

```sh
make kernel-rt
# 或 bash scripts/build-kernel.sh --rt
```

RT 构建使用固定 CV610 BSP 和 kernel.org 的 5.10.221-rt113 补丁，保留厂商的启动日志控制，并启用 `CONFIG_PREEMPT_RT`、强制 IRQ 线程化、高分辨率定时器、1000 Hz 和 idle tick 抑制。它是上游 PREEMPT_RT 的平台适配版本。普通内核仍通过 `make kernel` 构建，两种配置互斥，构建过程串行保护同一个外部源码目录。

输出目录为 `build/kernel-rt/`，含 FIT `uImage`、有效 `.config`、内核版本、基线提交和补丁 SHA256。普通内核输出 `build/kernel-built/` 保持独立。构建只修改被忽略的依赖工作目录，退出时反向恢复自身应用的补丁。

原厂非抢占 MPP 模块与 RT 内核的 `vermagic` 不同，RT 还改变 `spinlock_t` 等锁的实现和执行上下文。需要匹配 RT 内核重新构建并适配 MPP/OSAL/ISP/VI 等模块；修改版本字符串或强制加载不能解决 ABI 与锁语义差异。因此 RT 内核不能和保留的普通内核模块直接组成相机固件。[独立媒体模块构建路线](rt-media.md) 通过重编 OSAL、驱动源码和媒体核心封装，链接固定版本的厂商核心对象，提供配套实验套件；它需要单独核实运行行为与组件许可。入口为 `make rt-media-experimental`，不参与默认构建。普通 Rootfs 默认仍使用普通内核，不自动加入 RT 镜像。[Linux 锁类型说明](https://docs.kernel.org/locking/locktypes.html)

PREEMPT_RT 通过使更多 IRQ 和内核路径可抢占，能够为降低负载下的调度尾延迟提供条件；实际结果还受驱动临界区、CPU负载、IRQ与应用优先级影响。它不会增加 MAC/PHY 硬件时间戳，也不会消除 Sensor 的逐行扫描、帧周期量化或 PTP 链路不对称误差。[Linux 实时内核说明](https://docs.kernel.org/core-api/real-time/differences.html)

对比应在相同硬件、负载、采集配置和调度参数下进行，分别记录调度探针、GPIO事件延迟和多机曝光时差。`camera_latency` 可以输出调度延迟分布，例如 `camera_latency -n 100000 -i 1000 -p 50`；它不是曝光时差测量工具。选择最终内核应同时检查视频连续性、CPU/内存开销及最大延迟。

内核与 RT 补丁按 GPL-2.0 提供。对外提供镜像时应同时提供固定基线源码、全部已应用补丁、有效配置及构建脚本；主机侧源码归档不写入 Flash。[上游 rt113 补丁](https://cdn.kernel.org/pub/linux/kernel/projects/rt/5.10/older/patch-5.10.221-rt113.patch.xz)

## 同时内嵌认证维护环境与板级设备树

RT 可以使用与普通内核相同的维护架构和私有账户输入，但每个变体必须记录其实际 CPIO 和配置身份，不能用普通内核的记录替代。构建示例：

```sh
bash scripts/build-rescue-busybox.sh
python3 scripts/build-early-initramfs.py \
  --accounts-dir /absolute/private-backup/rootfs/etc \
  --output-dir build/early-initramfs-rt
bash scripts/build-kernel.sh --rt \
  --early-initramfs build/early-initramfs-rt/initramfs.cpio
```

输出为独立的 `build/kernel-rt-early/`。外置模块需要仍保留已应用 RT 补丁的完整源码和生成头；内核构建脚本退出后会恢复共享源码的补丁，因此不能仅把该共享目录视为匹配的模块编译树。可建立独立源码工作树，并使用内核输出中的有效配置：

```sh
# 新工作树只需建立一次；输入基线由内核构建回执固定。
git -C third_party/linux-cv610 worktree add --detach \
  "$PWD/build/rt-media-kernel" "$(cat build/kernel-rt-early/kernel-base-commit)"
for patch in "$PWD"/board/hi3516cv610/patches/linux/*.patch \
             "$PWD"/board/hi3516cv610/patches/linux-rt/*.patch; do
  git -C build/rt-media-kernel apply "$patch"
done
cp build/kernel-rt-early/.config build/rt-media-kernel/.config
RT_KERNEL_ROOT="$PWD/build/rt-media-kernel" \
RT_MEDIA_OUTPUT="$PWD/artifacts/rt-board-candidate/rt-drivers" \
  bash scripts/build-rt-media.sh
python3 scripts/repack-board-kernel.py \
  --factory-fit /absolute/private-backup/factory-kernel.bin \
  --kernel-dir build/kernel-rt-early \
  --rt-drivers artifacts/rt-board-candidate/rt-drivers \
  --output-dir build/kernel-rt-board
```

`--rt-drivers` 是显式启用 RT 重封装的校验输入。它要求实际模块的 SHA256 和完整 vermagic 匹配，并核对模块构建使用的配置、vmlinux、内核导出表及严格 modpost 记录；还会从实际 ELF 重新检查强符号闭包。只有版本号相同不足以通过验证。普通重封装继续校验原厂模块，不能自动接受 RT 套件。

板级设备树、私有认证 CPIO、内核配置和补丁摘要随各自制品保存。部署时还需要与模块内部名称、参数和可用组件一致的独立 RT Rootfs 加载器，不能把 `open_*` 与原厂 `ot_*` 混装，也不能把普通模块补进 RT 套件。维护协议走明确的 ioctl 启用、禁用和状态确认，不依赖不同版本 watchdog 的 write/magic-close 广告。设备上的运行验证必须先完成普通内核，再单独验证 RT 变体；尺寸与坏块预算对每个实际 FIT 重新核对。

构造完整的独立 RT Rootfs/内核制品时，应使用匹配套件和已保留的普通制品作为恢复输入：

```sh
python3 scripts/package-firmware.py --variant rt \
  --kernel-dir build/kernel-rt-board \
  --rt-media-dir artifacts/rt-board-candidate/rt-drivers \
  --normal-artifacts artifacts/cam-0.1.0-dev3 \
  --factory-root /absolute/private-backup/rootfs \
  --factory-backup-record /absolute/private-backup/rootfs.tar.gz \
  --geometry-from /absolute/private-backup/mtd-ubi-probe.json --ubi-device ubi0
```

几何探测必须来自将要刷写的设备，不能仅按 Flash 商品型号选择 OOB/ECC。RT 输出使用独立目录，不覆盖普通制品；备份输入、早期维护环境和完整刷写步骤见[部署说明](deployment.md)与[板级内核说明](kernel-board.md)。这些构建命令不执行设备刷写。
