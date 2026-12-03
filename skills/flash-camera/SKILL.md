---
name: flash-camera
description: 通过本项目 Telnet 入口一键刷写 Hi3516CV610 摄像头 RT 固件，并设置指定部署 IP。适用于“烧下一台”“刷固件”等实际刷写请求；分辨率咨询或一般摄像头问题不触发。
---

在包含 `scripts/flash-camera.py` 的项目根目录执行；本技能在仓库 `skills/flash-camera` 维护，本机安装链接可能位于其他目录。

- 用户明确请求刷写即授权该次刷写，不按内部阶段重复确认。只补充无法从本次请求、部署配置和现有 RT 产物推断的入口 IP、物理网卡、部署 IP 或产物路径；不要询问已知参数。
- 入口 `--host` 与部署 `--address` 不同。固定维护地址始终是 `192.168.1.168`，不得用部署地址覆盖。凭据仅使用现有私有输入或 `CAM_TELNET_PASSWORD`，不打印、不写进技能或公开文件。
- 使用已验证 RT 内核及配套驱动，选择该目标的包目录；新目标使用新目录，让入口采集必要配置并生成目标包。不能把其他设备的配置迁移记录当作本机记录，也不要由 Agent 另行编译固件、备份原固件或重演底层刷写阶段。
- 入口为每个新事务生成独立的 0600 运行控制令牌，烧录阶段自动注入设备；完成 JSON 只返回 `control_token_file` 路径，绝不打印令牌。同一设备升级需保留旧令牌时显式提供 `--control-token-file`，不得复用其他设备的令牌。
- 包、编译二进制、事务目录及结果放在 Git 忽略的 `artifacts/`、`build/`。脚本负责容量、设备身份、配置迁移、救援和回读校验。

确认参数后只启动一次 `scripts/flash-camera.py … --quiet … run`，等待进程退出并读取最终 JSON。不逐阶段调用，不在等待中登录设备、下载备份或启动另一条刷写流程。长任务用进程等待工具续等，不重复执行入口。

默认输出为 1280×720、30fps；用户显式指定分辨率时按其参数执行（仍支持 2560×1440）。下例展示真实参数名称；按当前目标替换地址、物理网卡、已验证内核目录和新事务/包目录：

```sh
python3 scripts/flash-camera.py \
  --interface eth15 --host 192.168.1.169 --address 192.168.50.22 \
  --width 1280 --height 720 --fps 30 \
  --image artifacts/camera-50.22-rt --kernel-dir build/kernel-rt-board \
  --work-dir build/flash/50.22 --quiet \
  --result-json build/flash/50.22/result.json run
```

已有目标包时，按该包来源提供匹配的 `--configuration-record`、`--runtime-data-root` 等必要参数；需要其他选项时只查 `python3 scripts/flash-camera.py --help`。不要把示例路径当作已经验证的产物。冷新板的 DT 兼容检查和本次证明由入口自动生成；只允许已审查的启动器动态字段差异，未知硬件差异会停止。不要让 Agent 预做证明、借其他板记录或绕过校验。

退出码 0 且最终 `status=verified` 才报告完成。失败立即停止，报告最终阶段、私有错误日志路径和脚本给出的维护/救援地址及端口；保留 RAM 救援供电，写入失败不自行重启。不自动无限重试；仅在故障已经查明、原事务身份和状态得到确认且用户授权继续时，才用同一事务的 `--resume run`。
