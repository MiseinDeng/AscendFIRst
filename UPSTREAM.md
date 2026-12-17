# AscendFIRst 的上游来源

## 本次 Web 发行

Python wheel 及 Windows、macOS、Linux 解压包包含 AscendFIRst 自研的本机服务与预构建的 Web 界面。三种解压包还提供独立的 CPU 向量加法示例。

AscendFIRst 自研代码采用 MIT。第三方材料保留原许可。请随分发件保留版权和许可声明。[MIT 许可](LICENSE) · [NOTICE](NOTICE) · [第三方版权及许可全文](frontend/THIRD-PARTY-NOTICES.txt)

## 随包组件

前端依赖以下列入构建结果的模块为准。预构建界面的第三方代码经过打包、转译和压缩。Windows 应用和托盘图标采用项目自有品牌素材，托盘图标的构建方式见源码仓中的 `tools/windows/TRAY_ICONS.md`。

| 用途 | 组件和版本 | 许可 |
| --- | --- | --- |
| 界面 | [Vue](https://github.com/vuejs/core) 的 `@vue/reactivity`、`@vue/runtime-core`、`@vue/runtime-dom`、`@vue/shared`，均为 3.5.47 | MIT |
| Markdown 和链接 | [markdown-it](https://github.com/markdown-it/markdown-it) 15.0.3、[linkify-it](https://github.com/markdown-it/linkify-it) 6.1.1、[mdurl](https://github.com/markdown-it/mdurl) 2.1.0、[punycode.js](https://github.com/mathiasbynens/punycode.js) 2.3.1、[uc.micro](https://github.com/markdown-it/uc.micro) 3.0.0 | MIT |
| HTML 实体 | [entities](https://github.com/fb55/entities) 8.1.0，由 markdown-it 引入 | BSD-2-Clause |
| 代码高亮 | [lowlight](https://github.com/wooorm/lowlight) 3.3.0、[highlight.js](https://github.com/highlightjs/highlight.js) 11.11.2 | 分别为 MIT、BSD-3-Clause |
| 数学公式 | [Temml](https://github.com/ronkok/Temml) 0.14.1 | MIT |
| 工作区事件流 | [eventsource-parser](https://github.com/rexxars/eventsource-parser/tree/v3.1.1) 3.1.1 | MIT |
| 流式消息合并 | [JiuwenSwarm](https://github.com/openJiuwen-ai/jiuwenswarm/tree/67d59801235d9b55aafb947ec948f6b8d6f4052a) 的 `streamDeltaBatcher.ts` | Apache-2.0 |

Temml 0.14.1 的解析器等代码源自 KaTeX。自动渲染中的分隔符处理参考了 Khan Academy 的 Perseus，两者采用 MIT。Temml 的 `src/utils.js` 将 `hyphenate` 和 `escape` 标为改编自早期 React，适用 Apache-2.0。随包声明包含相应版权和许可全文。[Temml 的来源说明](https://github.com/ronkok/Temml#acknowledgements) · [第三方版权及许可全文](frontend/THIRD-PARTY-NOTICES.txt)

前端直接使用 [openJiuwen JiuwenSwarm 的 streamDeltaBatcher.ts](https://gitcode.com/openJiuwen/jiuwenswarm/blob/67d59801235d9b55aafb947ec948f6b8d6f4052a/jiuwenswarm/channels/web/frontend/src/services/streamDeltaBatcher.ts)。原件保存在 `frontend/src/vendor/streamDeltaBatcher.ts`，用于合并正文和思考的流式增量。文件未经修改，SHA-256 为 `eb3ec7563ce307a4d1807f2fc86fcce3d80665ce546f601e2867fc92b23d5f00`。[上游 Apache-2.0 许可](https://gitcode.com/openJiuwen/jiuwenswarm/blob/67d59801235d9b55aafb947ec948f6b8d6f4052a/LICENSE) 已收入随包的前端许可文本。

工作区事件流使用 [eventsource-parser 3.1.1](https://github.com/rexxars/eventsource-parser/releases/tag/v3.1.1) 解析 SSE。模型响应的字节分行和 SSE 解码改编自 [httpx-sse 0.4.3](https://pypi.org/project/httpx-sse/0.4.3/)，适配无额外依赖的同步流、停止和重试。上游 [httpx-sse 解码器](https://github.com/florimondmanca/httpx-sse/blob/0.4.3/src/httpx_sse/_decoders.py) 说明行解码逻辑来自 HTTPX。[httpx-sse 的 MIT 许可](https://github.com/florimondmanca/httpx-sse/blob/0.4.3/LICENSE)与 [HTTPX 的 BSD-3-Clause 许可](https://github.com/encode/httpx/blob/0.28.1/LICENSE.md)随 `ascendfirst/provider_sse.py` 和第三方声明提供。

`ascendfirst/context.py` 中的 `_max_prefix` 使用了与 openJiuwen agent-core v0.1.20 的 `openjiuwen/harness/moa/proposal.py` 相同的二分循环。该实现将搜索独立成函数，允许前缀长度为零，由调用方复核请求大小。相关片段保留 Apache-2.0 说明。[上游代码](https://gitcode.com/openJiuwen/agent-core/blob/5e4daee7588d8cffd15fdcf6a5c295827c97023d/openjiuwen/harness/moa/proposal.py) · [上游许可](https://gitcode.com/openJiuwen/agent-core/blob/5e4daee7588d8cffd15fdcf6a5c295827c97023d/LICENSE)

以下会话压缩和网页工具对应的 agent-core v0.1.22 固定提交为 `296c5d54f5377ca6a6c6e2e977506c5d6523c058`。工作会话压缩改编自 [agent-core v0.1.22 的 FullCompactProcessor](https://gitcode.com/openJiuwen/agent-core/blob/296c5d54f5377ca6a6c6e2e977506c5d6523c058/openjiuwen/core/context_engine/processor/compressor/full_compact_processor.py)（[固定版本](https://pypi.org/project/openjiuwen/0.1.22/)，[Apache-2.0](https://gitcode.com/openJiuwen/agent-core/blob/296c5d54f5377ca6a6c6e2e977506c5d6523c058/LICENSE)）。`ascendfirst/session_compact.py` 复用近期消息保留、工具配对和摘要提取的做法，改用本项目的原生协议分组、权限过滤、用量计量和会话检查点。只对短期会话启用。运行时不依赖完整 agent-core 框架。

网页阅读工具参考 [agent-core v0.1.22 的 fetch_webpage.py](https://gitcode.com/openJiuwen/agent-core/blob/296c5d54f5377ca6a6c6e2e977506c5d6523c058/openjiuwen/harness/tools/web/fetch_webpage.py)，将正文选择、导航过滤和表格提取改为标准库 HTMLParser 实现，保留预格式化代码缩进。改动位于 `ascendfirst/web_page.py`。上游相关部分遵循 [Apache-2.0](https://gitcode.com/openJiuwen/agent-core/blob/296c5d54f5377ca6a6c6e2e977506c5d6523c058/LICENSE)。网页下载由本地工作台直接完成。

搜索结果过滤采用 [agent-core v0.1.22 的导航链接识别规则](https://gitcode.com/openJiuwen/agent-core/blob/296c5d54f5377ca6a6c6e2e977506c5d6523c058/openjiuwen/harness/tools/web/free_search.py)，直接用于 RSS 结果，无模型评分。`ascendfirst/eval.py` 中普通命令的输出截取改编自 [iCode 的有界采集实现](https://gitcode.com/openJiuwen/iCode/blob/02690fea48a155a5767450d125416eb376ca7a67/src/chrys/foundation/platform/output_capture.py#L64)，改为进程回收后在文件中定位读取，保留输出开头和结尾。正式评测仍保留完整日志。[iCode 许可](https://gitcode.com/openJiuwen/iCode/blob/02690fea48a155a5767450d125416eb376ca7a67/LICENSE) 与 [署名](https://gitcode.com/openJiuwen/iCode/blob/02690fea48a155a5767450d125416eb376ca7a67/NOTICE)。

## 设计灵感

DeepSeek SuperAgent 启发了工单与执行者分离的设计，Agent Autoloop 启发了事件驱动的推进和中断恢复。两者均采用 MIT，作为设计参考。[DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype) · [Agent Autoloop](https://github.com/KKKKhazix/agent-autoloop)

## 昇腾算子方法与可选工具

本项目编写的六份算子开发方法及两份参考说明位于 `ascendfirst/operator_skills`。工作流调研参考了 [CANNBot](https://gitcode.com/cann/cannbot/tree/41f52fae31d91010dab573a5a01e9d2811c0ef90) 和 [CANNBot Skills](https://gitcode.com/cann/cannbot-skills/tree/34b3934e870055ec5b6869c0b46dd4d361730a9d)。两仓分别采用 [CANNBot 许可](https://gitcode.com/cann/cannbot/blob/41f52fae31d91010dab573a5a01e9d2811c0ef90/LICENSE)和 [Skills 许可](https://gitcode.com/cann/cannbot-skills/blob/34b3934e870055ec5b6869c0b46dd4d361730a9d/LICENSE)，均为 CANN Open Software License Agreement 2.0。本次发行未捆绑两仓的技能文件、参考模板或插件。源码测试中的 profiling 样本只使用公开字段名和合成数据。

工作台可按需查询 [asc-devkit](https://gitcode.com/cann/asc-devkit) 和昇腾社区。使用者可另行配置 [ascend-doc-mcp](https://www.npmjs.com/package/ascend-doc-mcp) 或 [cannbot-knowledge](https://gitcode.com/cann/cannbot-knowledge/tree/e86ed7ca9a036149ec99223c5fce79bd2e9aeb17/mcp-server) 服务。asc-devkit 和 cannbot-knowledge 的上游代码分别受 [DevKit 许可](https://gitcode.com/cann/asc-devkit/blob/c8c1b9df6bb9cd61c09751c7ef414b89e06af274/LICENSE)和 [Knowledge 许可](https://gitcode.com/cann/cannbot-knowledge/blob/e86ed7ca9a036149ec99223c5fce79bd2e9aeb17/LICENSE)约束。软件包仅包含本项目的适配代码。外部服务、上游知识库、SDK、用户配置和原文缓存不随包提供。获取或转发外部资料时请核对对应版本的许可。

[Codex CLI](https://github.com/openai/codex)、MCP 客户端可选依赖和 WASI 工具链由使用者另行安装并按各自许可使用。

## 历史源码审计

上游源码审计于 2026-11-20 开始。下表仅记录早期研发中审阅或使用过的上游版本及其许可。

| 上游 | 固定版本 | 许可与来源 |
| --- | --- | --- |
| asc-devkit | v9.0.0，`c8c1b9df6bb9cd61c09751c7ef414b89e06af274` | 仓库许可为 CANN-2.0。该版本根目录保留 `LICENSE` 和 `Third_Party_Open_Source_Softerware_Notice`。[固定源码](https://gitcode.com/cann/asc-devkit/tree/c8c1b9df6bb9cd61c09751c7ef414b89e06af274) |
| openJiuwen agent-core | v0.1.20，`5e4daee7588d8cffd15fdcf6a5c295827c97023d` | Apache-2.0。该上游 wheel 的许可和 Harness 署名分别见 `openjiuwen-0.1.20.dist-info/LICENSE`、`openjiuwen/harness/moa/NOTICE`。[上游 LICENSE](https://gitcode.com/openJiuwen/agent-core/blob/5e4daee7588d8cffd15fdcf6a5c295827c97023d/LICENSE) · [固定版本 wheel](https://pypi.org/project/openjiuwen/0.1.20/#files) |
| CANNBot | 应用仓 `57f65add1a4a2a90401da6d6b6979b300aba4ba2`。历史性能审查另记录 `17025af5a8a50e9a0d5d83e0e14b1577b0c7d554` | 应用仓许可为 CANN-2.0。早期源码分析使用过 CAKE 插件的 `CodeMatcher`。[应用仓 LICENSE](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/LICENSE) · [CodeMatcher 原件](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/collaborative-agent-kernel-evolution/skills/code-performance-advisor/scripts/utils/code_matcher.py) · [历史性能审查](https://gitcode.com/cann/cannbot/tree/17025af5a8a50e9a0d5d83e0e14b1577b0c7d554/plugins-official/ops-perf-optimize/skills/ascendc-performance-review) |
| CANNBot Skills | CANNBot 记录的子模块提交 `f771534d582d9896483eada2c2a147ab46b32674` | 技能仓许可为 CANN-2.0。早期接入参考过 Ascend C 直调模板及进阶资料。[子模块位置](https://gitcode.com/cann/cannbot/tree/57f65add1a4a2a90401da6d6b6979b300aba4ba2/vendor) · [技能仓 LICENSE](https://gitcode.com/cann/cannbot-skills/blob/f771534d582d9896483eada2c2a147ab46b32674/LICENSE) · [直调模板](https://gitcode.com/cann/cannbot-skills/blob/f771534d582d9896483eada2c2a147ab46b32674/ops/ascendc-direct-invoke-template/SKILL.md) |
| AutoResearch | CANNBot `57f65add1a4a2a90401da6d6b6979b300aba4ba2` 内的 `plugins-community/autoresearch`，包版本 0.1.0，插件 tree `73af34ac3213cde0ebcb8fbd66b9ef138b268aaf` | 运行时采用 Apache-2.0，历史 Add 和 CATLASS Matmul 参考示例采用 CANN-2.0。上游 NOTICE 载有 AutoResearch、MindSpore AKG 和相关 Ascend C 直调模板的署名。[来源清单](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/SOURCE_REVISION) · [运行时许可](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/LICENSE-APACHE) · [示例许可](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/LICENSE) · [上游 NOTICE](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/NOTICE) |
| CANNJudge | 历史赛事的题面、模板、参考实现和基线，包括 GroupedMatmulGelu | 赛事材料仅列作历史来源。历史记录的再分发条款标为待确认。 |

## 历史验证范围

- 2026-11-21 的记录覆盖 Ascend910_9362 和 CANN 9.0.0 上的原生路径及初赛 BatchMatmulMaxSum。openJiuwen 0.1.20 曾用于实际中断后的交接复核。
- v2.0 M5 的 2026-11-24 实机记录使用 Ascend910_9362（Atlas A3，`dav-2201`）、Driver 25.5.5、CANN 9.1.0、`msprof` 26.1.0 和 `torch_npu` 2.7.1.post4。记录涵盖 BatchMatmulMaxSum 的 15 用例冻结对照、FusedSiLUAdd 16M 配对复验和 FusedMishSiLU 两种输入规格的配对复验。
- 历史 AutoResearch 兼容批次在 CANN 9.0.0 上调整了 `add_custom` 包装层的 C 链接声明。沿用设备源码、参考实现和输入，固定版本的校验器对两个长度为 4096 的 FP32 输入向量完成了一次设备正确性验证。该记录采用 `verify_only`。

这些结果限于当时记录的源码、设备和软件版本。本次 Web 发行的安装与运行验证单独记录。
