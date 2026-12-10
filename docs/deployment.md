# 构建产物与 Telnet 部署

当前固件仅支持 Linux 5.10.221-rt113 PREEMPT_RT 与对应重编媒体模块。原厂备份用于配置迁移与恢复。

部署地址从独立 `deploy.json` 读取，修改后无需编译和重新打包。Telnet 连接参数属于 `target`，应用地址属于 `network`。

```sh
# 只读读取内核、网络、分区、UBI 与工具能力
python3 scripts/telnet-deploy.py --config deploy.json probe

# 经同一 Telnet 连接传输应用，SHA256 校验后解压到 RAM
python3 scripts/telnet-deploy.py --config deploy.json deploy artifacts/cam-0.1.0-dev5-rt/camera-app.tar.gz

# 指定已存在的持久化挂载目录，将应用安装到其中的 camera/releases/
python3 scripts/telnet-deploy.py --config deploy.json deploy artifacts/cam-0.1.0-dev5-rt/camera-app.tar.gz --destination /VERIFIED_MOUNT
```

密码优先从本地 `CAM_TELNET_PASSWORD` 环境变量读取；未设置时，工具可以读取私有原厂输入中的登录线索。密码不打印、不提交。原厂输入缺失时需要通过环境变量提供。

应用安装不改写原厂网络文件、账号、U-Boot 或根分区。配置应用脚本在已有主地址之外添加 `interface:cam` 地址别名，保留原地址。已存在的同名版本目录不会覆盖；安装前检查剩余空间。

新 Rootfs 以配置中的部署地址启动，同时保留 `192.168.1.168/24` 维护别名。非法部署 JSON 保留上次有效配置；应用配置无法读取时，网络启动回退到默认配置，以便通过 Telnet 修复。

Rootfs 上的有效部署文件为 `/data/config/deploy.json`。正式 Release 刷写将 `ubi0` 划分为 `static` 只读根卷 `ubi0:rootfs`（内核级禁止 `rw` 挂载及 `remount,rw`）与 `dynamic` 可读写数据卷 `ubi0:data`（由 `rcS` 自动以 `rw,noatime` 挂载至 `/data`），单机 `/data/config`、`/data/factory/etc/{ws73,wireless}` 校准及 `/data/diagnostics` 均持久保存在 `ubi0:data`。开发态单卷可写 UBIFS/JFFS2 根上的 `/data/config` 也可直接持久保存配置；只读且无独立数据卷的存储则回退到 RAM 并报告 `W_CONFIG_VOLATILE`；可通过 `/run/camera/config-storage` 核对存储状态。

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
python3 scripts/telnet-deploy.py --config deploy.json flash-rootfs artifacts/cam-0.1.0-dev5-rt/rootfs.ubifs --volume /dev/ubiN_M
# 确认具体目标后，添加 --write 执行卷更新
```

N、M 必须替换为只读探测得到的实际设备号。主机端在上传前只读获取当前 MTD/UBI 几何，并核对 UBIFS 超级块 CRC、min I/O、LEB、卷大小范围和挂载状态；板端写入前再次核对这些几何与容量条件及 SHA256，完成写入后校验读回 SHA256。目标不匹配、挂载别名不明确或卷已挂载时拒绝操作。工具不自动擦除整片 NAND、覆盖 U-Boot、猜测分区或修改启动环境。

legal-info 中的对应源码和许可证保存在主机，不写入 Flash，也不放入上板应用包；Flash 容量检查针对实际镜像及卷预算。

公开源码归档应由干净 Git 提交生成；`rootfs/`、工具链、`third_party/`、`md/`、`build/` 和 `artifacts/` 均不是公开仓库内容。


### 原厂私有数据保全输入

完整刷写候选可从已在主机验证完整性的实机备份目录迁移原厂私有数据：

```sh
python3 scripts/package-firmware.py \
  --factory-root /private/complete-factory-root \
  --factory-backup-record /private/full-backup-manifest.json \
  --kernel-dir build/kernel-rt-board \
  --geometry-from build/board/target.json --ubi-device ubi0
