# CV610 多摄像头同步采集

本项目面向易百纳生产的 Hi3516CV610 摄像头模组，为多摄像头画面拼接提供相机端同步采集前端。板级适配以 G610Q-IPC-38E、SC4336P Sensor 为基础，使用 Linux 5.10.221-rt113 PREEMPT_RT 与配套媒体驱动，完成采集、编码、同步状态管理和视频传输。

主机侧通过 RTSP 视频与逐帧时间元数据接入自己的标定、帧配对和拼接流程。仓库提供相机端固件与控制、部署工具，主机拼接应用由使用方实现。支持在视频流运行时切换五档固定曝光并保留自动增益，见[运行时控制](docs/runtime-control.md)。

## 多机采集方式

| 模式 | 参考与行为 |
| --- | --- |
| `synchronized`，默认 | 软件 PTP 统一时钟，在共同 UTC 帧网格上调整 Sensor 帧周期、追踪采集相位。各机使用相同 GM、domain、帧率、相位和曝光时长。 |
| `external` | J10 PIN4（GPIO1_4）接收同源的 0V/3.3V 周期边沿，PIN5 共地。相机连续采集，软件依据边沿时间戳调整帧周期追锁。 |
| `free_running` | 连续自由采集，用于预览和独立运行。 |

默认启用严格同步门控。UTC 模式须同时满足 PTP 授时和帧相位条件，GPIO 模式须满足外参考和帧相位条件，合格帧才进入视频传输。失锁时暂停输出，重新收敛后从关键帧恢复。Linux 主机授时配置见 [PTP 主机说明](docs/ptp-grandmaster.md)。

GPIO 边沿作为帧相位参考，不直接控制 Sensor 曝光。外部信号源应在相机报告 `external_reference_ready=true` 后才驱动输入，接线与上电时序见 [GPIO 外参考接口](docs/external-trigger.md)。

SC4336P 为滚动快门，帧相位对齐后仍存在逐行曝光与读出时间。VI PTS 到物理曝光参考点的关系需要标定，软件锁定状态、控制容差与多机曝光时差应分别评估。时间定义和测量方法见 [多机采集时间](docs/frame-timing.md)。

默认输出 **1280×720、30 fps**，H.264/H.265 可选。曝光固定为五档可选时长，默认第 3 档 10 ms，自动增益常开，以保留共同曝光时长并适应亮度变化。参数与生效方式见 [运行时控制](docs/runtime-control.md)。

## 主机接入

本节中的 `192.168.50.21` 是示例地址，也是部署模板的默认值。部署 IP 可通过烧录工具的 `--address` 或 [deploy.json](deploy.json) 的 `network.ip` 配置，使用以下地址和命令时应替换为该相机的实际部署 IP。

视频地址为 `rtsp://192.168.50.21/live`，支持 RTP/UDP 和 RTSP TCP interleaved。视频轨道与逐帧 JSON 元数据分别获取，主机可通过 `rtp_timestamp` 关联视频帧，依据 `utc_frame_id`、`target_capture_timestamp_ns` 和同步有效性进行 UTC 模式下的多机帧配对。GPIO 模式的参考编号由各机独立计数，配对协议需由主机定义。字段语义见 [应用接口](docs/interfaces.md)。

状态、帧元数据和运行控制使用 RTSP `GET_PARAMETER` / `SET_PARAMETER` 扩展，主机工具仅需 Python 3 标准库：

```sh
python3 scripts/camera-control.py rtsp://192.168.50.21/live get status health
python3 scripts/camera-control.py rtsp://192.168.50.21/live get frames --after-seq 0 --limit 16
```

局域网环境下读写参数和重启动作均无需凭据，调用方式见 [运行时控制](docs/runtime-control.md)。Telnet 用于烧录和调试。

## 构建

本机模拟目标可从源码构建，需要 Linux、GCC 和 Make：

```sh
make host
```

该目标使用帧文件模拟采集，便于开发协议、配置与时间控制逻辑。实机应用使用 MPP 后端，需要匹配的 ARM musl 交叉工具链与 SDK。公开 SDK 包含预编译库，RT 媒体套件也使用上游提供的预编译核心对象，完整固件构建还需要板级原厂 FIT、认证维护账号和设备配置输入。

完整 RT 构建按以下文档准备输入并执行：

- [RT 内核与配套驱动](docs/kernel-rt.md)：认证 initramfs、固定 BSP 与 RT 补丁、原厂设备树、媒体模块重编及最终封装。`make kernel` 是内核脚本入口。
- [RT 媒体驱动](docs/rt-media.md)：上游来源、构建目录与内核匹配要求。
- [部署与制镜像](docs/deployment.md)：Buildroot Rootfs、配置迁移、目标 MTD/UBI 几何及容量检查。

依赖版本固定在 [dependencies.lock.json](configs/dependencies.lock.json)。编译输出、下载依赖和设备输入分别保存在被 Git 忽略的 `build/`、`artifacts/`、`third_party/` 等目录。

## 烧录与配置

使用 [一键烧录工具](scripts/flash-camera.py) 和 [Agent 烧录技能](skills/flash-camera/SKILL.md) 完成设备识别、出厂校准采集、Telnet 写入及回读校验。支持直接以 CI 发布的 Release 固件包（`--release-bundle`）作为唯一产物输入原样烧录，主机侧仅需 Python 3 标准库及 `tar`/`cpio` 基础工具，不在宿主机修改或重打包 `rootfs.ubifs`，无需本地交叉编译链、`mkfs.ubifs` 或宿主机编译产物。`mtd3`（`ubi0`）划分为静态只读根卷 `ubi0:rootfs`（`static` UBI 卷，内核级禁止挂载或重挂载为可写）与独立可读写数据卷 `ubi0:data`（`dynamic` UBIFS 卷，保存单机部署配置、出厂校准文件及诊断记录）；复刷时自动回读比对内核并在一致时跳过 `mtd2` 擦写。流程保留原厂校准配置，使用独立标准维护账号，不备份原固件。Flash 主数据预算为 128 MiB。

[deploy.json](deploy.json) 定义部署地址与采集方式，默认部署地址为 `192.168.50.21`。维护/救援地址 `192.168.1.168` 仅用于烧录和根文件系统故障恢复；相机按正式部署 IP 正常启动后会自动释放 `192.168.1.168`，避免多机同网段 ARP 冲突。修改配置无需重新编译，采集模式、边沿和曝光等参数在下次服务启动时生效。已部署设备通过 RTSP 控制接口免凭据修改配置与重启服务，详见 [运行时控制](docs/runtime-control.md)。

持久诊断记录、复位信息与导出方式见 [复位诊断](docs/diagnostics.md)。

## 版本号规范

固件版本号在 `include/camera.h` 的 `CAM_VERSION` 中定义，采用标准三段式语义版本号 `MAJOR.MINOR.PATCH`（CI 自动发布标签格式为 `<版本>-<短提交哈希>`）：

- **小版本号（PATCH，`x.y.Z`）**：板端固件需要更新的普通功能新增、兼容改进与缺陷修复（主机端调用方式保持兼容、无需协同改动）时递增。
- **中版本号（MINOR，`x.Y.0`）**：破坏性更新——即主机端使用摄像头功能的行为需要协同更改（如 RTSP 控制协议/鉴权变化、元数据或配置结构不兼容调整等）时递增，并将小版本号归零。
- **大版本号（MAJOR，`X.0.0`）**：必须由人工明确指定方可推进，禁止自动递增。

## 许可证

本项目采用混合许可证，文件归属见 [许可证索引](LICENSES/README.md)，第三方组件见 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES.md)。
