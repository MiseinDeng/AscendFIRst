# 运行与配置 AscendFIRst

## 跨平台安装包

用户安装、临时运行、升级和卸载见[安装说明](INSTALL.md)。`ascendfirst web` 默认在前台运行，Windows 可用 `ascendfirst web --tray`。两种模式均支持 `--no-open`、`--port`、`--state-dir` 和 `--no-terminal`。运行中的工作台需先停止才能切换到新版本。

发布时先在仓库根目录用 `npm ci --prefix frontend`、`npm run --prefix frontend typecheck` 和 `npm run --prefix frontend build` 生成当前 Web 产物，并准备下文的 Windows 启动器。再用 `uv build --wheel` 构建安装包，运行 `python -B tests/verify_web_wheel.py <wheel文件路径>` 验证安装、启动和卸载。构建步骤不会上传包。

## 本地工作台

本地工作台需要 Python 3.10 或更新版本。在仓库根目录启动工作台。

```sh
python workspace.py
```

工作台监听 `127.0.0.1:8765`，默认状态目录是 `.state/`。使用 `--no-browser` 可只启动服务。使用 `--state-dir <目录>` 或 `--port <端口>` 可指定工作区位置或回环端口。工单在工作台进程中执行。关掉网页后，保持该进程运行即可继续。

### macOS 与 Linux

源码根目录运行 `sh ./tools/posix/start.sh`。发行包使用相同的脚本，macOS 包根目录为 `AscendFIRst.command`，Linux 包根目录为 `start.sh`。可用 `--port 0` 自动选择空闲端口。无图形会话的 Linux 默认只打印本机地址。后台执行期间保留终端，结束服务按 Ctrl+C。

脚本检查 Python 3.10 及以上版本、SSL、SQLite JSON 和 FTS5 trigram。可用 `ASCENDFIRST_PYTHON` 指定解释器路径。状态目录按以下顺序选择。

1. 命令行的 `--state-dir` 或环境变量 `ASCENDFIRST_STATE_DIR`。
2. 启动脚本所在目录已有的 `.state/`。
3. macOS 使用 `~/Library/Application Support/AscendFIRst`。Linux 使用 `$XDG_STATE_HOME/ascendfirst`，未配置绝对路径时使用 `~/.local/state/ascendfirst`。

直接调用 `python3 workspace.py` 仍沿用原来的默认目录。升级时请沿用原启动方式或显式指定已有状态目录。构建前端并准备 Windows 启动器后，执行 `python3 tools/package_web.py --output dist --label 1.2.0` 生成 Windows、macOS、Linux 三份解压包。每份都包含本机 Python 服务、Web 文件和 CPU 示例。参阅 [Windows 启动说明](tools/windows/README.md)和 [macOS、Linux 启动说明](tools/posix/README.md)。

### Windows

源码和解压版可双击带 C 图标的 `AscendFIRst.exe`。Windows 压缩包顶层还包含 `README.md` 和 `resources/`，请完整解压。工作台在浏览器里打开。托盘 B 图标随任务栏明暗切换。左键双击打开浏览器，右键菜单可选择「打开工作台」「复制地址」或「退出工作台」。

同一数据目录只运行一个服务。托盘启动器确认自己启动的服务就绪后才显示图标，服务进程结束时图标随之移除。重复打开会复用已有服务。若工作台已在终端前台运行，启动器只打开网页，仍由原终端管理进程。

关闭网页会保留后台服务。点击「退出工作台」时，正在处理或排队的主对话、活跃工单和其他写入请求会阻止退出。工作完成后可以再次退出。若托盘异常结束，后台服务会在空闲后自行退出。

源码和解压版继续使用同目录的 `.state/`。安装版可运行 `ascendfirst web --tray`，继续使用 `%LOCALAPPDATA%\AscendFIRst\state`。可用 `--state-dir` 指向其他目录或已有工作区。

在 Windows 仓库根目录重建启动器。

```powershell
python -B tools/windows/build_launcher.py
```

### 前端构建与离线部署

源码、Python 安装包和三平台便携包共用 `web/` 下的静态文件。修改 Vue 源码后，在仓库根目录用 Node.js 20.19 或更新版本重新构建。

```sh
npm ci --prefix frontend
npm run --prefix frontend typecheck
npm run --prefix frontend build
```

## 模型和执行目标

