# 安装 AscendFIRst Web 工作台

Windows、macOS 和 Linux 使用同一个 Python wheel，内含本机服务和编译好的 Web UI。需要 Python 3.10 或更高版本，推荐 3.12。无需安装 Node.js。模型和工程在打开工作台后配置。

## 安装一次

先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，在下载目录执行以下命令。直接使用本地文件名即可，无需解压。

```sh
uv tool install ./ascendfirst-1.0.0-py3-none-any.whl
ascendfirst web
```

如果终端找不到 `ascendfirst`，按 uv 的提示将工具目录加入 PATH，重新打开终端。以后在任意目录运行 `ascendfirst web`。当前目录不会自动登记为工程。

## 只试一次

```sh
uvx --from ./ascendfirst-1.0.0-py3-none-any.whl ascendfirst web
```

临时运行和已安装命令默认使用相同的用户工作区。想从空白工作区试用，可在命令后加 `--state-dir` 和一个新的目录路径。

## 使用

- 本地启动后自动打开浏览器。SSH 下只打印本机地址。可用 `--no-open` 关闭自动打开，使用 `--port 0` 选择空闲端口。服务仅监听 `127.0.0.1`，远端使用时需自行转发该端口。
- 首次在「配置模型」填写自己的服务地址和凭据，测试连接后保存并确认默认模型。工作台可以运行工程代码，请仅接入可信工程。
- 不选工程也能开始工作。默认工作区的文件保存在下表所列数据目录的 `workspaces/default` 中，关闭和重启后保留。「工程内自动」允许主聊和编码助手在默认工作区运行本机命令，命令具有当前系统账户的访问权限。需要逐次确认可在设置中选择「逐项确认」。
- 关掉网页后，保持服务进程运行即可继续后台工作。同一工作区重复启动会复用现有服务。需要停止时在启动终端按 Ctrl+C。
- 已有 Python 虚拟环境也可用 `python -m pip install ./ascendfirst-1.0.0-py3-none-any.whl`，激活该环境后运行 `ascendfirst web`。

## 数据和升级

| 系统 | 默认数据目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\AscendFIRst\state` |
| macOS | `~/Library/Application Support/AscendFIRst` |
| Linux | `$XDG_STATE_HOME/ascendfirst`，无有效设置时使用 `~/.local/state/ascendfirst` |

命令行 `--state-dir` 优先于 `ASCENDFIRST_STATE_DIR` 和默认目录。以前用源码目录里的 `.state` 时，请先停止旧进程，再用 `--state-dir` 指定其绝对路径。安装器不会自动复制历史、密钥或工程。

升级前先停止旧进程。下载新版 wheel，在下载目录运行 `uv tool install --reinstall ./新版文件名.whl`，将文件名换成实际下载的名称，再运行 `ascendfirst web`。用 `ascendfirst --version` 核对安装版本。卸载请运行 `uv tool uninstall ascendfirst`，工作区数据会保留。
