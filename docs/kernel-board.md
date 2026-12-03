# 使用板级原厂设备树封装普通内核

通用 DEMO 板设备树可能与目标板的 USB、SDIO、RTC 等启停状态不同。首次适配应比较实际板设备树与候选内核驱动的绑定、时钟、网络、内存和闪存支持，并保留板上启动参数及分区布局。

取得普通内核构建和只读保存的原厂 FIT 后，可独立封装：

```sh
make kernel
python3 scripts/repack-board-kernel.py \
  --factory-fit /absolute/private-backup/factory-kernel.bin \
  --kernel-dir build/kernel-built \
  --output-dir build/kernel-board
```

该入口检查 FIT 的 ARM 架构、加载与入口地址、压缩方式和配置映射，从私有原厂 FIT 取出外部 DTB，并保持新编译的普通内核代码。若 zImage 确有附加 DTB，也会替换该附加副本；不识别的尾部内容会导致拒绝封装。脚本验证实际内核版本及保留模块的 vermagic；RT 必须提供匹配的 `--rt-drivers` 校验输入，详见 [RT 板级构建](kernel-rt.md)。输入目录与输出目录必须分开，原始构建不会被覆盖。

输出保留有效内核配置、补丁摘要、实际内核身份及设备树，并生成 `board-fit-identity.json`，记录原厂 FIT、DTB、输入和输出内核的 SHA256，以及附加 DTB 的实际状态。原厂镜像及设备派生设备树为私有输入，不应加入公开 Git；设备树与输入来源记录随私有板级制品保存。重新封装不能代替芯片驱动支持、NAND ECC/坏块策略核对或启动验证。

封装过程只读输入并写主机输出目录，不访问设备，不更改 boot/env。只有一个启动槽且仅能通过 Telnet 访问时，重启后的内核、闪存挂载或网络故障会使 Telnet 恢复通道失效。RAM 刷写环境只能保护仍在运行的更新阶段；跨失败启动的回退必须依靠另行验证的引导器恢复机制或独立物理访问。

## 独立的早期认证维护环境

需要在 UBIFS 挂载或其 init/运行库失效时继续维护，可选择在普通内核中内嵌精简静态环境：

```sh
bash scripts/build-rescue-busybox.sh
python3 scripts/build-early-initramfs.py \
  --accounts-dir /absolute/private-backup/rootfs/etc
bash scripts/build-kernel.sh --early-initramfs build/early-initramfs/initramfs.cpio
python3 scripts/repack-board-kernel.py \
  --factory-fit /absolute/private-backup/factory-kernel.bin \
  --kernel-dir build/kernel-early --output-dir build/kernel-board
```

账户取自明确提供的私有 `passwd`、`shadow`、`group`，拒绝空或锁定的 root 密码。CPIO 与内核均包含该私有认证输入，不能当作公开源码发布；更换维护密码应重新提供账户输入并构建。生成器只复制 `rescue/init`、`rescue/etc/inittab` 和 `rescue/sbin/` 中指定的早期脚本。该目录顶层的其他脚本用于在线 RAM 切根，两种入口不互相调用。

`/init` 保留静态 BusyBox init 为 PID 1，负责回收子进程、重启维护服务和处理系统关机。它独立挂载 proc、sysfs、devtmpfs、devpts，在 `192.168.1.168:2323` 启动必须经过 `/bin/login` 的 Telnet。根卷挂载到 `/newroot` 后，通过其 BusyBox `linuxrc` 运行原有 inittab/rcS；真实系统的 `/run`、`/etc` 和动态库不会覆盖维护环境。根卷挂载或 init 启动失败会保留维护环境，不自动重复启动可能残留服务的 init。修复后可以同步并重启系统。

这里使用 chroot，没有进程或网络命名空间隔离。BusyBox linuxrc 的 shutdown 路径会向全局进程发信号；不能把向它发送 TERM、QUIT、USR1 或 USR2 当作局部停止。维护控制只针对已确认的应用进程，不向 linuxrc 发送这些信号。系统级关机由维护 PID 1 处理。

原厂 watchdog 不提供可靠的 write/magic-close 实现，因此独立静态助手使用 ioctl。模块启动后先由维护助手确认超时、启用状态并喂狗，再允许应用申请交接；应用必须真正取得设备、设置超时、启用并确认状态，才能报告自己的 watchdog 已启用。应用确认接管后，维护助手不会因连接断开自动代喂，应用故障仍会触发硬件重启。正常退出通过明确协议交回维护助手。

已登录 2323 的维护人员可以显式暂停应用并接管计时器，进行修复：

```sh
/sbin/rescue-watchdog --recover
/sbin/rescue-watchdog --status
# 修复后允许应用监督器重新启动并申请真正的设备所有权
/sbin/rescue-watchdog --resume
```

`--recover` 设置运行期 hold，先终止已认证的应用进程，必要时强制终止该进程，再真实重新打开计时器；设备未能释放或 ioctl 失败时不会假报接管成功。控制 socket 仅允许 root，成功接管后的应用死亡与操作人员明确请求恢复是不同路径。故障出现前保持维护连接有助于在 watchdog 倒计时内发出恢复请求。

构建使用单独的 `build/kernel-early/`，不覆盖通用普通内核或 RT 产物。生成的配置、CPIO 身份、实际 FIT 内嵌校验与板级 DTB 身份随私有制品保存；验证入口会解压真实 FIT 中的内核，确认其内嵌 CPIO SHA256 与输入一致。压缩镜像尺寸必须连同坏块预算一起核对；常驻维护文件、进程和内存开销应在目标上测量。这一环境不能覆盖发生在 `/init` 之前的内核崩溃或网卡驱动故障，也不是自动恢复原厂镜像的备用启动槽。