打开「工作区设置 → 模型」，按 API Key 添加提供商，配置协议和接口地址。同一个提供商可添加一组模型。每个模型的「推理强度」菜单可多选可用档位，并指定默认档位。「高级设置」可配置生成上限、超时和流式响应等选项。测试连接并保存后，从列表选择工作区默认模型。工程契约中的环境变量留给工具链和评测配置。

在 Web 输入框左下角，分别为主对话、规划器和编排器选择模型与推理强度。未单独选择的角色使用工作区默认模型和该模型的默认档位。切换主对话模型不会改变规划器或编排器。主对话请规划器复核、临时委托编排器、准备工程契约和后台角色互相唤起时，都按执行角色选模型。

选择保存在当前工作台的数据目录中。默认工作区、全部工程和已有工单共享一套选择，刷新页面或重启后仍然生效。排队中的主对话消息在开始处理时取当前选择。正在执行的请求沿用原模型，后台下一次唤起角色时使用新选择。不同 `--state-dir` 的模型配置、选择和凭据互相隔离。

点模型名旁的档位，或按 Ctrl+Shift+M（macOS 上为 ⌘+Shift+M），可以直接切换主对话的推理强度。勾选标记表示当前档位。选择标有「默认」的档位后，主对话会跟随该模型的默认设置。

右上角的「临时对话」在右侧打开，沿用发起时的工程。每次发送时跟随主对话当前的模型和推理强度。按 Esc 收起或打开工单会保留这段对话，点关闭则清除。选「放入主对话草稿」会在已有文字后追加回复，仍由你决定是否发送。

输入框右下角可切换审批权限。切到更高档位会弹出确认，确认后生效。

上下文窗口留空按 256K（262,144）计算。实际模型窗口更小时，请在模型设置填入对应容量。工作区和模型都填写上限时取较小值。单次生成上限包括服务计入输出的思考 token。

两处均未设置单次生成上限时，OpenAI 兼容请求省略生成上限，由模型服务决定。工作台估算上下文时仍为回答预留空间。Anthropic Messages 接口要求传入上限，默认给正文预留 4,096 token，开启手动思考时加上配置的思考预算。独立的摘要请求根据可用空间确定长度，手动思考预算装不下时仅该请求关闭思考。

主对话、规划器和编排器的历史热窗上限默认也是 262,144，已保存的上限继续生效。实际可用空间会扣除工具定义、固定内容、输出和工具往返余量。没有对应模型版本的计数器时，按请求的 UTF-8 字节数保守估算，因而可能提前翻页。原始消息仍可按位置回读。OpenAI 兼容协议按完整请求的余量分配生成空间。需要保留原生签名的续接使用原有输入校验。

执行目标可用本地设备、SSH 或自定义执行器。可在「工作区设置 → 工程与执行 → 执行目标」登记目标，需要更改工程默认值时再保存到工程契约。SSH 需要工作台主机的 OpenSSH、可非交互登录的 SSH 别名以及目标机的工具链。远端 Python、环境变量和资源标识按所选主机配置。[直调样例](examples/fused_silu_add/README.md) 列出其 Python、CANN 和设备设置。挂载 Git 资料时需要系统 Git。

### 从自然语言选择环境

