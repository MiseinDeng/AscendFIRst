# AscendFIRst 原生桌面端（Tauri v2）

Windows 客户端将 `web/` 嵌入 Tauri，并在 `http://tauri.localhost` 渲染工作台。首次从 `/` 打开极简聊天，可在设置中切换到经典 EVE 或返回聊天。经典 EVE 的浏览器地址为 `/eve/`，桌面客户端使用内嵌的 `/eve/index.html`。界面加载后连接本机 `workspace.py`，优先接管同一数据目录的服务，必要时静默启动 Python 引擎。连接失败时可在工作台内重试或退出。

## 核心特性

- **无边框顶栏**。拖动 38px 顶栏的空白处可移动主窗口，双击可最大化或还原。
- **Windows 11 原生材质**。默认使用 Mica，可在界面切换为 Acrylic 或深空实底。系统磨砂开启时，内层面板关闭重复的 CSS 模糊。
- **偏好同步**。界面选择和极简聊天的外观保存到数据目录下的 `ui/shell-preferences.json`。经典 EVE 的主题、窗口材质和桌面布局继续使用 `ui/preferences.json`。
- **桌面右键菜单**。可在输入框编辑文本、复制或引用工作台内容、管理任务和窗口，以及切换桌面外观。
- **系统托盘**。点窗口的「×」隐藏到托盘。托盘可以重新显示工作台、新建任务或打开数据目录。「退出界面」保留活跃任务和外部引擎，自启引擎空闲时有序关闭。「停止所有任务并彻底退出」会在存在活跃任务时列出任务并请求确认。

## 本地编译与运行

桌面编译直接嵌入发布用静态文件，使用现有产物时无需 Node.js。若修改了 `frontend/`，先按部署指南运行前端构建，再编译客户端。[前端构建与离线部署](../DEPLOY.md#前端构建与离线部署)

```powershell
$env:Path = "$env:USERPROFILE\.cargo\bin;$env:Path"
cd desktop/src-tauri
cargo build --release
```
编译产物位于 `desktop/src-tauri/target/release/ascendfirst-desktop.exe`，也可直接双击根目录的 `打开桌面客户端.cmd` 启动。
