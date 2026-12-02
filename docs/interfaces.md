# 应用接口

## 配置

`camera.conf` 为严格的 `key=value` 格式，支持空行和整行 `#` 注释。拒绝未知键和非法数值。配置先写临时文件、`fsync`，再通过同文件系统 `rename` 替换并同步目录。

| 字段 | 范围／值 |
| --- | --- |
| device_id | 1～63 个字母、数字、`_-.` |
| sensor | sc4336p / sc450ai / sc500ai / imx662，需相应硬件与驱动 |
| codec | h264 / h265 |
| width / height | 偶数，640～2560 / 360～1440，默认 1920 / 1080 |
| fps | 1～30；Sensor 原生采集 30 FPS，VPSS 输出可降帧 |
| bitrate_kbps | 64～20000，rc_mode=cbr / vbr |
| gop | 1～300，Normal P |
| rtsp_port | 1～65535 |
| interface | Linux 网口名 |
| ip / netmask / gateway | IPv4；0.0.0.0 网关表示不添加默认路由 |
| mirror / flip | 0 / 1 |
| ptp_domain | 0～127 |
| freeze_timeout_ms | 1000～60000 |
| watchdog | 0 关闭，1 必须可用，2 自动检测（默认）；需 `/dev/watchdog` |
| ae_auto / exposure_us / gain_q10 | 自动曝光或手动曝光微秒／Q10 增益 |
| awb_auto / wb_r / wb_g / wb_b | 自动白平衡或 Q8 四通道增益（两路 G 共用设置） |
| drc / denoise / sharpen / dehaze | DRC、Bayer/3DNR、锐化、去雾开关 |
| gamma / shading / defect_pixel / ldci | Gamma、镜头阴影、动态坏点、局部对比度开关 |
| brightness / contrast / saturation | 0～100 |
| wdr | 0 / 1；需 sc450ai 或 sc500ai 的相应 WDR 模式，sc4336p 线性模式拒绝开启 |
| low_delay / profile / jpeg_quality | 低延迟队列、H264 profile 0～2、JPEG 质量 1～99 |
| ptp_mode | software / off |
| capture_pts_assumed | 1 使用显式 VI PTS 采集参考假设；0 不生成采集参考时间 |

`deploy.json` 为独立的运行时部署配置，格式如下。四个 `network` 字段必填，拒绝重复键、未知键与非法地址。字段使用不含 JSON 转义的 ASCII 字符。

```json
{
  "target": {"factory_ip": "192.168.1.168", "telnet_port": 23},
  "network": {
    "interface": "eth0", "ip": "192.168.50.21",
    "netmask": "255.255.255.0", "gateway": "0.0.0.0"
  }
}
```

```sh
camera_ctl -c ./camera.conf apply-deploy ./deploy.json
camera_ctl -c ./camera.conf get ip
camera_ctl -c ./camera.conf set bitrate_kbps 6000
```

JSON 修改后通过 `configure-runtime.sh` 应用到地址别名和应用配置。编码参数变更后重启应用。Rootfs 启动时读取 `/data/config/deploy.json`；不存在时才从默认模板复制，已有配置不会被模板覆盖。

## 服务与本机控制

```sh
camera_service -c /data/config/camera.conf
camera_service --check-config -c /data/config/camera.conf
camera_ctl status
camera_ctl frame
camera_ctl frames 0
camera_ctl restart
camera_ctl reload
camera_ctl health
camera_ctl idr
camera_ctl snapshot
camera_ctl raw
camera_diag
```

控制通道为 UNIX stream socket，默认 `/run/camera/control.sock`，权限 `0660`。服务和客户端均可通过 `-s` 指定路径。命令以换行结束，状态与单帧响应为 JSON。`frames N` 返回 NDJSON：首行为缓存范围，后续为序号大于 N 的元数据。缓存最多 128 帧；消费者应检查可用范围，避免将缓存窗口以外的数据当作已取得。

`frame_seq` 在同一内核 `boot_id` 和运行目录内通过预留序号段保证应用重启后不重复。异常退出可造成序号空洞。`frames_encoded` 是本进程实际编码输出计数，不等同于帧序号，也不等同于 Sensor 采集计数。

## 视频与时间