- `probe_environment` 无参数时按需列举本机、已登记目标和可见线索。可选的 `vscode.py` 从当前窗口和近期 Remote-SSH 记录提取别名。它缺失或出错时，已登记环境、终端、文件和命令仍可用。列举不会连接远端，候选也不表明当前在线。
- 传入 `target_id` 可检查相应主机，`executables` 和 `modules` 可选。内置 SSH 通过本机 OpenSSH 独立连接，使用 `BatchMode=yes`。内置主机检查需要 Python 3。如果远程命令有响应而解释器未能启动，回执保留连接和命令通道的证据。文件传输、工具链、设备可见性、实际负载分别记录。内置远程评测还使用 `mktemp`、`tar`、`flock` 和工程工具链。
- 主对话自行判断已验证的环境方法是否值得保存。可核对的依据包括本轮主机检查和成功退出的独立启动命令。可用 `run_command` 的 `workspace=default`、`runner_path` 和 `runner_content` 在默认工作区复现启动脚本。即使已选择工程，使用默认工作区也要通过权限校验。保存和调用前都会核对脚本摘要，文件变化后需重新验证。
- 方法记录保存在工作区的 `environment.methods`，独立于通用 Skill 库和聊天历史。保存时无需额外确认。同一工作区的工程和后续会话可按需向所选模型提供该方法。可在设置中查看、停用或删除环境。不同工作区各自隔离。保存不会授予执行权限。凭据由本机认证渠道管理，方法中只保留引用。
- 主对话调用 `read_environment_method()` 时只取名称、标识和版本，传入 `target_id` 才读取正文。用 `bind_target` 设为工程默认环境后，新工单会绑定创建时的方法版本，单张工单仍可另选环境。方法正文不会写进工程配置。若对应版本已被替换或停用，旧工单无法读取新版正文。
- 工单通过 `options.environment` 绑定本次目标，可选字段为 `python`、`env`、`packages` 和 `stage_launcher`。解释器来自本次探测，SSH 路由变化需要重新核对。工程可用 `environment_bindings` 将环境变量名映射到 `soc`、`npu_arch`、`set_env` 和 `cann_version`。有多套安装时用实测路径指定 SDK。
- 依赖支持分发包名或 `名称==版本`。已安装且满足的依赖直接复用。缺失时使用临时虚拟环境和二进制 wheel。工程内 `wheelhouse/` 优先，缺包会返回具体错误。没有该目录时可从 PyPI 获取。远端访问索引失败且平台信息足够时，可以由工作台下载兼容 wheel 再传输。安装不改系统 Python、驱动或 CANN。

### 长任务与恢复

主对话默认不设模型调用次数上限。高级设置里的 `max_chat_calls` 留空（API 传 `null`）即取消限制，已保存的正整数继续生效。每条新消息单独计算，主对话、临时编排器、建单准备和审批续接共用本轮计数。成功派工后，后台工单沿用独立授权。

主对话只检查最近 32 组只读查询或失败请求。连续 32 组都在重复之前的请求和相同结果时暂停，出现新的参数、结果或执行操作就重新计算。历史分页时沿用回执中的 `locator` 和 `cursor`，省略 `radius`。它只控制包含多少相邻对话轮次。

主对话可直接调用 `run_command`。选了工程时，默认的 `workspace=copy` 让主对话与临时编排器 在同一轮共享工程副本。主对话可用 `workspace=copy` 查看产物，用 `save_file` 的 `from_copy` 交付选定的 UTF-8 文本。未选工程且省略目录时，命令使用数据目录中的 `workspaces/default`，文件在下一轮和重启后保留。「工程内自动」允许在默认工作区运行本机命令。工作目录不限制命令访问宿主机。

本机 Web 版在主对话工具表末尾增加 `terminal`。它在一轮内保留进程，可连续写入和读取输出。选了工程时每个进程有自己的工程副本，未选工程时使用默认工作区。SSH 快捷方式使用已验证主机密钥且能非交互登录的本机别名。其他命令可通过标准输入输出交互，不提供伪终端。完成回答或停止本轮会关闭进程，等待同一轮审批时可以暂时保留。启动选项 `--no-terminal` 只关闭此工具，已有命令执行能力仍然可用。

后台工单独立使用获准的执行目标。若每个阶段都要初始化，可把 `target.stage_launcher` 设为 `["/bin/bash","env/enter.sh","{argv}"]`，或在本次工单的 `options.environment` 中指定。各阶段命令用参数数组。启动脚本在每个阶段加载环境后执行 `exec "$@"`，不接管文件传输和依赖准备。自定义执行器的 `target.command` 也支持独立的 `{argv}`，兼容原有 `{command}`。自定义脚本负责平台特有的传输、调度、等待和结果回收。脚本应等待作业终态再退出。工作台无法根据普通退出码判断已脱离的异步作业是否仍在运行。

对同一计算资源可使用统一的 `resource_id`。内置 SSH 在建单时固定实际连接配置，默认以目标主机名和端口标识资源。自定义启动器没有指定资源标识时，后备锁只覆盖当前工作区。启动后超时、取消或回收状态未知时，工作台会保留资源锁，防止重复提交。

使用工作区令牌请求 `GET /api/tickets/{ticket_id}/runs/{run_id}/launcher-cleanup` 获取回执。若状态为 `unknown`，先在外部作业系统核对终态，再向同一地址 `POST` 提交原 `receipt_id`、`terminal_status`（`completed`、`failed`、`cancelled` 或 `not_submitted`）及 `evidence`（1 至 2000 字的核对依据，不含凭据）。工作台先记录核查结果再释放锁，保留原运行结论和评测证据。

