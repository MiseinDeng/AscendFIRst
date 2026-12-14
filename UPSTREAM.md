# AscendFIRst 的代码来源与许可

## Web 1.0.0

[MIT 许可](LICENSE)适用于 AscendFIRst 有权授权的自研代码。第三方材料保留原许可。请随分发件保留 [NOTICE](NOTICE) 和[第三方版权及许可全文](frontend/THIRD-PARTY-NOTICES.txt)。

### 随包组件

Web 界面的构建结果位于 `web/app.js`、`web/style.css` 和 `web/index.html`。下表列出实际打入生产构建的 npm 组件。构建工具与锁文件中的其他开发依赖可在 [frontend/package-lock.json](frontend/package-lock.json) 查阅。

| 用途 | 组件和版本 | 许可 |
| --- | --- | --- |
| 界面 | [Vue](https://github.com/vuejs/core) 的 `@vue/reactivity`、`@vue/runtime-core`、`@vue/runtime-dom`、`@vue/shared`，均为 3.5.47 | MIT |
| Markdown 和链接 | [markdown-it](https://github.com/markdown-it/markdown-it) 15.0.3、[linkify-it](https://github.com/markdown-it/linkify-it) 6.1.1、[mdurl](https://github.com/markdown-it/mdurl) 2.1.0、[punycode.js](https://github.com/mathiasbynens/punycode.js) 2.3.1、[uc.micro](https://github.com/markdown-it/uc.micro) 3.0.0 | MIT |
| HTML 实体 | [entities](https://github.com/fb55/entities) 8.1.0，由 markdown-it 引入 | BSD-2-Clause |
| 代码高亮 | [lowlight](https://github.com/wooorm/lowlight) 3.3.0、[highlight.js](https://github.com/highlightjs/highlight.js) 11.11.2 | 分别为 MIT、BSD-3-Clause |
| 数学公式 | [Temml](https://github.com/ronkok/Temml) 0.14.1 | MIT |

[Temml 的来源说明](https://github.com/ronkok/Temml#acknowledgements)说明其解析器等源自 KaTeX。自动渲染中的分隔符处理借鉴了 Khan Academy 的 Perseus，两者采用 MIT。Temml 的 `src/utils.js` 将 `hyphenate` 和 `escape` 标为改编自早期 React，对应 Apache-2.0。随包声明包含相关原始版权和许可全文。

### 后端与示例

[上下文预算计算](ascendfirst/context.py)的 `_max_prefix` 使用了与 openJiuwen 0.1.20 中 `openjiuwen/harness/moa/proposal.py` 相同的二分循环。这里将搜索独立成函数，允许前缀长度为零，由调用方复核请求大小。为保留可能适用的上游权利，该片段按 Apache-2.0 标注。发行包不包含 openJiuwen 运行时。

`examples/fused_silu_add` 使用 Ascend C 接口。编译时由用户安装的 CANN 提供头文件与运行库。工作台也能按需读取外部资料。SDK、外部文档、第三方模型及服务仍受相应提供方的条款约束。

## 设计灵感

[DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype)（MIT）启发了长期工单与执行者分离的设计。[Agent Autoloop](https://github.com/KKKKhazix/agent-autoloop)（MIT）启发了事件驱动的推进与中断恢复。二者为设计参考，本版没有随包提供它们的运行时。

## 历史研究与致谢

下表列出早期研究与验证用过的版本，便于追溯。公开版未随包提供 asc-devkit 原文、知识库索引、CANNBot 插件、参考工程或赛事题包。上游项目的许可仅适用于各自的材料。

| 上游 | 固定版本 | 许可与来源 |
| --- | --- | --- |
| asc-devkit | v9.0.0，`c8c1b9df6bb9cd61c09751c7ef414b89e06af274` | 仓库许可为 CANN-2.0。该版本根目录保留 `LICENSE` 和 `Third_Party_Open_Source_Softerware_Notice`。[固定源码](https://gitcode.com/cann/asc-devkit/tree/c8c1b9df6bb9cd61c09751c7ef414b89e06af274) |
| openJiuwen agent-core | v0.1.20，`5e4daee7588d8cffd15fdcf6a5c295827c97023d` | Apache-2.0。该上游 wheel 的许可和 Harness 署名分别见 `openjiuwen-0.1.20.dist-info/LICENSE`、`openjiuwen/harness/moa/NOTICE`。[上游 LICENSE](https://gitcode.com/openJiuwen/agent-core/blob/5e4daee7588d8cffd15fdcf6a5c295827c97023d/LICENSE) · [固定版本 wheel](https://pypi.org/project/openjiuwen/0.1.20/#files) |
| CANNBot | 应用仓 `57f65add1a4a2a90401da6d6b6979b300aba4ba2`。历史性能审查另记录 `17025af5a8a50e9a0d5d83e0e14b1577b0c7d554` | 应用仓许可为 CANN-2.0。早期源码分析使用过 CAKE 插件的 `CodeMatcher`。[应用仓 LICENSE](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/LICENSE) · [CodeMatcher 原件](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/collaborative-agent-kernel-evolution/skills/code-performance-advisor/scripts/utils/code_matcher.py) · [历史性能审查](https://gitcode.com/cann/cannbot/tree/17025af5a8a50e9a0d5d83e0e14b1577b0c7d554/plugins-official/ops-perf-optimize/skills/ascendc-performance-review) |
| CANNBot Skills | CANNBot 记录的子模块提交 `f771534d582d9896483eada2c2a147ab46b32674` | 技能仓许可为 CANN-2.0。早期接入参考过 Ascend C 直调模板及进阶资料。[子模块位置](https://gitcode.com/cann/cannbot/tree/57f65add1a4a2a90401da6d6b6979b300aba4ba2/vendor) · [技能仓 LICENSE](https://gitcode.com/cann/cannbot-skills/blob/f771534d582d9896483eada2c2a147ab46b32674/LICENSE) · [直调模板](https://gitcode.com/cann/cannbot-skills/blob/f771534d582d9896483eada2c2a147ab46b32674/ops/ascendc-direct-invoke-template/SKILL.md) |
| AutoResearch | CANNBot `57f65add1a4a2a90401da6d6b6979b300aba4ba2` 内的 `plugins-community/autoresearch`，包版本 0.1.0，插件 tree `73af34ac3213cde0ebcb8fbd66b9ef138b268aaf` | 运行时采用 Apache-2.0，历史 Add 和 CATLASS Matmul 参考示例采用 CANN-2.0。上游 NOTICE 载有 AutoResearch、MindSpore AKG 和相关 Ascend C 直调模板的署名。[来源清单](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/SOURCE_REVISION) · [运行时许可](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/LICENSE-APACHE) · [示例许可](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/LICENSE) · [上游 NOTICE](https://gitcode.com/cann/cannbot/blob/57f65add1a4a2a90401da6d6b6979b300aba4ba2/plugins-community/autoresearch/NOTICE) |
| CANNJudge | 历史赛事的题面、模板、参考实现和基线，包括 GroupedMatmulGelu | 仅列作历史来源，未确认再分发许可，未随本版提供。 |

## 历史验证范围

- 2026-11-21 的记录覆盖 Ascend910_9362 和 CANN 9.0.0 上的原生路径及初赛 BatchMatmulMaxSum。openJiuwen 0.1.20 曾用于实际中断后的交接复核。
- v2.0 M5 的 2026-11-24 实机记录使用 Ascend910_9362（Atlas A3，`dav-2201`）、Driver 25.5.5、CANN 9.1.0、`msprof` 26.1.0 和 `torch_npu` 2.7.1.post4。记录涵盖 BatchMatmulMaxSum 的 15 用例冻结对照、FusedSiLUAdd 16M 配对复验和 FusedMishSiLU 两种输入规格的配对复验。
- 历史 AutoResearch 兼容批次在 CANN 9.0.0 上调整了 `add_custom` 包装层的 C 链接声明。沿用设备源码、参考实现和输入，固定版本的校验器对两个长度为 4096 的 FP32 输入向量完成了一次设备正确性验证。该记录采用 `verify_only`。

这些结果限于当时记录的源码、设备和软件版本。本次 Web 发行的安装与运行验证单独记录。
