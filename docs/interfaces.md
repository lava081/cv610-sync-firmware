# 应用接口

当前运行目标为 Linux 5.10.221-rt113 PREEMPT_RT 与精确匹配的重编媒体模块。服务启动前须通过 `camera-media-ready` 核验内核、加载回执和完整模块集合；原厂内核模块不参与运行。

## 配置

`camera.conf` 为严格的 `key=value` 格式，支持空行和整行 `#` 注释。拒绝未知键和非法数值。配置先写临时文件、`fsync`，再通过同文件系统 `rename` 替换并同步目录。

| 字段 | 范围／值 |
| --- | --- |
| device_id | 1～63 个字母、数字、`_-.` |
| sensor | sc4336p / sc450ai / sc500ai / imx662，需相应硬件与驱动 |
| codec | h264 / h265 |
| width / height | 偶数，640～2560 / 360～1440，默认 1920 / 1080 |
| fps | 1～30；UTC 同步和 GPIO 外参考模式支持 SC4336P 线性模式的 3～30 FPS，Sensor 连续采集 |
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
| frame_sync | software / external / off；分别为 UTC 同步、GPIO 外参考锁相和连续自由运行，发货默认 software |
| frame_phase_us | UTC 网格或 GPIO 参考边沿之后的采集相位，默认 0；须小于 1000000/fps |
| frame_tolerance_us | 帧相位控制容差，10～2000 微秒，默认 50；不是实测精度保证 |
| frame_sync_gate | 1 在同步模式未锁定时抑制视频输出；0 保留诊断视频，元数据仍标记未同步 |
| external_edge | GPIO 外参考采用 rising 或 falling，默认 rising；仅下次启动服务生效 |

`deploy.json` 为独立的运行时部署配置，格式如下。四个 `network` 字段必填；`capture` 出现时必须指定 `mode`。拒绝重复键、未知键与非法地址。字段使用不含 JSON 转义的 ASCII 字符。

```json
{
  "target": {"factory_ip": "192.168.1.168", "telnet_port": 23},
  "network": {
    "interface": "eth0", "ip": "192.168.50.21",
    "netmask": "255.255.255.0", "gateway": "0.0.0.0"
  },
  "capture": {
    "mode": "synchronized",
    "phase_us": 0,
    "tolerance_us": 50,
    "gate_unsynced": true,
    "exposure_us": 10000,
    "trigger_edge": "rising"
  }
}
```

```sh
camera_ctl -c ./camera.conf apply-deploy ./deploy.json
camera_ctl -c ./camera.conf get ip
camera_ctl -c ./camera.conf set bitrate_kbps 6000
```

JSON 修改后通过 `configure-runtime.sh` 应用到地址别名和应用配置。编码参数变更后重启应用。Rootfs 启动时读取 `/data/config/deploy.json`；不存在时才从默认模板复制，已有配置不会被模板覆盖。

可写 UBIFS/JFFS2 根文件系统中的 `/data/config` 直接用于持久化，不要求另建数据卷；配置也可保存在已核验并挂载的可写持久 `/data` 卷上。启动时保留已有配置，模板仅补充缺失文件。只读或无法写入的文件系统会保留可读取的配置后使用 RAM 回退，并报告 `W_CONFIG_VOLATILE`；此时修改不能保证跨设备重启保留。`/run/camera/config-storage` 的首行为 `persistent` 或 `volatile`，可用于核对当前存储模式。

`capture.mode` 支持 `synchronized`（固定 UTC 帧时刻、软件 PTP）、`external`（GPIO 周期脉冲作为同步参考，连续采集软件锁相）和 `free_running`。采集参考和 `trigger_edge` 的切换仅在下次启动服务时生效；`reload` 返回需要重启时，执行 `restart` 或重新运行 `board-run.sh`。服务通过 `--deploy PATH` 在每次启动时重新读取 JSON，修改该文件无需编译或重新打包；省略 `--deploy` 可继续使用单独的 camera.conf。

UTC 同步和 GPIO 外参考模式会选择固定手动曝光，`capture.exposure_us` 设置各机共同的曝光时长；曝光加 500 微秒须小于当前 `1000000/fps` 微秒周期。省略 `capture` 的旧 JSON 保留 camera.conf 中的采集模式及曝光设置，省略 `trigger_edge` 保留默认或已保存的边沿设置。GPIO 外参考只使用现有 J10 PIN4（GPIO1_4）和 PIN5（GND），周期脉冲由内核 GPIO 边沿时间戳提供参考，控制器调整 SC4336P 帧周期来锁相。Sensor 始终连续采集，单个脉冲不是单次曝光命令；无参考或失去参考时默认阻断不合格的视频输出。该模式不依赖 PTP 锁定，具体接线及 3.3V 输入要求见 [GPIO 外参考接口](external-trigger.md)。

## 服务与本机控制