可对主对话说「挂载随包的 remote-execution Skill」。主对话通过 `workspace()` 列出可选内容，使用 `add_skill` 和路径 `bundled:remote-execution` 按正常授权挂载。[远端执行指南](examples/skills/remote-execution/SKILL.md)也可直接阅读。建单前启用的 Skill 会随工单冻结，已开始的工作不跟随后续编辑。规划器 和 编排器 可按需读同一版本及运行记录。失败时看记录的第一个出错步骤，编排器 可在预算内对可写文件做临时试验，再正式验证。修改受保护的执行方式仍由主对话提请授权。

主对话工具表在原有 `history_read` 后固定追加 `run_command` 和 `workspace`，不会随工程选择或审批状态切换。命令回执保留状态、退出码和输出长度，附首段预览。工具组空间紧张时优先保留可查询的回执，按需通过 `read_approval` 指定审批编号、`stdout` 或 `stderr` 和偏移量回读。临时编排器 的执行过程留在独立上下文中。工具表升级会改变请求前缀，实际缓存命中取决于模型服务。

主对话用空参数调用 `workspace` 即可查看工程、执行目标、工单、技能、资料和经验的操作与参数。查询沿用当前可见范围。登记和归档工程、写入目标、修改资料或技能、恢复经验、提炼工单和增加预算都在原审批卡确认。自动模式下，已有执行授权的重规划和冻结已验证的交付可直接执行。新预算填写调整后的总额。审批时若工单版本已变，需要重新核对。

Web 输入框上方的队列默认按发送顺序排列，可拖动调整。当前轮完成后自动处理队首。选择「编辑」会把该消息撤回到输入框并替换草稿。对当前工程的消息启用「引导」后，等当前操作结束，跳过旧轮尚未开始的步骤，优先处理引导消息。对话中实时显示处理过程，生成答复时收起为可展开的摘要。

网页的「停止本轮」使用 `POST /api/chat/stop`，传入聊天消息页返回的 `active_turn.id` 作为 `turn_id`。停止只影响对应主对话的后续步骤。已开始且不支持取消的工具仍可能完成，已提交审批保持独立，排队消息和后台工单继续处理。

Web 主对话派工后能继续处理其他请求。等待审批时，主对话和建单准备都能在原调用额度内处理独立工作。模型已见的待批结果留在原位，决定回执在完整工具组之后追加。批准时会复核原操作依据的有效偏好和工程规则。依据已变更的待批操作会失效，避免按旧指令执行。批准、拒绝和执行失败都可以续接仍有效的原轮。执行结果未知时不自动重试。旧决定不会触发新话题续接。同步接口 `Runtime.route` 在整组都待批时仍返回 `approval_required`。

| 委托 | 默认边界 |
| --- | --- |
| 普通工单 | 默认不额外限制总周期数和逻辑评测次数。高级设置可填写 `max_cycles` 和 `max_evals`，留空或传 `null` 可清除对应默认值。工程或工作区明确授权的对应额度优先，两者都指定时取较低值。达到验收目标后可自动交付。 |
| 给定时长或截止时间 | 按 `max_seconds` 或 `deadline_at` 限制。时间从批准起算，等待和暂停也计时。可同时限定总调用、总周期、逻辑评测和物理运行。 |
| `continue_research=true` | 达标后仍可继续，在授权内保存阶段包。只沿用实际给出的总量限制。没有授权总量或时长上限时，可能持续调用模型和设备。 |

新工单默认不限制单周期模型调用和基线修复次数。已生效的工单授权保持原值，工作区、工程和委托都有明确上限时取较小值。并行委托共享工单的模型、评测和时间预算。预算包括实际调用模型生成的摘要。调度器可以在安全的操作边界轮换工单或同一工单内的委托，同一周期的消耗和草稿随工作保留。可随时请求暂停。

主对话保留原文，按窗口和高低水位选取最近的完整轮次，旧记录可用 `history_read` 按需读取。临时对话、临时编排器、建单准备和工单里的 Planner、Coder 使用独立压缩。接近窗口容量时把较早的模型答复与配套工具回执整理成摘要，保留系统指令、有效委托与近期完整操作。摘要不修改已保存的原始对话、文件、工单授权或评测证据。原生签名待续的工具组保持原样。

