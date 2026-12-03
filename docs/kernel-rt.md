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
