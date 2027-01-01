<picture>
  <source media="(prefers-color-scheme: dark)" srcset="frontend/src/brand/B-Horizontal-reverse.svg">
  <img src="frontend/src/brand/B-Horizontal.svg" alt="AscendFIRst" width="320">
</picture>

# 昇腾算子自主研发工作台

AscendFIRst（Focused Intelligent Research SuperAgent）用于 Ascend C 算子的开发、调试与持续调优。用户在主对话中指定工程、设备、验收条件和预算。后台工单组织多轮研发，把候选源码、实测结果和交付版本保存在本地。

[下载 v1.2.0](https://github.com/MiseinDeng/AscendFIRst/releases/tag/v1.2.0) · [安装与升级](INSTALL.md) · [使用指南](docs/workbench.md) · [实测复盘](docs/batch-matmul-max-sum.md) · [参与开发](CONTRIBUTING.md)

## Ticket 持有任务，Session 承载思考过程

用户通过工作区的主对话管理多个工程。每张研发工单（Ticket）保存任务目标和剩余预算，关联源码版本与评测记录。**接手同一份草稿时，既可以沿用原工作会话（Session），也可以开启新会话。** 接手者按需查回代码和实测结果，用户无需重述前几轮的调优过程。

![AscendFIRst 系统架构。主对话创建工单，规划器与编排器围绕工单协作，借助昇腾工具链验证候选并回传结果](docs/assets/architecture.png)

规划器（Planner）可以邀请另一位规划器独立审计，也可以把不同方案交给多位编排器（Coder）并行实现。每份委托都有独立的源码草稿，编排器可以把需要权衡的改动交给规划器复核。

图中角色数量仅作示例。每张工单默认最多同时执行 4 份委托，同一独占设备上的评测仍需排队。

工作台按工程约定独立校验和选优。每次晋升后，工单的「可下载版本」会突出显示**当前冠军**。展开「历史冠军」可取回历次入选的源码、差异和评测依据。需要留存当时的验收结论时，还可以[冻结阶段交付包](docs/work-versions.md)。

### 从旧版本取回一条更快的计算路径

调优 BatchMatmulMaxSum 时，15 组输入的综合耗时从第 13 轮的 80.33 μs 降至第 15 轮的 25.37 μs。其中一组长 K 输入（`K = 8192`）却从 23.16 μs 增至 28.22 μs。

规划器把第 13 轮的版本号和两轮的逐项耗时写进委托。新的编排器据此取回旧版的长 K 分支，移植到第 15 轮的实现中。规划器进一步整合后，第 22 轮该输入的耗时降至 23.54 μs，综合耗时仍高于第 21 轮。

**代码可以复用，新版本仍需单独验证。** 这次调优中，基线通过了精度校验，但校验脚本没有向工作台回传实测协议和比较上下文，正式选优因此受阻。67 轮独立真机实验为规划器提供了取舍依据，工单到期时仍无正式冠军或交付包。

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

从源码启动工作台，或按照[安装说明](INSTALL.md)安装 wheel 后运行 `ascendfirst web`。升级前请退出服务并备份完整工作区。1.1.0 的工作区可直接沿用。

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