配对复测会消耗多次物理运行，读日志不会占用设备次数。工作台区分逻辑调用、HTTP 尝试、端点报告的 token 和未报告用量。命中率为同时报告输入和缓存读取的请求中，读取 token 之和除以输入 token 之和。没有可比数据时显示缺失。

新工单默认使用第二版委托协议。普通工单通常由编排器直接实施，持续研究由规划器先判断方向。规划器可自行调查、编辑和验证，也可以并行派工。编排器可独立完成实现、修错和验证。两者共用工程授权和证据工具。单张工单默认可同时处理 4 份委托，角色比例不限。启动前设置正整数环境变量 `ASCENDFIRST_WORK_CONCURRENCY` 可调整容量。满载且有新委托排队时，完成工具组的执行者可在安全边界让位。正在运行的命令和活跃终端不会被抢占。同一独占评测资源的操作仍然串行。

不同委托在独立目录中工作。用 `save_version` 保存版本，`read_version` 阅读来源与差异，`merge_versions` 创建合并候选，`assign_work(from_version=...)` 交给新委托继续验证。详见[并行研发与版本回溯](docs/work-versions.md)。

首次唤醒提供目标、用户指令、委托、约束、预算和相关观测。旧方案、其他会话的结论及主对话建议可按需读取。用 `assign_work` 交接工作，`read_work` 查进度和结果，`request_plan` 可在没有评测记录时提问。按需指定 `reply_to` 唤醒接收方。`from_work` 指定文件来源，只有显式传入 `resume=true` 且上下文仍兼容时才复用原会话。更换方向或从冠军重启后，旧委托无法继续写入。仅要求重新规划时可沿用上一份草稿，有多个版本时可显式指定。

一次 `finish` 交回当前委托。`wait_for` 说明缺少的证据，`keep_context=false` 释放会话。持有结项权的委托可以通过 `close_ticket=true` 请求结束研究，运行时会核对未完成工作。验收和交付依据仍来自独立评测。重复操作无进展时会保留草稿，允许复核或暂停。主对话可通过 `workspace(operation="consult", params={ticket_id, question})` 请 规划器 只读排障，占用当前主对话预算，不重排工单或重启评测。

后台 `run_command` 和 `terminal` 在工作台宿主机的临时副本中运行，具有宿主账户权限。正式评测使用工单获准的执行目标。工程内自动模式保留额外宿主命令的授权检查。等待授权的操作可以与其他工作并行。可从工程侧栏的「待审批」进入对应工单处理请求，决定和回执返回原委托。暂停、改变方向或授权失效后，旧申请不可执行。若提交结果未知，先查询原作业。临时终端结束后，后续会话可依据作业号和运行记录接手。

普通追加保留上一请求的消息和工具定义。翻页保留原始指令、最近工具组和可回读的位置。权限撤销、模型或工具变化会重新核对可见范围。服务端缓存可用性由端点决定。新协议的会话和回执保存在本地。进程重启会丢失内存中的页面索引与活跃终端。已确认完整且归属不变的终止回执可直接结算，遇到不完整的回执先核对执行结果。

主对话按这条消息提交的工程选择工作。工作台会随新消息发送工程编号，移除绑定后发送 `project_id: null`。脚本省略 `project_id` 时沿用同一主对话里上一次有效的选择。解绑、归档或新开主对话后，不会自动退回更早的工程。重试同一条消息应原样保留这项选择。模型收到的是该轮的工程编号、可显示的短名称和消息编号。历史搜索、原文引用和工单交接保留用户输入本身。

持续研究没有新证据可推进时会进入等待。计时器只核对有无新输入或有效观测，检查本身不调用模型。追加引导或重新规划可以唤醒。工作台也会区分模型服务暂不可用、设备暂不可用和存储不足。

在本地数据目录的 `tickets/<工单编号>/` 下，`baseline` 保存原始基线，`attempts/<轮次>/draft` 保存轮次起点，`work/<委托编号>/draft` 保存每份委托的私有草稿，`runs/<运行编号>/source` 保存实际评测的源码。远端临时目录清理无法确认时会隔离相应资源。工作台不会把失联的测量当成成功结果。

后端重启时，自动模式可继续已有基线和草稿的规划或编码，重新核对原授权与受保护文件，保留该周期已消耗的额度。明确暂停、已停止、存在更新输入或有执行结果待核实的工作不会按旧进度自动恢复。未进入工单的主对话临时副本只在本轮使用。要持续运行，保留后端进程和本机电源。

### 可选的离线计算

