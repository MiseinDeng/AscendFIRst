# Ascend C 直调 FusedSiLUAdd

算子计算 `z = x * sigmoid(x) + y`。输入与输出是一维连续、基址按 32 字节对齐的 FP32 张量，元素数是 8 的倍数。两个固定测试长度为 4,104 和 262,152，覆盖两个工作量级和短末块。此接口未定义 FP16、广播或非对齐长度。

## 接入工单

在 AscendFIRst 仓库中运行以下命令，分别准备已有实现与空实现。

```sh
python examples/fused_silu_add/prepare.py path/to/fused-ready
python examples/fused_silu_add/prepare.py path/to/fused-empty --empty
```

登记准备好的目录后，说明要使用的执行环境。主对话可通过 `probe_environment` 获取实际设备、工具链和 Python，在建单时用 `options.environment` 为本次任务绑定目标和环境变量。也可以自行配置工程的 `target`。项目不预选芯片与版本。工单只允许编辑 `kernel.asc`。已有实现可以直接做对照。空工程通过硬件预检后会产生“`kernel.asc` 为空”的编写反馈，首个通过精度且有完整计时的实现才可用于性能比较。

空工程在 `kernel.asc` 定义 `__global__ __vector__ void fused_silu_add(GM_ADDR x, GM_ADDR y, GM_ADDR out, uint32_t elements)`。受保护的 `launch.asc` 提供设备流及块数。内核按 `GetBlockIdx()` / `GetBlockNum()` 分配互不重叠的输出区间，32 字节作为 GM 拷贝的最小对齐单位。

Linux 目标需要 CMake、CANN 的 ASC CMake 包和 `bisheng`、可导入 CANN 自带 `acl` 模块的 Python 3.10+ 以及可用 NPU。设备内存、传输、流和事件计时直接使用 `acl.rt`，无需安装 PyTorch。本地目标使用启动工作台的 Python，SSH 目标可使用已有目标配置的 `python` 字段。

本工程声明了 `environment_bindings`。工单选定探测过的目标后，工作台自动填入安装脚本、实装版本、编译架构和完整 SoC 名。如果只有一套 SDK，一般只需选择 `target_id` 和可用的 `python`。多个 SDK 并存时用探测到的 `AF_CANN_SET_ENV` 路径选中所需版本。以下变量也可用于手动运行。

| 变量 | 用途 |
| --- | --- |
| `AF_CANN_SET_ENV` | 目标机上官方 CANN 的 `set_env.sh` 绝对路径，或使用 `AF_CANN_HOME` 加已配好的编译和运行环境。 |
| `AF_CANN_HOME`、`ASC_DIR` | 按需指定工具包目录和 ASC CMake 包目录。 |
| `AF_CANN_VERSION` | 可选的期望工具包版本。实装版本从所选 SDK 元数据取得。 |
| `AF_NPU_ARCH`、`AF_NPU_SOC`、`AF_NPU_DEVICE` | 前两项分别取自平台配置的 `NpuArch` 和 ACL 返回的完整 SoC 名。运行前再次核对。第三项是可见设备的逻辑序号，默认 0。虚拟分区的显示名可能与 SoC 不同。 |
| `AF_FUSED_BLOCK_DIM` | 启动块数，默认为 16。 |
| `AF_FUSED_CACHE_BYTES` | 缓存准备缓冲大小，默认为 0，表示无驱逐的重复访问。正数时每次预热及每次计时前改写该大小的 NPU 缓冲并同步；回执记录执行次数和缓冲大小，缓存是否完全驱逐仍待硬件证据确认。 |

如果期望单独检查脚本，在目标 Linux 上配置上述环境后运行 `python -B measure.py /path/to/result.json`。CPU 或缺少工具链的环境会产生 `environment_unavailable`，没有性能指标。

## 核对结果

- 可信 Python 入口在独立 CPU 进程中生成固定输入及 FP32 golden。设备子进程接收输入，加载编译产物并返回结果。CPU 入口逐元素比较首次调用和两种计时末次调用的结果，容差为 `1e-5 + 1e-5 * abs(golden)`，同时检查输入内容未变。结果只覆盖这两组 FP32 数据。
- 当前协议为 `fused-silu-add/native-v2`。每种输入的两种时钟各自沿完整计时路径预热 32 次，再各取 31 个单次同步样本。预热和正式数据分开保存。采样次数是本工程的设置，旧版 `native-v1` 的结果不能直接混用。
- `e2e_us` 包含输出分配、绑定、Host 调度和等待执行流完成。`device_kernel_us` 记录已预分配输出时，两次同流 NPU 事件之间的时间。这个区间可能包含空闲时间。两者均排除编译、数据传输和缓存准备，各自独立采样，不能把差值直接归为框架开销。
- 未请求缓存准备时复用输入。请求后，每个用例先后为两条计时路径各准备 63 次，共 126 次。使用 `acl.rt.memset` 改写独立缓冲并同步，标记为 `requested_unconfirmed`。只有压力操作得到验证，实际 L2 命中情况仍需性能计数器等证据。
- 同一对比须保持输入、设备、编译配置、缓存处理和计时口径一致。观察每对的改善率及其中位数，核对每个输入规模。若相同源码复测的波动足以左右验收，单次过线无法证明稳定收益。
- `native-evidence.json` 保留实际设备和 SDK 版本依据、编译工具版本摘要、源码与载入库摘要、两组输入与 golden 的摘要、逐例精度结果、缓存准备及原始计时。默认主指标为两个用例端到端中位数之和，配对保留逐例和两种时钟的结果。
- 使用正式工单时，分别在独立的项目副本上检查两种入口。空实现成功后的第一份完整报告建立性能起点，之后的候选可与该起点或冠军进行配对。若明确要求相对初始空文件提速，缺少可运行对照，不能给出改善率。
