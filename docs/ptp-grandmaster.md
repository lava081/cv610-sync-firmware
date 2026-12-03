# Linux 主机授时

固定时刻采集需要同一 PTP grandmaster（GM）。主机提供时间，相机作为 client。Windows 播放器预览可以使用 `capture.mode=off`；它不要求播放器主机提供 PTP。正式默认 `synchronized` 模式在授时与采集相位均有效后输出，缺少 GM 时等待。参见[采集时间说明](frame-timing.md)。

相机与 GM 均使用 UDPv4、E2E 和 domain 0。相机 domain 可通过运行时配置调整，所有设备必须匹配。相机软件授时要求网卡驱动支持发送、接收与系统时钟的软件时间戳，`ethtool -T` 应显示三项软件能力。缺失发送时间戳的内核必须先更新；仅安装应用或 GM 不能补足该能力。

## 软件 GM

安装发行版提供的 LinuxPTP，或从其官方源码构建 `ptp4l` 与 `pmc`。本示例使用 LinuxPTP 4.4 的 `serverOnly` 配置名。确认连接相机的真实接口，以该接口的实际名称替换 `eno1`：

```sh
ip address show dev eno1
ethtool -T eno1
timedatectl status
timedatectl timesync-status
sudo mkdir -p /run/camera-gm
sudo ptp4l -i eno1 -f configs/ptp-grandmaster.cfg -m
```

[示例配置](../configs/ptp-grandmaster.cfg)使用软件时间戳和 `free_running=1`，分发主机已有的系统时间，不调整主机时钟。主机可由已有 NTP 服务维持 UTC；不要再运行会调整同一时钟的 PTP client 或 `phc2sys`。主机 UTC 的误差会传递给全部相机。虚拟化、WSL 与系统时钟跳变还可能影响帧相位，接口可见不等于组播报文能穿过虚拟网络。

网络须允许所选接口上的 UDP 319/320 和组播 `224.0.1.129`。检查实际交换机、网段和防火墙，不以改相机地址代替链路诊断。运行中的 GM 应进入 `MASTER`，同时还必须验证相机收到了 Announce/Sync 并进入 `SLAVE`；单独观察 GM 发包不足以证明授时成功。

## 如实公布 UTC 属性

软件 GM 使用系统 UTC 时间戳，LinuxPTP 默认公布任意时标，`ptpTimescale=0`。不要把它改成 1 或人为给系统时钟加 TAI 偏移。硬件 PHC/TAI GM 需要另一套正确的 PHC 校时配置，本示例不适用。

LinuxPTP 默认不声明 `currentUtcOffsetValid`。相机的 UTC 有效门槛要求该属性；设置前须检查 GM 的真实 UTC 来源、同步状态、闰秒公告与当前 TAI−UTC。`currentUtcOffsetValid` 只说明 UTC 偏移属性有效，不证明主机 UTC 误差很小。普通网络 NTP 也不能仅凭状态标志推导可追溯性或纳秒精度。

以下命令仅适用于已经确认主机使用 UTC、NTP 来源有效、无待处理闰秒，且当前 TAI−UTC 确认为 37 秒的场合。37 秒是示例值，部署时须核对 [IERS 最新 Bulletin C](https://www.iers.org/IERS/EN/Publications/Bulletins/bulletins.html)。`timeSource=50` 表示 NTP，未知精度用 `fe`，不声明时间或频率可追溯：

```sh
sudo pmc -u -b 0 -f configs/ptp-grandmaster.cfg \
  'SET GRANDMASTER_SETTINGS_NP clockClass 248 clockAccuracy fe offsetScaledLogVariance ffff currentUtcOffset 37 leap61 0 leap59 0 currentUtcOffsetValid 1 ptpTimescale 0 timeTraceable 0 frequencyTraceable 0 timeSource 50'
sudo pmc -u -b 0 -f configs/ptp-grandmaster.cfg \
  'GET GRANDMASTER_SETTINGS_NP' 'GET TIME_PROPERTIES_DATA_SET' 'GET PORT_DATA_SET'
```

若来源是其他授时系统，应按实际来源填写；无法确认时保留无效属性，相机继续等待。该设置随 GM 进程重启丢失，重启后应重新检查再设置。来源失效或闰秒属性变化时，也必须更新或撤销声明；此示例没有自动监测主机授时来源的守护程序。停止前台 `ptp4l` 可用 Ctrl-C，确认进程退出后可移除其 `/run/camera-gm` 临时目录。

## 验证与失锁

在相机上检查 `camera_ctl status` 中授时、采集相位及帧有效性，并用 `pmc` 查询相机 `PORT_DATA_SET`、`TIME_STATUS_NP` 和 `TIME_PROPERTIES_DATA_SET`。相机须获得 `SLAVE`、GM 存在、UTC 属性有效及连续合格偏差样本；随后采集相位还须收敛。确认各机拥有相同 GM、domain、帧率和相位。

停止 GM 后检查同步帧输出门控关闭、状态撤销；恢复 GM 后检查重新收敛与关键帧恢复。软件时间戳残差、相位残差和实际多机曝光误差是不同的量，不能用很小的 `master_offset` 代替曝光时差测量。

协议与时标定义见 [LinuxPTP 官方配置说明](https://www.linuxptp.org/documentation/ptp4l/)；`pmc` 属性操作见 [LinuxPTP 管理客户端说明](https://www.linuxptp.org/documentation/pmc/)。
