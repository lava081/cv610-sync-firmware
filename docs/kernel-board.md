# RT 板级内核与维护环境

内核使用私有原厂 FIT 中的实际设备树，保留板级 USB、SDIO、RTC、网络、时钟和内存配置。构建必须提供经核对的原厂 FIT；原始镜像和设备派生 DTB 不加入公开 Git。完整命令见[RT 构建说明](kernel-rt.md)。

构建与重封装均检查 ARM 架构、FIT 配置映射、压缩方式以及加载和入口地址。zImage 若确有附加 DTB，会同步处理该副本；不识别的尾部内容会被拒绝。最终封装还要求匹配的 RT 媒体模块，不能通过修改 vermagic 或强制加载绕过校验。

## 独立认证维护

静态早期环境保留 BusyBox init 为 PID 1，负责子进程回收和系统关机。它独立挂载 proc、sysfs、devtmpfs、devpts，在 `192.168.1.168:2323` 运行经过 `/bin/login` 的 Telnet。账户取自明确提供的私有 `passwd`、`shadow`、`group`，拒绝空或锁定的 root 密码。CPIO 与内核包含该私有认证输入，不能当作公开源码发布。

UBIFS 根挂到 `/newroot` 后，使用其 BusyBox `linuxrc` 执行 inittab/rcS。真实根的 `/run`、`/etc` 和运行库不会覆盖维护环境；根挂载或 init 启动失败会保留维护，不自动重复启动可能残留服务的 init。修复后可同步并重启。

这里是 chroot，不是进程或网络命名空间隔离。linuxrc 的 shutdown 路径会影响全局进程，不能把向它发送 TERM、QUIT、USR1 或 USR2 当作局部停止。维护控制只针对已确认的应用进程。真实 PID 1 的诊断 shutdown hook 在同步前请求持久记录；真实根或诊断服务不可用时不会伪造正常关闭标记。

生成器只复制早期 `init`、`etc/inittab`、指定 `sbin` 脚本及静态助手。`board/hi3516cv610/rescue/` 顶层的其他脚本用于在线 RAM 切根，不会混入早期镜像。构建输出保留输入 CPIO SHA256，校验器还会解压实际 FIT 内核，确认真正内嵌的 CPIO 与回执相同。

## Watchdog 所有权

厂商 SETOPTIONS、KEEPALIVE 的 ioctl 编码与 Linux 标准宏不同，双方使用 `include/watchdog_abi.h` 的明确 ABI。维护助手先确认真实设备的超时、启用状态并喂狗；应用须真正打开设备、配置和确认状态，才能报告自己的 watchdog 已启用。接管后助手不会因应用断连自动代喂，正常退出通过协议交回。

已登录维护环境的 root 可显式暂停应用并重新接管：

```sh
/sbin/rescue-watchdog --recover
/sbin/rescue-watchdog --status
# 修复完成后允许监督器重新启动应用并申请真实设备所有权
/sbin/rescue-watchdog --resume
```

恢复操作设置运行期 hold，终止已认证应用进程，必要时强制终止，再实际重新打开计时器。设备未释放或 ioctl 失败时不会假报成功。故障前保持维护连接有助于在硬件倒计时内发出请求。

## 容量与恢复边界

每个实际 FIT 都应核对分区容量、好块数量、NAND ECC 和引导器坏块跳过策略。OS 与 MMZ 地址边界必须保持一致，设备树不能把媒体保留内存重新交给 Linux 分配。

早期维护能覆盖部分根卷、用户态 init 和库故障，不能覆盖 `/init` 之前的内核崩溃或网络驱动故障，也不是备用启动槽。完整原厂 boot/env/kernel/rootfs 备份应独立保留。没有经过验证的恢复通路时，失败启动后不能依赖 Telnet 自行恢复。
