# 可选的昇腾 MCP 资料源

常规的 `auto` 检索使用公开的 asc-devkit 与昇腾社区手册。DevKit 只请求 Git 引用、相关目录和命中的文件，检索词在本机匹配。`source=devkit` 可带仓内相对 `path` 和完整提交号 `revision` 读取指定版本的目录、源码或样例。`source=manual` 可单独查询手册。工程明确离线时，所有在线来源均停用，已保存的资料仍可回读。

要额外使用文档或知识卡服务，请在运行工作台的同一 Python 环境安装可选依赖。源码安装可用 `python -m pip install ".[knowledge-mcp]"`，已有隔离环境也可直接安装 `python -m pip install "mcp>=2.3,<3"`。MCP 服务本身单独提供。部署者在启动工作台前配置对应服务。每个来源只填写 `_COMMAND` 或 `_URL` 中的一项。

| 查询来源 | 本机 stdio | Streamable HTTP |
| --- | --- | --- |
| `ascend_doc` 和 `ascend_repo` | `ASCENDFIRST_ASCEND_DOC_MCP_COMMAND` | `ASCENDFIRST_ASCEND_DOC_MCP_URL` |
| `knowledge_card` | `ASCENDFIRST_KNOWLEDGE_CARD_MCP_COMMAND` | `ASCENDFIRST_KNOWLEDGE_CARD_MCP_URL` |

`_COMMAND` 是 JSON 字符串数组。首项为已安装的可执行文件的绝对路径，其余为参数。Windows 使用 `.exe`，例如以 `node.exe` 直接启动已经安装的 `ascend-doc-mcp` 入口脚本。知识卡 stdio 运行时会调用 Git 核对索引，请用可信启动脚本把 `PATH` 设为已安装 Git 的目录，再启动 `mcp-server/server.py`。在配置里仅填写运行所需的非机密参数。

```powershell
$env:ASCENDFIRST_ASCEND_DOC_MCP_COMMAND = '["C:/tools/node.exe","C:/tools/node_modules/ascend-doc-mcp/dist/index.js"]'
$env:ASCENDFIRST_KNOWLEDGE_CARD_MCP_URL = 'http://127.0.0.1:8000/mcp'
```

HTTP 支持 HTTPS 和本机回环 HTTP，无自动登录或凭据注入。示例地址代表操作者自己的服务。日志留存由所连接的服务决定。本机启动的知识卡服务带 `CANNBOT_MCP_LOG=off`，子进程使用独立临时目录和受限环境。若服务依赖 Git 等外部程序，可在可信启动脚本中明确设置路径。工作台不扫描编辑器的配置。

显式选择 `ascend_doc` 时，可按公开技术词查询昇腾社区，并按官网文档定位读取原文。显式选择 `knowledge_card` 时，请将 `product` 设为上游的规范平台 ID，或传已知知识卡路径。平台 ID 使用小写字母、数字和下划线。知识卡可用于找到相关声明、实现或经验，结论仍应核对原始来源和实际环境。按 GitCode 提交固定的 asc-devkit 源稿继续使用 `devkit`。

`ascend_repo` 共用文档 MCP。用项目名或主题搜索公开仓库，返回的 `entries` 可供选择。再次传入条目中的 `path` 即可列目录或读文件。目录路径以 `/` 结尾。只有打开文件后才会生成可交接的正文引用。仓库索引记录的提交号描述索引快照，在线读取分支文件时只保留来源链接和保存文本的摘要值，版本标为未确认。

主对话和后台工单共用 `search_official_docs`。只有显式选用 MCP 来源，才会向对应服务发送公开查询词、平台或资料路径。`list_official_docs` 的 `optional_sources` 只反映本机配置，连通性以查询回执为准。版本不一致时核对 `query_target`、`target_evidence`、`document_version` 和 `version_relation`。上游只返回摘录时，`excerpt_only` 为真。

以下示例共用 `POST /api/knowledge/official/search`。查找开源项目和查看其中的文件可以分两次请求。

```json
{"query":"catlass","source":"ascend_repo"}
```

```json
{"query":"catlass","source":"ascend_repo","path":"cann/catlass/README.md"}
```

知识卡查询需要上游支持的平台 ID，示例中的平台与版本仅用于演示参数。

```json
{"query":"Gelu","source":"knowledge_card","product":"a3"}
```

如果卡片给出了 `related_paths` 中的头文件提示，可以在所需版本独立核对。

```json
{"query":"Gelu","source":"devkit","cann_version":"9.2.2","path":"include/adv_api/activation/gelu.h"}
```

也可以单独查阅文档 MCP 返回的官网资料。

```json
{"query":"Gelu","source":"ascend_doc","cann_version":"9.2.2"}
```

- [Ascend 文档 MCP 包](https://www.npmjs.com/package/ascend-doc-mcp)
- [cannbot-knowledge MCP 工具参考](https://gitcode.com/cann/cannbot-knowledge/blob/e86ed7ca9a036149ec99223c5fce79bd2e9aeb17/mcp-server/TOOLS.md)
