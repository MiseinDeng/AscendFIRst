# 运行与配置 AscendFIRst

## 跨平台安装包

用户安装、临时运行、升级和卸载见[安装说明](INSTALL.md)。安装版入口为 `ascendfirst web`，支持 `--no-open`、`--port` 和 `--state-dir`。运行中的工作台需先停止才能切换到新版本。

发布时先在仓库根目录用 `npm ci --prefix frontend`、`npm run --prefix frontend typecheck` 和 `npm run --prefix frontend build` 生成当前 Web 产物。再用 `uv build --wheel` 构建安装包，运行 `python -B tests/verify_web_wheel.py <wheel文件路径>` 验证安装、启动和卸载。构建步骤不会上传包。

## 本地工作台

本地工作台需要 Python 3.10 或更新版本。在仓库根目录启动工作台。

```sh
python workspace.py
```

工作台监听 `127.0.0.1:8765`，默认状态目录是 `.state/`。使用 `--no-browser` 可只启动服务。使用 `--state-dir <目录>` 或 `--port <端口>` 可指定工作区位置或回环端口。工单在工作台进程中执行。关掉网页后，保持该进程运行即可继续。

### macOS 与 Linux

源码目录运行 `sh ./start.sh`。发行包使用相同的脚本，macOS 中名为 `AscendFIRst.command`，Linux 中名为 `start.sh`。可用 `--port 0` 自动选择空闲端口。无图形会话的 Linux 默认只打印本机地址。后台执行期间保留终端，结束服务按 Ctrl+C。

脚本检查 Python 3.10 及以上版本、SSL、SQLite JSON 和 FTS5 trigram。可用 `ASCENDFIRST_PYTHON` 指定解释器路径。状态目录按以下顺序选择。

1. 命令行的 `--state-dir` 或环境变量 `ASCENDFIRST_STATE_DIR`。
2. 启动脚本所在目录已有的 `.state/`。
3. macOS 使用 `~/Library/Application Support/AscendFIRst`。Linux 使用 `$XDG_STATE_HOME/ascendfirst`，未配置绝对路径时使用 `~/.local/state/ascendfirst`。

直接调用 `python3 workspace.py` 仍沿用原来的默认目录。升级时请沿用原启动方式或显式指定已有状态目录。构建前端后执行 `python3 tools/package_web.py --output dist --label 1.0.0` 生成 Windows、macOS、Linux 三份解压包。每份都包含本机 Python 服务、Web 文件和 CPU 示例。启动方式见[随包说明](tools/posix/README.md)。

### Windows

Windows 可用 `打开AscendFIRst.cmd` 启动浏览器工作台。桌面壳与本机 Python 后端配套使用，先在仓库中构建，再双击 `打开桌面客户端.cmd`。

```powershell
cd desktop/src-tauri
cargo build --release
```

浏览器和桌面壳均使用仓库中的 `web/` 静态产物。修改 Vue 源码后，在仓库根目录用 Node.js 20.19 或更新版本重新构建，再编译桌面壳。

```sh
npm ci --prefix frontend
npm run --prefix frontend typecheck
npm run --prefix frontend build
```

## 模型和执行目标

从工作区菜单「配置模型」选择与端点一致的协议，保存地址、模型名和凭据并测试连接。凭据由模型配置单独保存。工程契约中的环境变量留给工具链和评测配置。

模型的上下文窗口和单次生成上限应与实际端点匹配。生成上限包含模型计入输出的思考 token。工作区的两项全局上限可以留空，已填写时和模型配置取较小值。两处都未填写时，工作台使用 32,768 的窗口和 4,096 的单次生成上限。已有工作区保存的 4,096 仍然生效。长思考在没有可见正文时结束，可先核对结束原因和模型返回的生成量，再判断该调哪一项。

历史热窗默认 65,536，适用于主聊、规划和编码各自的会话。实际可用空间要扣除工具定义、固定内容、输出和工具往返余量。OpenAI 兼容协议按当前完整请求的余量分配生成空间。需要保留原生签名的续接使用原有输入校验。减少热窗会提前翻页。增大热窗也不能越过请求大小或模型窗口的限制。

执行目标可用本地设备、SSH 或自定义执行器。可在「工作区设置 → 工程与执行 → 执行目标」登记目标，需要更改工程默认值时再保存到工程契约。SSH 需要工作台主机的 OpenSSH、可非交互登录的 SSH 别名以及目标机的工具链。远端 Python、环境变量和资源标识按所选主机配置。[直调样例](examples/fused_silu_add/README.md) 列出其 Python、CANN 和设备设置。挂载 Git 资料时需要系统 Git。

### 从自然语言选择环境

