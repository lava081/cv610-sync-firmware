# 通过 RTSP 控制摄像头

运行时控制使用摄像头 `/live` 的 RTSP `GET_PARAMETER` / `SET_PARAMETER` 扩展。Telnet 仅用于烧录和调试。此扩展是本项目协议，不是 ONVIF，也不表示普通视频播放器能够修改配置。

主机工具仅依赖 Python 3 标准库，支持 Linux 和 Windows。读取状态不需要令牌；所有写入和动作必须使用独立的设备控制令牌。令牌由部署流程写入设备 `/data/config/control.token`，不使用 Telnet 账户，不通过查询接口返回。RTSP 为明文协议，应在受信任的摄像头网络使用。

```sh
python3 scripts/camera-control.py rtsp://192.168.50.22/live get status health capabilities
python3 scripts/camera-control.py rtsp://192.168.50.22/live get config active_config
python3 scripts/camera-control.py rtsp://192.168.50.22/live get frames --after-seq 0 --limit 16
python3 scripts/camera-control.py --token-file /private/camera22.token rtsp://192.168.50.22/live set exposure_level=3
python3 scripts/camera-control.py --token-file /private/camera22.token rtsp://192.168.50.22/live action restart
```

也可用 `CAMERA_CONTROL_TOKEN` 环境变量提供令牌。工具每次输出一个 JSON 结果，不自动重试写请求；网络超时后应先读取配置，确认上次写入是否成功。不要将令牌文件提交到版本库。

配置写入通过完整验证后原子保存，返回 `restart_required`；下次服务启动生效。`config` 返回持久配置，`active_config` 返回当前运行配置。曝光档位 1～5 对应 1、3、10、20、30 毫秒，默认档位 3；自动增益固定开启，保持固定曝光时长。`gain_auto` 是只读策略字段，`gain_q10` 仅保留旧配置值供兼容读取；两者均不接受运行时 SET。实际增益读取 `health` 的模拟、数字、ISP 和总增益字段。支持的字段和动作以 `get capabilities` 为准。一个请求不能同时写 `exposure_level` 和 `exposure_us`，也不能跨越 `deploy.json` 与 `camera.conf` 两种存储归属；收到拒绝时请求不保存。动作必须单独发送。

固定曝光模式可用单独的 `live_exposure_level` 请求切换档位，服务和 RTSP 视频连接继续运行。该指令仅更新当前 ISP 曝光范围和帧周期控制预算。服务下次启动时读取持久配置。支持该命令的固件在 `capabilities.live_exposure_level` 中返回 `true`。

```sh
python3 scripts/camera-control.py --token-file /private/camera22.token rtsp://192.168.50.22/live set live_exposure_level=2
python3 scripts/camera-control.py rtsp://192.168.50.22/live get live_exposure_level health
```

SET 成功响应包含 `applied: true`、档位 `live_exposure_level`、目标微秒 `exposure_us` 和 `restart_required: false`。GET 返回 `live_exposure_level` 对象，其中 `level` 与 `exposure_us` 描述当前目标。ISP 参数回读确认目标范围，`health.exposure_us` 提供实际积分时间的最新采样，受传感器行周期量化和收敛影响。重复写入当前档位为幂等操作。响应超时后先 GET 核对当前档位，再决定是否重试。ISP 更新失败时返回 503，已确认恢复的旧档位继续运行。如果 ISP 无法确认恢复，服务退出并由监督器按持久配置恢复。

协议请求体为 `Content-Type: text/parameters`，最大 1024 字节；参数和值使用 ASCII（ASCII 是 UTF-8 子集）。GET 每行一个查询名，SET 每行 `key: value`，推荐 CRLF 行尾。响应体为 `application/json`，`Content-Length` 是字节数。GET 空体保留媒体 keepalive 行为。控制请求不需要先 SETUP 媒体会话，播放路径保持原有行为。

SET 使用 `Authorization: Bearer <token>`。缺失或错误令牌返回 401，未知/非法参数通常返回 451，格式错误返回 400，忙碌动作返回 455。重复参数和未知字段整体拒绝。重启/reload 动作在成功响应全部交给 TCP socket 后才安排退出并由服务监督器重启；这保证响应发送顺序，不保证客户端已经收到它。断连前未能完整发送响应的动作取消。

五档与自动增益不能保证适合所有镜头和昼夜光照：强日光、大光圈下，即使第 1 档 1ms 与最低 1× 增益也可能过曝。`health.gain_at_minimum` 只表示增益已经到下限，不是自动测得过曝。可按画面和实际亮度评估更短的自定义 `exposure_us`；设置后 `exposure_level=0`，再通过重启、`active_config` 与 `health` 核对。主机配置解析接受 1～1,000,000us，并限制在当前帧周期和同步窗口内；这不是传感器可实现范围的承诺。传感器以行时间量化，当前未取得 SC4336P 最小积分行数的可审查来源，也未实测 100/125us；不要把这些数值写成已验证档位。

一键烧录工具会为新事务生成独立主机令牌文件，并在离线根文件系统安装阶段写入 `/data/config/control.token`；无需另外用 Telnet 配置运行控制密码。普通可复用包中没有控制密钥，尚未注入有效令牌时所有写入拒绝。升级同一设备需显式向烧录工具提供 `--control-token-file` 保留其旧令牌，主机控制 CLI 使用最终 JSON 的 `control_token_file`。
