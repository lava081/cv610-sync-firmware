# CV610 Camera

Hi3516CV610 单摄像头应用与 Rootfs 工程。应用使用 MPP 完成 Sensor、ISP、VPSS、H.264/H.265 编码，通过 RTSP/RTP/RTCP 输出视频，并提供配置、逐帧元数据和本机诊断接口。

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

固件打包从外部 `rootfs/etc/{passwd,shadow,group}` 保留账号，从 `rootfs/komod/` 保留原厂模块；不会修改输入目录。输出位于 `artifacts/cam-0.1.0-dev1/`。打包硬限制为 W25N01GVZEIG 的 128 MiB 主数据区。具体分区匹配需依据设备的 MTD/UBI 信息。

`make kernel` 从固定 CV610 BSP 源码构建普通 Linux 5.10.221、DTB 和 FIT，启用内嵌配置查询。内核为独立可选构建产物，打包不会修改原厂 U-Boot 环境。PTP 使用软件时间戳。

## 运行时部署配置

直接编辑 [deploy.json](deploy.json)。`network.ip` 默认 `192.168.50.21`。修改 JSON 后执行配置应用命令即可，不需要重新编译或重新打包固件。

```sh
# 在应用部署目录执行，增加网络别名，保留原有主地址和原厂配置文件
sh configure-runtime.sh

# 应用读取更新后的配置
sh board-run.sh
```

部署工具通过 Telnet 单独传输当前 JSON；`target.factory_ip` 用于连接原厂设备，`network.ip` 用于应用部署后的访问地址。完整用法见 [部署接口](docs/deployment.md) 和 [应用接口](docs/interfaces.md)。

## 许可证

本工程原创代码采用 [MIT](LICENSE)。外部 SDK、模块、工具链与系统组件保留各自许可证；本工程许可证不授予第三方二进制的再分发权。依赖说明见 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES.md)。`legal-info` 用于收集系统组件的许可证、源码、补丁与构建配置。