- `probe_environment` 无参数时重新列举本机、已登记的本地和 SSH 目标及可见的远程线索。Windows 下可识别当前桌面的 VS Code 远程窗口，窗口中的别名须与本机 `~/.ssh/config` 的明确 Host 项匹配。还会检查最新编辑器会话中近一天的 Remote-SSH 成功解析记录。没有桌面权限、窗口标题被自定义或使用其他 SSH 配置时，自动发现可能不完整。只列候选不会连接远端，也不能证明目标在线或离线。
- 再传候选的 `target_id`，可附带要找的 `executables` 和 `modules`。工作台实际连接并查询解释器、编译工具和可见设备。SSH 使用 `BatchMode=yes`，目标需要可用的 Python 3。远程执行还使用 `mktemp`、`tar`、`flock` 和工程工具链。
- 工单通过 `options.environment` 绑定本次目标，可选字段为 `python`、`env` 和 `packages`。解释器来自本次探测，SSH 路由变化需要重新核对。工程可用 `environment_bindings` 将环境变量名映射到 `soc`、`npu_arch`、`set_env` 和 `cann_version`。有多套安装时用实测路径指定 SDK。
- 依赖支持分发包名或 `名称==版本`。已安装且满足的依赖直接复用。缺失时使用临时虚拟环境和二进制 wheel。工程内 `wheelhouse/` 优先，缺包会返回具体错误。没有该目录时可从 PyPI 获取。远端访问索引失败且平台信息足够时，可以由工作台下载兼容 wheel 再传输。安装不改系统 Python、驱动或 CANN。

### 长任务与恢复

主聊默认不设模型调用次数上限。高级设置里的 `max_chat_calls` 留空（API 传 `null`）即取消限制，已保存的正整数继续生效。每条新消息单独计算，主聊、临时 Coder、建单准备和审批续接共用本轮计数。成功派工后，后台工单沿用独立授权。

主聊只检查最近 32 组只读查询或失败请求。连续 32 组都在重复之前的请求和相同结果时暂停，出现新的参数、结果或执行操作就重新计算。历史分页时沿用回执中的 `locator` 和 `cursor`，省略 `radius`。它只控制包含多少相邻对话轮次。

主聊可直接调用 `run_command`。默认的 `workspace=copy` 让主聊与临时 Coder 在同一轮共享当前工程副本。未选工程且省略目录时，两者共享本轮的空白临时目录，仅可使用 `copy`。主聊的目录列举、文件读取和搜索可用 `workspace=copy` 查看其中的产物。`save_file` 的 `from_copy` 可将选定的 UTF-8 文本交到已有目录下。临时目录随本轮释放，待审批时可保留到续接或下一轮开始。无工程的本机命令在默认模式下须批准。工作目录不限制命令访问宿主机。

主聊工具表在原有 `history_read` 后固定追加 `run_command` 和 `workspace`，不会随工程选择或审批状态切换。命令回执保留状态、退出码和输出长度，附首段预览。工具组空间紧张时优先保留可查询的回执，按需通过 `read_approval` 指定审批编号、`stdout` 或 `stderr` 和偏移量回读。临时 Coder 的执行过程留在独立上下文中。工具表升级会改变请求前缀，实际缓存命中取决于模型服务。

主聊用空参数调用 `workspace` 即可查看工程、执行目标、工单、技能、资料和经验的操作与参数。查询沿用当前可见范围。登记和归档工程、写入目标、修改资料或技能、恢复经验、提炼工单和增加预算都在原审批卡确认。自动模式下，已有执行授权的重规划和冻结已验证的交付可直接执行。新预算填写调整后的总额。审批时若工单版本已变，需要重新核对。

网页的「停止本轮」使用 `POST /api/chat/stop`，传入聊天消息页返回的 `active_turn.id` 作为 `turn_id`。停止只影响对应主聊的后续步骤。已开始且不支持取消的工具仍可能完成，已提交审批保持独立，排队消息和后台工单继续处理。

Web 主聊派工后能继续处理其他请求。等待审批时，主聊和建单准备都能在原调用额度内处理独立工作。模型已见的待批结果留在原位，决定回执在完整工具组之后追加。批准、拒绝和执行失败都可以续接仍有效的原轮。执行结果未知时不自动重试。旧决定不会触发新话题续接。同步接口 `Runtime.route` 在整组都待批时仍返回 `approval_required`。