如果希望规划器和编排器能就地计算、枚举或检查中间结果，可在启动工作台前将 `ASCENDFIRST_WASI_PYTHON` 设为**受信任安装目录的绝对路径**。不设置时不声明 `calculate_python`。这项能力独立于业务评测，计算结果不会被登记为一次正式校验。

本地验证使用 [CPython 3.12.0 WASI](https://github.com/vmware-labs/webassembly-language-runtimes/releases/tag/python%2F3.12.0%2B20231211-040d5a6) 的 `python-3.12.0.wasm` 和 [Wasmtime 51.0.0](https://pypi.org/project/wasmtime/51.0.0/#files)。将核过发行校验值的模块放在该目录下，也接受文件名 `python.wasm`。用工作台的 Python 把对应平台的 Wasmtime 安装到该目录下的 `vendor`。工作进程从这里导入原生绑定，安装目录应由操作者维护，放在模型和工程都不能改写的位置。

工具只接收显式选中的 UTF-8 草稿文本和计算代码。WASI 来宾不挂载宿主目录，不继承宿主环境变量，不提供网络。每次计算最多 20 秒，线性内存上限 64 MiB，输出上限 8 KiB。代码上限 16 KiB，最多选 8 个文件，单文件 64 KiB，合计 128 KiB。这些边界只适用于该工具。工程脚本、主对话命令和业务评测遵循各自的执行权限。

## 设置允许读取的工程

最直接的方式是在「＋ 添加材料」登记并选中本地工程。即使没有 `ascendfirst.json`，已登记的工程也可直接读取。只在需要额外授权目录时，才在「工程内自动」的根目录输入框或通过下列本机 API 添加路径。

新工作区默认「工程内自动」，已明确选择的模式继续生效。当前工程可自动运行副本命令和预算范围内的本地工单，已配置的工程执行目标可照原契约使用。新增远端、安装新依赖、切换模型、扩大预算或原目录命令可能超出自动执行范围。主对话会先收到 `outside_grant` 及现有权限。确实需要扩大范围时，可用 `approval_reason` 说明目的并发起审批。这一字段不会授予权限。逐项确认模式仍按操作请求审批。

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

API 供同一台机器上的工作台前端和脚本使用。通过 `GET /api/session` 获取令牌，写请求使用 JSON 和 `X-Workspace-Token`。主对话提交需带 `client_turn_id`，同一条消息重试沿用该值。批准动作携带审批详情返回的 `expected_digest`。直接使用工程、工单与配置写入 API 即代表本机操作者授权。

| 操作 | 入口 |
| --- | --- |
| 对话、审批和事件 | `/api/chat/messages`、`/api/approvals`、`/api/approvals/{id}/approve`、`/api/events` |
| 现有工程、契约和模型配置 | `/api/projects`、`/api/projects/{id}/contract`、`/api/targets`、`/api/model-providers`、`/api/models` |
| 创建或查看工单 | `POST /api/tickets` 要求已登记且有契约的工程，以 `project_id`、`goal` 和可选 `options` 提交。`GET /api/tickets/{id}` 返回验收、用量和交付。未知工程的契约由主对话审批创建。 |
| 调整和交付 | 工单下的 `/steer` 支持 `message` 和可选 `changes`，`/budget` 支持带版本的预算更新。`POST /api/tickets/{id}/deliveries` 携带 `expected_version` 显式冻结，`GET /api/tickets/{id}/deliveries/{delivery_id}` 下载指定版本。 |
| 按运行取证 | `GET /api/tickets/{id}/runs/{run_id}/evidence` 返回源码身份、差异和文件列表。附加 `artifact` 和 `offset` 可读分页。`GET /api/tickets/{id}/runs/{run_id}/source.zip` 下载该次可用的候选快照，未验证的结果会如实标明。 |
| 资料 | `/api/knowledge/mounts` 管理本地资料，`/api/knowledge/sync` 同步自选 Git 来源。`POST /api/knowledge/official/search` 接收 `query`，可选 `cann_version`、`product`、`source`、`path`、`revision`、`limit`。`GET /api/knowledge/official/history` 只列已保存资料，`GET /api/knowledge/official/read?reference=…` 分页回读。三个接口操作同一工单时均传相同 `ticket_id`，省略时使用工作区记录。[查询来源和配置](docs/knowledge-mcp.md) |
| 技能 | `GET /api/skills` 分开返回登记技能 `skills` 和内置方法 `operator_skills`。两者都可通过 `POST /api/skills/{id}/toggle` 设置 `enabled`。 |

`GET /api/models` 和 `GET /api/session` 的 `model_selection` 只列出显式选择。`POST /api/models/selection` 每次更新一个角色，需要 `role`（`main`、`planner` 或 `coder`）和 `model_id`，可选 `reasoning_effort`。用 `model_id: null` 恢复该角色的默认选择。主对话和临时对话发送消息时，由服务端解析角色设置。旧客户端在建临时对话时提供的模型与强度必须匹配主对话。重试主对话消息时保留原来的 `client_turn_id` 和请求内容。

`options.criteria` 和 `changes.criteria` 均按条款 ID 提交。`{"op":"verified"}` 表示通过独立校验并完成契约测量。修订时可用 `null` 删除对应条款。主对话自动建单时，额外的数值门槛需绑定选中原话里的比较关系和数值。试跑成绩或推测可作为研究备注。用户直接提交或明确批准的条款以该次授权为准。

批准命令及文件读取时附加 `continue_turn=true`，工作台可将执行结果交回原工具调用并继续同一轮主对话。会话已重置或出现新委托时，旧结果不会作为新指令注入。

未指定查询版本时，优先使用工单实测版本，其次读取工程契约或工程声明。资料面板填写的版本或请求中的 `cann_version` 仅用于本次查询。返回值分别列出本次查询目标与已知的工程信息。契约可设 `target.offline` 禁用在线检索。默认从公开目录定位原文，在本机匹配关键词。显式选用 MCP 时会向相应服务发送公开检索参数。已保存的资料可以按引用离线回读。

### 主对话消息引用

`POST /api/chat/messages` 支持有序的 `quotes` 数组。`message` 只写本次输入。例如，助手消息的 `id` 为 42，`content` 为 `🍨 方法可跨工程复用。`，可以选中其中一句继续追问。

```json
{
  "client_turn_id": "quote-example-1",
  "message": "这不是全局吗？",
  "quotes": [
    {"message_id": 42, "text": "方法可跨工程复用"}
  ]
}
```

- 每段取主对话消息的 `id` 和所选原文。原文重复时传 `start` 指定位置，`end` 可省略。本例也可以传 `"start": 3, "end": 11`。位置从 0 开始，按 UTF-16 计数，满足 `content.slice(start, end) === text`。以接口返回的文本为准，保留 Markdown 标记、空白和换行。渲染后的选区跨越标记时，先映射回原文。
- 可引用同一主对话中已落库的用户或助手正文，包括已经退出模型窗口的历史消息。引用不会切换工程。流式预览需等消息有正式编号，临时对话、工具回执、系统提示、重置前和已删除的消息不可引用。
- 最多 16 段，合计不超过 16,384 个 UTF-16 单元。引文计入模型输入预算。未使用时省略 `quotes`。重试时保持同一个 `client_turn_id` 和相同参数，改动选区或顺序后使用新编号。
- 普通主对话提问的 `question_id` 可以与引用同传。直接答复工单问题会跳过主对话模型，该路径不接受引用。引用不会替代用户原话、授权或验收条款。

成功仍返回 HTTP 202。通过 `GET /api/chat/messages?activity=1` 读取时，已发送消息的 `messages[].quotes` 和排队消息的 `queue[].quotes` 使用相同格式。无引用时省略该字段。上例的引用记录如下。

```json
{"message_id": 42, "role": "assistant", "text": "方法可跨工程复用", "start": 3, "end": 11, "locator": "router/messages/42"}
```

`role` 和 `locator` 由服务端生成。再次引用时只提交选区字段。若本地未加载来源，可用 `GET /api/chat/messages?before=43&limit=1` 定位编号 42，确认返回的 `id` 匹配后再高亮。

引用校验失败时，整条消息不会入队。响应中的 `error` 描述原因，`quote_index` 在能定位具体片段时给出从 0 开始的下标。

| HTTP | `code` | 处理 |
| --- | --- | --- |
| 400 | `quote_ambiguous` | 补充选中位置 `start` |
| 400 | `invalid_quotes`、`invalid_quote`、`invalid_quote_range`、`quotes_too_long` | 更正参数或缩短引用 |
| 409 | `quote_mismatch`、`quote_unavailable` | 核对原消息，保留草稿并让用户重新选择 |
