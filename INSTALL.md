# 安装 AscendFIRst Web 工作台

Windows、macOS 和 Linux 使用同一个 Python wheel，内含本机服务、编译好的 Web UI 和 Windows 托盘启动器。需要 Python 3.10 或更高版本，推荐 3.12。无需安装 Node.js。模型和工程在打开工作台后配置。

## 安装一次

先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，在下载目录执行以下命令。直接使用本地文件名即可，无需解压。

```sh
uv tool install ./ascendfirst-1.2.0-py3-none-any.whl
ascendfirst web
```

如果终端找不到 `ascendfirst`，按 uv 的提示将工具目录加入 PATH，重新打开终端。以后可在任意目录运行 `ascendfirst web`，默认在前台启动。Windows 可运行 `ascendfirst web --tray`，工作区数据目录相同。当前目录不会自动登记为工程。

## 只试一次

```sh
uvx --from ./ascendfirst-1.2.0-py3-none-any.whl ascendfirst web
```

临时运行和已安装命令默认使用相同的用户工作区。想从空白工作区试用，可在命令后加 `--state-dir` 和一个新的目录路径。

## 使用

内置的算子技能和公开文档查询可直接使用。若希望接入自己的昇腾文档或知识卡 MCP 服务，请参阅安装包内的 `ascendfirst/docs/knowledge-mcp.md`。MCP 服务单独配置。

- 本地启动后自动打开浏览器。SSH 下只打印本机地址。可用 `--no-open` 关闭自动打开，使用 `--port 0` 选择空闲端口。服务仅监听 `127.0.0.1`，远端使用时需自行转发该端口。
- 首次在「配置模型」按 API Key 添加提供商，可在同一提供商下配置多个模型。测试连接后保存并选择默认模型。工作台可以运行工程代码，请仅接入可信工程。
- 不选工程也能开始工作。默认工作区的文件保存在下表所列数据目录的 `workspaces/default` 中，关闭和重启后保留。「工程内自动」允许主对话和编排器在默认工作区运行本机命令，命令具有当前系统账户的访问权限。需要逐次确认可在设置中选择「逐项确认」。
- 关掉网页后，只要服务仍在运行，工单就能继续执行。同一工作区重复启动会复用现有服务。前台模式在终端按 Ctrl+C 停止。Windows 托盘模式在右键菜单选择「退出工作台」，任务或请求仍在运行时会阻止退出。
- 已有 Python 虚拟环境也可用 `python -m pip install ./ascendfirst-1.2.0-py3-none-any.whl`，激活该环境后运行 `ascendfirst web`。

### 可选接入 Codex CLI

在运行工作台的电脑上安装 [Codex CLI](https://developers.openai.com/codex/cli/)，确认终端能运行 `codex --version`。主对话和临时对话需要先配置普通模型。

1. 在「工作区设置 → 模型 → Codex CLI」选择「独立登录」，点击「连接」。如提示登录，点击「登录 ChatGPT」并在浏览器完成登录。使用 Python 3.10 读取已有 CLI 配置需要在工作台环境中安装 `tomli`，可选用安装包的 `codex-cli` 扩展依赖。
2. 也可选择「复用本机 Codex 登录」并确认。CLI 会使用本机的账号、额度和个人配置。工作台关闭记忆、插件和已识别的个人 MCP 服务，其他配置和组织策略仍可能生效。工作台不复制已有登录文件。
3. 通过账号、模型和沙箱检查后，在输入框下方的模型菜单里分别给「规划器」或「编排器」选「Codex CLI」。选中角色的新版工单任务和临时协助会把相应的委托、可见资料和工具结果交给 Codex，使用 `gpt-6.2-sol` 和 `high` 推理强度。旧版工单请继续使用普通模型。

原生命令只能在受限沙箱中运行，无法直接联网或申请临时提权。只读咨询通过工作台读取授权资料。允许修改时，CLI 在临时副本上操作，工作台核对授权和版本后才接收改动。正式评测仍由工作台在工单绑定的执行环境上运行，适用原有执行权限。沙箱的网络限制仅针对本机命令，模型服务、网页检索和工作台的执行环境分别管理。请只接入可信工程，并把敏感资料放在工程之外。

工作台按一次 Codex 工作轮次计一次模型调用，CLI 内部可能多次请求模型。代理断线时优先由 CLI 重连。需要重新启动角色时，已交回的工单草稿和回执可继续使用，尚未同步的临时改动可能丢失。在设置中「断开连接」会清除角色对 CLI 的选择，保留登录状态。

## 数据和升级

**升级到 1.2.0 前，请先退出旧工作台并备份完整数据目录。** 不要让新旧服务同时使用一份数据。

- 从 1.1.0 升级可沿用原工作区。两版的数据库结构均为版本 4，文件名仍为 `workspace-v2.sqlite3`。
- 从 1.0.0 直接升级时，首次打开会自动迁移数据库。原有工单继续按创建时的协议执行。退回 1.0.0 时，请退出新版，保留当前数据，用升级前的备份启动旧版。
- 从旧版源码启动的用户请改用 Web 工作台。Windows 双击 `AscendFIRst.exe`，macOS 和 Linux 在源码根目录运行 `sh ./tools/posix/start.sh`。如原来的数据目录与新入口的默认位置不同，请通过 `--state-dir` 指向原目录。

| 系统 | 默认数据目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\AscendFIRst\state` |
| macOS | `~/Library/Application Support/AscendFIRst` |
| Linux | `$XDG_STATE_HOME/ascendfirst`，无有效设置时使用 `~/.local/state/ascendfirst` |

命令行 `--state-dir` 优先于 `ASCENDFIRST_STATE_DIR` 和默认目录。Windows 源码和解压版默认沿用同目录的 `.state`。如果改用安装版，可先停止旧进程，再用 `--state-dir` 指定原目录的绝对路径。安装器不会自动复制历史、密钥或工程。

备份完成后，下载新版 wheel，在下载目录运行 `uv tool install --reinstall ./ascendfirst-1.2.0-py3-none-any.whl`，用 `ascendfirst --version` 核对安装版本，再运行 `ascendfirst web`。卸载请运行 `uv tool uninstall ascendfirst`，工作区数据会保留。