| 委托 | 默认边界 |
| --- | --- |
| 普通工单 | 默认不额外限制总周期数和逻辑评测次数。高级设置可填写 `max_cycles` 和 `max_evals`，留空或传 `null` 可清除对应默认值。工程或工作区明确授权的对应额度优先，两者都指定时取较低值。达到验收目标后可自动交付。 |
| 给定时长或截止时间 | 按 `max_seconds` 或 `deadline_at` 限制。时间从批准起算，等待和暂停也计时。可同时限定总调用、总周期、逻辑评测和物理运行。 |
| `continue_research=true` | 达标后仍可继续，在授权内保存阶段包。只沿用实际给出的总量限制。没有授权总量或时长上限时，可能持续调用模型和设备。 |

各类工单默认每周期共用 40 次规划与编码调用、1 次局部修复。周期用完后可在已有授权内带着草稿进入下一周期。更改默认值只影响新工单。普通工单未设周期和时间上限时，若重复续做且输入、草稿、评测证据和工具活动都没变，会请规划助手复核一次，仍无进展就保留草稿等待新证据。没有总量上限时，持续产生新候选会继续消耗模型和设备资源，可按需停止工单。

配对复测会消耗多次物理运行，读日志不会占用设备次数。工作台区分逻辑调用、HTTP 尝试、端点报告的 token 和未报告用量。命中率为同时报告输入和缓存读取的请求中，读取 token 之和除以输入 token 之和。没有可比数据时显示缺失。

编码会话沿同一研发方向继续。周期切换、一次评测、一次阶段发布都可以留在同一段对话内。编码助手请求建议、用户要求重规划或研究停滞时，规划助手就当下问题独立读取证据，允许跨周期完成一次咨询。只把建议或未完成原因交回编码会话。若总额只够最后一次调用，留给编码。变更方向或从冠军重启会建立新的研发会话。

普通追加保留上一请求的消息和工具定义。翻页保留原始指令、最近工具组和可回读的位置。权限撤销、模型或工具变化会重新核对可见范围。服务端缓存可用性由端点决定。进程重启会丢失内存中的页面索引和未结束的私有规划对话，恢复依据为本地工单、已保存的原文和草稿。

主聊按这条消息提交的工程选择工作。工作台会随新消息发送工程编号，移除绑定后发送 `project_id: null`。脚本省略 `project_id` 时沿用同一主聊里上一次有效的选择。解绑、归档或新开主聊后，不会自动退回更早的工程。重试同一条消息应原样保留这项选择。模型收到的是该轮的工程编号、可显示的短名称和消息编号。历史搜索、原文引用和工单交接保留用户输入本身。

持续研究没有新证据可推进时会进入等待。计时器只核对有无新输入或有效观测，检查本身不调用模型。追加引导或重新规划可以唤醒。工作台也会区分模型服务暂不可用、设备暂不可用和存储不足。

基线、草稿和每次实际评测的源码保存在本地状态目录的 `tickets/<工单编号>/baseline`、`attempts/<轮次>/draft` 和 `runs/<运行编号>/source`。修改先落在本地草稿，再上传冻结快照。远端临时目录清理无法确认时会隔离相应资源。工作台不会把失联的测量当成成功结果。

后端重启时，自动模式可继续已有基线和草稿的规划或编码，重新核对原授权与受保护文件，保留该周期已消耗的额度。明确暂停、已停止、存在更新输入或有执行结果待核实的工作不会按旧进度自动恢复。未进入工单的主聊临时副本只在本轮使用。要持续运行，保留后端进程和本机电源。

### 可选的离线计算

如果希望规划和编码助手能就地计算、枚举或检查中间结果，可在启动工作台前将 `ASCENDFIRST_WASI_PYTHON` 设为**受信任安装目录的绝对路径**。不设置时不声明 `calculate_python`。这项能力独立于业务评测，计算结果不会被登记为一次正式校验。

