# 可选 RT 媒体模块实验

`scripts/build-rt-media.sh` 是独立的主机实验入口，不参与默认固件构建、rootfs 打包或设备部署。它不会访问设备。其产物需要单独进行设备加载、连续采集和延迟验证。

先安装项目交叉编译器并取得锁定的 Linux 依赖，然后运行：

```sh
python3 scripts/fetch-deps.py --kernel
make rt-media-experimental
# 或 bash scripts/build-rt-media.sh
```

脚本使用独立的 `build/rt-media/kernel` 和 `build/rt-media/openhisilicon`，不会改写普通内核的构建目录。可通过 `RT_KERNEL_ROOT` 指定独立且已应用本项目 RT 补丁的完整内核树，通过 `RT_MEDIA_SOURCE` 指定锁定版本的上游源码目录；路径需为绝对路径。`RT_MEDIA_OUTPUT` 和 `JOBS` 可配置输出目录及并发数。复用目录时必须保留已审核的源码与配置，不能用共享的 `third_party/linux-cv610` 作为实验内核树。

驱动来源是 [OpenIPC/openhisilicon](https://github.com/OpenIPC/openhisilicon/tree/9a71ac607d7f05d5486057887c3082a4b3c3fbfc)，固定提交 `9a71ac607d7f05d5486057887c3082a4b3c3fbfc`。CV6xx 路径包含 OSAL/MMZ/MIPI 等源码及厂家提供的媒体核心 `.o`，不是完整开源的 MPP 实现。厂商核心的版本字符串为 `HI3516CV610_MPP_V1.0.2.0 B051 Release`。锁容器使用 OSAL 指针封装，Linux 锁实体在源码层分配和重编；兼容补丁使 OSAL 通过公共 `linux/spinlock.h` 选择 RT 锁定义。

脚本重编全部封装并验证实际模块具有 `5.10.221-rt113` 和 `preempt_rt` ABI 标记。它额外以真实内核导出表执行不带 `-w` 的严格 modpost，检查未解析符号和 GPL-only 导出限制。默认产物位于忽略目录 `artifacts/cam-0.1.0-dev2/rt-drivers/`，含媒体模块、`modules.dep`、逐模块 SHA256/ABI/许可标签、闭包日志及私有输入归档。输入归档只用于本地可复现研究。

这些检查不能证明闭源核心没有中断关闭、锁时序或其他内联假设，也不能代替运行验证。实验模块不会自动加入默认固件。

## 开源与商用边界

上游根 LICENSE 为 GPLv3，部分 OSAL 模块标记 GPL，媒体核心封装则标记 `Proprietary`。根许可证与源码封装不足以证明厂家 `.o` 具有商用产品制造、销售和再分发授权。GPLv3 源码与 GPL-2.0-only Linux 的组合许可也需单独核实。此构建入口及兼容补丁不把第三方源码或二进制复制进本项目 Git，也不作商业发布许可结论。

将实验套件用于固件前，应核实对应权利人的授权和组合许可，并完成模块加载、视频连续性及延迟验证。构建工具记录源码与 ABI 信息，不判断使用者是否已取得商业授权；生成 `.ko` 或 vermagic 相同不能代替这些检查。
