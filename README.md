# CV610 Camera

Hi3516CV610 单摄像头应用与 Rootfs 工程，当前唯一固件目标为 Linux 5.10.221-rt113 PREEMPT_RT 及其配套重编媒体驱动。应用使用 MPP 完成 Sensor、ISP、VPSS、H.264/H.265 编码，通过 RTSP/RTP/RTCP 输出视频，并提供配置、逐帧元数据和本机诊断接口。

## 构建

主机需要 Linux、GCC、Make、Python 3.12+、Git、交叉工具链、mtd-utils、QEMU ARM user mode。测试还需要 FFmpeg。原厂 Rootfs 和工具链属于外部输入，不纳入仓库。

```sh
python3 scripts/fetch-deps.py
make all
make test
bash scripts/build-system.sh
bash scripts/build-system.sh legal-info
python3 scripts/fetch-deps.py --kernel
make kernel
make firmware
```

默认工具链路径为 `gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc`，可用 `TOOLCHAIN`、`CAM_TOOLCHAIN` 修改。MPP 示例依赖固定在 [dependencies.lock.json](configs/dependencies.lock.json) 中；可用 `SDK` 指定与设备驱动匹配的 SDK。更换 SDK 后需清理 `build/sdk/` 并重新构建应用。

固件打包支持仅迁移目标设备配置：`--factory-config-dir` 指定按原路径收集的 `etc/ws73/`、`etc/wireless/` 配置和校准数据，`--accounts-dir` 指定独立的私有标准账号目录，`--factory-config-record` 可记录配置采集校验依据。这一路径不读取原固件，清单明确记录没有原固件备份；标准账号必须与实际内嵌救援 initramfs 完全一致。其他 Sensor/ISP 数据可用 `--factory-runtime-path` 显式指定。`--factory-root` 兼容已有的私有完整根文件系统输入；两种输入互斥。

配置迁移保存在非执行目录 `/data/factory/<清单SHA256>/`，无线配置和校准保留原路径，原厂服务不参与启动。运行模块仅使用与实际 RT 内核匹配的重编套件。`--output-dir` 可为每台设备选择独立的、尚不存在的 `build/` 或 `artifacts/` 子目录；默认输出 `artifacts/cam-0.1.0-dev6-rt/`。打包硬限制为 128 MiB 主数据区，依据实际 MTD/UBI 几何生成镜像，不含 OOB。Winbond、Dosilicon 及其他满足目标几何和容量的 NAND 无需型号白名单；几何变化时按探测结果重新制镜像，无需重编应用。

`make kernel` 构建固定 CV610 BSP 加 PREEMPT_RT 的 Linux 5.10.221-rt113、DTB 和 FIT；`make kernel-rt` 为同一 RT 构建入口。内核启用内嵌配置查询，并为 hleth 驱动补齐软件发送时间戳。媒体模块必须针对该内核及其实际导出符号重编，不能搭配原厂内核模块。构建和模块要求见 [RT 内核说明](docs/kernel-rt.md) 与 [媒体模块源码重编路线](docs/rt-media.md)。

打包不会修改原厂 U-Boot 环境。PTP 使用软件时间戳；缺少发送时间戳的原厂内核需要更新，不能仅替换应用实现软件 PTP。原厂固件不作为本工程的另一发布目标。

## 运行时部署配置

直接编辑 [deploy.json](deploy.json)。`network.ip` 默认 `192.168.50.21`。修改 JSON 后执行配置应用命令即可，不需要重新编译或重新打包固件。

```sh
# 在应用部署目录执行，增加网络别名，保留原有主地址和原厂配置文件
sh configure-runtime.sh

# 应用读取更新后的配置
sh board-run.sh
```

部署工具通过 Telnet 单独传输当前 JSON；`target.factory_ip` 用于连接原厂设备，`network.ip` 用于应用部署后的访问地址。完整用法见 [部署接口](docs/deployment.md) 和 [应用接口](docs/interfaces.md)。

`capture.mode` 默认 `synchronized`，在共同 UTC 帧网格上控制 Sensor 周期；选择 `external` 时，使用板上 J10 PIN4（GPIO1_4）的周期脉冲作为相位参考，Sensor 持续采集并由软件调整帧周期追锁。参考输入采用 0V/3.3V CMOS 电平，与 J10 PIN5 共地；`capture.trigger_edge` 可选上升沿或下降沿。模式、边沿和固定曝光参数在下次启动服务时生效，无需编译或重新打包。接线与输入资源要求见 [GPIO 外参考接口](docs/external-trigger.md)，时间定义与精度边界见 [多机采集时间](docs/frame-timing.md)。

诊断默认启用：独立记录进程按 boot ID 保留有界复位证据，配置和导出见 [复位诊断](docs/diagnostics.md)。

## 许可证

本工程原创代码采用 [MIT](LICENSE)。外部 SDK、模块、工具链与系统组件保留各自许可证；本工程许可证不授予第三方二进制的再分发权。依赖说明见 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES.md)。`legal-info` 用于收集系统组件的许可证、源码、补丁与构建配置。