本地验证使用 [CPython 3.12.0 WASI](https://github.com/vmware-labs/webassembly-language-runtimes/releases/tag/python%2F3.12.0%2B20231211-040d5a6) 的 `python-3.12.0.wasm` 和 [Wasmtime 51.0.0](https://pypi.org/project/wasmtime/51.0.0/#files)。将核过发行校验值的模块放在该目录下，也接受文件名 `python.wasm`。用工作台的 Python 把对应平台的 Wasmtime 安装到该目录下的 `vendor`。工作进程从这里导入原生绑定，安装目录应由操作者维护，放在模型和工程都不能改写的位置。

工具只接收显式选中的 UTF-8 草稿文本和计算代码。WASI 来宾不挂载宿主目录，不继承宿主环境变量，不提供网络。每次计算最多 20 秒，线性内存上限 64 MiB，输出上限 8 KiB。代码上限 16 KiB，最多选 8 个文件，单文件 64 KiB，合计 128 KiB。这些边界只适用于该工具。工程脚本、主聊命令和业务评测遵循各自的执行权限。

## 设置允许读取的工程

最直接的方式是在「＋ 添加材料」登记并选中本地工程。即使没有 `ascendfirst.json`，已登记的工程也可直接读取。只在需要额外授权目录时，才在「工程内自动」的根目录输入框或通过下列本机 API 添加路径。

新工作区默认「工程内自动」，已明确选择的模式继续生效。当前工程可自动运行副本命令和预算范围内的本地工单，已配置的工程执行目标可照原契约使用。新增远端、安装新依赖、切换模型、扩大预算或原目录命令可能超出自动执行范围。主聊会先收到 `outside_grant` 及现有权限。确实需要扩大范围时，可用 `approval_reason` 说明目的并发起审批。这一字段不会授予权限。逐项确认模式仍按操作请求审批。

副本命令与阶段脚本使用当前账户权限，可访问副本外文件和网络。请使用可信工程和依赖，在需要更强隔离时使用受限账户或容器。

```powershell
$workspaceUrl = 'http://127.0.0.1:8765'
$workspaceToken = (Invoke-RestMethod "$workspaceUrl/api/session").token
$workspacePolicy = Invoke-RestMethod "$workspaceUrl/api/settings/approval"
$workspaceSettings = @{
    mode = $workspacePolicy.mode
    expected_version = $workspacePolicy.version
    roots = @($workspacePolicy.roots) + @('D:\projects\operator')
    mounts = @($workspacePolicy.mounts)
    budget_grant = $workspacePolicy.budget_grant
}
Invoke-RestMethod "$workspaceUrl/api/settings/approval" -Method Put `
    -Headers @{ 'X-Workspace-Token' = $workspaceToken } -ContentType 'application/json' `
    -Body ($workspaceSettings | ConvertTo-Json)
```

尚未登记、仅获目录读取权限的工程仍需确认建单。批准后工作台登记工程并保存本工单的契约。工程级契约可按需另行保存。见 [已有项目接入样例](examples/existing_project/README.md)。

## 本机 HTTP API

API 供同一台机器上的工作台前端和脚本使用。通过 `GET /api/session` 获取令牌，写请求使用 JSON 和 `X-Workspace-Token`。主聊提交需带 `client_turn_id`，同一条消息重试沿用该值。批准动作携带审批详情返回的 `expected_digest`。直接使用工程、工单与配置写入 API 即代表本机操作者授权。

| 操作 | 入口 |
| --- | --- |
| 对话、审批和事件 | `/api/chat/messages`、`/api/approvals`、`/api/approvals/{id}/approve`、`/api/events` |
| 现有工程、契约和模型配置 | `/api/projects`、`/api/projects/{id}/contract`、`/api/targets`、`/api/models` |
| 创建或查看工单 | `POST /api/tickets` 要求已登记且有契约的工程，以 `project_id`、`goal` 和可选 `options` 提交。`GET /api/tickets/{id}` 返回验收、用量和交付。未知工程的契约由主聊审批创建。 |
| 调整和交付 | 工单下的 `/steer` 支持 `message` 和可选 `changes`，`/budget` 支持带版本的预算更新。`POST /api/tickets/{id}/deliveries` 携带 `expected_version` 显式冻结，`GET /api/tickets/{id}/deliveries/{delivery_id}` 下载指定版本。 |
| 按运行取证 | `GET /api/tickets/{id}/runs/{run_id}/evidence` 返回源码身份、差异和文件列表。附加 `artifact` 和 `offset` 可读分页。`GET /api/tickets/{id}/runs/{run_id}/source.zip` 下载该次可用的候选快照，未验证的结果会如实标明。 |
| 资料 | `/api/knowledge/mounts` 管理本地资料，`/api/knowledge/sync` 同步自选 Git 来源。`POST /api/knowledge/official/search` 接收 `query` 和目标版本，`GET /api/knowledge/official/read?reference=…` 回读已保存的原文。 |

`options.criteria` 和 `changes.criteria` 均按条款 ID 提交。`{"op":"verified"}` 表示通过独立校验并完成契约测量。修订时可用 `null` 删除对应条款。主聊自动建单时，额外的数值门槛需绑定选中原话里的比较关系和数值。试跑成绩或推测可作为研究备注。用户直接提交或明确批准的条款以该次授权为准。

批准命令及文件读取时附加 `continue_turn=true`，工作台可将执行结果交回原工具调用并继续同一轮主聊。会话已重置或出现新委托时，旧结果不会作为新指令注入。

官方检索优先使用工单实测版本，其次读取工程契约或工程声明。未提供目标时，可在资料面板输入版本或在请求中指定 `cann_version`。契约可设 `target.offline` 禁用在线官方检索。系统通过官方公开目录定位原文，问题文本和源码留在本机。只读回查使用已保存的引用与摘要。
