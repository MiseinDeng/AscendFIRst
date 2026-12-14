# AscendFIRst 本机 Web 工作台

需要 Python 3.10 或以上版本，推荐 Python 3.12。使用系统已有的浏览器，无需安装 Node.js。请从压缩包中完整解压后再启动。

## 打开工作台

- **Windows**　双击 `打开AscendFIRst.cmd`。请将压缩包完整解压到自己有写入权限的文件夹。
- **macOS**　双击 `AscendFIRst.command`。也可在终端进入解压目录运行 `sh ./AscendFIRst.command`。
- **Linux**　在终端进入解压目录运行 `./start.sh`。如果解压工具没有保留执行权限，可用 `sh ./start.sh`。

浏览器会打开本机工作台。若未自动打开，请访问终端显示的 `http://127.0.0.1:端口/`。可加 `--no-browser` 只启动服务，或加 `--port 0` 自动选择空闲端口。首次运行若提示缺少可用的 Python，请确认解释器含 SSL、SQLite JSON 和 FTS5 trigram。可设置环境变量 `ASCENDFIRST_PYTHON` 为解释器的完整路径。

关掉网页后，工单可在工作台进程中继续。请保留启动它的终端，结束服务时在终端按 Ctrl+C。再次启动同一工作区会优先复用已经运行的服务。

## 第一次使用

在「配置模型」填写自己的模型服务信息，测试连接后保存，确认已有默认模型。无需新建工程即可开始。默认工作区的文件保存在数据目录的 `workspaces/default` 中，重启后保留。「工程内自动」允许在这里以本机账户权限运行命令。可在工作区设置中切换为「逐项确认」。已有工程可在「工作区设置 → 工程与执行」登记，再回到输入框下方选择。

随包的 `examples/vector_add` 是一个独立的 CPU 示例工程，可用该目录的绝对路径登记。示例可在本地运行，无需 NPU。工程脚本以当前用户的权限运行，请仅接入可信工程。模型调用和持续研发可能产生费用。

## 工作区数据

Windows 解压版默认使用解压目录中的 `.state`，换版本前请保留这个目录。可以用 `--state-dir` 指向原目录的绝对路径。安装版和解压版的数据位置可能不同。

macOS 默认使用 `~/Library/Application Support/AscendFIRst`。Linux 默认使用 `~/.local/state/ascendfirst`，设置了绝对路径 `XDG_STATE_HOME` 时改用其下的 `ascendfirst` 目录。若解压目录里已有 `.state` 目录，脚本会优先复用它。也可通过 `ASCENDFIRST_STATE_DIR` 或优先级更高的 `--state-dir` 指定其他目录。

升级时先停掉旧进程，将新版本解压到新目录并沿用原状态目录。请勿把该目录和凭据随软件转发。`SHA256SUMS` 可用于核对解压后的文件，macOS 使用 `shasum -a 256 -c SHA256SUMS`，Linux 使用 `sha256sum -c SHA256SUMS`。