```sh
camera_service -c /data/config/camera.conf --deploy /data/config/deploy.json
camera_service --check-config -c /data/config/camera.conf --deploy /data/config/deploy.json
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

逐帧字段包含 `device_id`、`boot_id`、`frame_seq`、`raw_pts`、`capture_timestamp_ns`、`monotonic_timestamp_ns`、`encode_timestamp_ns`、`send_timestamp_ns`、`rtp_timestamp`、`clock_offset_ns`、`clock_uncertainty_ns`、`timestamp_source`、`time_scale`、`sync_state`、`timestamp_valid`、`pts_discontinuity`，以及以下采集同步字段：

| 字段 | 含义 |
| --- | --- |
| sync_reference | PTP_UTC、GPIO_MONOTONIC 或 NONE，分别表示 UTC 网格、GPIO 单调时钟参考和自由运行 |
| utc_frame_id | UTC 模式的共同帧网格槽号；GPIO 外参考模式固定为 0 |
| target_capture_timestamp_ns | UTC 模式的目标采集时刻；GPIO 外参考模式固定为 0 |
| target_capture_monotonic_ns | GPIO 外参考模式的本机单调时钟目标采集时刻 |
| reference_frame_id | 本机观测的参考序号，不是跨设备全局触发计数 |
| reference_epoch | 本机参考重建的分段编号，配合参考序号判断参考连续性 |
| reference_age_ns | GPIO 参考边沿的年龄，用于识别参考是否陈旧 |
| capture_phase_error_ns | 估算采集时刻减去当前参考下的目标时刻；正值表示晚于目标 |
| frame_sync_state | 采集相位控制状态，独立于 PTP 的 `sync_state` |
| frame_sync_valid | 此帧满足当前参考、采集关联、相位及连续性检查；GPIO 外参考下不代表 UTC 有效 |
| clock_uncertainty_estimated | 固定为 true，时钟不确定性字段是工程估计 |
| clock_error_bound_valid | 固定为 false，未给出已验证的绝对时间误差上界 |

同步模式以 UTC Unix epoch 为共同起点，目标时刻为 `phase_us × 1000 + floor(utc_frame_id × 1000000000 / fps)`。例如 30 FPS、相位 0 时，目标为每秒内的 0、33333333、66666666、100000000 纳秒等；按槽号计算，避免整数周期累积舍入漂移。各台设备必须使用同一帧率、相位和曝光时长。控制器根据 VI 采集时间观测调整 Sensor 帧周期，RTP 和元数据保留实际采集时间关系。

| frame_sync_state | 含义 |
| --- | --- |
| OFF | 连续自由采集，未启用相位控制 |
| WAIT_CLOCK | 等待软件 PTP 锁定；未声明帧相位同步 |
| WAIT_REFERENCE | 等待 GPIO 周期参考稳定，或先前参考已失效 |
| ACQUIRING | 当前参考可用，正在调整 Sensor 相位或积累稳定帧 |
| LOCKED_ESTIMATED | 连续采集观测满足可配置的相位残差窗口；物理曝光精度仍依赖时间戳语义与标定 |
| ACTUATOR_LIMIT | Sensor 帧率或曝光预算限制了所需调整，不能声明满足同步条件 |
| FAULT | 采集时间关联或 Sensor 控制失败 |

默认 `gate_unsynced=true`：UTC 或 GPIO 外参考尚未锁定、失锁或当前帧未满足同步条件时，连续采集、编码和诊断仍继续，RTSP 不输出这些帧。门控重新开放时请求 IDR，并从随机访问帧恢复输出。`send_timestamp_ns=0` 表示此帧尚未交给视频传输层，包括被门控或等待 IDR 的帧。设为 false 可输出未对齐的诊断视频，但不会把其 `frame_sync_valid` 标成 true。

服务重启或设备复位后，自动读取 `/data/config/camera.conf` 和 `/data/config/deploy.json`，重新获取授时和采集相位资格；UTC 模式须先取得有效 PTP 锁定，再取得连续合格的采集相位帧，才自动恢复视频，无需人工重启服务。等待期间 RTSP 连接和 PLAY 可以成功，但没有视频 RTP；查看 `sync_state`、`frame_sync_state` 和 `frame_sync_valid` 区分等待授时、等待相位收敛与视频故障。播放器应在断线后自动重连，等待新的随机访问帧。`/run` 中的临时配置会随设备复位消失，不会覆盖上述持久配置或改变默认同步要求。

`tolerance_us=50` 是可配置的相位残差控制目标，不是软件 PTP 的绝对精度承诺，也不是跨摄像头曝光时差已达到 50 微秒的证明。当前 Sensor 模式的行周期、可调帧率范围、时钟误差、采集时间关联及曝光标定都会影响可达到的精度。达到 Sensor 帧率上限时没有任意加速余量，状态会反映控制限制。

MPP VENC PTS 按微秒约定映射 RTP 媒体时钟。原始值始终保留。VI 帧 PTS 与 VENC PTS 精确匹配后，通过 MPP 当前时基与本机时钟采样计算采集参考时间。`capture_pts_assumed=1` 时明确标记 `capture_assumed=true`、`timestamp_source=VI_PTS_ASSUMED_CAPTURE`；只有 PTP LOCKED 且映射有效时才标记 UTC 有效。不确定性计入时基采样预算与曝光时长。该标记表示在所列假设下的时间映射有效，不代表曝光精度经过台架标定。

关闭该假设或匹配失败时，`capture_timestamp_ns=0`、来源为 `MPP_VENC_UNVERIFIED`、时间尺度 UNKNOWN、有效性 false、不确定性 `UINT64_MAX`。`clock_uncertainty_ns` 计入的时钟偏差、软件采样和曝光预算属于估计，不能排除网络非对称等未测量误差。MPP 暴露的曝光读数来自 ISP 状态采样。切换实时曝光后，本次服务运行使用历次切换前后的最大目标曝光与最近读数中较大的值计入曝光预算。编码及发送字段使用单调时钟。非零 `send_timestamp_ns` 表示交给传输层处理后的时刻，不保证已到达网卡或接收端。

RTCP SR 将媒体时钟与发送时的系统墙钟估计相关联，不代表真实曝光 UTC。PTP LOCKED 状态也不自动使曝光时间有效。

软件 PTP 使用 LinuxPTP，经本机管理接口观察 SLAVE、GM、UTC 属性及偏差。连续 5 个合格样本后 LOCKED；超过 3 秒无新样本进入 HOLDOVER，超过 30 秒进入 UNSYNCED。NTP 备用脚本拒绝与 PTP 同时运行。网卡能力可用 camera_netprobe 查询。

GPIO 外参考模式不要求 PTP 已锁定。参考必须是与配置帧率相符的连续稳定周期信号，控制器以连续 Sensor 采集观测反馈。采集和编码持续运行；没有参考边沿或参考失效时，默认阻断视频输出。GPIO 参考编号由本机独立观测，跨机配对须另外定义共同编号协议或结合可信 UTC 时间。`utc_frame_id` 与目标 UTC 字段在 GPIO 模式保持 0，帧相位有效性与 UTC 有效性分别报告；需要 UTC 采集时间时，仍要求独立 PTP 锁定与采集时间映射有效。

JPEG 与 RAW 请求为异步：health 中状态 1 表示进行中、2 表示成功、负值表示错误。文件分别在 `/tmp/camera/snapshot.jpg` 和 `/tmp/camera/raw.bin`；RAW 的尺寸、格式、stride 与原始 PTS 在相邻 raw.json。请求超时自动释放硬件资源。health 同时提供 VI 硬件丢帧、编码间隔丢帧估计、资源占用及 RTCP RR 的丢包、90kHz jitter 和 RTT；RTT 不是视频端到端延迟。

## 故障

| 错误 | 含义 |
| --- | --- |
| E_CONFIG | 配置非法，拒绝启动 |
| E_DEPLOY_CONFIG | 部署 JSON 非法或与采集配置约束冲突 |
| E_ALREADY_RUNNING | 运行目录已被服务锁定 |
| E_CONTROL_SOCKET / E_RTSP_BIND | 控制接口／视频端口不可用 |
| E_MPP_INIT / E_MEDIA_INIT | 媒体初始化失败 |
| E_MEDIA_STREAM | 编码流读取失败 |
| E_VIDEO_FREEZE | 超时无编码帧；退出后由 init 重新拉起 |
| E_FRAME_SEQUENCE | 帧序号预留失败，避免产生重复标识 |
| E_FRAME_SYNC_ACTUATOR | Sensor 帧周期调整失败，停止声明帧相位锁定 |
| E_GPIO_REFERENCE | GPIO 外参考输入资源不可用、被占用或与固定板级接口不匹配 |
| E_GPIO_REFERENCE_READ | GPIO 边沿事件读取失败 |
| E_CLOCK_STEP | 检测到系统墙钟跳变，撤销时钟同步有效状态 |
| E_WATCHDOG_OPEN | 显式启用的硬件看门狗不可用 |
| E_KERNEL_ABI / E_MMZ_LAYOUT | 内核版本或预期内存保留布局不匹配 |
| E_PTP_EXIT | 时间同步进程退出 |
| W_CONFIG_VOLATILE | 未配置持久化 `/data`，配置仅保存在 RAM |

`camera_latency` 通过绝对 CLOCK_MONOTONIC 定时输出 CSV 调度延迟和 P99/最大值。只有显式 `-p` 时设置 FIFO 调度，不自动调整其他线程优先级。

## 复位诊断

`/data/config/diagnostics.conf` 独立配置持久记录与应用 RAM 环；修改后下次相关进程启动生效，无需编译。默认总预算 4 MiB、每秒摘要、普通记录每 10 秒同步，异常事件请求立即保存。记录使用 boot ID 与 RAW 时间，不把未计划复位推断成已知原因。配置字段、CRC 解码、关机标记及流式导出见 [复位诊断](diagnostics.md)。
