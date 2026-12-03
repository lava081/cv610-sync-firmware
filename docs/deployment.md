# 构建产物与 Telnet 部署

部署地址从独立 `deploy.json` 读取，修改后无需编译和重新打包。Telnet 连接参数属于 `target`，应用地址属于 `network`。

```sh
# 只读读取内核、网络、分区、UBI 与工具能力
python3 scripts/telnet-deploy.py --config deploy.json probe

# 经同一 Telnet 连接传输应用，SHA256 校验后解压到 RAM
python3 scripts/telnet-deploy.py --config deploy.json deploy artifacts/cam-0.1.0-dev2/camera-app.tar.gz

# 指定已存在的持久化挂载目录，将应用安装到其中的 camera/releases/
python3 scripts/telnet-deploy.py --config deploy.json deploy artifacts/cam-0.1.0-dev2/camera-app.tar.gz --destination /VERIFIED_MOUNT
```

密码优先从本地 `CAM_TELNET_PASSWORD` 环境变量读取；未设置时，工具可以读取私有原厂输入中的登录线索。密码不打印、不提交。原厂输入缺失时需要通过环境变量提供。

应用安装不改写原厂网络文件、账号、U-Boot 或根分区。配置应用脚本在已有主地址之外添加 `interface:cam` 地址别名，保留原地址。已存在的同名版本目录不会覆盖；安装前检查剩余空间。

新 Rootfs 以配置中的部署地址启动，同时保留 `192.168.1.168/24` 维护别名。非法部署 JSON 保留上次有效配置；应用配置无法读取时，网络启动回退到默认配置，以便通过 Telnet 修复。

修改已部署目录中的 JSON 后运行：

```sh
cd /VERIFIED_MOUNT/camera/releases/VERSION
sh configure-runtime.sh
sh board-run.sh
```

Rootfs 镜像分为以下格式，不能混用：

| 文件 | 用途 |
| --- | --- |
| camera-app.tar.gz | 应用与外置配置，可先通过 Telnet 独立部署 |
| rootfs.tar.gz | 根文件系统目录归档，不是裸 NAND 镜像 |
| rootfs.nand.jffs2 | little-endian JFFS2、无 clean marker、无 OOB；页及擦除块由镜像几何确定 |
| rootfs.ubifs | UBI 卷内容；超级块包含 min I/O、LEB 和卷大小范围 |
| rootfs.ubi | UBI 容器模板；EC 头包含 VID/data offset，不含 OOB |
| SHA256SUMS / manifest.json | 校验文件、来源和容量信息 |

Flash 主数据预算为 134217728 字节，OOB 不计入可用容量。刷写按内核实际识别的 MTD/UBI 信息匹配镜像，不使用 Flash 型号白名单。Winbond、Dosilicon 及其他型号可以使用相同的无 OOB 镜像，条件是页大小、UBI 最小 I/O、LEB 和卷容量范围均兼容，且目标内核驱动支持该 NAND 及其 ECC。64B、128B 等 OOB 布局由目标驱动处理，不能复制其他芯片的 OOB。

容量相同不代表几何相同。`probe` 读取 MTD sysfs、UBI sysfs，并从带有效 CRC 的 UBI EC 头提取实际 VID/data offset，保存到本地 `build/board/target.json` 的 `flash_profile`。按探测结果重新生成镜像：

```sh
python3 scripts/telnet-deploy.py --config deploy.json probe
python3 scripts/package-firmware.py --geometry-from build/board/target.json --ubi-device ubi0
```

此操作只重新制镜像，不重新编译应用。默认模板为页 2048、PEB 131072、min I/O 2048、VID offset 2048、data offset 4096、LEB 126976；目标不匹配时拒绝刷写。多个 UBI 设备须明确选择 `--ubi-device`。找不到有效 EC 头时拒绝推断偏移。

打包器检查每个 NAND 镜像及 UBI 卷预算。`--volume-mib` 指逻辑卷模板；元数据、坏块预留和对齐使所需物理分区更大。检查清单中的 `minimum_ubi_partition_bytes`，并在设备上再次校验目标卷与分区容量。

总容量检查不替代现有分区检查。整片 Flash、Bootloader、内核、环境区、根分区、校准和业务数据不能按推测偏移拼接。全 Rootfs 刷写需要实际分区资料与恢复路径；禁止直接擦除正在使用的根分区。应用部署工具不会执行此类操作。

已经进入 RAM 救援环境，或目标为明确未挂载的备用 UBI 卷时，可通过 Telnet 验证并写入：

```sh
# 默认只核对目标、几何、容量、挂载状态和 SHA256
python3 scripts/telnet-deploy.py --config deploy.json flash-rootfs artifacts/cam-0.1.0-dev2/rootfs.ubifs --volume /dev/ubiN_M
# 确认具体目标后，添加 --write 执行卷更新
```

N、M 必须替换为只读探测得到的实际设备号。主机端在上传前只读获取当前 MTD/UBI 几何，并核对 UBIFS 超级块 CRC、min I/O、LEB、卷大小范围和挂载状态；板端写入前再次核对这些几何与容量条件及 SHA256，完成写入后校验读回 SHA256。目标不匹配、挂载别名不明确或卷已挂载时拒绝操作。工具不自动擦除整片 NAND、覆盖 U-Boot、猜测分区或修改启动环境。

legal-info 中的对应源码和许可证保存在主机，不写入 Flash，也不放入上板应用包；Flash 容量检查针对实际镜像及卷预算。

公开源码归档应由干净 Git 提交生成；`rootfs/`、工具链、`third_party/`、`md/`、`build/` 和 `artifacts/` 均不是公开仓库内容。固件中的外部库、模块和账号数据需分别按其用途与授权管理。