RTSP URL 为 `rtsp://ADDRESS:PORT/live`，单路 H.264 或 H.265，最多 4 个客户端。支持 OPTIONS、DESCRIBE、SETUP、PLAY、PAUSE、GET_PARAMETER、TEARDOWN；支持 UDP unicast 与 TCP interleaved。RTP 使用动态 PT 96、90 kHz 时钟；H.264 FU-A 与 H.265 FU 分片在同一访问单元最后一个 RTP 包设置 Marker。RTCP 为复合 SR + SDES/CNAME。TCP 慢客户端断开，避免视频队列无限积压。

当前接口没有 RTSP 鉴权。网络访问控制由部署环境提供。Telnet 使用保留的账号认证，并由 init 监控。

逐帧字段包含 `device_id`、`boot_id`、`frame_seq`、`raw_pts`、`capture_timestamp_ns`、`monotonic_timestamp_ns`、`encode_timestamp_ns`、`send_timestamp_ns`、`rtp_timestamp`、`clock_offset_ns`、`clock_uncertainty_ns`、`timestamp_source`、`time_scale`、`sync_state`、`timestamp_valid`、`pts_discontinuity`。

MPP VENC PTS 按微秒约定映射 RTP 媒体时钟。原始值始终保留。VI 帧 PTS 与 VENC PTS 精确匹配后，通过 MPP 当前时基与本机时钟采样计算采集参考时间。`capture_pts_assumed=1` 时明确标记 `capture_assumed=true`、`timestamp_source=VI_PTS_ASSUMED_CAPTURE`；只有 PTP LOCKED 且映射有效时才标记 UTC 有效。不确定性计入时基采样预算与曝光时长。该标记表示在所列假设下的时间映射有效，不代表曝光精度经过台架标定。

关闭该假设或匹配失败时，`capture_timestamp_ns=0`、来源为 `MPP_VENC_UNVERIFIED`、时间尺度 UNKNOWN、有效性 false、不确定性 `UINT64_MAX`。编码及发送字段使用单调时钟。`send_timestamp_ns` 表示交给传输层处理后的时刻，不保证已到达网卡或接收端。

RTCP SR 将媒体时钟与发送时的系统墙钟估计相关联，不代表真实曝光 UTC。PTP LOCKED 状态也不自动使曝光时间有效。

软件 PTP 使用 LinuxPTP，经本机管理接口观察 SLAVE、GM、UTC 属性及偏差。连续 5 个合格样本后 LOCKED；超过 3 秒无新样本进入 HOLDOVER，超过 30 秒进入 UNSYNCED。NTP 备用脚本拒绝与 PTP 同时运行。网卡能力可用 camera_netprobe 查询。

JPEG 与 RAW 请求为异步：health 中状态 1 表示进行中、2 表示成功、负值表示错误。文件分别在 `/tmp/camera/snapshot.jpg` 和 `/tmp/camera/raw.bin`；RAW 的尺寸、格式、stride 与原始 PTS 在相邻 raw.json。请求超时自动释放硬件资源。health 同时提供 VI 硬件丢帧、编码间隔丢帧估计、资源占用及 RTCP RR 的丢包、90kHz jitter 和 RTT；RTT 不是视频端到端延迟。

## 故障

| 错误 | 含义 |
| --- | --- |
| E_CONFIG | 配置非法，拒绝启动 |
| E_ALREADY_RUNNING | 运行目录已被服务锁定 |
| E_CONTROL_SOCKET / E_RTSP_BIND | 控制接口／视频端口不可用 |
| E_MPP_INIT / E_MEDIA_INIT | 媒体初始化失败 |
| E_MEDIA_STREAM | 编码流读取失败 |
| E_VIDEO_FREEZE | 超时无编码帧；退出后由 init 重新拉起 |
| E_FRAME_SEQUENCE | 帧序号预留失败，避免产生重复标识 |
| E_WATCHDOG_OPEN | 显式启用的硬件看门狗不可用 |
| E_KERNEL_ABI / E_MMZ_LAYOUT | 内核版本或预期内存保留布局不匹配 |
| E_PTP_EXIT | 时间同步进程退出 |
| W_CONFIG_VOLATILE | 未配置持久化 `/data`，配置仅保存在 RAM |

`camera_latency` 通过绝对 CLOCK_MONOTONIC 定时输出 CSV 调度延迟和 P99/最大值。只有显式 `-p` 时设置 FIFO 调度，不自动调整其他线程优先级。