```

`--factory-root` 默认为外部 `rootfs/`；`--kernel-dir` 默认为 `build/kernel-rt-board`，上面的显式目录用于经过目标板设备树核对的内核。备份证明文件可选，打包器核算其实际 SHA256；该哈希本身不代替事先验证备份完整性。

所有原厂 `/etc` 普通文件和小于等于 1 MiB 的 `/root` 文本（含原厂脚本、版本），以及各目录中的配置格式和可识别标定数据，保存到 `/data/factory/<来源清单SHA256>/files/`，目录权限 0700、文件权限 0600。符号链接和特殊节点仅在清单中记录，避免执行或越出快照目录。`inventory.json` 记录完整输入文件清单及 SHA256、原模式、链接目标、已迁移和未迁移项；大型媒体、模型和可执行样例仍保留在主机备份中，不占用目标 Flash。配置格式包括 cfg/conf/ini/json/xml/yaml/yml；其他必要调参文件须显式指定。

账号 passwd/shadow/group 原样进入运行路径，要求原厂 root 为 UID 0 且 shell 为 `/bin/sh`，不符合时拒绝打包而不改写密码或账户。原厂 init、inittab、nologin、securetty 和网络启动逻辑仅留存于私有快照，不覆盖项目启动树。`/etc/ws73/`、`/etc/wireless/` 普通文件和 `/root` 配置格式文件保留原路径；其他必要的 ISP/Sensor 调参文件可以重复使用 `--factory-runtime-path root/相对文件名` 指定，此路径也支持大于 1 MiB 的二进制调参文件，不接受脚本、启动树或越界路径。运行媒体模块来自与实际 RT 内核构建身份匹配的重编套件；打包核对全部模块的实际 SHA256、内部名称、ABI、依赖及参数。原厂模块只作为取证输入保留，不进入活动加载目录。

以上文件、清单、账号和制品都属于私有输入或私有输出，不应加入公开 Git 仓库。镜像容量检查仍对包含快照后的最终文件系统生效。

### 救援看门狗交接

带早期救援环境的内核由救援进程先持有并喂硬件看门狗，应用通过 root 专用 Unix socket `/proc/1/root/run/rescue/watchdog.sock` 请求交接。救援明确释放后，应用必须真实打开设备、设置超时、启用并完成首次喂狗，才会报告 `watchdog_active=true`；占用或 ioctl 失败不会被当成成功。`watchdog=1` 交接失败终止服务，`watchdog=2` 记录未启用状态；模拟后端不操作硬件看门狗。

应用健康运行后独立喂狗，异常退出不请求救援代喂，保留硬件超时复位语义。正常退出明确关闭并交还救援；无法确认交接时保留或重启硬件倒计时。RT 看门狗驱动通过启停 ioctl 交接；打开设备会启动计时，关闭设备不会重新装载超时，不能依赖 close 延长租约。人工救援的 hold 标记阻止 supervisor 再启应用，解除 hold 后才恢复启动；该策略的主机和 ARM 测试不能替代实机复位验收。


### 升级时保留当前应用配置

原厂来源与当前设备配置使用独立输入。`--factory-root` 始终指向原始完整厂商备份，保留原账号、校准及私有快照；新增 `--runtime-data-root` 接受升级前从设备 `/data` 完整备份并解包的目录：

```sh
python3 scripts/package-firmware.py \
  --factory-root /private/original-factory-root \
  --factory-backup-record /private/original-factory-rootfs.tar.gz \
  --runtime-data-root /private/current-data-backup/data \
  --runtime-backup-record /private/current-data-backup/proof.json \
  --kernel-dir build/kernel-rt-board \
  --geometry-from /private/current-target.json --ubi-device ubi0
```

该接口只迁入 `config/camera.conf` 和 `config/deploy.json` 两个普通文件，先用本次候选 ARM 程序的真实配置解析器和严格 JSON schema 校验，再以 0600 权限写入新镜像 `/data/config/`。原始值不重写，因此部署地址与采集模式保持升级前配置，启动初始化也不会覆盖已有配置。输入配置或父目录为符号链接、缺少文件、未知字段或无效配置都会拒绝打包。备份中的脚本、运行状态及 `/data/factory` 不进入活动路径；这些项仅记录在私有来源清单，不能替代完整主机备份。

私有制品的 `runtime-data-inventory.json` 记录完整输入来源清单、已迁移文件 SHA256、遗漏项和实际备份证明文件 SHA256；manifest 单独记录此来源，不把当前设备根文件系统冒充厂商原始输入。当前 RT 固件支持上述两个 runtime 参数。
