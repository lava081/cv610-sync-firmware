# RT 媒体驱动

驱动来源固定为 [OpenIPC/openhisilicon](https://github.com/OpenIPC/openhisilicon/tree/9a71ac607d7f05d5486057887c3082a4b3c3fbfc) 提交 `9a71ac607d7f05d5486057887c3082a4b3c3fbfc`。CV6xx 路径包含 OSAL/MMZ/MIPI 等源码、媒体核心封装和厂商核心 `.o`；它不是完整开源的 MPP 实现。核心版本为 `HI3516CV610_MPP_V1.0.2.0 B051 Release`。

先构建带认证维护环境和板级设备树的 RT 内核，再运行：

```sh
bash scripts/build-rt-media.sh
```

默认内核输入为 `build/kernel-rt-built/`，模块输出为 `build/rt-media-output/`。构建使用独立完整源码树，复制内核的有效配置并应用对应补丁，产生真实 vmlinux 导出表和生成头。可用 `RT_BASE_KERNEL_DIR` 改内核输入，或用 `RT_KERNEL_ROOT` 指定已准备好的匹配树；`RT_MEDIA_SOURCE`、`RT_MEDIA_OUTPUT` 和 `JOBS` 分别配置媒体源码、输出和并发数。目录覆盖参数使用绝对路径。

OSAL 锁通过指针封装分配，RT 适配使用公共 `linux/spinlock.h` 选择正确锁定义。构建重编源码与封装，并通过不带 `-w` 的严格 modpost 检查导出闭包；回执记录实际 ELF 的完整 vermagic、SHA256、许可标签及其内核配置、vmlinux 和导出表身份。最终[板级重封装](kernel-rt.md)再次核对实际模块与内核。

驱动内部 `open_*` 名称及所需参数由 RT 加载器配套处理。设备接口或 MPP API 的 `ot_*` 名称本身不代表内核变体，不能仅按前缀改写 API 或混入其他内核的模块。

## 开源与商用边界

上游根 LICENSE 为 GPLv3，部分 OSAL 模块标记 GPL，媒体核心封装标记 `Proprietary`。根许可证与源码封装不足以证明厂商核心对象具有商用产品制造、销售和再分发授权；GPLv3 源码与 GPL-2.0-only Linux 的组合许可也应单独核实。本工程不把第三方源码或二进制复制进 Git，构建工具也不判断使用者是否已取得相应授权。

私有制品保留上游输入归档、补丁、内核配置和许可证据。发布时应针对每个组件核实适用许可及授权，提供相应源码与通知；成功生成 `.ko`、通过符号检查或设备运行正常都不能替代这些工作。
