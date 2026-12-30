<picture>
  <source media="(prefers-color-scheme: dark)" srcset="frontend/src/brand/B-Horizontal-reverse.svg">
  <img src="frontend/src/brand/B-Horizontal.svg" alt="AscendFIRst" width="320">
</picture>

# 昇腾算子自主研发工作台

AscendFIRst（Focused Intelligent Research SuperAgent）用于 Ascend C 算子的开发、调试与持续调优。用户在主对话中指定工程、设备、验收条件和预算。后台工单组织多轮研发，把候选源码、实测结果和交付版本保存在本地。

[下载 v1.1.0](https://github.com/MiseinDeng/AscendFIRst/releases/tag/v1.1.0) · [安装与升级](INSTALL.md) · [使用指南](docs/workbench.md) · [实测复盘](docs/batch-matmul-max-sum.md) · [参与开发](CONTRIBUTING.md)

## Ticket 持有任务，Session 承载思考过程

一次调优可能跨越几十轮实验。用户通过同一个主对话引导研发、调整预算、取回成果。后台的规划器和编排器可以更换会话，从工单读取目标和证据，继续使用已有的源码与剩余额度。

| 研发中的选择 | 工作台如何支持 |
| --- | --- |
| 并行探索多条路线 | 规划器（Planner）可以委托另一位规划器独立审计，也可以让多位编排器（Coder）在独立草稿上实现候选。角色可以相互委托，共享工单预算。 |
| 复用落选版本 | 按版本回读源码与差异，保留局部有效的改动。组合后的新版本需要重新验证，不能继承父版本的成绩。 |
| 让用户先取走可用成果 | 通过验收后可冻结阶段版本。后续实验继续，已经交付的 ZIP 仍保留当时的源码、差异与验证报告。 |

调优 BatchMatmulMaxSum 时，综合耗时从第 13 轮的 80.33 μs 降至第 15 轮的 25.37 μs，一个长 K 输入却从 23.16 μs 增至 28.22 μs。规划器把旧版编号和逐点结果交给新的编排器。后续整合版把该输入的耗时降回了约 23.5 μs。同一张工单也暴露了一个缺口，旧稿可查，后来的纠错记录却未必随它一起返回。

[阅读实测复盘 · 67 轮真机实验中的版本交接、换向与证据缺口](docs/batch-matmul-max-sum.md)

## 离线验证一次交接

在完整源码根目录运行。需要 Python 3.10 或更高版本，其 SQLite 应支持 JSON、FTS5 trigram 和 `RETURNING`。无需模型密钥、CANN 或 NPU。

```sh
python -B -m examples.ticket_handoff
```

[交接示例](examples/ticket_handoff/__main__.py)让一位编排器改写求极差的函数，再将草稿交给另一份委托验证。两次运行只改变 `resume`。模型回复由脚本提供，调度、文件交接、独立校验与 ZIP 交付均由实际 Runtime 执行。

| 交接方式 | 编排器会话数 | 验证时能看到此前的写文件调用 | 元素访问次数 |
| --- | ---: | --- | ---: |
| 只接手草稿 | 2 | 否 | 24 → 12 |
| 续用原会话 | 1 | 是 | 24 → 12 |

两组都把求最大值和最小值的两次遍历合成一次。示例会打开交付包，核对源码和评测编号，并确认原工程中的 `span.py` 保持不变。元素访问次数只用于校验示例，不能换算为 NPU 加速比。

## 接入实际工程

从源码启动工作台，或按照[安装说明](INSTALL.md)安装 wheel 后运行 `ascendfirst web`。从 1.0 升级前请先退出服务，备份完整工作区。

```sh
python cli.py web
```

在「工作区设置」配置模型、登记可信工程并选择执行环境。已有[评测脚本](examples/existing_project/README.md)可直接接入。规划器和编排器可分别选择模型，也可[接入 Codex CLI](INSTALL.md#可选接入-codex-cli)。

> 保持算子接口和参考实现不变。在现有精度测试全部通过的前提下，持续优化 15 组输入的综合耗时，最多运行两小时。保留可下载的阶段版本。

工作台提供 [Ascend C 开发方法](ascendfirst/operator_skills/)、按版本检索的文档与 SDK 声明查询。Agent 自行选择调优方向，工程契约限定可写文件、验证程序、比较条件和选优规则。NPU 实测需要另备兼容的设备与工具链。

**执行与费用**　默认「工程内自动」允许在授权范围内执行命令。副本保护工程原件，命令仍拥有运行账户的系统权限。持续工单在未设总量上限时可能一直消耗模型和设备资源。停止主对话不会停止已建工单。

## 开发者文档

- [运行时架构与源码入口](docs/runtime.md) · [并行研发与版本回溯](docs/work-versions.md)
- [昇腾能力与验收边界](docs/operator-acceptance.md) · [FusedSiLUAdd 真机示例](examples/fused_silu_add/README.md) · [可选知识库 MCP](docs/knowledge-mcp.md)
- [部署、权限与恢复](DEPLOY.md) · [GitCode 镜像](https://gitcode.com/misein/AscendFIRst)

## 设计参考与许可

工单与执行者分离的设计借鉴了 [DeepSeek SuperAgent 研究原型](https://github.com/deepseek-ai/dsh-superagent-prototype)，事件驱动与中断恢复参考了 [Agent Autoloop](https://github.com/KKKKhazix/agent-autoloop)。昇腾算子开发方法由本项目编写，工作流调研参考了 [CANNBot 与 CANNBot Skills](UPSTREAM.md)。

自研代码采用 [MIT 许可](LICENSE)。第三方代码及材料的来源、改动和许可见[来源清单](UPSTREAM.md)、[版权声明](NOTICE)及[第三方许可全文](frontend/THIRD-PARTY-NOTICES.txt)。
