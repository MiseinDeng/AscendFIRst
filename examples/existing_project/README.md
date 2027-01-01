# 接入已有评测脚本的工程

在主对话中选择已登记的本地工程后，说清楚要改的行为、保留的接口和验收目标。工程没有 `ascendfirst.json` 时，主对话可为这次工单冻结一份执行契约。原目录无需预先补文件。默认模式在已获授权的范围内自动执行，首次启用额外资源或扩大预算时可能需要确认。

例如先交代「输入是变长向量，空向量也要支持，参考实现不许改」，再说「按刚才的要求实现，在工程原有测试上验收，交给我能下载的版本」。建单可引用这两条原文。接入助手负责识别脚本入口、校验条件和可写文件。工单详情里可以查看使用的输入和执行目标。

如果只想尽量提速，直接说「在正确性不变的前提下持续降低耗时，最多运行两小时，先保留通过验证的版本」。计时最优值可以用来选优。只有明确给出的验收阈值才应写进 `criteria`。试跑得到的数值可留在交接说明里。

## 用已有脚本

下面的示例假设 `scripts/check.py` 会独立核对业务结果，并在标准输出写一个 JSON 对象。`matches` 是布尔值，`median_ns` 是有限数值。脚本参数、实际字段和单位以你的工程为准。

```json
{
  "writable": ["kernel.py"],
  "trusted_execution": ["scripts"],
  "stages": [
    {
      "name": "check",
      "command": ["{python}", "-B", "scripts/check.py", "{work_dir}"],
      "verify": true,
      "stdout_json": {"verified": "matches", "metrics": {"latency": "median_ns"}}
    }
  ],
  "metrics": [{"name": "latency", "unit": "ns", "direction": "min"}]
}
```

阶段按数组顺序执行，名称唯一。也兼容按名称排列的旧版对象。当前目录 `{source_dir}` 是待测源码，共用产物放 `{work_dir}`，阶段文件放 `{stage_dir}`。`script` 可提供额外脚本文本，命令中用单独的 `{script}` 参数引用它。

也可将报告写入 `{result_path}`，格式为 `{"verified":true,"metrics":{"latency":416}}`，数值和布尔值都须来自实际对照。普通命令成功只说明进程正常退出。用于构建、预处理或只报告退出码的测试可以作为 `verify=false` 的阶段，独立校验由其他阶段承担。

硬件评测时，用 `measurement_protocol` 声明计时边界，并在报告的 `comparison_context.protocol` 提供实际口径。`acceptance.require_comparison_context` 可要求比较各次的环境、输入域和计时条件。参见 [直调样例](../fused_silu_add/README.md)。

## 用独立校验函数

若工程缺少覆盖用户要求的对照，可在 `contract.python_check` 提供 Python 源码，定义 `check(source_dir, work_dir)`。两个参数都是 `pathlib.Path`，返回布尔值，或含布尔 `verified` 的字典。建议保留已测样本和失败信息，便于按运行编号回读。函数与已有阶段可组合，原版和候选都用同一份校验。

在主对话中进行本地试验时，`run_command` 默认使用本轮共享副本 `copy`，`fresh` 每次创建原工程的干净副本，`project` 在原目录运行。文件读取默认看原工程，`workspace="copy"` 可读实验副本。建单时按需移交两类材料。

- `draft_from_copy` 选择已试过的可写业务文件，形成未验证的起始草稿。临时生成的其他文件不会自动进入候选。
- `contract.python_check` 或阶段的 `script` 可用 `{"from_copy":"check.py"}` 引用副本里的脚本。工作台在申请执行前取出正文并冻结，远端使用本地生成的快照。

工单内的 `run_probe` 可以临时替换可写文件或停在已有的某个阶段，用于验证猜想。每次计入评测，无权修改正式检查器、覆盖草稿或参与选优。主对话可用 `read_ticket(ticket_id, run_id)` 列出当时的证据，工单内用 `read_run(run_id)`。传 `artifact` 和 `offset` 分页，传 `query` 定位文本。

[接手工程测试](../../tests/test_project_intake.py) 覆盖已有构建、校验、计时入口和一次性契约。[委托场景测试](../../tests/test_agents.py) 覆盖从副本移交、未达标候选、恢复与实际交付。
