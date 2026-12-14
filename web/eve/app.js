"use strict";

const $ = (selector) => document.querySelector(selector);
const form = $("#create-form");
const dialog = $("#create-dialog");
const fields = form.elements;
const desktopPathButtons = [...form.querySelectorAll("[data-desktop-path]")];
const modelSettingsDialog = $("#model-settings-dialog");
const modelSettingsForm = $("#model-settings-form");
const modelSettingsFields = modelSettingsForm.elements;
const modelSettingsPath = "/model-settings";
const taskList = $("#task-list");
const taskDetail = $("#task-detail");
const domainCostPlanner = "input-domain-cost";
const metricsRefreshInterval = 10000;
const themeColors = {steel: "#040507", carbon: "#040405", gallente: "#040606", amarr: "#050504", light: "#e7ebee"};
const allowedBackdrops = new Set(["mica", "acrylic", "solid"]);
const themeKey = "ascendfirst.theme";
const backdropKey = "ascendfirst.backdrop";
const desktopLayoutKey = "ascendfirst.desktop.v2";
const desktopWorkspaceKey = "ascendfirst.desktop.workspace";
const shellWorkspaceKey = "ascendfirst.shell.workspace";
const shellPreferencesPath = "/ui/shell-preferences";
const shellPreferenceValues = {
  preferred_shell: ["chat", "eve"], theme: ["system", "light", "dark"],
  backdrop: [...allowedBackdrops], reading: ["comfortable", "compact"],
};
const desktopCache = readDesktopLayout();
let shellWorkspaceId = "";
let shellPreferenceSave;
let switchingShell = false;
let desktopSession = null;
let desktopConnecting = false;
let desktopPreferencesReady = false;
let desktopPreferenceSave;
let preferenceBatch = {};
let preferenceTimer = 0;
const preferenceChanges = new Set();
let desktopUiSyncTimer = 0;
let desktopUiSyncing = false;
let desktopUiChanged = false;
let eveGestureActive = false;
let requestedBackdrop = "mica";
let backdropRevision = 0;
const desktopProjectExtensions = ["asc", "c", "cc", "cpp", "cxx", "zip", "json"];
const desktopWallpaperExtensions = ["png", "jpg", "jpeg", "webp", "gif", "avif"];
let desktopTaskSnapshot = null;
let resumeDesktopEvents = () => {};
let stopDesktopEvents = async () => {};
let eventStream = null;
let eventStreamOpen = false;
let eventRetryTimer = 0;
let eventRetryDelay = 1000;
let eventTaskTimer = 0;
let eventTasksChanged = false;
let eventTasksRefreshing = false;
let pollTimer = 0;
let polling = false;

const statuses = {
  queued: "待执行", running: "运行中", pausing: "正在暂停", paused: "已暂停",
  blocked: "遇到阻塞", failed: "执行失败", completed: "已完成",
  succeeded: "已完成", passed: "已通过", interrupted: "已中断", skipped: "已跳过",
  verified: "已核验", rejected: "未通过核验",
  waiting_resource: "等候设备", cancelling: "正在取消", cancelled: "已取消",
  waiting_model: "等候模型决策", waiting_external: "等候外部条件", incomplete: "已收尾，未通过验收",
  preflight: "正在只读预检", waiting_human: "预检等候材料或授权", waiting_preflight_environment: "预检等候运行环境",
  ready: "待开始下一轮", waiting_device: "等候设备",
  waiting_retry: "等待重试", waiting_storage: "等待磁盘空间", cooldown: "轮间冷却",
  stopping: "正在停止研究", stopped: "已停止研究",
  waiting: "等待中", waiting_decision: "等候决定",
  unknown: "状态未确认", timed_out: "已超时", not_started: "尚未开始", error: "执行错误", pending: "待处理",
  held: "占用中", unresolved: "释放待确认", released: "已释放",
};
const lifecycleLabels = { READY: "待执行", WAITING: "等待中" };
const waitLabels = {
  NPU: "等候 NPU", HUMAN: "等候材料或人工决定",
  RETRY: "等候重试", EXTERNAL_DEPENDENCY: "等候外部条件",
};
const desiredLabels = {
  RUN: "继续执行", PAUSE: "暂停执行", CANCEL: "停止执行", active: "继续研究", paused: "暂停研究",
  waiting: "等候决定", stopping: "结束研究", stopped: "已停止研究",
  completed: "已完成",
};
const engineLabels = { CODING: "编程引擎", CPU_BUILD: "CPU 构建", NPU_EXEC: "NPU 执行" };
const leaseReleaseLabels = {
  previous_host_boot_ended: "原宿主机启动会话已结束", previous_owner_exited_between_stages: "原持有者在阶段之间退出",
  previous_supervisor_drained_descendants: "原监护进程已确认子进程退出",
  previous_process_group_has_exited: "原进程组已退出", worker_returned_without_active_processes: "执行器已退出，设备进程已结束",
  worker_did_not_complete: "执行器未正常完成", stage_wait_interrupted: "等待阶段结果时中断",
  supervised_stage_interrupted: "受监护的阶段已中断",
};
const engineFailureLabels = {
  compile: "编译失败", numeric: "数值校验失败", compile_failed: "编译失败",
  execution_failed: "执行失败", evaluation_failed: "验证失败", runtime: "运行时故障", timeout: "超时",
  correctness_failed: "正确性检查失败", benchmark_failed: "计时失败", cancelled: "已取消",
};
const kinds = {
  import: "导入运行证据", baseline: "执行本地基线", review: "核验运行证据",
  research: "运行候选研究", plan: "请求模型规划", delivery: "生成交付",
  diagnosis: "研究诊断", integration: "整合与完整复验",
  agent_plan: "模型研究决策", agent_action: "获取研究资料", agent_evaluate: "验证算子实现",
  build: "构建", correctness: "正确性检查", benchmark: "性能计时", preflight: "环境检查",
  manifest: "运行清单", source: "源码", environment: "环境记录", log: "运行日志",
  configuration: "受信配置", stage_result: "阶段结果", stdout: "标准输出", stderr: "标准错误",
};
const events = {
  TICKET_CREATED: "任务已创建", ASSIGNMENT_CREATED: "执行步骤已登记", RUN_STARTED: "开始执行",
  ASSIGNMENT_COMPLETED: "步骤已完成", TICKET_COMPLETED: "任务已完成", DELIVERY_READY: "交付已生成",
  RUN_FAILED: "执行失败", RUN_INTERRUPTED: "执行中断", PAUSE_REQUESTED: "已请求暂停",
  TICKET_PAUSED: "任务已暂停", TICKET_RESUMED: "任务已恢复", RETRY_REQUESTED: "重新排队执行",
  STAGE_DELIVERY_ARCHIVED: "阶段交付已归档",
  TICKET_PREFERENCES_UPDATED: "展示偏好已更新", TICKET_SUGGESTION_ADDED: "研究建议已入箱",
  PREFLIGHT_DONE: "预检已完成", PREFLIGHT_INPUTS_CONFIRMED: "预检材料或授权已补充",
  MANDATE_AMENDED: "授权已收紧", TICKET_NOTE_ADDED: "已添加任务备注", ASSIGNMENT_SKIPPED: "已跳过步骤",
  RECOVERY_CHECKPOINT_RETAINED: "已恢复可重放的步骤", BASELINE_RECOVERED: "已接回原基线结果",
  EXECUTOR_HANDOFF: "执行器已接手",
  RESOURCE_WAITING: "等待设备释放", CANCEL_REQUESTED: "已请求取消", CANCEL_WAITING: "正在确认停止状态",
  TICKET_CANCELLED: "任务已取消", ATTENTION_OPENED: "新增待处理事项", ATTENTION_RESOLVED: "待处理事项已解决",
  AGENT_MODEL_CLAIMED: "已发起模型请求", AGENT_MODEL_RESULT: "已收到模型回执",
  ENGINE_RUN_STARTED: "引擎开始执行", ENGINE_RUN_SETTLED: "引擎运行已结算",
  LOCAL_FIX_DISPATCHED: "已安排局部修复", CODING_RESULT_RECOVERED: "已恢复编程结果",
  CODING_REQUEST_OPENED: "编程请求已登记", CODING_REQUEST_CLAIMED: "编程请求已领取", CODING_REQUEST_RECEIVED: "已收到编程回执",
  RESEARCH_EXECUTOR_SELECTED: "已选择研究执行器",
  AGENT_REQUEST_OPENED: "模型请求已登记", AGENT_STATE: "研究状态已更新", AGENT_NATIVE_ABORTED: "原生验证已中止",
  CANDIDATE_REGISTERED: "候选已登记", CHAMPION_CANDIDATE_BOUND: "冠军候选已更新", EVIDENCE_RECORDED: "证据已登记",
};
const agentPhases = {establish_baseline: "建立正确基线", repair: "根据验证反馈修复", optimize: "继续性能研究"};
const agentActions = {read_source: "读取业务源码", search_docs: "查找开发资料", read_doc: "阅读开发资料",
  analyze_source: "检查源码机制", inspect_result: "核对实验结果", evaluate: "构建、验证和计时",
  plan_research: "更新研究计划", diagnose: "诊断实验结果", profile: "采集性能证据",
  generalize: "验证补充输入范围", integrate: "验证整合实现", evaluate_batch: "安排候选批次", screen_batch: "并行构建筛选",
  compare: "配对复验", finish: "收尾并交付"};
const agentOutcomes = {baseline_established: "已建立正确基线", promoted: "候选已晋升", champion_retained: "保留当前冠军",
  pairing_required: "待配对复验", unchanged_source_remeasurement: "相同源码重测",
  incomparable: "本次计时缺少可比条件", rejected_correctness_or_evidence: "未通过验证或证据不足"};
const amendmentLabels = {
  finish_with_evidence: "停止后续研究并交付", retain_baseline: "保留基线，由我决定是否采用候选",
  note: "追加只读备注",
  update_objective: "更新研究目标", add_constraint: "追加研究约束", suggest_research: "提出研究建议",
  update_preferences: "修改报告展示偏好",
};
const evidenceLabels = {
  device_name: "设备", api: "接口", compute_capability: "计算能力", cuda_driver_version: "CUDA 驱动版本",
  software_version: "软件版本",
  soc_version: "SoC", cann_version: "CANN 版本", measured: "计时区间",
  outside_event_interval: "区间之外", buffers: "缓冲区",
  baseline: "基线", candidate: "候选", direction: "观测方向",
  speedup: "加速比", pair_count: "配对次数", improved_pairs: "候选获优次数",
  median_paired_reduction_percent: "配对降幅中位数（%）",
};
const directionLabels = { lower: "候选观测值更低", higher: "候选观测值更高", equal: "观测值相同" };
const metricLabels = {
  median_us_per_call: "单次调用耗时中位数（μs）",
  min_us_per_call: "单次调用最短耗时（μs）",
  max_us_per_call: "单次调用最长耗时（μs）",
  median_us_per_launch: "单次启动耗时中位数（μs）",
  min_us_per_launch: "单次启动最短耗时（μs）",
  max_us_per_launch: "单次启动最长耗时（μs）",
  median_us: "耗时中位数（μs）",
  min_us: "最短耗时（μs）",
  max_us: "最长耗时（μs）",
  median_ms: "耗时中位数（ms）",
  median_ms_per_sample: "每组采样耗时中位数（ms）",
  sum_case_medians_us: "各用例耗时中位数之和（μs）",
};
const researchStops = {
  no_favorable_candidate: "初测未发现值得复测的有利观测",
  no_verified_candidate: "已验证候选均未通过核验",
  confirmation_failed: "候选或基线复测未通过核验",
  confirmation_protocol_insufficient: "初测与复测记录不足以支持可比结论",
  observation_repeated: "初测的有利方向在复测中重现",
  observation_not_repeated: "初测的有利方向在复测中未重现",
  user_finish_requested: "按最新授权结束后续研究",
  no_matching_timed_domain: "基线没有可匹配的有效计时",
  domain_observations_recorded: "已保留候选逐例计时",
};
const researchPhases = {
  candidate_screening: "候选初测", candidate_confirmation: "候选复测", baseline_confirmation: "基线复测",
  paired_baseline: "配对计时 · 基线", paired_candidate: "配对计时 · 候选",
};
const taskFilters = {
  all: () => true,
  active: (task) => ["queued", "running", "pausing", "cancelling", "waiting_resource", "waiting_model"].includes(task.status),
  attention: (task) => ["paused", "blocked", "failed"].includes(task.status),
  decisions: (task) => task.attention_count > 0,
  complete: (task) => task.continuous_phase === "stopped" || ["completed", "incomplete"].includes(task.status),
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
const shanghaiTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "medium", timeStyle: "medium", hour12: false,
});
const completionLabels = {on_outcome: "达成目标后自动交付", until_stopped: "持续研究至手动结束"};
const continuousWaitReasons = {
  storage_low: "工作台可用磁盘空间低于设定下限。", round_cooldown: "本轮已收尾，等待下一轮。",
  model_unavailable: "最近一轮未取得可用的模型回执。", device_busy: "设备暂时不可用。",
  model_reply_unconfirmed: "模型请求缺少回执，工作台正在确认调用结果。",
  network: "模型连接出现网络故障。", rate_limit: "模型服务暂时限制请求速率。", timeout: "上一次模型请求超时。",
  cli_not_found: "历史模型执行器不可用。", invocation_artifact_unavailable: "无法读取上一次模型调用记录。",
  task_outcome_wait: "等待下一步研究决定。",
};
const taskTabs = { overview: "概览", evidence: "证据", lineage: "谱系", audit: "审计" };
const taskTabIds = Object.keys(taskTabs);
const taskPanelSnapshots = new Map();
const taskTabsById = new Map();
const expandedObjectives = new Set();
const objectiveResize = new ResizeObserver((entries) => {
  for (const {target} of entries) updateObjectiveToggle(target);
});
const chatUiEventKinds = new Map([
  ["viewed_task", "ticket"], ["opened_tab", null],
]);
const reportedTaskViews = new Map();
const state = {
  tasks: [], task: null, selected: storedTaskSelection(), filter: "all", loaded: false,
  listError: "", detailError: "", connected: false, pendingAction: "", refreshId: 0,
  usage: null, usageError: "", metrics: null, metricsError: "",
};
let selectedTaskTab = storedTaskTab(state.selected);
let detailView;
let detailScrollPending = false;
let taskHighlight;
let listSignature;
let detailSignature;
let usageRequest;
let metricsRequest;
let metricsSignature;
let metricsUpdatedAt = 0;
let sessionRequest;
let sampleProjects = {};
let registeredProjects = [];
let projectsRequest;
let projectsSignature;
let modelProfiles = new Map();
let plannerDefaultProfile;
let codingDefaultProfile;
let remoteEvalWorker;
let modelSettingsCatalog;
let selectedModelPreset;
let suggestedModels = [];
let modelCatalogRevision = 0;
let modelSettingsPending = false;
let modelSettingsLoading = false;
let modelSettingsAvailable = false;
let noticeClearTimer = 0;
let deploymentLoaded = false;
let formPending = false;
let preview = null;
let submittedForm = null;
let proposalForm = null;
let creationRevision = 0;

function node(tag, className, content) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (content != null) element.textContent = String(content);
  return element;
}

const svgNamespace = "http://www.w3.org/2000/svg";
const engineIcons = {CODING: "coding", CPU_BUILD: "cpu", NPU_EXEC: "npu"};
const statusTones = {
  active: ["active", "running", "preflight", "cancelling", "stopping", "held"],
  done: ["completed", "succeeded", "passed", "verified", "released"],
  paused: ["paused", "pausing", "stopped"],
  waiting: ["waiting", "pending", "cooldown", "unresolved", "exhausted"],
  error: ["failed", "blocked", "interrupted", "rejected", "incomplete", "timed_out", "error"],
};

function icon(name) {
  const svg = document.createElementNS(svgNamespace, "svg");
  const use = document.createElementNS(svgNamespace, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  use.setAttribute("href", `#ico-${name}`);
  svg.append(use);
  return svg;
}

function iconLabel(element, name, label) {
  element.replaceChildren(icon(name), node("span", "icon-label-text", label));
  return element;
}

function desktopInvoke(command, args = {}) {
  const invoke = window.__TAURI__?.core?.invoke ?? window.__TAURI_INTERNALS__?.invoke;
  if (typeof invoke !== "function") return null;
  return invoke(command, args);
}

function desktopWindow() {
  return window.__TAURI__?.window?.getCurrentWindow?.() ?? null;
}

function isDesktopApp() {
  return typeof (window.__TAURI__?.core?.invoke ?? window.__TAURI_INTERNALS__?.invoke) === "function";
}

function pickDesktopFile(title, name, extensions, defaultPath) {
  return desktopInvoke("desktop_pick_file", {title, filters: [{name, extensions}], defaultPath});
}

function absoluteLocalPath(path) {
  return typeof path === "string" && /^(?:[a-z]:[\\/]|\\\\[^\\]+\\|\/[^/])/i.test(path) && !/[\r\n\0]/.test(path);
}

function explorerButton(label, path, focusKey) {
  if (!isDesktopApp() || !absoluteLocalPath(path)) return null;
  const button = iconLabel(node("button", "button secondary small"), "project", label);
  button.type = "button";
  button.dataset.focusKey = focusKey;
  button.addEventListener("click", async () => {
    try { await desktopInvoke("desktop_open_path", {path}); }
    catch (error) { desktopContextFeedback(error?.message || String(error), true); }
  });
  return button;
}

function getStoredValue(key) {
  try { return localStorage.getItem(key); }
  catch { return null; }
}

function setStoredValue(key, value) {
  try { localStorage.setItem(key, value); }
  catch { /* The current session still works without storage. */ }
}

function pendingShellKey(workspaceId) {
  return `ascendfirst.shell.pending.${workspaceId || "unbound"}`;
}

function parsePendingShell(raw) {
  try {
    const value = JSON.parse(raw);
    if (value?.version === 1) {
      return Object.fromEntries(Object.entries(shellPreferenceValues)
        .filter(([field, allowed]) => allowed.includes(value[field]))
        .map(([field]) => [field, value[field]]));
    }
  } catch { /* Ignore malformed preference journals. */ }
  return {};
}

function clearPendingShell(key, saved) {
  try {
    if (localStorage.getItem(key) === saved) localStorage.removeItem(key);
  } catch { /* Keep an unsaved journal available for another attempt. */ }
}

function rememberShellWorkspace(id) {
  if (typeof id !== "string" || !id) return;
  shellWorkspaceId = id;
  setStoredValue(shellWorkspaceKey, id);
  const unboundKey = pendingShellKey();
  const unbound = getStoredValue(unboundKey);
  if (unbound === null) return;
  try {
    const key = pendingShellKey(id);
    if (localStorage.getItem(key) === null) localStorage.setItem(key, unbound);
    clearPendingShell(unboundKey, unbound);
  } catch { /* Retry the migration when storage is available. */ }
}

function flushPendingShellPreference() {
  if (shellPreferenceSave || switchingShell || !shellWorkspaceId) return shellPreferenceSave;
  const workspaceId = shellWorkspaceId;
  const key = pendingShellKey(workspaceId);
  const saved = getStoredValue(key);
  const pending = parsePendingShell(saved);
  if (!Object.keys(pending).length) return;
  shellPreferenceSave = api(shellPreferencesPath, {version: 1, ...pending}, undefined, AbortSignal.timeout(5000))
    .then(preferences => {
      setStoredValue(`ascendfirst.shell.saved.${workspaceId}`, JSON.stringify(preferences));
      clearPendingShell(key, saved);
    }).catch(() => {}).finally(() => {
      shellPreferenceSave = null;
    });
  return shellPreferenceSave;
}

async function switchToChatShell() {
  if (switchingShell) return;
  switchingShell = true;
  const button = $("#menu-chat-shell");
  const status = $("#shell-switch-status");
  button.disabled = true;
  status.hidden = false;
  status.textContent = "正在保存界面偏好…";
  const currentWorkspace = () => shellWorkspaceId || getStoredValue(shellWorkspaceKey) ||
    (isDesktopApp() ? getStoredValue(desktopWorkspaceKey) : "");
  const payloadFor = (raw) => ({version: 1, ...parsePendingShell(raw), preferred_shell: "chat"});
  try {
    await shellPreferenceSave;
    await flushDesktopPreferences();
    try {
      if (!isDesktopApp()) rememberShellWorkspace((await session(AbortSignal.timeout(5000))).workspace_id);
      const workspaceId = currentWorkspace();
      const key = pendingShellKey(workspaceId);
      const previous = getStoredValue(key);
      const preferences = await api(shellPreferencesPath, payloadFor(previous), undefined, AbortSignal.timeout(5000));
      if (workspaceId) setStoredValue(`ascendfirst.shell.saved.${workspaceId}`, JSON.stringify(preferences));
      clearPendingShell(key, previous);
    } catch (error) {
      if (error.status >= 400 && error.status < 500) throw error;
      const key = pendingShellKey(currentWorkspace());
      localStorage.setItem(key, JSON.stringify(payloadFor(getStoredValue(key))));
    }
    await stopDesktopEvents();
    location.assign(isDesktopApp() ? "/index.html" : "/");
  } catch (error) {
    status.textContent = `无法保存界面偏好，切换未完成。${error.message || ""}`;
    button.disabled = false;
    switchingShell = false;
    resumeDesktopEvents();
  }
}

function readDesktopLayout() {
  try { return JSON.parse(getStoredValue(desktopLayoutKey) || "null"); }
  catch { return null; }
}

function setDesktopBackdropState(material) {
  document.documentElement.dataset.backdrop = material;
}

async function syncDesktopBackdrop() {
  if (!isDesktopApp()) return;
  const revision = ++backdropRevision;
  const dark = document.documentElement.dataset.theme !== "light";
  try {
    const applied = await desktopInvoke("desktop_set_backdrop", {material: requestedBackdrop, dark});
    if (revision === backdropRevision) setDesktopBackdropState(allowedBackdrops.has(applied) ? applied : "solid");
  } catch {
    if (revision === backdropRevision) setDesktopBackdropState("solid");
  }
}

function applyBackdrop(name, save = false) {
  requestedBackdrop = allowedBackdrops.has(name) ? name : "mica";
  for (const button of document.querySelectorAll("[data-backdrop-choice]")) {
    button.setAttribute("aria-pressed", String(button.dataset.backdropChoice === requestedBackdrop));
  }
  void syncDesktopBackdrop();
  if (save) {
    setStoredValue(backdropKey, requestedBackdrop);
    queueDesktopPreference("backdrop");
  }
}

function applyTheme(name, save = false, updateBackdrop = true) {
  const theme = Object.hasOwn(themeColors, name) ? name : "steel";
  document.documentElement.dataset.theme = theme;
  $('meta[name="theme-color"]').content = themeColors[theme];
  for (const button of document.querySelectorAll("[data-theme-choice]")) {
    button.setAttribute("aria-pressed", String(button.dataset.themeChoice === theme));
  }
  if (updateBackdrop) void syncDesktopBackdrop();
  if (save) {
    setStoredValue(themeKey, theme);
    queueDesktopPreference("theme");
  }
}

function startThemePicker() {
  const menu = $("#theme-menu");
  const launchers = [$("#rail-theme"), $("#mast-settings")];
  let opener;
  const choices = [...menu.querySelectorAll("[data-theme-choice]")];
  const close = (restoreFocus = false) => {
    menu.hidden = true;
    for (const launcher of launchers) launcher.setAttribute("aria-expanded", "false");
    if (restoreFocus && opener?.getClientRects().length) opener.focus({preventScroll: true});
  };
  applyTheme(getStoredValue(themeKey), false, false);
  for (const launcher of launchers) launcher.addEventListener("click", () => {
    if (!menu.hidden) {
      close(true);
      return;
    }
    menu.hidden = false;
    opener = launcher;
    menu.dataset.fromMasthead = String(launcher.id === "mast-settings");
    launcher.setAttribute("aria-expanded", "true");
    menu.querySelector('[aria-pressed="true"]')?.focus({preventScroll: true});
  });
  for (const choice of choices) choice.addEventListener("click", () => {
    applyTheme(choice.dataset.themeChoice, true);
    close(true);
  });
  $("#menu-chat-shell").addEventListener("click", () => void switchToChatShell());
  document.addEventListener("click", (event) => {
    if (!menu.hidden && !menu.contains(event.target) && !launchers.some(launcher => launcher.contains(event.target))) close();
  });
  document.addEventListener("focusin", (event) => {
    if (!menu.hidden && !menu.contains(event.target) && !launchers.some(launcher => launcher.contains(event.target))) close();
  });
  document.addEventListener("keydown", (event) => {
    if (menu.hidden || event.key !== "Escape") return;
    event.preventDefault();
    close(true);
  });
}

function statusTone(status) {
  const key = String(status ?? "").toLowerCase();
  if (key.startsWith("waiting_")) return "waiting";
  return Object.keys(statusTones).find((tone) => statusTones[tone].includes(key)) ?? "idle";
}

function badge(status, label = engineLabels[status] ?? statusLabel(status)) {
  const element = node("span", "badge");
  const tone = statusTone(status);
  if (typeof status === "string") element.dataset.status = status.toLowerCase();
  element.dataset.tone = tone;
  return iconLabel(element, engineIcons[status] ?? `state-${tone}`, label);
}

function statusLabel(status) {
  return (typeof status === "string" ? statuses[status.toLowerCase()] : null) ?? "状态未记录";
}

function time(value) {
  const date = new Date(value);
  const element = node("time", null, Number.isNaN(date.getTime()) ? value : dateFormat.format(date));
  element.dateTime = value;
  return element;
}

function format(value) {
  if (value == null || value === "") return "";
  if (Array.isArray(value)) return value.map(format).filter(Boolean).join("；");
  if (typeof value === "object") {
    return Object.entries(value).map(([key, child]) => {
      const label = evidenceLabels[key] ?? kinds[key] ?? key;
      const description = key === "direction" ? directionLabels[child] ?? format(child) : format(child);
      return `${label}：${description}`;
    }).join("；");
  }
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Number.isFinite(value) && !Number.isInteger(value)) return String(Number(value.toPrecision(7)));
  return String(value);
}

function attributeSelector(attributes) {
  return Object.entries(attributes ?? {}).map(([name, value]) => `${name}=${JSON.stringify(value)}`).join(" · ");
}

function targetLabel(target) {
  if (target && typeof target === "object" && !Array.isArray(target)) {
    const parts = [target.device, target.soc_version, target.software, target.cann_version].filter(Boolean);
    if (parts.length) return parts.join(" / ");
  }
  return format(target);
}

function hasModelSuggestion(plan) {
  return plan.attempted !== false && plan.status === "unvalidated_hypothesis";
}

function pair(parent, name, value, useCode = false) {
  const description = format(value);
  if (!description) return;
  const group = node("div", "field-pair");
  const definition = node("dd");
  definition.append(useCode ? node("code", null, description) : description);
  group.append(node("dt", null, name), definition);
  parent.append(group);
}

function section(title, aside, glyph) {
  const element = node("section", "section");
  const heading = node("div", "section-heading");
  const label = node("h3", glyph ? "heading-label" : null, title);
  heading.append(glyph ? iconLabel(label, glyph, title) : label);
  if (aside) heading.append(aside);
  element.append(heading);
  return element;
}

function fold(label, key, className = "fold") {
  const element = node("details", className);
  element.dataset.fold = key;
  element.append(node("summary", null, label));
  return element;
}

function downloadLink(taskId, endpoint, label, className, filename = "", digest = "") {
  const link = iconLabel(node("a", `button ${className} small`), "download", label);
  const path = `/tasks/${encodeURIComponent(taskId)}/${endpoint}`;
  link.href = apiUrl(path);
  link.dataset.apiPath = path;
  link.download = filename;
  if (digest) link.dataset.sha256 = digest;
  link.addEventListener("click", downloadFile);
  return link;
}

async function retryDownloadRead(read) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await read();
    } catch (error) {
      const retryable = error instanceof TypeError || [502, 503, 504].includes(error.status);
      if (!retryable || attempt >= 5) throw error;
      await new Promise((resolve) => setTimeout(resolve, 900 * (attempt + 1)));
    }
  }
}

async function downloadFile(event) {
  event.preventDefault();
  const link = event.currentTarget;
  if (link.getAttribute("aria-disabled") === "true") return;
  link.setAttribute("aria-disabled", "true");
  showNotice();
  try {
    let expected = link.dataset.sha256;
    if (link.dataset.recoverTicket) {
      const ticket = link.dataset.recoverTicket;
      const receipt = await retryDownloadRead(() => api(`/tasks/${encodeURIComponent(ticket)}/recovered-delivery-receipt`));
      if (receipt.ticket_id !== ticket || receipt.original_delivery_sha256 !== link.dataset.originalSha256 ||
          !/^[0-9a-f]{64}$/.test(receipt.sha256)) throw new Error("补导出的回执与任务不符。");
      expected = receipt.sha256;
    }
    const step = 256 * 1024;
    function request(offset) {
      return retryDownloadRead(async () => {
        const response = await apiFetch(link.dataset.apiPath, {cache: "no-store",
          headers: expected ? { Range: `bytes=${offset}-${offset + step - 1}` } : {}});
        if (!response.ok) throw await readError(response);
        return { response, bytes: await response.arrayBuffer() };
      });
    }
    let part = await request(0);
    const response = part.response;
    const disposition = response.headers.get("Content-Disposition");
    const filename = disposition?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
    let blob;
    if (response.status === 206) {
      const parts = [];
      let offset = 0;
      let total;
      while (true) {
        const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(part.response.headers.get("Content-Range") ?? "");
        if (!range || Number(range[1]) !== offset || (total != null && Number(range[3]) !== total)) {
          throw new Error("下载范围有误，请重新下载。");
        }
        total = Number(range[3]);
        const bytes = part.bytes;
        if (!bytes.byteLength || bytes.byteLength !== Number(range[2]) - offset + 1) throw new Error("下载分段不完整。");
        parts.push(bytes);
        offset += bytes.byteLength;
        if (offset === total) break;
        if (offset > total) throw new Error("下载数据超过交付长度。");
        part = await request(offset);
        if (part.response.status !== 206) throw new Error("交付分段未能继续，请重新下载。");
      }
      blob = new Blob(parts, {type: response.headers.get("Content-Type")});
    } else {
      blob = new Blob([part.bytes], {type: response.headers.get("Content-Type")});
    }
    if (expected) {
      const raw = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
      const actual = Array.from(new Uint8Array(raw), (b) => b.toString(16).padStart(2, "0")).join("");
      if (actual !== expected) throw new Error("下载的交付文件与任务记录指纹不同。");
    }
    const url = URL.createObjectURL(blob);
    const download = document.createElement("a");
    download.href = url;
    download.download = filename ? decodeURIComponent(filename) : link.download || "任务交付";
    download.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    showNotice(error.message, true);
    $("#notice").scrollIntoView({ block: "nearest" });
  } finally {
    link.removeAttribute("aria-disabled");
  }
}

function selectedFromUrl() {
  return taskTargetFromUrl()?.id ?? "";
}

function taskTargetFromUrl() {
  const params = new URLSearchParams(location.hash.slice(1));
  const id = params.get("task") || "";
  return /^[TJ]-[0-9a-f]{16}$/.test(id) ? {id, tab: params.get("tab"), anchor: params.get("anchor")} : null;
}

function taskTargetHash({id, tab, anchor}) {
  const params = new URLSearchParams({task: id});
  if (tab) params.set("tab", tab);
  if (anchor) params.set("anchor", anchor);
  return `#${params}`;
}

async function initializeBrowserUiMode() {
  try {
    const browserSession = await api("/session", undefined, undefined, AbortSignal.timeout(5000));
    sessionRequest = Promise.resolve(browserSession);
    const {workspace_id} = browserSession;
    rememberShellWorkspace(workspace_id);
    void flushPendingShellPreference();
    const {desktop} = await api("/ui/preferences", undefined, undefined, AbortSignal.timeout(5000)).catch(() => ({}));
    if (desktop?.windows && !desktopCache?.windows && !eveAssistantFirst()) {
      eveRestoreLayout(desktop);
      eveSetQueueCollapsed(eveDesktop.queueCollapsed, false);
      eveSyncWindows(false);
    }
    adoptWorkspaceUiMode(workspace_id, desktop);
  } catch {
    const button = $("#ui-mode-toggle");
    button.disabled = false;
    const target = taskTargetFromUrl();
    if (target) void openTaskTarget(target, {push: false, persist: false});
  }
}

function taskTabForAnchor(anchor) {
  if (!anchor) return null;
  if (anchor.startsWith("lineage-") || anchor === "task-lineage") return "lineage";
  if (anchor.startsWith("event-")) return "audit";
  if (["task-dual-timing", "task-profiling", "task-comparison", "task-diagnosis"].includes(anchor)) return "evidence";
  if (anchor.startsWith("attention-") || ["task-attention", "task-preflight", "task-delivery", "task-stage-deliveries"].includes(anchor)) return "overview";
  return null;
}

function openTaskTarget(target, {push = true, persist = true} = {}) {
  if (typeof target === "string") target = {id: target};
  const id = target?.id ?? target?.task_id;
  if (!chatTicketPattern.test(id ?? "")) return;
  const anchor = typeof target.anchor === "string" && /^[\w:.-]{1,160}$/.test(target.anchor) ? target.anchor : null;
  const tab = taskTabIds.includes(target.tab) ? target.tab : taskTabForAnchor(anchor);
  const opened = openTask(id, {push: false, tab, persist});
  if (push) {
    const hash = taskTargetHash({id, tab, anchor});
    if (location.hash !== hash) history.pushState(null, "", hash);
  }
  if (anchor) {
    taskHighlight = {id, tab: selectedTaskTab, anchors: [anchor, ...(target.fallbackAnchors ?? [])]};
    applyTaskHighlight();
  }
  return opened;
}

function storedTaskSelection() {
  if (isDesktopApp() && typeof desktopCache?.taskSelection === "string") return desktopCache.taskSelection;
  try { return localStorage.getItem("ascendfirst.taskSelection") ?? ""; }
  catch { return ""; }
}

function storedTaskTab(id) {
  if (taskTabsById.has(id)) return taskTabsById.get(id);
  const cached = desktopCache?.taskTabs?.[id];
  if (isDesktopApp() && taskTabIds.includes(cached)) return cached;
  try {
    const tab = localStorage.getItem(`ascendfirst.taskTab.${id}`);
    if (taskTabIds.includes(tab)) return tab;
  } catch { /* Task navigation remains usable without storage. */ }
  return "overview";
}

async function readError(response) {
  const payload = await response.json().catch(() => null);
  const error = new Error(payload?.error?.message ?? payload?.error ?? payload?.message ?? `请求失败（HTTP ${response.status}）`);
  error.status = response.status;
  error.details = payload;
  error.payload = payload;
  return error;
}

function session(signal) {
  sessionRequest ??= api("/session", undefined, undefined, signal).catch((error) => {
    sessionRequest = null;
    throw error;
  });
  return sessionRequest;
}

function apiUrl(path) {
  const apiPath = path.startsWith("/api/") ? path : `/api${path}`;
  return desktopSession ? desktopSession.url + apiPath : apiPath;
}

function apiFetch(path, options = {}) {
  if (isDesktopApp() && !desktopSession) throw new Error("工作台服务尚未连接。");
  const headers = new Headers(options.headers);
  if (desktopSession) headers.set("X-Workspace-Token", desktopSession.token);
  return fetch(apiUrl(path), {...options, headers});
}

async function api(path, payload, requestKey, signal) {
  const options = { cache: "no-store", signal, headers: { Accept: "application/json" } };
  const authenticated = payload !== undefined || path === modelSettingsPath ||
    /^\/(?:chat|extensions\/skills|knowledge)(?:[/?]|$)/.test(path);
  if (authenticated && !isDesktopApp()) options.headers["X-Workspace-Token"] = (await session(signal)).token;
  if (payload !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    if (requestKey) options.headers["Idempotency-Key"] = requestKey;
    options.body = JSON.stringify(payload);
  }
  const response = await apiFetch(path, options);
  if ((response.status === 401 || response.status === 403) && authenticated) sessionRequest = null;
  if (!response.ok) throw await readError(response);
  return response.json();
}

function reportChatUiEvent(kind, entityId, label, details = {}) {
  if (!chatUiEventKinds.has(kind) || typeof label !== "string" || !details || typeof details !== "object" ||
      Array.isArray(details) || Object.keys(details).some(key => key !== "entity_ref")) return;
  const expectedKind = chatUiEventKinds.get(kind);
  const ref = Object.hasOwn(details, "entity_ref") ? details.entity_ref
    : expectedKind && {kind: expectedKind, id: entityId};
  const payload = {kind, label: label.trim().slice(0, 120)};
  if (ref != null) {
    if (typeof ref !== "object" || Array.isArray(ref) || Object.keys(ref).some(key => key !== "kind" && key !== "id") ||
        !["ticket", "project"].includes(ref.kind) || (expectedKind && ref.kind !== expectedKind) ||
        typeof ref.id !== "string" || (entityId != null && entityId !== ref.id) ||
        !chatScopePattern.test(`${ref.kind}:${ref.id}`)) return;
    payload.entity_id = ref.id;
    payload.details = {entity_ref: {kind: ref.kind, id: ref.id}};
  } else if (expectedKind || Object.hasOwn(details, "entity_ref") || entityId != null) return;

  let viewedAt;
  if (kind === "viewed_task") {
    viewedAt = performance.now();
    for (const [id, reportedAt] of reportedTaskViews) {
      if (viewedAt - reportedAt >= 30000) reportedTaskViews.delete(id);
    }
    if (reportedTaskViews.has(payload.entity_id)) return;
    reportedTaskViews.set(payload.entity_id, viewedAt);
  }
  void api("/chat/ui-events", payload).catch(() => {
    if (viewedAt !== undefined && reportedTaskViews.get(payload.entity_id) === viewedAt) {
      reportedTaskViews.delete(payload.entity_id);
    }
  });
}

function showNotice(message = "", isError = false) {
  clearTimeout(noticeClearTimer);
  const notice = $("#notice");
  notice.hidden = !message;
  notice.textContent = message;
  notice.dataset.error = String(isError);
  if (message) {
    evePushNotice(message, isError);
    if (!isError) {
      noticeClearTimer = setTimeout(() => {
        if (notice.textContent === message) notice.hidden = true;
      }, 4500);
    }
  }
}

function showFormMessage(message = "") {
  const feedback = $("#form-message");
  feedback.hidden = !message;
  feedback.textContent = message;
  if (message) feedback.scrollIntoView({ block: "nearest" });
}

function setConnection(connected) {
  state.connected = connected;
  const element = $("#connection");
  const connectionState = connected ? "online" : "offline";
  const wasOffline = element.dataset.state === "offline";
  if (element.dataset.state === connectionState) return;
  element.dataset.state = connectionState;
  $("#connection-status").textContent = connected ? "工作台在线" : "连接中断 · 正在重连";
  if (connected && eveAssistantFirst()) schedulePilotRefresh();
  if (connected && !isDesktopApp() && (wasOffline || !assistantPilot.workspace)) void initializeBrowserUiMode();
  if (connected && desktopSession) void flushPendingShellPreference();
}

function showDesktopConnection(status, detail = "") {
  const banner = $("#desktop-connection");
  const failed = status === "error";
  banner.hidden = status === "online";
  banner.dataset.state = status;
  $("#desktop-connection-title").textContent = failed ? "暂时无法连接工作台" : "正在连接本地工作台…";
  $("#desktop-connection-detail").textContent = detail;
  $("#desktop-connection-detail").hidden = !detail;
  $("#desktop-retry").hidden = !failed;
  $("#desktop-diagnostics").hidden = !failed;
  $("#desktop-restart").hidden = !failed;
  if (status !== "online") {
    const connection = $("#connection");
    connection.dataset.state = failed ? "offline" : "connecting";
    $("#connection-status").textContent = failed ? "工作台未连接" : "正在连接";
  }
}

function queueDesktopPreference(field) {
  if (!isDesktopApp()) return;
  preferenceChanges.add(field);
  if (desktopUiSyncing) desktopUiChanged = true;
  storeDesktopPreferenceJournal();
  if (!desktopPreferencesReady || desktopPreferenceSave) return;
  clearTimeout(preferenceTimer);
  preferenceTimer = setTimeout(() => void flushDesktopPreferences(), 250);
}

function desktopPreferencePayload() {
  const payload = {};
  if (preferenceChanges.has("theme")) payload.theme = document.documentElement.dataset.theme;
  if (preferenceChanges.has("backdrop")) payload.backdrop = requestedBackdrop;
  if (preferenceChanges.has("desktop")) payload.desktop = eveLayout();
  return payload;
}

function storeDesktopPreferenceJournal(workspaceId = desktopSession?.workspaceId || getStoredValue(desktopWorkspaceKey)) {
  if (!workspaceId) return;
  const key = `ascendfirst.desktop.pending.${workspaceId}`;
  const payload = {...preferenceBatch, ...desktopPreferencePayload()};
  if (Object.keys(payload).length) setStoredValue(key, JSON.stringify(payload));
  else {
    try { localStorage.removeItem(key); }
    catch { /* A repeated save is harmless if local storage cannot be updated. */ }
  }
}

async function flushDesktopPreferences() {
  clearTimeout(preferenceTimer);
  if (desktopPreferenceSave) await desktopPreferenceSave;
  if (!desktopPreferencesReady || !desktopSession || !preferenceChanges.size) return;
  const payload = desktopPreferencePayload();
  const changes = [...preferenceChanges];
  const workspaceId = desktopSession.workspaceId;
  preferenceBatch = payload;
  preferenceChanges.clear();
  desktopPreferenceSave = api("/ui/preferences", payload, undefined, AbortSignal.timeout(5000)).then(() => {
    if (preferenceChanges.size) {
      preferenceTimer = setTimeout(() => void flushDesktopPreferences(), 250);
    }
  }).catch(() => {
    for (const field of changes) preferenceChanges.add(field);
  }).finally(() => {
    desktopPreferenceSave = null;
    preferenceBatch = {};
    storeDesktopPreferenceJournal(workspaceId);
  });
  await desktopPreferenceSave;
}

function applyDesktopPreferences(preferences, pending = false) {
  const use = (field) => !preferenceChanges.has(field) && !Object.hasOwn(preferenceBatch, field) && Object.hasOwn(preferences, field);
  const previousTheme = document.documentElement.dataset.theme;
  if (use("theme") && Object.hasOwn(themeColors, preferences.theme)) {
    if (preferences.theme !== previousTheme) applyTheme(preferences.theme, false, false);
    setStoredValue(themeKey, preferences.theme);
    if (pending) preferenceChanges.add("theme");
  }
  const useBackdrop = use("backdrop") && allowedBackdrops.has(preferences.backdrop);
  const backdropChanged = useBackdrop && preferences.backdrop !== requestedBackdrop;
  if (useBackdrop) {
    if (backdropChanged) applyBackdrop(preferences.backdrop);
    setStoredValue(backdropKey, preferences.backdrop);
    if (pending) preferenceChanges.add("backdrop");
  }
  if (!backdropChanged && previousTheme !== document.documentElement.dataset.theme) void syncDesktopBackdrop();
  if (use("desktop") && preferences.desktop) {
    if (eveGestureActive) {
      desktopUiChanged = true;
      return;
    }
    if (JSON.stringify(preferences.desktop) !== JSON.stringify(eveLayout())) {
      eveRestoreLayout(preferences.desktop);
      if (eveAssistantFirst()) assistantPilot.classicLayout = snapshotClassicWindows();
      if (!eveAssistantFirst()) eveSetQueueCollapsed(eveDesktop.queueCollapsed, false);
      eveSyncWindows(false);
      setStoredValue(desktopLayoutKey, JSON.stringify(eveLayout()));
      chatRender(true);
      renderList();
      renderDetail();
    }
    if (pending) preferenceChanges.add("desktop");
  }
}

function scheduleDesktopUiSync() {
  if (!desktopSession || !desktopPreferencesReady) return;
  desktopUiChanged = true;
  if (eveGestureActive || desktopUiSyncing || desktopUiSyncTimer) return;
  desktopUiSyncTimer = setTimeout(syncDesktopUi, 120);
}

async function syncDesktopUi() {
  desktopUiSyncTimer = 0;
  if (!desktopSession || !desktopPreferencesReady || eveGestureActive) return;
  const session = desktopSession;
  desktopUiChanged = false;
  desktopUiSyncing = true;
  try {
    if (desktopPreferenceSave) await desktopPreferenceSave;
    if (session !== desktopSession) return;
    await Promise.all([restoreWallpaper(), (async () => {
      const preferences = await api("/ui/preferences", undefined, undefined, AbortSignal.timeout(5000));
      if (session !== desktopSession) return;
      if (eveGestureActive || desktopUiChanged) scheduleDesktopUiSync();
      else applyDesktopPreferences(preferences);
    })()]);
  } catch { /* The next event or stream reconnection reads a fresh snapshot. */ }
  finally {
    desktopUiSyncing = false;
    if (desktopUiChanged) scheduleDesktopUiSync();
  }
}

function resetDesktopConnection() {
  stopEventStream();
  clearTimeout(desktopUiSyncTimer);
  desktopUiSyncTimer = 0;
  desktopUiChanged = false;
  desktopPreferencesReady = false;
  desktopSession = null;
  sessionRequest = null;
  state.refreshId++;
  state.connected = false;
}

async function adoptDesktopSession(result) {
  if (!result?.ready) throw new Error(result?.error || "本地服务尚未就绪。");
  if (!/^http:\/\/127\.0\.0\.1:\d{1,5}\/?$/.test(result.url) || !result.token || !result.workspace_id) {
    throw new Error("桌面服务返回了无效的连接信息。");
  }
  resetDesktopConnection();
  showDesktopConnection("connecting");
  desktopSession = {url: new URL(result.url).origin, token: result.token, workspaceId: result.workspace_id};
  setStoredValue(desktopWorkspaceKey, desktopSession.workspaceId);
  rememberShellWorkspace(desktopSession.workspaceId);
  await restoreDesktopPreferences();
  showDesktopConnection("online");
  setConnection(true);
  metricsUpdatedAt = 0;
  startDesktopData();
  restartEventStream();
  openCreationFromUrl();
  resumeDesktopEvents();
}

async function restoreDesktopPreferences() {
  const workspaceId = desktopSession.workspaceId;
  try {
    const journal = JSON.parse(getStoredValue(`ascendfirst.desktop.pending.${workspaceId}`) || "{}");
    if (journal && typeof journal === "object") applyDesktopPreferences(journal, true);
  } catch { /* Corrupt cache is repaired by the service snapshot. */ }
  try {
    const preferences = await api("/ui/preferences", undefined, undefined, AbortSignal.timeout(5000));
    applyDesktopPreferences(preferences);
    adoptWorkspaceUiMode(workspaceId, preferences.desktop);
  } catch { /* The first-frame cache remains active when preferences are unavailable. */ }
  adoptWorkspaceUiMode(workspaceId);
  desktopPreferencesReady = true;
  if (preferenceChanges.size) preferenceTimer = setTimeout(() => void flushDesktopPreferences(), 250);
  if (desktopUiChanged) scheduleDesktopUiSync();
}

async function connectDesktop() {
  if (desktopConnecting) return;
  desktopConnecting = true;
  resetDesktopConnection();
  showDesktopConnection("connecting");
  try {
    if (desktopPreferenceSave) await desktopPreferenceSave;
    await adoptDesktopSession(await desktopInvoke("desktop_bootstrap"));
  } catch (error) {
    showDesktopConnection("error", error?.message || String(error));
  } finally {
    desktopConnecting = false;
  }
}

function renderList() {
  const timing = state.task?.id === state.selected && !isNonlinearTask(state.task) ? taskMeasuredSpeedup(state.task) : null;
  const signature = JSON.stringify([state.tasks, state.filter, state.selected, state.loaded, state.listError, timing?.kernel]);
  if (signature === listSignature) return;
  listSignature = signature;
  const focused = document.activeElement?.dataset.taskId;
  const previousScroll = taskList.scrollTop;
  const visible = state.tasks.filter(taskFilters[state.filter]);
  $("#task-count").textContent = state.loaded ? String(visible.length) : "";
  if (!visible.length) {
    const text = state.loaded
      ? (state.filter === "all" ? "暂无任务" : "没有符合此筛选的任务")
      : "正在读取任务…";
    taskList.replaceChildren(node("p", "queue-message", text));
  } else {
    const list = node("ul", "task-items");
    for (const task of visible) {
      const item = node("li");
      const button = node("button", "task-item");
      button.type = "button";
      button.dataset.taskId = task.id;
      item.dataset.taskId = task.id;
      const status = task.continuous_phase ?? task.status;
      button.dataset.tone = statusTone(status);
      if (task.id === state.selected) button.setAttribute("aria-current", "true");
      const meta = node("span", "item-meta");
      meta.append(badge(status));
      if (task.updated_at) {
        const stamp = time(task.updated_at);
        stamp.title = stamp.textContent;
        if (Number.isFinite(Date.parse(task.updated_at))) stamp.textContent = queueTime.format(new Date(task.updated_at));
        meta.append(stamp);
      }
      const title = node("span", "item-title", task.title);
      title.title = task.title;
      button.append(title, meta);
      const summary = node("span", "item-summary");
      if (task.attention_count > 0) {
        summary.append(iconLabel(node("span", "item-attention"), "warning", `${task.attention_count} 项待决定`));
      }
      if (isNonlinearTask(task)) {
        summary.append(node("span", "item-progress", taskProgressText(task)));
      } else if (task.id === state.selected && timing) {
        const prefix = timing.isChampion ? "纯核" : "候选";
        summary.append(iconLabel(node("span", "item-speedup"), "evidence", `${prefix} ${timing.kernel.toFixed(3)}×`));
      } else {
        const progress = taskProgressText(task);
        if (progress) summary.append(node("span", "item-progress", progress));
      }
      if (summary.childElementCount) button.append(summary);
      item.append(button);
      list.append(item);
    }
    taskList.replaceChildren(list);
    taskList.scrollTop = previousScroll;
    if (focused) [...list.querySelectorAll("button")].find((button) => button.dataset.taskId === focused)
      ?.focus({preventScroll: true});
  }
  if (state.listError) taskList.append(node("p", "queue-message queue-error", state.listError));
  eveRenderNotifications();
}

const queueTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});

function renderEmpty(title, message, canCreate = false) {
  const element = node("div", "empty");
  element.append(node("h2", null, title));
  if (message) element.append(node("p", null, message));
  if (canCreate) {
    const actions = node("div", "task-empty-actions");
    const create = node("button", "button primary", "新建任务");
    create.type = "button";
    create.addEventListener("click", () => void openCreation());
    const demo = node("button", "button secondary", "打开示例任务");
    demo.type = "button";
    demo.addEventListener("click", runDemo);
    actions.append(create, demo);
    element.append(actions);
  }
  taskDetail.replaceChildren(element);
}

function taskStatusControls(task) {
  if (task.continuous_parent || task.read_only) return [];
  if (task.continuous?.desired === "waiting") return [["pause", "暂停"], ["resume", "继续研究"]];
  const action = {
    queued: ["pause", "暂停"], running: ["pause", "暂停"], paused: ["resume", "恢复"],
    blocked: ["retry", "重试"], failed: ["retry", "重试"], waiting_resource: ["pause", "暂停等待"],
    waiting_model: ["pause", "暂停"], waiting_external: ["resume", "继续研究"],
    preflight: ["pause", "暂停"], waiting_preflight_environment: ["retry", "重新预检"],
  }[task.status];
  const controls = action && (action[0] !== "retry" || task.retry_target) ? [action] : [];
  if (task.continuous?.phase === "blocked" && task.continuous.desired === "active") controls.push(["pause", "暂停"]);
  return controls;
}

function renderHeader(task) {
  const continuous = task.continuous;
  const parent = task.continuous_parent;
  const header = node("header", "detail-header");
  header.id = "task-detail-heading";
  header.dataset.taskId = task.id;
  const row = node("div", "detail-title-row");
  const title = node("h2", "detail-title", task.title);
  title.title = task.title;
  row.append(title);
  const meta = node("div", "detail-meta");
  meta.append(badge(continuous?.phase ?? task.status), referenceCell(task.id));
  if (task.read_only) meta.append(node("span", "muted", "历史任务 · 只读"));
  const actions = node("div", "task-actions");
  const chat = iconLabel(node("button", "button secondary small"), "assistant", "讨论此任务");
  chat.type = "button";
  chat.dataset.focusKey = "task-chat";
  chat.addEventListener("click", () => openChatScope(`ticket:${task.id}`, task.title));
  actions.append(chat);
  const sourceButton = explorerButton("打开源码目录", task.mandate?.input?.project_dir, "task-source-directory");
  if (sourceButton) actions.append(sourceButton);
  const artifactDir = task.runs?.findLast((run) => absoluteLocalPath(run.artifact_dir))?.artifact_dir;
  const artifactsButton = explorerButton("打开最新运行工件目录", artifactDir, "task-artifact-directory");
  if (artifactsButton) actions.append(artifactsButton);
  for (const [operation, label] of taskStatusControls(task)) {
    const caption = continuous && operation === "resume" ? "继续研究" : label;
    const button = node("button", "button secondary small", state.pendingAction === operation ? "处理中…" : caption);
    button.type = "button";
    button.dataset.action = operation;
    button.disabled = Boolean(state.pendingAction);
    if (operation === "retry") button.addEventListener("click", event => {
      event.stopPropagation();
      void changeStatus("retry", {retryTarget: task.retry_target});
    });
    actions.append(button);
  }
  const canStop = continuous ? ["active", "paused", "waiting"].includes(continuous.desired)
    : ["queued", "running", "pausing", "paused", "blocked", "failed", "waiting_resource", "waiting_model",
      "waiting_external", "preflight", "waiting_human", "waiting_preflight_environment"].includes(task.status);
  if (canStop && !parent && !task.read_only) {
    const cancelLabel = continuous ? "停止研究" : "取消任务";
    const cancel = node("button", "button secondary small", state.pendingAction === "cancel" ? "处理中…" : cancelLabel);
    cancel.type = "button";
    cancel.dataset.action = "cancel";
    cancel.disabled = Boolean(state.pendingAction);
    actions.append(cancel);
  }
  if (parent) {
    const back = node("a", "button secondary small", "返回持续研究");
    back.href = `#task=${encodeURIComponent(parent.job_id)}`;
    actions.append(back);
  }
  if (continuous?.latest_delivery) {
    const latest = continuous.latest_delivery;
    actions.append(downloadLink(latest.ticket_id, "delivery", `下载第 ${latest.round} 轮交付`, "primary",
      latest.filename, latest.sha256));
  } else if (!continuous && task.delivery) {
    const original = task.delivery;
    const recoverable = task.mandate?.export === "zip" && original.export === "report" && Boolean(original.export_note) &&
      (original.integration || original.research?.paired?.kind === "ascendfirst.full_case_pairs");
    if (recoverable) {
      const recovered = downloadLink(task.id, "recovered-delivery", "下载完整证据包", "primary", `${task.id}-evidence.zip`);
      recovered.dataset.recoverTicket = task.id;
      recovered.dataset.originalSha256 = original.sha256;
      actions.append(recovered);
    }
    actions.append(downloadLink(task.id, "delivery", recoverable ? "下载原始报告" : "下载交付",
      recoverable ? "secondary" : "primary", original.filename, original.sha256));
  }
  row.append(meta, actions);
  header.append(row);
  if (task.objective) header.append(renderObjective(task));
  header.append(renderTaskKpis(task));
  return header;
}

function updateObjectiveToggle(objective) {
  const toggle = objective.nextElementSibling;
  const lineHeight = parseFloat(getComputedStyle(objective).lineHeight);
  toggle.hidden = objective.scrollHeight <= lineHeight * 2 + 1;
}

function renderObjective(task) {
  const group = node("div", "objective-group");
  const objective = node("p", "objective", task.objective);
  objective.id = "task-objective";
  const toggle = node("button", "objective-toggle");
  toggle.type = "button";
  toggle.id = "task-objective-toggle";
  toggle.hidden = true;
  toggle.setAttribute("aria-controls", objective.id);
  const sync = () => {
    const expanded = expandedObjectives.has(task.id);
    objective.classList.toggle("is-expanded", expanded);
    toggle.setAttribute("aria-expanded", String(expanded));
    iconLabel(toggle, "chevron", expanded ? "收起目标" : "展开目标");
  };
  toggle.addEventListener("click", () => {
    if (expandedObjectives.has(task.id)) expandedObjectives.delete(task.id);
    else expandedObjectives.add(task.id);
    sync();
  });
  sync();
  group.append(objective, toggle);
  return group;
}

function isNonlinearTask(task) {
  return task?.progress_kind === "agent_nonlinear";
}

function isLegacyTask(task) {
  return task.progress_kind === "legacy_continuous" || task.progress_kind == null;
}

function taskProgressText(task) {
  if (isNonlinearTask(task)) return task.research_progress?.summary_line ?? "";
  const live = isLegacyTask(task) ? task.continuous_live : null;
  const round = live?.round ?? (isLegacyTask(task) ? task.continuous_parent?.round : null);
  const progress = live ? live.active_round_progress : task.progress;
  return [round > 0 ? `第 ${round} 轮` : "", progress?.total ? `${progress.completed ?? 0}/${progress.total} 步` : ""]
    .filter(Boolean).join(" · ");
}

function renderTaskKpis(task) {
  const continuous = task.continuous;
  const kpis = node("dl", "task-kpis");
  const acceptance = taskAcceptanceReview(task);
  const add = (label, value, glyph, note, featured = false) => {
    const cell = node("div", featured ? "task-kpi task-kpi-featured" : "task-kpi");
    const definition = node("dd", "task-kpi-value");
    definition.append(value);
    cell.append(iconLabel(node("dt", "task-kpi-label"), glyph, label), definition);
    if (note) definition.append(note);
    kpis.append(cell);
  };
  if (isNonlinearTask(task)) {
    const projected = task.research_progress;
    const id = projected?.champion?.candidate_id;
    add("当前冠军", id ? referenceCell(id, 16) : "尚未确定", "champion");
    add("目标验收", taskAcceptanceLabels[acceptance?.status] ?? "等待验收证据", "shield");
    return kpis;
  }
  const progress = task.progress ?? {};
  const agent = task.research_state?.agent ?? task.agent_state;
  const inherited = new Set(agent?.inherited_run_ids ?? []);
  const evaluated = (agent?.experiments ?? []).filter(experiment => !inherited.has(experiment.id)).length
    + (agent?.comparison_runs ?? 0) + (agent?.capability_runs ?? 0);
  const championId = task.current_champion_candidate_id;
  const champion = task.candidates?.find((candidate) => candidate.id === championId)?.source_hash
    ?? championId ?? continuous?.current_champion?.source_sha256;
  const speedup = taskMeasuredSpeedup(task);
  if (speedup) {
    const note = [speedup.e2e ? `端到端 ${speedup.e2e.toFixed(3)}×` : null, speedup.scope].filter(Boolean).join(" · ");
    add("纯核加速比", `${speedup.kernel.toFixed(3)}×`, "evidence", node("span", "task-kpi-note", note), true);
  }
  const finished = progress.completed ?? 0;
  const count = progress.total ? Math.max(0, Math.min(10, Math.floor(10 * finished / progress.total))) : 0;
  const meter = node("span", "progress-segments");
  meter.setAttribute("aria-hidden", "true");
  for (let index = 0; index < 10; index++) meter.append(node("span", index < count ? "is-filled" : null));
  add("进度", continuous ? `第 ${continuous.round ?? 0} 轮${progress.total ? ` · ${finished}/${progress.total}` : ""}`
    : progress.total ? `${finished} / ${progress.total} 步` : "待安排", "clock", meter);
  const addExperiments = () => add("实验验证", agent ? `${evaluated} 次` : `${task.candidates?.length ?? 0} 个候选`, "cpu");
  if (!speedup) addExperiments();
  add("当前冠军", champion ? referenceCell(champion, 16) : "尚未确定", "champion");
  if (speedup && Number.isFinite(speedup.timingDeltaRatio)) {
    add("计时差额 / 端到端（来源待判）", `${(100 * speedup.timingDeltaRatio).toFixed(1)}%`);
  } else if (speedup && acceptance?.status == null) {
    addExperiments();
  } else {
    add("目标验收", taskAcceptanceLabels[acceptance?.status] ?? "等待验收证据", "shield");
  }
  return kpis;
}

function renderTaskFacts(task) {
  const continuous = task.continuous;
  const parent = task.continuous_parent;
  const mandate = task.mandate ?? {};
  const panel = section("任务状态");
  const facts = node("dl", "field-pairs observation-facts");
  const lifecycle = task.lifecycle_status ?? continuous?.phase ?? task.status;
  pair(facts, "生命周期", lifecycleLabels[lifecycle] ?? statusLabel(lifecycle));
  if (task.wait_reason && task.wait_reason !== "NONE") pair(facts, "等待原因", waitLabels[task.wait_reason] ?? "等待原因未分类");
  const desired = task.desired ?? continuous?.desired;
  if (desired) pair(facts, "期望状态", desiredLabels[desired] ?? "状态未记录");
  const mandateVersion = task.mandate_version ?? mandate.version;
  if (mandateVersion != null) pair(facts, "授权版本", `v${mandateVersion}`, true);
  pair(facts, isLegacyTask(task) ? "观测轮次任务" : "观测所属工单", task.observability_ticket_id, true);
  pair(facts, "任务类型", continuous ? "持续自主研发" : parent ? `持续研发 · 第 ${parent.round} 轮` :
    mandate.mode === "agent" ? "自主研发" : mandate.research ? "候选研究" :
    { evidence: "复核已有证据", local: "执行基线" }[mandate.mode] ?? mandate.mode);
  if (mandate.agent?.coding?.adapter === "native") pair(facts, "编程引擎", "原生编程引擎");
  const modelAuthorized = ["allow_model", "allow_desktop_planner", "allow_agent_model"]
    .some(key => mandate.authorization?.[key] === true);
  const modelRecorded = task.runs?.some(run => run.kind === "plan" || run.kind === "agent_plan");
  const stopModel = mandate.restrictions?.finish_with_evidence || ["stopping", "stopped"].includes(continuous?.desired);
  pair(facts, "模型调用", stopModel ? "停止后续调用" : continuous?.desired === "paused" ? "已暂停" : modelAuthorized ? "已授权" :
    modelRecorded ? "有历史记录" : "未授权");
  const continuation = task.agent_state?.continuation ?? task.research_state?.continuation;
  if (continuation) pair(facts, "继承研究", `${continuation.source_ticket_id}（旧任务 ${continuation.prior_model_calls} 次调用；本票另计）`);
  if (task.created_at) pair(facts, "创建时间", time(task.created_at).textContent);
  if (task.updated_at) pair(facts, "最近更新", time(task.updated_at).textContent);
  panel.append(facts);
  return panel;
}

function renderTaskBlocker(task) {
  const continuous = task.continuous;
  const reason = !continuous && task.research_state?.blocked_reason;
  if (reason) {
    const blocker = section("执行受阻");
    blocker.append(node("p", "blocker", reason));
    return blocker;
  }
  if (task.status === "pausing") return node("p", "blocker", "当前步骤结束后暂停，已完成的记录会保留。");
  if (task.status === "cancelling") return node("p", "blocker", continuous ? "正在收尾当前轮次。" : "正在等待当前执行和设备租约结算。");
  return null;
}

function renderProgress(task) {
  const { completed = 0, total = 0 } = task.progress ?? {};
  const progress = section("执行进度", node("p", null, `已处理 ${completed} / ${total}`));
  if (total) {
    const bar = node("progress", "progress");
    bar.max = total;
    bar.value = completed;
    bar.setAttribute("aria-label", "已处理步骤");
    progress.append(bar);
  }
  const timeline = node("ol", "timeline");
  for (const assignment of task.assignments ?? []) {
    const step = node("li", "step");
    step.dataset.status = assignment.status;
    const heading = node("div", "step-heading");
    heading.append(node("strong", null, kinds[assignment.kind] ?? assignment.kind), badge(assignment.status));
    appendAssignmentAttention(heading, assignment.blocking_attention_id, task.attention_items);
    step.append(heading);
    const attempts = (task.runs ?? []).filter((run) => run.assignment_id === assignment.id);
    for (const run of attempts) {
      const details = fold(`第 ${run.attempt} 次运行 · ${run.id}`, run.id, "run");
      details.firstChild.append(badge(run.status));
      const info = node("dl", "run-info");
      if (run.started_at) pair(info, "开始时间", time(run.started_at).textContent);
      if (run.finished_at) pair(info, "结束时间", time(run.finished_at).textContent);
      pair(info, "运行目录", run.artifact_dir, true);
      details.append(info);
      if (run.error) details.append(node("p", "run-info run-error", run.error));
      if (run.kind === "plan" && run.result && !hasModelSuggestion(run.result)) {
        const reason = run.result.reason;
        step.append(node("p", "muted", reason ? `未取得模型建议。原因：${reason}` : "未取得模型建议。"));
      }
      step.append(details);
    }
    timeline.append(step);
  }
  if (timeline.childElementCount) progress.append(timeline);
  const handoff = task.research_state?.handoff;
  if (handoff && handoff.from_kind && handoff.to_kind) {
    const from = kinds[handoff.from_kind] ?? handoff.from_kind;
    const to = kinds[handoff.to_kind] ?? handoff.to_kind;
    progress.append(node("p", "provenance", `执行衔接：${to}沿用「${from}」的运行记录 ${handoff.from_run_id}。`));
  }
  return progress;
}

function renderResearchProgress(projected) {
  if (!projected) return null;
  const panel = section("规划与探索动态");
  panel.id = "task-research-activity";
  panel.append(node("p", null, projected.summary_line));
  if (projected.activities.length) {
    const list = node("ul", "evidence-list");
    for (const activity of projected.activities) {
      const row = node("li");
      row.append(node("strong", null, activity.label));
      if (activity.planned) row.append(node("span", "muted", " · 待执行"));
      if (activity.target_id) row.append(" · ", node("code", null, activity.target_id));
      if (activity.detail) row.append(node("p", "muted", activity.detail));
      list.append(row);
    }
    panel.append(list);
  }
  const facts = node("dl", "field-pairs");
  pair(facts, "等待原因", projected.waiting_for);
  pair(facts, "探索状态", [projected.route_state.label, projected.route_state.reason].filter(Boolean).join(" · "));
  const batch = projected.batch;
  if (batch) {
    pair(facts, "当前批次", `已结算 ${batch.settled}/${batch.total} · 通过 ${batch.passed} · 未通过 ${batch.failed} · 执行中 ${batch.running} · 待执行 ${batch.pending}`);
  }
  pair(facts, "已记录候选", projected.candidate_count);
  pair(facts, "活跃方向", projected.active_branch_count);
  panel.append(facts);
  return panel;
}

function renderHandoff(task) {
  const panel = section("任务交接");
  const exports = fold("交接导出", "handoff", "fold handoff");
  const links = node("div", "task-actions");
  links.append(downloadLink(task.id, "handoff", "导出交接记录", "secondary"));
  exports.append(links);
  panel.append(exports);
  return panel;
}

function renderTaskRestrictions(task) {
  const restrictions = task.mandate?.restrictions ?? {};
  const active = Object.keys(restrictions).filter((key) => restrictions[key]);
  if (!active.length) return null;
  const panel = section("当前限制");
  const limits = node("ul", "fact-list");
  const mechanisms = {"loop-unroll": "循环展开", "invariant-hoist": "循环不变表达式外提"};
  const labels = {
    preserve_interface: "保持对外接口", verify_variant_id: `仅验证候选 ${restrictions.verify_variant_id}`,
    verify_mechanism: `仅验证${mechanisms[restrictions.verify_mechanism] ?? restrictions.verify_mechanism}`,
  };
  for (const key of active) limits.append(node("li", null, labels[key] ?? amendmentLabels[key] ?? key));
  panel.append(limits);
  return panel;
}

function renderScope(task) {
  const mandate = task.mandate ?? {};
  const input = mandate.input ?? {};
  const scope = section("授权范围");
  const values = node("dl", "field-pairs");
  pair(values, "授权版本", mandate.version && `v${mandate.version}`, true);
  pair(values, "用途", mandate.description);
  pair(values, "目标环境", targetLabel(mandate.target));
  pair(values, "交付范围", { zip: "报告、源码与运行证据", report: "仅报告" }[mandate.export]);
  pair(values, "运行清单", input.manifest_path, true);
  pair(values, "候选运行清单", input.candidate_manifest_path, true);
  pair(values, "配对实测记录", input.paired_record_path, true);
  pair(values, "源码目录", input.project_dir, true);
  pair(values, "受信配置", input.trusted_config, true);
  if (input.cache_eviction_bytes != null) pair(values, "计时缓存", cacheProtocolLabel(input.cache_eviction_bytes));
  pair(values, "源码 SHA-256", input.source_sha256, true);
  pair(values, "候选源码 SHA-256", input.candidate_source_sha256, true);
  pair(values, "配对记录 SHA-256", input.paired_record_sha256, true);
  pair(values, "配置 SHA-256", input.config_sha256, true);
  if (mandate.mode === "agent") {
    pair(values, "可改文件", mandate.agent?.editable_files ?? mandate.research?.editable_files ?? mandate.agent?.source_file, true);
    if (mandate.agent?.coding?.adapter === "native") pair(values, "编程引擎", "原生编程引擎");
    const model = mandate.agent ?? {};
    pair(values, "规划模型", model.model ?? model.model_profile);
    pair(values, "规划思考模式", thinkingModeLabels[model.thinking_mode] ?? model.thinking_mode);
    pair(values, "规划推理强度", reasoningEffortLabels[model.reasoning_effort] ?? model.reasoning_effort);
    pair(values, "执行模型", model.coding_model ?? model.coding_model_profile);
    pair(values, "执行思考模式", thinkingModeLabels[model.coding_thinking_mode] ?? model.coding_thinking_mode);
    pair(values, "执行推理强度", reasoningEffortLabels[model.coding_reasoning_effort] ?? model.coding_reasoning_effort);
    pair(values, "性能指标", metricLabels[mandate.agent?.metric] ?? mandate.agent?.metric);
    const completionMode = mandate.completion_mode ?? task.continuous?.config?.completion_mode ?? mandate.continuous?.completion_mode;
    if (completionMode) pair(values, "任务结束方式", completionLabels[completionMode]);
  } else if (mandate.research) {
    pair(values, "原授权候选", (mandate.research.variants ?? []).map(({ id, files, input_attributes }) =>
      [`${id} (${files.join(", ")})`, attributeSelector(input_attributes)].filter(Boolean).join(" · ")), true);
    if (mandate.research.source_file && Array.isArray(mandate.research.mechanisms)) pair(values, "自主研究范围",
      mandate.research.source_file + " · " + mandate.research.mechanisms.join("、"), true);
    if (mandate.research.paired) {
      pair(values, "配对计时", `${mandate.research.paired.pair_count} 组交替配对`);
    }
  }
  pair(values, "报告展示偏好", task.user_preferences?.report_detail);
  const config = task.continuous?.config ?? mandate.continuous;
  if (config) {
    pair(values, "轮间冷却时间", `${config.cooldown_seconds} 秒`);
    pair(values, "暂时故障后重试间隔", `${config.retry_seconds} 秒`);
    pair(values, "可用磁盘空间下限", `${config.min_free_mb} MiB`);
  }
  scope.append(values);
  const revisions = task.continuous?.revisions ?? task.events?.filter(event =>
    event.type === "MANDATE_AMENDED" && event.payload?.text).map(event => event.payload) ?? [];
  if (revisions.some(revision => revision.text)) {
    const changes = fold("研究指令记录", "research-revisions");
    const entries = node("ol", "evidence-list");
    for (const revision of revisions.filter(revision => revision.text).slice(-8)) {
      entries.append(node("li", null, `v${revision.mandate_version} · ${amendmentLabels[revision.action]} · ${revision.text}`));
    }
    changes.append(entries);
    scope.append(changes);
  }
  const directions = node("div", "task-actions");
  for (const action of task.continuous_parent || task.read_only ? [] : task.available_amendments ?? []) {
    if (!amendmentLabels[action]) continue;
    const button = node("button", "button secondary small", amendmentLabels[action]);
    button.type = "button";
    button.dataset.action = `amend-${action}`;
    button.disabled = Boolean(state.pendingAction);
    directions.append(button);
  }
  if (directions.childElementCount) scope.append(directions);
  return scope;
}

function renderFoundationReview(review) {
  const findings = review.findings ?? [];
  const label = {unavailable: "分析器不可用", no_findings: "未匹配到静态线索"}[review.status]
    ?? `${findings.length} 项静态线索`;
  const details = fold(`设备源码分析 · ${label}`, "experiment-source-review");
  if (review.reason) details.append(node("p", null, review.reason));
  for (const check of review.target_checks ?? []) {
    details.append(node("p", null, `目标适用范围 · 第 ${check.line} 行 · ${check.reason}`));
  }
  for (const finding of findings) {
    const location = Number.isInteger(finding.line) ? `第 ${finding.line} 行` : null;
    const item = node("p", null, [location, finding.observation, finding.direction].filter(Boolean).join(" · "));
    details.append(item);
  }
  if (review.upstream?.revision) details.append(node("p", "provenance", `上游提交 ${review.upstream.revision}`));
  return details;
}

function renderResearch(research, attentionItems, nonlinear = false) {
  const attempts = research.attempts ?? [];
  const element = section("候选研究", node("p", null, nonlinear ? `已记录 ${attempts.length} 次运行`
    : `已记录 ${attempts.length} / ${research.max_runs} 次额外运行`));
  const facts = node("dl", "field-pairs");
  const metric = metricLabels[research.metric] ?? research.metric;
  const plan = research.planner_decision;
  const domainRanked = research.planner === domainCostPlanner;
  const autonomous = research.planner === "operator-research" ||
    plan?.rounds?.some(round => "hypothesis" in round || "proposal_origin" in round);
  if (autonomous) {
    for (const round of plan?.rounds ?? []) {
      pair(facts, nonlinear ? "候选实验" : `第 ${round.round} 轮`, [round.variant_id, round.hypothesis, round.evidence_gap ?? round.reason]
        .filter(Boolean).join(" · "));
      if (round.proposal_origin === "local") pair(facts, "实验设计", "本地实验设计");
      if (round.source_strategy_decision?.action === "allow_model_from_baseline") {
        pair(facts, "从基线请求模型设计的原因", round.source_strategy_decision.reason);
      }
      if (round.prediction) pair(facts, "实验预期", round.prediction);
      if (round.source_fallback) pair(facts, "源码建议未采用", round.source_fallback);
      if (round.source_authoring?.admission?.reason && round.source_authoring.admission.reason !== round.source_fallback) {
        pair(facts, "源码准入检查", round.source_authoring.admission.reason);
      }
      if (round.source_authoring?.invocation) {
        const call = round.source_authoring.invocation;
        const outcome = round.status === "model_stop" ? "建议收尾" : call.status;
        pair(facts, "源码设计调用", [call.model, call.reasoning_effort, outcome].filter(Boolean).join(" · "));
      }
      if (round.foundation_decision?.reason) pair(facts, nonlinear ? "选择依据" : "本轮选择依据", round.foundation_decision.reason);
      for (const check of round.applicability_checks ?? []) {
        if (check.reason && ["inapplicable", "not_applicable"].includes(check.status)) pair(facts, "跳过的改法", check.reason);
      }
      for (const item of round.cases ?? []) {
        pair(facts, item.name, `基线 ${item.baseline_us.toFixed(3)} μs → 候选 ${item.candidate_us.toFixed(3)} μs`);
      }
      const next = {exclude_mechanism_in_this_ticket: "本票后续试验跳过此机制",
        compare_alternative_mechanism: "另一个机制有可验证的假设，纳入对照",
        allow_new_hypothesis_in_same_mechanism: "此机制仍可提出其他候选",
        prioritize_untried_mechanisms_then_evidence_backed_followup: "先检查尚未验证的改法，再用实测决定是否修订已试方案"}[round.next_decision];
      if (next) pair(facts, "后续选择依据", next);
    }
  }
  const invoked = plan?.desktop_review?.invocation ?? plan?.invocation;
  if (invoked) pair(facts, "模型回执", [invoked.model, `推理强度 ${invoked.reasoning_effort}`,
    invoked.status === "succeeded" ? "成功" : invoked.status, invoked.diagnostic].filter(Boolean).join(" · "));
  if (plan?.desktop_review) {
    const review = plan.desktop_review;
    const action = { continue: "继续下一项获准实验", complete: "结束研究并交付" }[review.action] ?? review.action;
    const decisionSource = nonlinear ? "规划决策" : review.status === "reviewed"
      ? (invoked?.status === "succeeded" ? "首轮后的模型决策" : "首轮后的执行器建议")
      : "首轮后的本地决定";
    pair(facts, decisionSource, action);
    if (review.input_summary?.next_observed_sum_us != null) {
      pair(facts, "下一实验目标输入的既有耗时", `${Number(review.input_summary.next_observed_sum_us.toPrecision(6))} μs（候选运行前）`);
    }
    pair(facts, "决策依据", {
      desktop_not_connected: "等待期间没有执行器领取请求", desktop_timeout: "等待模型回执超时",
      model_unavailable: invoked ? "模型调用未产生可用决策" : "模型调用失败，缺少可核实的回执",
      no_matching_case_timings: "下一项实验缺少对应输入的实测计时",
      unverified_model_receipt: "模型建议缺少能对应本次数值摘要的成功回执",
    }[review.reason] ?? review.reason);
  }
  if (domainRanked) {
    pair(facts, "初测排序依据", plan?.basis);
    pair(facts, "选定初测候选", plan?.selected_ids?.join(" → ") || "无");
    for (const candidate of plan?.candidates ?? []) {
      const cost = candidate.sum_matched_medians_us;
      pair(facts, candidate.id, [
        attributeSelector(candidate.input_attributes), candidate.reason,
        cost != null ? `${Number(cost.toPrecision(6))} μs · ${candidate.matched_cases.map((item) => item.name).join("、")}` : "",
      ].filter(Boolean).join(" "));
    }
    for (const round of plan?.rounds ?? []) {
      pair(facts, nonlinear ? round.variant_id : `第 ${round.round} 轮 · ${round.variant_id}`,
        [round.reason, round.observation?.reason].filter(Boolean).join(" "));
    }
    if (plan?.stop?.reason) pair(facts, nonlinear ? "实验结算" : "本轮结算", plan.stop.reason);
  } else if (!autonomous) {
    const strategy = plan?.status === "ranked" ? "模型排序" : "配置顺序";
    if (plan?.status === "ranked") pair(facts, "模型建议次序", plan.order.join(" → "));
    pair(facts, "候选选择", `${metric} · ${research.direction === "min" ? "越低越好" : "越高越好"} · ${strategy}`);
    if (plan?.status === "fallback") pair(facts, "规划器回退原因", plan.reason);
    pair(facts, "复测候选", research.confirmation_variant_id ?? "未进入复测");
  }
  pair(facts, "停止原因", researchStops[research.stop_reason] ?? research.stop_reason);
  pair(facts, "原基线运行", research.baseline_run_id, true);
  if (research.paired) {
    const pairedLabels = { completed: "已完成", ineligible: "未满足触发条件", failed: "未通过核验" };
    pair(facts, "追加配对", pairedLabels[research.paired.status] ?? research.paired.status);
    pair(facts, "配对说明", research.paired.reason);
  }
  element.append(facts);
  const foundation = plan?.rounds?.find(round => round.foundation_review)?.foundation_review;
  if (foundation) element.append(renderFoundationReview(foundation));

  for (const attempt of attempts) {
    const phase = researchPhases[attempt.phase] ?? attempt.phase;
    const label = [phase, attempt.variant_id, attempt.id].filter(Boolean).join(" · ");
    const details = fold(label, attempt.id, "run");
    const status = attempt.status === "verified" ? "passed" : attempt.status === "rejected" ? "failed" : attempt.status;
    const stateBadge = badge(status);
    stateBadge.textContent = statuses[attempt.status] ?? attempt.status;
    details.firstChild.append(stateBadge);
    appendAssignmentAttention(details.firstChild, attempt.blocking_attention_id, attentionItems);
    const values = node("dl", "run-info");
    pair(values, "源码 SHA-256", attempt.source_sha256, true);
    pair(values, "运行清单 SHA-256", attempt.manifest_sha256, true);
    pair(values, "指标观测值", attempt.metrics?.[research.metric]);
    pair(values, "结果说明", attempt.reason ?? attempt.comparison?.reason);
    details.append(values);
    element.append(details);
  }
  return element;
}

function renderDiagnosis(diagnosis) {
  const element = section("研究诊断");
  element.id = "task-diagnosis";
  const { basis } = diagnosis;
  const facts = node("dl", "field-pairs");
  pair(facts, "阶段决定", diagnosis.action);
  pair(facts, "研究假设", diagnosis.hypothesis);
  pair(facts, "重开条件", diagnosis.reopen_when);
  pair(facts, "当前证据", basis.comparison_reason);
  element.append(facts, node("p", "provenance", diagnosis.scope));

  const details = fold(`查看依据 · 基线和 ${basis.attempts_used} 次研究运行`, "research-diagnosis");
  const evidence = node("dl", "run-info");
  const metric = metricLabels[diagnosis.metric] ?? diagnosis.metric;
  pair(evidence, "诊断运行", diagnosis.run_id, true);
  pair(evidence, "基线运行", basis.baseline.run_id, true);
  pair(evidence, "基线源码 SHA-256", basis.baseline.source_sha256, true);
  pair(evidence, "筛选指标", metric);
  pair(evidence, "指标观测", basis.compared_metric);
  if (basis.paired) pair(evidence, "配对核验", basis.paired);
  details.append(evidence);
  if (basis.tried.length) {
    const tried = node("ul", "fact-list");
    for (const attempt of basis.tried) {
      const item = node("li");
      item.append(node("code", null, attempt.run_id), " · ", [researchPhases[attempt.phase] ?? attempt.phase,
        attempt.variant_id, statuses[attempt.status] ?? attempt.status].filter(Boolean).join(" · "));
      tried.append(item);
    }
    details.append(tried);
  }
  element.append(details);
  return element;
}

function metricsTable(metrics) {
  const rows = Object.entries(metrics).map(([key, value]) => [metricLabels[key] ?? key, format(value) || null]);
  return workspaceTable(["指标", "观测值"], rows, "运行证据指标");
}

function evidenceFiles(result, label, key) {
  const files = result.evidence;
  const details = fold(`${label}（${files.length}）`, key);
  const location = node("dl", "field-pairs");
  pair(location, "保留的运行清单", result.manifest_path, true);
  details.append(location);
  const list = node("ul", "evidence-list");
  for (const file of files) {
    const item = node("li");
    const name = [kinds[file.stage] ?? file.stage, kinds[file.kind] ?? file.kind].filter(Boolean).join(" · ");
    item.append(node("strong", null, name || "证据文件"), node("code", "evidence-path", file.path));
    if (file.sha256) item.append(node("code", "evidence-path", `SHA-256 ${file.sha256}`));
    list.append(item);
  }
  details.append(list);
  return details;
}

function renderEvidence(task) {
  const results = (task.runs ?? []).filter((run) => run.result).map((run) => ({ ...run.result, kind: run.kind }));
  const imported = results.findLast((result) => ["import", "baseline"].includes(result.kind));
  const review = results.findLast((result) => result.kind === "review");
  const evidence = section("运行证据");
  if (task.read_only) evidence.append(downloadLink(task.id, "handoff", "导出历史运行记录", "secondary"));
  if (!imported && !review) {
    if (!task.read_only) evidence.append(node("p", "muted", "执行或导入完成后，此处会显示可核对的证据。"));
    return evidence;
  }
  const info = node("dl", "field-pairs");
  const origin = review ?? imported;
  pair(info, "证据层级", { cpu: "CPU 基线", local_script: "本地脚本" }[origin.tier] ?? origin.tier);
  pair(info, origin.target_basis === "operator_configuration" ? "配置声明的目标环境" : "目标环境", targetLabel(origin.target));
  const observed = { ...review?.observed_target };
  if (Array.isArray(observed.compute_capability)) observed.compute_capability = observed.compute_capability.join(".");
  pair(info, "运行记录中的设备与版本", observed);
  const coverage = review?.coverage ?? {};
  if (review && (!task.read_only || review.coverage)) pair(info, "正确性用例数", coverage.case_count ?? "未记录");
  const caseSamples = review?.measurement_protocol?.case_sample_counts;
  if (caseSamples) pair(info, "有逐例计时的用例数", caseSamples.length);
  pair(info, "正确性参考", coverage.reference);
  pair(info, "计时方式", coverage.timer);
  pair(info, "计时范围", coverage.timing_boundary);
  pair(info, "计时参数", coverage.benchmark_parameters);
  pair(info, "运行编号", origin.worker_run_id);
  pair(info, "源码 SHA-256", origin.source_sha256, true);
  evidence.append(info);
  const probePlan = coverage.input_coverage;
  if (probePlan && probePlan.status !== "undeclared") {
    const probes = fold("输入域与验证探针", "input-probes");
    const facts = node("dl", "field-pairs");
    if (probePlan.detail) pair(facts, "覆盖声明", probePlan.detail);
    if (probePlan.domain?.length) pair(facts, "工程声明的合法输入域", probePlan.domain.map(family => family.name));
    for (const probe of probePlan.probes ?? []) {
      const status = {verified: "已实测", ready_to_measure: "材料齐备，待测", uncovered: "尚未覆盖", invalid: "不符合声明"}[probe.status];
      pair(facts, [probe.name, status].filter(Boolean).join(" · "), [probe.reason, probe.detail].filter(Boolean).join("。"));
      if (probe.observation) {
        pair(facts, "输入 SHA-256", probe.observation.input_sha256, true);
        pair(facts, "独立参考 SHA-256", probe.observation.golden_sha256, true);
      }
    }
    probes.append(facts);
    evidence.append(probes);
  }
  if (review?.caveats?.length) {
    const caveats = node("ul", "fact-list muted");
    for (const caveat of review.caveats) caveats.append(node("li", null, caveat));
    evidence.append(caveats);
  }
  if (review?.metrics && Object.keys(review.metrics).length) evidence.append(metricsTable(review.metrics));
  evidence.append(...[
    renderAclnnTimingBreakdown(timingObservation(review?.native_measurement), "基线"),
    renderAclnnTimingBreakdown(timingObservation(review?.candidate?.native_measurement), "候选"),
  ].filter(Boolean));
  if (review?.stages?.length) {
    const stages = fold("查看各阶段结果", "stages");
    const stageInfo = node("dl", "scope field-pairs");
    for (const stage of review.stages) {
      const result = [statusLabel(stage.status)];
      if (stage.elapsed_seconds != null) result.push(`耗时 ${Number(stage.elapsed_seconds.toFixed(3))} 秒`);
      pair(stageInfo, kinds[stage.name] ?? stage.name, result.join(" · "));
    }
    stages.append(stageInfo);
    evidence.append(stages);
  }
  if (imported?.evidence?.length) evidence.append(evidenceFiles(imported, "基线证据文件", "evidence"));
  if (imported?.candidate?.evidence?.length) evidence.append(evidenceFiles(imported.candidate, "候选证据文件", "candidate-evidence"));
  const plan = results.findLast((result) => result.kind === "plan");
  if (plan) {
    const recommendation = fold(hasModelSuggestion(plan) ? "研究假设（待验证）" : "未取得模型建议", "plan");
    const planInfo = node("dl", "scope field-pairs");
    pair(planInfo, "假设", plan.hypothesis);
    pair(planInfo, "依据", plan.rationale);
    pair(planInfo, "建议实验", plan.experiment);
    pair(planInfo, "验收条件", plan.acceptance);
    pair(planInfo, "限制", plan.limitations);
    pair(planInfo, "原因", plan.reason);
    pair(planInfo, "配置模型", plan.model);
    recommendation.append(planInfo);
    evidence.append(recommendation);
  }
  return evidence;
}

function renderStageDeliveries(task) {
  const champions = task.champion_deliveries ?? [];
  const records = [...(task.stage_deliveries ?? []), ...champions];
  if (!records.length) return null;
  const panel = section(champions.length ? "交付归档" : "阶段交付归档");
  panel.id = "task-stage-deliveries";
  const list = node("ul", "evidence-list archive-list");
  for (const record of records.slice().reverse()) {
    const item = node("li");
    const details = node("div", "record-copy");
    details.append(node("strong", null, record.filename));
    const metadata = [record.mandate_version != null ? `授权 v${record.mandate_version}` : null,
      record.created_at ? time(record.created_at).textContent : null, record.champion_candidate_id ?? record.candidate_id];
    if (metadata.some(Boolean)) details.append(node("div", "muted", metadata.filter(Boolean).join(" · ")));
    if (record.sha256) {
      const digest = node("code", "evidence-path", `SHA-256 ${record.sha256.slice(0, 12)}`);
      digest.title = record.sha256;
      details.append(digest);
    }
    const ticketId = record.ticket_id ?? task.observability_ticket_id ?? task.id;
    const query = record.delivery_id ? `delivery_id=${encodeURIComponent(record.delivery_id)}`
      : `run_id=${encodeURIComponent(record.run_id)}`;
    item.append(details, downloadLink(ticketId, `delivery?${query}`,
      record.delivery_id ? "下载冠军快照" : "下载此阶段", "secondary", record.filename, record.sha256));
    list.append(item);
  }
  panel.append(list);
  return panel;
}

function renderInboxNotes(notes) {
  if (!notes?.length) return null;
  const panel = section("用户留言");
  const list = node("ul", "evidence-list notes-list");
  const labels = {note: "备注", suggestion: "研究建议"};
  for (const record of notes.slice().reverse()) {
    const item = node("li");
    const metadata = node("div", "muted");
    metadata.append(node("strong", null, labels[record.kind] ?? record.kind));
    if (record.created_at) metadata.append(" · ", time(record.created_at));
    item.append(metadata, node("p", "record-text", record.text));
    list.append(item);
  }
  panel.append(list);
  return panel;
}

function renderDelivery(task) {
  const delivery = task.delivery;
  if (!delivery) {
    const pending = section("任务交付");
    pending.append(node("p", "muted", "交付文件尚未生成。"));
    return pending;
  }
  const element = section("任务交付");
  element.id = "task-delivery";
  if (delivery.filename) element.append(node("strong", "delivery-file", delivery.filename));
  if (delivery.conclusion) element.append(node("p", "delivery-copy", format(delivery.conclusion)));
  if (delivery.patch_file) {
    const patch = node("dl", "field-pairs");
    pair(patch, "源码补丁", delivery.patch_file, true);
    pair(patch, "补丁 SHA-256", delivery.patch_sha256, true);
    element.append(patch);
  }
  if (delivery.input_domains?.length) {
    const details = fold(`已测输入范围（${delivery.input_domains.length}）`, "input-domains");
    const list = node("ul", "evidence-list");
    for (const entry of delivery.input_domains) {
      const domain = entry.input_domain;
      const tensors = domain.contract
        ? domain.contract.tensors.map((t) => `${t.name} [${t.shape.join(", ")}] / ${t.dtype} / ${t.layout}`).join("；")
        : `[${domain.shape.join(", ")}] / ${domain.dtype}`;
      const line = node("li", null, tensors);
      const fingerprint = node("small", "muted", `　输入 ${domain.input_sha256.slice(0, 12)}`);
      fingerprint.title = domain.input_sha256;
      line.append(fingerprint);
      for (const observation of entry.observations) {
        const summary = node("div", null, `${observation.case || "未命名用例"} · ${observation.passed ? "正确性通过" : "正确性未通过"} · `);
        const timing = observation.timing;
        if (timing) {
          summary.append(node("strong", null, measuredValue(timing.median_us_per_call, " μs/次")));
          summary.append(node("small", "muted", `（${timing.samples} 个样本的中位数）`));
        } else {
          summary.append("未取得计时");
        }
        const context = [observation.run_id, observation.evidence_prefix,
          observation.source_sha256 ? `源码 ${observation.source_sha256.slice(0, 12)}` : null];
        summary.append(node("small", "muted", `　${context.filter(Boolean).join(" · ")}`));
        line.append(summary);
      }
      list.append(line);
    }
    details.append(list);
    element.append(details);
  }
  if (delivery.export_note) element.append(node("p", "delivery-copy", delivery.export_note));
  return element;
}

function renderContinuous(task) {
  const research = task.continuous;
  const panel = section("持续研究进度");
  const facts = node("dl", "field-pairs");
  const champion = research.current_champion;
  const metric = task.mandate?.agent?.metric;
  if (research.round > 0) pair(facts, "轮次", `第 ${research.round} 轮`);
  if (research.wait_reason) {
    const reason = continuousWaitReasons[research.wait_reason]
      ?? research.wait_reason.replace(/^round_evidence:\s*/, "核对本轮证据时遇到问题。 ");
    pair(facts, "等待或停止原因", reason);
  }
  if (research.next_wake_at) pair(facts, "下次排程检查（北京时间）", shanghaiTime.format(new Date(research.next_wake_at)));
  if (champion) {
    pair(facts, "当前冠军 · 源码 SHA-256", champion.source_sha256, true);
    pair(facts, `当前冠军 · ${metricLabels[metric] ?? metric ?? "实测指标"}`, champion.metric);
  }
  const latest = research.latest_delivery;
  if (latest) {
    pair(facts, "最近交付", `第 ${latest.round} 轮 · ${latest.filename}`);
  }
  panel.append(facts);
  if (research.task_outcome) panel.append(node("p", "muted", `任务决策：${research.task_outcome.reason ?? research.task_outcome.decision}`));
  const plan = research.context_bundle?.research ?? research.research ?? task.research_state?.research;
  if (plan) panel.append(renderResearchPlan(plan, task.attention_items));
  if (research.phase === "waiting_model") panel.append(node("p", "muted", "工作台正在等待本轮模型回执。"));
  if (!latest) panel.append(node("p", "muted", "首份阶段交付生成后可在此任务下载。"));

  const rounds = research.recent_rounds ?? [];
  if (rounds.length) {
    const history = fold("近期轮次", "continuous-rounds");
    const list = node("ol", "evidence-list");
    for (const round of rounds) {
      const item = node("li");
      const link = node("a", null, `第 ${round.round} 轮 · ${round.ticket_id}`);
      link.href = `#task=${encodeURIComponent(round.ticket_id)}`;
      item.append(link, document.createTextNode(" "), badge(round.status));
      list.append(item);
    }
    history.append(list);
    panel.append(history);
  }
  return panel;
}

function agentOutcome(comparison) {
  const result = {
    champion_retained: "保留当前冠军", slower_confirmed: "确认耗时增加", insufficient_samples: "配对样本不足",
    case_regression: "存在用例退步", slower_observed: "观察到耗时增加",
    device_improvement_observed: "观察到部分用例设备耗时降低", no_gain_observed: "本次配对未观察到收益",
    mechanism_hit_offset: "观察到部分用例设备耗时降低", paired_no_gain: "本次配对未观察到收益",
    timing_unresolved: "计时尚未分辨", equivalent: "落入预设等效区间", below_target: "低于预设收益阈值",
  }[comparison?.outcome];
  if (result) return result;
  if (typeof comparison?.accepted === "boolean") {
    if (comparison.accepted) return "通过配对复验";
    return {completed: "未达到晋升门槛", failed: "配对复验失败", interrupted: "配对复验中断"}[comparison.status]
      ?? "未取得可晋升证据";
  }
  return agentOutcomes[comparison?.status];
}

function renderAgent(task, agent) {
  const nonlinear = isNonlinearTask(task);
  const panel = section(nonlinear ? "研究记录" : "自主研发");
  const facts = node("dl", "field-pairs");
  const experiments = agent.experiments ?? [];
  const inherited = new Set(agent.inherited_run_ids ?? []);
  const comparisonRuns = agent.comparison_runs ?? 0;
  const champion = experiments.find(experiment => experiment.id === agent.champion_id);
  const original = task.mandate?.input?.source_sha256;
  const measuredSources = new Set();
  const remeasurements = new Map();
  for (const experiment of experiments) {
    const fingerprint = experiment.file_sha256 ?? experiment.source_sha256;
    if (!fingerprint) continue;
    if (measuredSources.has(fingerprint)) {
      const label = original && experiment.source_sha256 === original ? "原版源码重测" : "相同源码重测";
      remeasurements.set(experiment.id, experiment.qualified ? label : `${label} · 未通过验证`);
    }
    if (experiment.feedback?.status !== "interrupted") measuredSources.add(fingerprint);
  }
  if (!nonlinear) pair(facts, "当前阶段", agentPhases[agent.phase] ?? agent.phase);
  pair(facts, "已调用模型", `${agent.model_calls ?? 0} 次`);
  const evaluated = experiments.filter(experiment => !inherited.has(experiment.id)).length + comparisonRuns + (agent.capability_runs ?? 0);
  pair(facts, "已验证运行", `${evaluated} 次`);
  if (comparisonRuns) pair(facts, "其中配对复验", `${comparisonRuns} 次运行`);
  if (!nonlinear && champion) {
    pair(facts, "当前冠军 · 源码 SHA-256", champion.source_sha256, true);
    const metric = task.mandate?.agent?.metric;
    pair(facts, metricLabels[metric] ?? metric ?? "实测指标", champion.metric);
  }
  const decision = agent.decisions?.at(-1);
  if (!nonlinear && decision) {
    pair(facts, "最近研究动作", agentActions[decision.action] ?? decision.action);
    pair(facts, "研究依据", decision.rationale);
  }
  if (!nonlinear && agent.last_result) {
    const {comparison, reason} = agent.last_result;
    pair(facts, "最近验证结论", remeasurements.get(agent.last_result.id)
      ?? agentOutcome(comparison ?? agent.last_result) ?? reason ?? comparison?.reason);
  }
  panel.append(facts);
  if (agent.research) panel.append(renderResearchPlan(agent.research, task.attention_items));
  if (!nonlinear && task.status === "waiting_model") {
    const run = task.runs?.findLast(item => item.kind === "agent_plan" && item.status === "running");
    const claimed = run && task.events?.some(event => event.run_id === run.id && event.type === "AGENT_MODEL_CLAIMED");
    const progress = claimed ? "已发起模型请求，工作台正在等待回执。"
      : "本次研究请求已排队。";
    panel.append(node("p", "muted", progress));
  }
  if (experiments.length) {
    const history = fold(`验证记录（${experiments.length}）`, "agent-experiments");
    const list = node("ol", "evidence-list");
    for (const experiment of experiments) {
      const row = node("li");
      const repeated = remeasurements.get(experiment.id);
      const outcome = inherited.has(experiment.id) ? "沿用前轮证据"
        : repeated ?? agentOutcome(experiment.comparison) ?? (experiment.qualified ? "已验证" : "未通过验证");
      row.append(node("strong", null, `${experiment.id} · ${outcome}`));
      appendAssignmentAttention(row, experiment.blocking_attention_id, task.attention_items);
      const evidence = node("dl", "field-pairs");
      pair(evidence, "源码 SHA-256", experiment.source_sha256, true);
      pair(evidence, "实验假设", experiment.hypothesis);
      pair(evidence, "实测指标", experiment.metric);
      pair(evidence, "相对当前冠军的改善", !repeated && Number.isFinite(experiment.comparison?.relative_improvement)
        ? `${(100 * experiment.comparison.relative_improvement).toFixed(2)}%` : null);
      pair(evidence, "运行记录", experiment.run_id, true);
      row.append(evidence);
      list.append(row);
    }
    history.append(list);
    panel.append(history);
  }
  const comparisons = agent.comparisons ?? [];
  if (comparisons.length) {
    const history = fold(`配对复验记录（${comparisons.length}）`, "agent-comparisons");
    const list = node("ol", "evidence-list");
    for (const comparison of comparisons) {
      const row = node("li");
      row.append(node("strong", null, `${comparison.candidate_id} · ${agentOutcome(comparison)}`));
      appendAssignmentAttention(row, comparison.blocking_attention_id, task.attention_items);
      const evidence = node("dl", "field-pairs");
      pair(evidence, "对照版本", comparison.champion_id, true);
      pair(evidence, "配对运行次数", `${comparison.runs_consumed} 次运行`);
      pair(evidence, "判定依据", comparison.reason);
      pair(evidence, "配对记录 SHA-256", comparison.receipt_sha256, true);
      row.append(evidence);
      list.append(row);
    }
    history.append(list);
    panel.append(history);
  }
  return panel;
}

function renderResearchPlan(research, attentionItems) {
  const panel = fold("研究计划、假设与输入范围", "research-plan");
  if (research.objective) panel.append(node("p", null, research.objective));
  const values = value => Array.isArray(value) ? value : Object.values(value ?? {});
  const researchStatuses = {pending: "待开展", open: "待验证", unobserved: "未观测", observed: "已有观测",
                            supported: "有证据支持", contradicted: "已有反证", deferred: "已暂缓"};
  for (const [label, rows] of [["研究任务", values(research.assignments)], ["研究假设", values(research.hypotheses)],
                              ["输入范围", values(research.domains)]]) {
    if (!rows.length) continue;
    const list = node("ul", "evidence-list");
    for (const row of rows) {
      const item = node("li", null, `${row.id ?? ""} · ${row.objective ?? row.statement ?? row.description ?? ""}`);
      if (row.status) item.append(node("small", "muted", ` · ${researchStatuses[row.status] ?? statuses[row.status] ?? row.status}`));
      appendAssignmentAttention(item, row.blocking_attention_id, attentionItems);
      if (row.prediction) item.append(node("p", "muted", `预期观测：${row.prediction}`));
      if (row.reopen_when) item.append(node("p", "muted", `重开条件：${row.reopen_when}`));
      list.append(item);
    }
    panel.append(node("strong", null, label), list);
  }
  return panel;
}

function renderComparison(comparison, selection) {
  const label = {
    paired: "已核验配对实测",
    observed: "已有可比较的观测", insufficient: "证据不足",
    non_comparable: "运行条件有差异", rejected: "候选证据未通过核验",
  }[comparison.status] ?? comparison.status;
  const element = section("候选对比", node("span", "muted", label));
  element.id = "task-comparison";
  const facts = node("dl", "field-pairs");
  const paired = comparison.paired ?? {};
  const domain = selection?.measured_domain ?? comparison.measured_domain ?? paired.measured_domain ?? paired.domain;
  const choice = selection?.selection ?? comparison.selection;
  pair(facts, "交付选择", { adopt_candidate: "选用候选", retain_baseline: "保留基线", retain_champion: "保留已有冠军" }[choice]);
  pair(facts, "Git 提交", selection?.git_version?.commit, true);
  pair(facts, "选用源码 SHA-256", selection?.source_sha256 ?? comparison.selected_source_sha256, true);
  if (comparison.status === "paired") {
    const target = paired.target ?? domain?.target;
    const versions = {
      software_version: "软件", runtime_version: "运行时", driver_version: "驱动",
      cann_version: "CANN", cuda_driver_version: "CUDA 驱动",
    };
    const measuredTarget = target && typeof target === "object"
      ? [...new Set([target.device_name, target.device, target.api, target.software, target.soc_version,
        ...Object.entries(versions)
          .filter(([key]) => target[key] != null)
          .map(([key, label]) => `${label} ${target[key]}`)])]
        .filter((part) => typeof part === "string" && part.length).join(" / ")
      : target;
    pair(facts, "实测设备与软件", measuredTarget);
    const shape = Array.isArray(domain?.shape) && domain.shape.every((part) => typeof part === "number")
      ? domain.shape.join(" × ") : domain?.shape;
    pair(facts, "实测输入", [shape || (domain?.length != null ? `长度 ${domain.length}` : ""), domain?.dtype].filter(Boolean));
    pair(facts, "计时方式", domain?.timer ?? paired.timer);
    pair(facts, "计时区间", paired.protocol?.timed_scope);
    if (paired.pair_count != null && paired.improved_pairs != null) {
      pair(facts, "观测方向", `候选在 ${paired.improved_pairs} / ${paired.pair_count} 组配对中更快`);
    } else {
      pair(facts, "依据", comparison.reason);
    }
    if (Number.isFinite(paired.median_paired_reduction_percent)) {
      pair(facts, "配对降幅中位数", `${paired.median_paired_reduction_percent.toFixed(2)}%`);
    }
  } else {
    pair(facts, "观测方向", directionLabels[comparison.direction] ?? comparison.direction);
    pair(facts, "依据", comparison.reason);
  }
  pair(facts, "配对记录核验", comparison.paired_record_error);
  pair(facts, "后续行动", comparison.next_action);
  pair(facts, "验收条件", comparison.acceptance);
  element.append(facts);
  const details = fold("对比依据与口径", "comparison", "fold comparison");
  const metadata = node("dl", "field-pairs");
  pair(metadata, "基线源码 SHA-256", comparison.baseline_source_sha256, true);
  pair(metadata, "候选源码 SHA-256", comparison.candidate_source_sha256, true);
  pair(metadata, "配对记录 SHA-256", comparison.paired_record_sha256, true);
  pair(metadata, "交付源码位置", selection?.local_source_path ?? selection?.source_prefix, true);
  details.append(metadata);
  const metrics = comparison.metrics && Object.keys(comparison.metrics).length ? metricsTable(comparison.metrics) : null;
  if (metrics) {
    if (comparison.status === "paired") element.append(metrics);
    else details.append(metrics);
  }
  if (metadata.childElementCount || (metrics && comparison.status !== "paired")) element.append(details);
  return element;
}

function renderEvents(task) {
  const element = section("状态记录");
  const details = fold(`查看 ${task.events.length} 条记录`, "events");
  const list = node("ol", "event-list");
  for (const event of [...task.events].reverse()) {
    const item = node("li");
    if (event.id != null) item.id = `event-${event.id}`;
    const kind = event.payload?.kind;
    if (event.created_at) item.append(time(event.created_at), "　");
    item.append(events[event.type] ?? event.type);
    if (kind && event.type !== "ATTENTION_OPENED") item.append(` · ${kinds[kind] ?? kind}`);
    if (event.type === "MANDATE_AMENDED") {
      item.append(` · v${event.payload.mandate_version} · ${amendmentLabels[event.payload.action] ?? event.payload.action}`);
    }
    if (event.type === "TICKET_NOTE_ADDED") item.append(` · ${event.payload.note}`);
    list.append(item);
  }
  details.append(list);
  element.append(details);
  return element;
}

function attentionAnchor(item) {
  const id = item.attention_id ?? item.id;
  if (!item.parent_job_id) return `attention-${id}`;
  if (item.opened_event_id != null) return `attention-event-${item.opened_event_id}`;
  return item.owner_ticket_id ? `attention-${item.owner_ticket_id}-${id}` : "task-attention";
}

function renderAttention(items, readOnly) {
  const panel = section(items.some((item) => item.scope === "assignment") ? "待处理事项" : "候选采用决定");
  panel.id = "task-attention";
  const list = node("ul", "attention-list");
  for (const item of items) {
    const entry = node("li", "workspace-card attention-item");
    const anchor = attentionAnchor(item);
    if (anchor !== panel.id) entry.id = anchor;
    entry.tabIndex = -1;
    if (item.scope === "assignment") {
      const assignment = item.research_assignment_id ?? item.assignment_id;
      entry.append(node("strong", null, "单项研究待处理"));
      if (assignment) entry.append(node("p", "muted", `关联步骤 ${assignment}`));
    }
    if (item.reason) entry.append(node("p", null, item.reason));
    const resolved = item.status === "resolved";
    if (resolved) {
      const outcome = item.decision === "retain_baseline" ? "已确认保留本次交付的基线。"
        : item.decision ? `已处理 · ${attentionActionLabels[item.decision] ?? item.decision}` : "已处理";
      entry.append(node("p", "muted", outcome));
    }
    const controls = node("div", "task-actions");
    for (const action of resolved || readOnly ? [] : item.actions ?? []) {
      const button = node("button", "button secondary small", attentionActionLabels[action] ?? action);
      button.type = "button";
      if (item.parent_job_id && item.owner_ticket_id) {
        button.addEventListener("click", () => void resolvePilotAttention(item, action));
        button.disabled = !pilotAttentionActionAllowed(item);
      } else {
        button.dataset.action = "amend-resolve_attention";
        button.dataset.attentionId = item.id;
        button.dataset.attentionDecision = action;
        button.disabled = Boolean(state.pendingAction);
      }
      controls.append(button);
    }
    if (controls.childElementCount) entry.append(controls);
    list.append(entry);
  }
  panel.append(list);
  return panel;
}

const attentionActionLabels = {retain_baseline: "确认保留基线", acknowledge: "确认已知悉"};

function appendAssignmentAttention(parent, id, items) {
  if (!id || !items?.some((item) => item.id === id && item.scope === "assignment" && item.status === "pending")) return;
  const marker = node("button", "badge attention-link", "此步骤待处理");
  marker.type = "button";
  marker.dataset.attentionTarget = id;
  marker.setAttribute("aria-controls", `attention-${id}`);
  parent.append(marker);
}

const workspaceEvidenceTypes = {
  BUILD: "构建", CORRECTNESS: "正确性", BENCHMARK: "基准计时", PROFILING: "性能采集",
  PAIRED_COMPARISON: "配对复验", DIAGNOSTIC: "诊断",
};

function workspaceTable(headers, rows, label) {
  const wrap = node("div", "table-wrap workspace-table workspace-table-wrap");
  wrap.tabIndex = 0;
  wrap.dataset.focusKey = `table:${label}`;
  const table = node("table");
  table.setAttribute("aria-label", label);
  const head = table.createTHead().insertRow();
  const numeric = (value) => typeof value === "number" || (typeof value === "string"
    && /^-?\d[\d.,]*(?:e[+-]?\d+)?(?:\s*(?:秒|μs|ms|%|×))?$/i.test(value))
    || value?.classList?.contains("ratio-cell") || value?.classList?.contains("speedup");
  const numericColumns = headers.map((heading, index) => rows.some((row) => numeric(row[index])));
  for (const [index, heading] of headers.entries()) {
    const cell = node("th", numericColumns[index] ? "table-value" : null, heading);
    cell.scope = "col";
    head.append(cell);
  }
  const body = table.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const [index, value] of values.entries()) {
      const cell = node("td", numericColumns[index] ? "table-value" : null);
      if (value != null && typeof value === "object") cell.append(value);
      else {
        const caption = String(value ?? "未记录");
        if (caption.length > 32) {
          const text = node("span", "table-text", caption);
          text.title = caption;
          cell.append(text);
        } else cell.textContent = caption;
      }
      row.append(cell);
    }
  }
  wrap.append(table);
  return wrap;
}

function referenceCell(value, maxLength = 22) {
  if (value == null) return null;
  const full = String(value);
  const reference = node("code", "table-reference", full.length > maxLength ? `${full.slice(0, maxLength - 7)}…${full.slice(-6)}` : full);
  reference.title = full;
  reference.setAttribute("aria-label", full);
  return reference;
}

function measuredValue(value, unit = "") {
  if (Number.isFinite(value)) return `${format(value)}${unit}`;
  return "未记录";
}

const dualFields = ["device_kernel_us", "e2e_us", "timing_delta_us", "timing_delta_ratio", "cache_state"];
const dualHeadings = ["纯核耗时", "端到端耗时", "计时差额（来源待判）", "差额 / 端到端耗时", "缓存状态"];

function timingObservation(measurement) {
  if (!measurement) return null;
  const values = {...measurement.metrics, ...(measurement.summary ?? measurement)};
  if (Number.isFinite(values.e2e_us) && values.e2e_us > 0 && Number.isFinite(values.device_kernel_us)) {
    values.timing_delta_us ??= values.e2e_us - values.device_kernel_us;
    values.timing_delta_ratio ??= values.timing_delta_us / values.e2e_us;
  }
  const cache = measurement.protocol?.cache_state ?? values.cache_state;
  const breakdown = values.timing_breakdown ?? measurement.timing_breakdown;
  if (!breakdown && !dualFields.some((field) => values[field] != null) && cache == null) return null;
  return {...values, timing_breakdown: breakdown, cache_state: cache, run_id: measurement.run_id};
}

const aclnnTimingFields = [
  ["registration_discovery_us", "注册发现"], ["workspace_query_us", "Workspace 查询"],
  ["framework_dispatch_us", "框架派发"], ["device_kernel_us", "纯核"], ["e2e_us", "端到端"],
];
const aclnnTimingReasons = {
  missing_device_kernel_time: "缺少纯核耗时",
  registration_conflated_with_kernel: "纯核计时包含注册发现",
  workspace_query_conflated_with_kernel: "纯核计时包含 Workspace 查询",
  framework_dispatch_conflated_with_kernel: "纯核计时包含框架派发",
  registration_kernel_separation_unverified: "尚未确认纯核计时排除注册发现",
  workspace_query_kernel_separation_unverified: "尚未确认纯核计时排除 Workspace 查询",
  e2e_less_than_kernel: "端到端耗时小于纯核耗时",
  invalid_e2e_time: "端到端耗时无效",
};

function renderAclnnTimingBreakdown(observation, label) {
  const breakdown = observation?.timing_breakdown;
  if (!breakdown) return null;
  const card = node("div", "aclnn-timing-breakdown");
  const heading = node("div", "aclnn-timing-heading");
  const comparable = breakdown.comparable_for_kernel_speedup === true;
  heading.append(node("strong", null, `ACLNN 分段计时 · ${label}`),
    badge(comparable ? "passed" : "waiting", comparable ? "核提速可比" : "核提速不可比"));
  const facts = node("dl", "field-pairs");
  for (const [field, name] of aclnnTimingFields) pair(facts, name, measuredValue(breakdown[field], " μs"));
  card.append(heading, facts);
  if (breakdown.phase_boundaries) {
    card.append(node("p", "muted", "注册发现位于模型准备。Workspace 查询和框架派发包含在端到端区间内。设备流来自独立采样，各阶段耗时不可直接相加。"));
  }
  if (Array.isArray(breakdown.reasons) && breakdown.reasons.length) {
    const reasons = node("ul", "fact-list muted");
    for (const reason of breakdown.reasons) {
      reasons.append(node("li", null, Object.hasOwn(aclnnTimingReasons, reason) ? aclnnTimingReasons[reason] : reason));
    }
    card.append(reasons);
  }
  return card;
}

function kernelTimingComparable(...observations) {
  return observations.every(observation => !observation?.timing_breakdown
    || observation.timing_breakdown.comparable_for_kernel_speedup === true);
}

function timingCells(observation) {
  const cache = observation?.cache_state;
  const cacheLabel = {cold_l2_evicted: "L2 已驱逐", warm_no_eviction: "热缓存 · 未驱逐", unknown: "缓存状态未知"}[cache];
  const cacheIcon = {cold_l2_evicted: "cold", warm_no_eviction: "hot", unknown: "state-idle"}[cache];
  return [
    measuredValue(observation?.device_kernel_us, " μs"),
    measuredValue(observation?.e2e_us, " μs"),
    measuredValue(observation?.timing_delta_us, " μs"),
    Number.isFinite(observation?.timing_delta_ratio) ? measuredValue(100 * observation.timing_delta_ratio, "%") : null,
    cacheLabel ? iconLabel(node("span", "table-mark cache-state"), cacheIcon, cacheLabel) : null,
  ];
}

function timingSide(side) {
  return iconLabel(node("span", "table-mark"), side === "baseline" ? "baseline" : "lineage",
    side === "baseline" ? "基线" : "候选");
}

function observedSpeedup(before, after) {
  return Number.isFinite(before) && Number.isFinite(after) && before > 0 && after > 0 && Number.isFinite(before / after)
    ? before / after : null;
}

function inlineSpeedup(baseline, candidate) {
  const parts = [["device_kernel_us", "纯核"], ["e2e_us", "端到端"]].flatMap(([field, label]) => {
    if (field === "device_kernel_us" && !kernelTimingComparable(baseline, candidate)) return [];
    const ratio = observedSpeedup(baseline?.[field], candidate?.[field]);
    return ratio != null
      ? [node(field === "device_kernel_us" ? "strong" : "span", field === "device_kernel_us" ? "kernel-speedup" : null,
        `${label} ${ratio.toFixed(3)}×`)] : [];
  });
  if (!parts.length) return null;
  const result = node("span", "speedup");
  for (const [index, part] of parts.entries()) {
    if (index) result.append(" · ");
    result.append(part);
  }
  return result;
}

const pairedTotals = [
  ["加权", "weighted_control_device_kernel_us", "weighted_candidate_device_kernel_us", "weighted_control_us", "weighted_candidate_us"],
  ["用例求和", "sum_baseline_device_kernel_us", "sum_candidate_device_kernel_us"],
];

function medianObservation(values) {
  if (!values.length || !values.every(Number.isFinite)) return null;
  const ordered = values.slice().sort((a, b) => a - b);
  const middle = Math.floor(ordered.length / 2);
  return ordered.length % 2 ? ordered[middle] : ordered[middle - 1] / 2 + ordered[middle] / 2;
}

function matchedTimingCache(before, after) {
  return !before?.cache_state || !after?.cache_state || before.cache_state === after.cache_state;
}

function pairedSpeedup(entry, championId) {
  const {status, accepted, pair_results: pairs} = entry.summary ?? {};
  if (!pairs?.length || (status && !["completed", "paired", "passed", "succeeded"].includes(status))
    || (!status && typeof accepted !== "boolean")) return null;
  const records = pairs.map(({native_measurement: native}) => ({
    before: timingObservation(native?.baseline), after: timingObservation(native?.candidate),
  }));
  if (records.some(({before, after}) => !matchedTimingCache(before, after) || !kernelTimingComparable(before, after))) return null;
  const cacheStates = new Set(records.flatMap(({before, after}) => [before?.cache_state, after?.cache_state]).filter(Boolean));
  if (cacheStates.size > 1) return null;
  const summarize = (metrics) => {
    const kernel = medianObservation(metrics.map(({kernel}) => kernel));
    if (kernel == null) return null;
    const orders = new Set(pairs.map(pair => pair.order?.join(",")));
    const scope = orders.has("baseline,candidate") && orders.has("candidate,baseline") ? "AB/BA" : "配对";
    return {
      kernel,
      e2e: medianObservation(metrics.map(({e2e}) => e2e)),
      timingDeltaRatio: medianObservation(metrics.map(({timingDeltaRatio}) => timingDeltaRatio)),
      isChampion: Boolean(championId && entry.candidate_id === championId),
      scope: entry.candidate_id === championId && championId ? `${scope} · 冠军对照` : `${scope} · 候选对照`,
    };
  };
  const weighted = summarize(pairs.map(pair => ({
    kernel: observedSpeedup(pair.weighted_control_device_kernel_us, pair.weighted_candidate_device_kernel_us),
    e2e: observedSpeedup(pair.weighted_control_us, pair.weighted_candidate_us),
  })));
  if (weighted) return weighted;
  const native = summarize(records.map(({before, after}) => ({
    kernel: observedSpeedup(before?.device_kernel_us, after?.device_kernel_us),
    e2e: observedSpeedup(before?.e2e_us, after?.e2e_us),
    timingDeltaRatio: after?.timing_delta_ratio,
  })));
  return native ?? summarize(pairs.map(pair => ({
    kernel: observedSpeedup(pair.sum_baseline_device_kernel_us, pair.sum_candidate_device_kernel_us),
  })));
}

function taskMeasuredSpeedup(task) {
  const championId = task.current_champion_candidate_id;
  let latestPair;
  for (const entry of (task.evidences ?? []).slice().reverse()) {
    if (entry.evidence_type !== "PAIRED_COMPARISON") continue;
    const speedup = pairedSpeedup(entry, championId);
    if (!speedup) continue;
    if (championId && entry.candidate_id === championId) return speedup;
    latestPair ??= speedup;
  }
  if (latestPair) return latestPair;
  const champion = task.candidates?.find(candidate => candidate.id === championId);
  const parent = task.candidates?.find(candidate => candidate.id === champion?.parent_candidate_id);
  const baselineHash = parent?.source_hash ?? task.mandate?.input?.source_sha256;
  if (baselineHash && champion?.source_hash && baselineHash !== champion.source_hash) {
    const trials = (task.research_state?.agent ?? task.agent_state)?.experiments ?? [];
    const usable = trials.filter(trial => trial.qualified === true && trial.comparison_key && trial.feedback?.native_measurement);
    const candidate = usable.findLast(trial => trial.source_sha256 === champion.source_hash);
    const control = candidate && usable.findLast(trial => trial.source_sha256 === baselineHash
      && trial.comparison_key === candidate.comparison_key);
    const before = timingObservation(control?.feedback.native_measurement);
    const after = timingObservation(candidate?.feedback.native_measurement);
    const kernel = observedSpeedup(before?.device_kernel_us, after?.device_kernel_us);
    if (kernel != null && matchedTimingCache(before, after) && kernelTimingComparable(before, after)) return {
      kernel, e2e: observedSpeedup(before?.e2e_us, after?.e2e_us),
      timingDeltaRatio: after.timing_delta_ratio, isChampion: true, scope: "双尺 · 冠军对照",
    };
  }
  const review = task.runs?.findLast(run => run.kind === "review" && run.result?.comparison?.status === "observed")?.result;
  if (!review?.native_measurement || !review.candidate?.native_measurement) return null;
  const before = timingObservation(review.native_measurement);
  const after = timingObservation(review.candidate.native_measurement);
  if (!kernelTimingComparable(before, after)) return null;
  const {device_kernel_us: kernelMetric, e2e_us: e2eMetric} = review.comparison.metrics ?? {};
  const kernel = observedSpeedup(kernelMetric?.baseline, kernelMetric?.candidate);
  if (kernel == null) return null;
  return {
    kernel, e2e: observedSpeedup(e2eMetric?.baseline, e2eMetric?.candidate),
    timingDeltaRatio: after?.timing_delta_ratio,
    scope: "双尺 · 已核对",
  };
}

function renderDualTiming(task, candidates, evidences) {
  const benchmarks = evidences.filter((entry) => entry.evidence_type === "BENCHMARK"
    && entry.summary?.status !== "failed" && timingObservation(entry.summary));
  const baselineHash = task.mandate?.input?.source_sha256;
  const byCandidate = new Map(candidates.map((candidate) => [candidate.id, candidate]));
  const benchmarkedIds = new Set(benchmarks.map((entry) => entry.candidate_id));
  const roots = candidates.filter((candidate) => !candidate.parent_candidate_id && benchmarkedIds.has(candidate.id));
  const baseline = candidates.find((candidate) => candidate.source_hash === baselineHash)
    ?? (roots.length === 1 ? roots[0] : null);
  const hasPairTiming = (result) => result.native_measurement
    || pairedTotals.some(([, ...keys]) => keys.some((key) => Number.isFinite(result[key])));
  const latestPair = evidences.findLast((entry) => entry.evidence_type === "PAIRED_COMPARISON"
    && entry.summary?.pair_results?.some(hasPairTiming));
  const lastCandidateBench = benchmarks.findLast((entry) => baseline
    ? entry.candidate_id !== baseline.id
    : byCandidate.get(entry.candidate_id)?.parent_candidate_id);
  const observedCandidateId = latestPair?.candidate_id ?? lastCandidateBench?.candidate_id;
  const candidateId = observedCandidateId === baseline?.id ? null : observedCandidateId;
  const candidate = candidateId && byCandidate.get(candidateId);
  const baselineId = baseline?.id ?? candidate?.parent_candidate_id;
  const review = task.runs?.findLast((run) => run.kind === "review" && run.result)?.result;
  const baselineBench = benchmarks.findLast((entry) => entry.candidate_id === baselineId);
  const candidateBench = benchmarks.findLast((entry) => entry.candidate_id === candidateId);
  const baselineTiming = timingObservation(baselineBench?.summary ?? review?.native_measurement);
  const candidateTiming = timingObservation(candidateBench?.summary ?? review?.candidate?.native_measurement);
  const pairResults = latestPair?.summary?.pair_results ?? [];
  const pairs = pairResults.filter(hasPairTiming);
  if (!baselineTiming && !candidateTiming && !pairs.length) return null;
  const panel = section("双尺子计时", null, "evidence");
  panel.id = "task-dual-timing";
  const timingRows = [];
  if (baselineTiming) timingRows.push([timingSide("baseline"), referenceCell(baselineBench?.candidate_id ?? baselineTiming.run_id), ...timingCells(baselineTiming)]);
  if (candidateTiming) timingRows.push([timingSide("candidate"), referenceCell(candidateBench?.candidate_id ?? candidateTiming.run_id), ...timingCells(candidateTiming)]);
  if (timingRows.length) panel.append(workspaceTable(["观测", "候选或运行编号", ...dualHeadings], timingRows, "基线与候选双尺子计时"));
  panel.append(...[
    renderAclnnTimingBreakdown(baselineTiming, "基线"), renderAclnnTimingBreakdown(candidateTiming, "候选"),
  ].filter(Boolean));

  if (pairs.length) {
    const rows = [];
    const aggregates = [];
    const breakdowns = [];
    for (const result of pairs) {
      const {baseline: before, candidate: after} = result.native_measurement ?? {};
      const timings = {baseline: timingObservation(before), candidate: timingObservation(after)};
      const sameCache = matchedTimingCache(timings.baseline, timings.candidate);
      const order = Array.isArray(result.order) ? result.order : [];
      const sequence = order.map((side) => ({baseline: "A", candidate: "B"})[side]).join("");
      const label = [result.pair != null ? `第 ${result.pair} 组` : null, sequence].filter(Boolean).join(" · ");
      for (const side of order.length ? order : ["baseline", "candidate"]) {
        const timing = timings[side];
        if (!timing) continue;
        rows.push([iconLabel(node("span", "table-mark"), "pair", label), timingSide(side), referenceCell(timing.run_id), ...timingCells(timing),
          side === "candidate" && sameCache ? inlineSpeedup(timings.baseline, timings.candidate) : "—"]);
        const breakdown = renderAclnnTimingBreakdown(timing, [label, side === "baseline" ? "基线" : "候选"].filter(Boolean).join(" · "));
        if (breakdown) breakdowns.push(breakdown);
      }
      for (const [basis, beforeKernel, afterKernel, beforeE2e, afterE2e] of pairedTotals) {
        const control = {device_kernel_us: result[beforeKernel], e2e_us: result[beforeE2e], timing_breakdown: timings.baseline?.timing_breakdown};
        const change = {device_kernel_us: result[afterKernel], e2e_us: result[afterE2e], timing_breakdown: timings.candidate?.timing_breakdown};
        if (![...Object.values(control), ...Object.values(change)].some(Number.isFinite)) continue;
        const nativeAggregate = Number.isFinite(control.device_kernel_us) && Number.isFinite(change.device_kernel_us)
          || (timings.baseline && timings.candidate);
        aggregates.push([iconLabel(node("span", "table-mark"), "pair", label), nativeAggregate ? basis : `${basis} · 原计时`,
          measuredValue(control.device_kernel_us, " μs"), measuredValue(change.device_kernel_us, " μs"),
          measuredValue(control.e2e_us, " μs"), measuredValue(change.e2e_us, " μs"),
          sameCache && nativeAggregate ? inlineSpeedup(control, change) : null]);
      }
    }
    panel.append(iconLabel(node("h4", "workspace-subheading heading-label"), "pair", "AB/BA 独立配对复验"));
    const {accepted, status} = latestPair.summary;
    const outcome = typeof accepted === "boolean" ? (accepted ? "达到晋升条件" : "未达到晋升条件") : statusLabel(status);
    panel.append(node("p", "muted", [latestPair.id, outcome].filter(Boolean).join(" · ")));
    if (rows.length) panel.append(workspaceTable(["配对顺序", "版本", "运行编号", ...dualHeadings, "同组加速比"], rows, "AB/BA 双尺子计时"));
    if (aggregates.length) panel.append(workspaceTable(["配对顺序", "汇总口径", "基线纯核耗时", "候选纯核耗时",
      "基线端到端 / 原计时", "候选端到端 / 原计时", "同组加速比"], aggregates, "配对汇总计时"));
    if (breakdowns.length) {
      const details = fold("配对 ACLNN 分段计时", "paired-aclnn-timing");
      details.append(...breakdowns);
      panel.append(details);
    }
  }
  return panel;
}

function renderMsprof(evidences) {
  const profiles = evidences.filter((entry) => entry.evidence_type === "PROFILING"
    && (entry.summary?.hardware_bottleneck_profile || entry.summary?.collector === "cann-msprof-task-time"));
  if (!profiles.length) return null;
  const panel = section("msprof 性能采集证据", null, "npu");
  panel.id = "task-profiling";
  for (const [index, entry] of profiles.slice().reverse().entries()) {
    const summary = entry.summary;
    const profile = summary.hardware_bottleneck_profile ?? {};
    const card = index === 0 ? node("div", "workspace-card") : fold(`采集记录 ${entry.id}`, `profiling-${entry.id}`);
    const facts = node("dl", "field-pairs observation-facts");
    pair(facts, "证据编号", entry.id, true);
    pair(facts, "候选 / 运行", [entry.candidate_id, entry.run_id].filter(Boolean).join(" / "), true);
    pair(facts, "采集状态", statusLabel(summary.status));
    pair(facts, "沙箱模式", summary.sandbox_mode ?? "未记录");
    pair(facts, "沙箱策略", summary.sandbox_policy);
    pair(facts, "用例", summary.case);
    pair(facts, "导出任务数", profile.exported_tasks);
    pair(facts, "业务任务归因", profile.business_task_attribution?.status);
    pair(facts, "用途", profile.evidence_use === "diagnostic" ? "性能诊断" : profile.evidence_use);
    card.append(facts);
    const tasks = profile.top_tasks ?? [];
    if (tasks.length) {
      const metrics = [
        ["task_duration_us", "任务耗时", " μs"], ["aicore_time_us", "AI Core 耗时", " μs"],
        ["aiv_time_us", "AIV 耗时", " μs"], ["block_dim", "Block Dim"], ["aiv_total_cycles", "AIV 周期"],
        ["aic_total_cycles", "AIC 周期"], ["aiv_vec_ratio", "AIV Vector 占比", "%"],
        ["aiv_mte2_ratio", "AIV MTE2 占比", "%"], ["aiv_mte3_ratio", "AIV MTE3 占比", "%"],
        ["aic_cube_ratio", "AIC Cube 占比", "%"], ["memory_bound", "访存瓶颈指标"],
      ].filter(([field]) => tasks.some((task) => Number.isFinite(task[field])));
      const rows = tasks.map((task) => [task.operation || "未命名任务", task.task_type,
        ...metrics.map(([field, , unit]) => {
          const value = task[field];
          return measuredValue(unit === "%" && Number.isFinite(value) ? value * 100 : value, unit);
        })]);
      card.append(workspaceTable(["耗时靠前的任务", "任务类型", ...metrics.map(([, title]) => title)], rows, `msprof 任务耗时 · ${entry.id}`));
    }
    if (summary.reason) card.append(node("p", "muted record-text", summary.reason));
    panel.append(card);
  }
  return panel;
}

function renderCandidateLineage(task, candidates, evidences) {
  if (!candidates.length) return null;
  const panel = section("候选谱系与证据", null, "lineage");
  panel.id = "task-lineage";
  const byCandidate = new Map();
  for (const evidence of evidences) {
    if (!byCandidate.has(evidence.candidate_id)) byCandidate.set(evidence.candidate_id, []);
    byCandidate.get(evidence.candidate_id).push(evidence);
  }
  const list = node("ul", "evidence-list lineage-list");
  for (const candidate of candidates) {
    const item = node("li");
    item.id = `lineage-${candidate.id}`;
    item.tabIndex = -1;
    const isChampion = candidate.id === task.current_champion_candidate_id;
    item.append(iconLabel(node("strong", "heading-label"), isChampion ? "champion" : "lineage",
      `${candidate.id}${isChampion ? " · 当前冠军" : ""}`));
    const facts = node("dl", "field-pairs observation-facts");
    const parentId = candidate.parent_candidate_id;
    if (parentId && candidates.some((other) => other.id === parentId)) {
      const parent = node("div", "field-pair");
      const parentLink = node("a", null, parentId);
      parentLink.href = `#lineage-${encodeURIComponent(parentId)}`;
      parentLink.addEventListener("click", (event) => {
        const anchor = document.getElementById(`lineage-${parentId}`);
        if (!anchor) return;
        event.preventDefault();
        anchor.focus({preventScroll: true});
        anchor.scrollIntoView({block: "nearest"});
      });
      const value = node("dd");
      value.append(parentLink);
      parent.append(node("dt", null, "父候选"), value);
      facts.append(parent);
    } else {
      pair(facts, "父候选", parentId ?? "无", true);
    }
    pair(facts, "源码 SHA-256", candidate.source_hash?.slice(0, 12), true);
    if (candidate.source_hash) facts.lastElementChild.title = candidate.source_hash;
    pair(facts, "假设编号", candidate.hypothesis_id, true);
    pair(facts, "关联步骤", candidate.assignment_id, true);
    pair(facts, "声明的输入域", candidate.declared_input_domain);
    item.append(facts);
    const attached = byCandidate.get(candidate.id) ?? [];
    if (attached.length) {
      const detail = fold(`关联证据（${attached.length}）`, `candidate-${candidate.id}`);
      const rows = attached.map((evidence) => {
        const {status, accepted, stage, sandbox_mode: sandbox, device_kernel_us: kernel, e2e_us: e2e,
          median_reduction_percent: reduction, hardware_bottleneck_profile: profile} = evidence.summary ?? {};
        const verdict = typeof accepted === "boolean" ? (accepted ? "passed" : "failed") : status;
        const indicator = verdict ? badge(verdict, typeof accepted === "boolean"
          ? (accepted ? "达到晋升条件" : "未达到晋升条件") : undefined) : null;
        const metrics = [
          Number.isFinite(kernel) ? `纯核 ${measuredValue(kernel, " μs")}` : null,
          Number.isFinite(e2e) ? `端到端 ${measuredValue(e2e, " μs")}` : null,
          Number.isFinite(reduction) ? `配对降幅中位数 ${measuredValue(reduction, "%")}` : null,
          Number.isFinite(profile?.exported_tasks) ? `${profile.exported_tasks} 项采集任务` : null,
        ].filter(Boolean).join(" · ");
        const reference = referenceCell(evidence.id);
        if (reference) reference.id = `lineage-evidence-${evidence.id}`;
        return [workspaceEvidenceTypes[evidence.evidence_type] ?? "其他证据", reference, kinds[stage] ?? stage, referenceCell(evidence.run_id),
          indicator, sandbox, metrics || null, format(evidence.measurement_protocol_ref) || null];
      });
      detail.append(workspaceTable(["类型", "证据编号", "阶段", "运行编号", "状态", "沙箱", "主要观测", "计时协议"],
        rows, `候选关联证据 · ${candidate.id}`));
      item.append(detail);
    }
    list.append(item);
  }
  panel.append(list);
  return panel;
}

function renderEngineRuns(task) {
  const runs = task.engine_runs ?? [];
  const leases = task.device_leases ?? [];
  if (!runs.length && !leases.length) return null;
  const panel = section("引擎运行与设备租约", null, "npu");
  if (runs.length) {
    const history = fold(`引擎运行（${runs.length}）`, "engine-runs");
    const rows = runs.slice().reverse().map((run) => [
      badge(run.run_type), referenceCell(run.id), referenceCell(run.parent_run_id), referenceCell(run.candidate_id), badge(run.status),
      run.started_at && time(run.started_at).textContent, run.finished_at && time(run.finished_at).textContent,
      measuredValue(run.run_output?.resource_usage?.wall_seconds
        ?? (run.started_at && run.finished_at ? (Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000 : null), " 秒"),
      run.run_output?.diagnostics?.failure_class
        ? engineFailureLabels[run.run_output.diagnostics.failure_class] ?? "未分类故障" : null,
    ]);
    history.append(workspaceTable(["执行通道", "运行编号", "父运行", "候选", "状态", "开始", "结束", "耗时", "故障类型"], rows, "引擎运行"));
    panel.append(history);
  }
  if (leases.length) {
    const history = fold(`设备租约（${leases.length}）`, "device-leases");
    const rows = leases.map((lease) => [
      referenceCell(lease.id), referenceCell(lease.run_id),
      [lease.device_slot === "ascend-npu" ? "昇腾 NPU" : lease.device_slot, lease.device_ordinal]
        .filter((value) => value != null).join(" / ") || null,
      badge(lease.status), lease.acquired_at && time(lease.acquired_at).textContent, lease.released_at && time(lease.released_at).textContent,
      lease.release_reason ? leaseReleaseLabels[lease.release_reason] ?? "释放原因未分类" : null,
    ]);
    history.append(workspaceTable(["租约编号", "运行编号", "设备 / 序号", "状态", "取得时间", "释放时间", "释放原因"], rows, "设备租约"));
    panel.append(history);
  }
  return panel;
}

function tokenObservation(field) {
  if (Number.isFinite(field?.total)) return field.total;
  if (Number.isFinite(field?.observed) && field.calls_with_unknown_value > 0) {
    return `已知 ${field.observed} · ${field.calls_with_unknown_value} 次用量未知`;
  }
  return "未记录";
}

function rateObservation(value) {
  return Number.isFinite(value) ? `${Number((value * 100).toFixed(2))}%` : "暂无样本";
}

function engineeringMetricsGrid(metrics, headingTag, openLeases, includeUsage = true) {
  const {
    autonomous_stage_delivery: delivery = {}, human_interventions: human = {},
    local_fix_convergence: fixes = {}, recovery_continuity: recovery = {},
    handoff_continuity: handoff = {}, npu_efficiency: npu = {},
  } = metrics;
  const interventions = human.by_category ?? {};
  const cards = [
    ["自主阶段交付", [
      ["自主交付率", rateObservation(delivery.rate)],
      ["自主交付工单", delivery.autonomous],
      ["有效交付工单", delivery.delivered],
      ["阶段归档", delivery.stage_delivery_count],
      ["运行中人工介入", delivery.mid_run_interventions],
    ]],
    ["人工介入", [
      ["合计", human.total],
      ["补充授权", interventions.authorization],
      ["研究建议", interventions.suggestion],
      ["任务控制", interventions.control],
    ]],
    ["本地修复收敛", [
      ["收敛率", rateObservation(fixes.rate)],
      ["修复尝试", fixes.attempts],
      ["已收敛", fixes.converged],
      ["未成功", fixes.failed],
      ["节省的 Planner 调用", fixes.planner_calls_avoided],
    ]],
    ["恢复连续性", [
      ["恢复成功率", rateObservation(recovery.rate)],
      ["恢复事件", recovery.incidents],
      ["已恢复", recovery.recovered],
    ]],
    ["交接连续性", [
      ["交接成功率", rateObservation(handoff.rate)],
      ["交接次数", handoff.handoffs],
      ["已完成交接", handoff.succeeded],
    ]],
    ["NPU 租约效率", [
      ["有效测量租约占比", rateObservation(npu.effective_lease_ratio)],
      ["资源等待占比", rateObservation(npu.resource_wait_ratio)],
      ["失败或拒绝的实验占比", rateObservation(npu.failed_or_rejected_experiment_ratio)],
      ...(includeUsage ? [["已结算租约", measuredValue(npu.settled_lease_seconds, " 秒")],
        ["资源等待", measuredValue(npu.resource_wait_seconds, " 秒")], ["未结算租约", openLeases]] : []),
    ]],
  ];
  const grid = node("div", "engineering-grid");
  for (const [title, rows] of cards) {
    const card = node("div", "workspace-card engineering-card");
    const facts = node("dl", "field-pairs");
    for (const [label, value] of rows) pair(facts, label, value);
    card.append(node(headingTag, null, title), facts);
    grid.append(card);
  }
  return grid;
}

function renderEngineeringOverview() {
  const signature = JSON.stringify([state.metrics, state.metricsError]);
  if (signature === metricsSignature) return;
  metricsSignature = signature;
  const container = $("#engineering-overview");
  const count = $("#engineering-ticket-count");
  const metrics = state.metrics;
  if (!metrics?.engineering_metrics) {
    count.textContent = "";
    container.replaceChildren(node("p", "muted", state.metricsError
      ? `暂时无法读取工程指标：${state.metricsError}` : "工程指标暂不可用"));
    return;
  }
  const tokens = node("dl", "observation-facts overview-tokens");
  pair(tokens, "规划模型 Token", tokenObservation(metrics.planner_token_usage?.total_tokens));
  pair(tokens, "编码引擎 Token", tokenObservation(metrics.coding_token_usage?.total_tokens));
  pair(tokens, "规划模型已领取调用", metrics.planner_calls_claimed);
  pair(tokens, "编码引擎已领取调用", metrics.coding_calls_claimed);
  count.textContent = Number.isFinite(metrics.ticket_count) ? `${metrics.ticket_count} 项工单` : "";
  container.replaceChildren(engineeringMetricsGrid(metrics.engineering_metrics, "h3", metrics.open_device_leases), tokens);
  if (state.metricsError) container.append(node("p", "muted", `工程指标更新暂不可用：${state.metricsError}`));
}

function showConsoleView(view, reportTab = false) {
  const target = view === "project" ? "project" : "tasks";
  const wasVisible = eveIsWindowVisible(target);
  eveOpenWindow(target);
  if (reportTab && !wasVisible) reportChatUiEvent("opened_tab", null, target === "project" ? "工程" : "工作台");
}

function renderRegisteredProjects(error = "") {
  const signature = JSON.stringify([registeredProjects, error]);
  if (signature === projectsSignature) return;
  projectsSignature = signature;
  const container = $("#registered-projects");
  const cards = registeredProjects.map((project) => {
    const card = node("article", "asset-project");
    card.id = "project-" + project.id;
    const heading = iconLabel(node("h3", "heading-label"), "project", project.title);
    const fingerprint = node("code", "asset-fingerprint", project.source_sha256?.slice(0, 12) || "指纹待核对");
    fingerprint.title = project.source_sha256 || "";
    const research = project.research;
    const scope = research
      ? [research.source_file, research.metric && (metricLabels[research.metric] || "已登记计时指标")].filter(Boolean).join(" · ")
      : "可按受信配置验证基线";
    const actions = node("div", "actions");
    const create = iconLabel(node("button", "button small secondary"), "plus", "基于此工程新建任务");
    const discuss = iconLabel(node("button", "button small secondary"), "assistant", "深入讨论此算子");
    for (const button of [create, discuss]) button.type = "button";
    create.addEventListener("click", () => openCreation({ project }));
    discuss.addEventListener("click", () => openChatScope("project:" + project.id, project.title));
    actions.append(create, discuss);
    card.append(heading, fingerprint, node("p", "muted", scope || "已登记可研范围"), actions);
    return card;
  });
  container.replaceChildren(...cards);
  if (error || !cards.length) container.append(node("p", "muted", error || "还没有已登记工程，可在新建任务时接入。"));
}

function renderWorkspaceUsage(usage, error) {
  const panel = section("任务用量");
  panel.id = "task-usage";
  if (!usage) {
    panel.append(node("p", "muted", error ? `暂时无法读取用量：${error}` : "正在读取用量…"));
    return panel;
  }
  const grid = node("div", "usage-grid");
  const roles = [
    {label: "规划 Planner", claims: usage.planner_calls_claimed ?? usage.model_calls_claimed,
      receipts: usage.model_calls_with_usage, missing: usage.model_calls_without_receipt,
      wait: usage.model_wait_seconds,
      tokens: usage.planner_token_usage ?? (usage.coding_token_usage ? null : usage.token_usage)},
    {label: "编程 CodingEngine", claims: usage.coding_calls_claimed, receipts: usage.coding_calls_with_usage,
      missing: usage.coding_calls_without_receipt, wait: usage.coding_wait_seconds, tokens: usage.coding_token_usage},
  ];
  for (const role of roles) {
    const card = node("div", "workspace-card");
    const facts = node("dl", "field-pairs observation-facts");
    pair(facts, "已领取调用", role.claims ?? "未记录");
    pair(facts, "含用量回执的调用", role.receipts ?? "未记录");
    pair(facts, "缺少回执的调用", role.missing ?? "未记录");
    pair(facts, "等待时长", measuredValue(role.wait, " 秒"));
    pair(facts, "输入 tokens", tokenObservation(role.tokens?.input_tokens));
    const cached = role.tokens?.cached_input_tokens ?? role.tokens?.cached_tokens;
    if (cached) pair(facts, "缓存输入 tokens", tokenObservation(cached));
    pair(facts, "输出 tokens", tokenObservation(role.tokens?.output_tokens));
    const reasoning = role.tokens?.reasoning_output_tokens ?? role.tokens?.reasoning_tokens;
    if (reasoning) pair(facts, "推理 tokens", tokenObservation(reasoning));
    pair(facts, "合计 tokens", tokenObservation(role.tokens?.total_tokens));
    card.append(node("h4", null, role.label), facts);
    grid.append(card);
  }
  const npu = node("dl", "field-pairs observation-facts");
  pair(npu, "任务经历时间", measuredValue(usage.wall_seconds, " 秒"));
  pair(npu, "已结算实验运行", usage.experiment_runs);
  const settled = usage.settled_device_lease_seconds ?? usage.npu_lease_seconds;
  pair(npu, "已结算 NPU 租约时长", measuredValue(settled, " 秒"));
  pair(npu, "租约数量", usage.lease_count ?? "未记录");
  pair(npu, "未结算租约", usage.open_device_leases ?? "未记录");
  pair(npu, "资源等待", measuredValue(usage.resource_wait_seconds, " 秒"));
  panel.append(grid, node("h4", "workspace-subheading", "NPU 租约与阶段耗时"), npu);
  const stages = Object.entries(usage.device_worker_stage_seconds ?? {});
  if (stages.length) panel.append(workspaceTable(["阶段", "记录时长"],
    stages.map(([name, seconds]) => [kinds[name] ?? name, measuredValue(seconds, " 秒")]), "设备阶段耗时"));
  const receipts = usage.model_receipts ?? [];
  if (receipts.length) {
    const history = fold(`模型回执（${receipts.length}）`, "model-receipts");
    const names = {agent_planning: "任务规划", research_planning: "研究规划", coding_engine: "编程引擎"};
    const rows = receipts.map((receipt) => [
      names[receipt.role] ?? "其他调用", receipt.model, referenceCell(receipt.run_id ?? receipt.request_id),
      receipt.status ? statusLabel(receipt.status) : null,
      reasoningEffortLabels[receipt.reasoning_effort] ?? receipt.reasoning_effort,
      receipt.usage?.input_tokens, receipt.usage?.cached_input_tokens ?? receipt.usage?.cached_tokens,
      receipt.usage?.output_tokens, receipt.usage?.reasoning_output_tokens ?? receipt.usage?.reasoning_tokens,
      receipt.usage?.total_tokens,
      measuredValue(receipt.elapsed_seconds, " 秒"), receipt.diagnostic,
    ]);
    history.append(workspaceTable(["用途", "模型", "运行或请求编号", "状态", "推理强度", "输入 tokens", "缓存输入 tokens",
      "输出 tokens", "推理 tokens", "合计 tokens", "耗时", "诊断"], rows, "模型回执"));
    panel.append(history);
  }
  if (usage.engineering_metrics) {
    panel.append(node("h4", "workspace-subheading", "任务工程指标"),
      engineeringMetricsGrid(usage.engineering_metrics, "h4", null, false));
  }
  if (error) panel.append(node("p", "muted", `用量更新暂不可用：${error}`));
  return panel;
}

function renderPreflight(task) {
  if (!task.preflight?.missing?.length || !task.status.startsWith("waiting_")) return null;
  const panel = section("预检待补充项");
  panel.id = "task-preflight";
  const missing = node("ul", "fact-list");
  for (const reason of task.preflight.missing) missing.append(node("li", null, reason));
  panel.append(missing);
  if (task.status === "waiting_human" && !task.read_only) {
    const labels = {allow_local: "批准运行此版本的受信命令", allow_agent_model: "批准模型使用此版本的材料参与研究"};
    const actions = node("div", "task-actions");
    for (const flag of task.preflight.pending_authorizations ?? []) {
      if (!labels[flag]) continue;
      const button = node("button", "button secondary small", labels[flag]);
      button.type = "button";
      button.dataset.action = `amend-approve_preflight-${flag}`;
      button.disabled = Boolean(state.pendingAction);
      actions.append(button);
    }
    if (actions.childElementCount) panel.append(actions);
  }
  return panel;
}

function renderFinalVerification(task) {
  const integration = task.delivery?.integration ?? task.runs?.findLast((run) => run.kind === "integration")?.result;
  if (!integration) return null;
  const panel = section("最终源码复验");
  const facts = node("dl", "field-pairs");
  pair(facts, "结论", integration.decision?.reason);
  pair(facts, "交付源码 SHA-256", task.delivery?.selection?.source_sha256 ?? integration.decision?.selected_source_sha256, true);
  if (integration.runs) pair(facts, "复验运行", integration.runs.reduce((count, pair) => count + Object.keys(pair.runs).length, 0));
  panel.append(facts);
  return panel;
}

function renderTaskSections(task, tab, relations) {
  const candidates = task.candidates ?? [];
  const evidences = task.evidences ?? [];
  if (tab === "overview") {
    const agent = task.research_state?.agent ?? task.agent_state;
    const nonlinear = isNonlinearTask(task);
    return [renderPreflight(task), task.attention_items?.length && renderAttention(task.attention_items, task.read_only),
      nonlinear ? renderResearchProgress(task.research_progress) : renderTaskBlocker(task),
      renderTaskRestrictions(task), renderTaskAcceptance(task),
      (!task.continuous || task.delivery) && renderDelivery(task), renderTaskChatRelations(task, relations), renderStageDeliveries(task),
      !nonlinear && (!task.continuous || task.assignments?.length) && renderProgress(task),
      isLegacyTask(task) && task.continuous ? renderContinuous(task) : agent && renderAgent(task, agent)].filter(Boolean);
  }
  if (tab === "lineage") {
    const sections = [renderCandidateLineage(task, candidates, evidences), renderEngineRuns(task)].filter(Boolean);
    return sections.length ? sections : [node("p", "empty", "暂无候选谱系、引擎运行或设备租约。")];
  }
  if (tab === "audit") {
    return [renderWorkspaceUsage(state.usage, state.usageError), renderTaskFacts(task), renderScope(task),
      task.events?.length && renderEvents(task), renderInboxNotes(task.inbox_notes), renderHandoff(task)].filter(Boolean);
  }
  const research = task.delivery?.research ?? task.research_state?.research;
  const diagnosis = task.delivery?.diagnosis ?? task.research_state?.diagnosis;
  const comparison = task.delivery?.comparison ?? task.research_state?.comparison
    ?? (task.runs ?? []).findLast((run) => run.kind === "review" && run.result)?.result?.comparison;
  return [renderDualTiming(task, candidates, evidences), renderMsprof(evidences),
    comparison && renderComparison(comparison, task.delivery?.selection), renderFinalVerification(task),
    research && renderResearch(research, task.attention_items, isNonlinearTask(task)), diagnosis && renderDiagnosis(diagnosis),
    renderEvidence(task)].filter(Boolean);
}

const taskAcceptanceLabels = {
  objective_met: "目标达成", stage_delivered: "已有阶段交付，目标待达成",
  unresolved: "验收条件尚未满足", user_stopped: "研究已收尾，目标未达成",
};

function taskAcceptanceReview(task) {
  return task.task_acceptance ?? task.continuous?.task_acceptance ?? task.research_state?.task_acceptance
    ?? task.agent_state?.task_acceptance ?? task.research_state?.agent?.task_acceptance ?? task.delivery?.task_acceptance;
}

function renderTaskAcceptance(task) {
  const review = taskAcceptanceReview(task);
  const policy = task.mandate?.acceptance_policy ?? review?.policy;
  if (!review && !policy) return null;
  const panel = section("目标验收");
  panel.append(node("strong", null, taskAcceptanceLabels[review?.status] ?? "等待验收证据"));
  if (policy) {
    const facts = node("dl", "field-pairs task-acceptance-grid");
    pair(facts, "验收类型", {research: "研究证据", performance: "性能目标", verification: "正确性与验证"}[policy.mode]);
    if (policy.min_improvement_percent != null) pair(facts, "最低改善", `${policy.min_improvement_percent}%`);
    if (policy.max_regression_percent != null) pair(facts, "允许的最大回退", `${policy.max_regression_percent}%`);
    if (policy.max_metric != null) pair(facts, "最高可接受指标值", String(policy.max_metric));
    if (policy.require_candidate) pair(facts, "候选要求", "完成基线之外的实际候选实验");
    if (policy.require_qualified_candidate) pair(facts, "合格候选", "至少一个新候选通过完整正确性并取得有效计时");
    if (policy.require_independent_comparison) pair(facts, "独立复验", "合格新候选完成独立配对复验");
    if (policy.all_cases) pair(facts, "输入范围", "全部输入");
    else if (policy.required_cases?.length) pair(facts, "输入范围", policy.required_cases.join("、"));
    panel.append(facts);
  }
  const gaps = review?.missing ?? policy?.unresolved;
  if (gaps?.length) {
    const list = node("ul", "evidence-list");
    list.append(...gaps.map((gap) => node("li", null, gap)));
    panel.append(list);
  }
  return panel;
}

function taskFocusKey(element) {
  if (element === taskDetail) return "detail";
  if (element.id) return `id:${element.id}`;
  const {focusKey, action, attentionId, attentionDecision, attentionTarget} = element.dataset;
  if (focusKey) return focusKey;
  if (action) return JSON.stringify([action, attentionId, attentionDecision]);
  if (attentionTarget) return `attention-target:${attentionTarget}`;
  const fold = element.closest("details[data-fold]")?.dataset.fold;
  if (element.tagName === "SUMMARY") return fold && `summary:${fold}`;
  const href = element.getAttribute("href");
  if (href) return JSON.stringify([fold, href, element.textContent]);
  return null;
}

function restoreTaskFocus(key) {
  if (!key) return;
  if (key === "detail") {
    taskDetail.focus({preventScroll: true});
    return;
  }
  const target = [...taskDetail.querySelectorAll("button, summary, a, [tabindex]")]
    .find((element) => taskFocusKey(element) === key);
  target?.focus({preventScroll: true});
  if (!target || document.activeElement !== target) {
    taskDetail.querySelector('.task-tab[aria-selected="true"]')?.focus({preventScroll: true});
  }
}

function captureTaskPanel() {
  if (!detailView) return;
  const previous = taskPanelSnapshots.get(detailView);
  const snapshot = {
    scroll: taskDetail.clientHeight ? taskDetail.scrollTop : previous?.scroll ?? 0,
    opened: new Set([...taskDetail.querySelectorAll("details[data-fold][open]")].map(element => element.dataset.fold)),
    tables: taskDetail.clientHeight ? new Map([...taskDetail.querySelectorAll(".workspace-table-wrap")]
      .map(table => [table.dataset.focusKey, table.scrollLeft])) : previous?.tables,
  };
  taskPanelSnapshots.set(detailView, snapshot);
}

function restoreTaskPanelScroll() {
  if (!detailScrollPending || !taskDetail.clientHeight) return;
  const snapshot = taskPanelSnapshots.get(detailView);
  taskDetail.scrollTop = snapshot?.scroll ?? 0;
  if (snapshot?.tables) {
    for (const table of taskDetail.querySelectorAll(".workspace-table-wrap")) {
      table.scrollLeft = snapshot.tables.get(table.dataset.focusKey) ?? 0;
    }
  }
  detailScrollPending = false;
}

function restoreTaskPanel() {
  const opened = taskPanelSnapshots.get(detailView)?.opened;
  if (opened) {
    for (const element of taskDetail.querySelectorAll("details[data-fold]")) {
      element.open = opened.has(element.dataset.fold);
    }
  }
  detailScrollPending = true;
  restoreTaskPanelScroll();
}

function changeTaskTab(tab, focus = false, persist = true) {
  if (!taskTabIds.includes(tab)) return;
  const changed = selectedTaskTab !== tab;
  selectedTaskTab = tab;
  taskTabsById.delete(state.selected);
  taskTabsById.set(state.selected, tab);
  try { if (persist && !eveAssistantFirst()) localStorage.setItem(`ascendfirst.taskTab.${state.selected}`, tab); }
  catch { /* Task navigation remains usable without storage. */ }
  if (persist && changed && isDesktopApp()) evePersistState();
  renderDetail();
  if (changed && state.selected) {
    reportChatUiEvent("opened_tab", state.selected, taskTabs[tab], {entity_ref: {kind: "ticket", id: state.selected}});
    if (tab === "overview") chatSchedule(0);
  }
  if (focus) taskDetail.querySelector(`#task-tab-${tab}`)?.focus({preventScroll: true});
}

function renderTaskTabs(task, relations) {
  const tabs = node("div", "task-tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "任务详情视图");
  const panels = [];
  for (const [tab, label] of Object.entries(taskTabs)) {
    const selected = tab === selectedTaskTab;
    const button = iconLabel(node("button", "task-tab"), tab, label);
    const panel = node("div", "task-tab-panel");
    button.type = "button";
    button.id = `task-tab-${tab}`;
    panel.id = `task-panel-${tab}`;
    button.dataset.taskTab = tab;
    button.setAttribute("role", "tab");
    button.setAttribute("aria-selected", String(selected));
    button.setAttribute("aria-controls", panel.id);
    button.tabIndex = selected ? 0 : -1;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", button.id);
    panel.tabIndex = 0;
    panel.hidden = !selected;
    if (selected) panel.append(...renderTaskSections(task, tab, relations));
    tabs.append(button);
    panels.push(panel);
  }
  tabs.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-task-tab]")?.dataset.taskTab;
    if (tab) changeTaskTab(tab, true);
  });
  tabs.addEventListener("keydown", (event) => {
    const tab = event.target.dataset.taskTab;
    const index = taskTabIds.indexOf(tab);
    if (index < 0) return;
    let next;
    if (event.key === "ArrowRight") next = (index + 1) % taskTabIds.length;
    else if (event.key === "ArrowLeft") next = (index + taskTabIds.length - 1) % taskTabIds.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = taskTabIds.length - 1;
    else return;
    event.preventDefault();
    changeTaskTab(taskTabIds[next], true);
  });
  return [tabs, ...panels];
}

function renderDetail() {
  const task = state.task?.id === state.selected ? state.task : null;
  const relations = task && selectedTaskTab === "overview" ? chatTaskRelations(task) : null;
  const signature = JSON.stringify([task, state.detailError, state.selected, selectedTaskTab,
    state.loaded, state.pendingAction, state.listError, relations,
    task?.attention_items?.map(pilotAttentionActionAllowed)]);
  if (signature === detailSignature) {
    restoreTaskPanelScroll();
    applyTaskHighlight();
    return;
  }
  detailSignature = signature;
  captureTaskPanel();
  objectiveResize.disconnect();
  const previousView = detailView;
  detailView = task ? JSON.stringify([task.id, selectedTaskTab]) : null;
  const active = document.activeElement;
  const focus = detailView === previousView && taskDetail.contains(active) ? taskFocusKey(active) : null;
  if (!task) {
    if (state.detailError) renderEmpty("任务详情暂不可用", state.detailError);
    else if (state.selected) renderEmpty("正在读取任务详情");
    else if (state.loaded) renderEmpty("创建你的第一项任务", "提交本地运行，或打开示例查看现有运行证据。", !state.tasks.length);
    else if (state.listError) renderEmpty("正在重连工作台", state.listError);
    else renderEmpty("正在读取工作台");
    return;
  }
  taskDetail.replaceChildren(renderHeader(task), ...renderTaskTabs(task, relations));
  const objective = $("#task-objective");
  if (objective) {
    updateObjectiveToggle(objective);
    objectiveResize.observe(objective);
  }
  restoreTaskPanel();
  restoreTaskFocus(focus);
  applyTaskHighlight();
}

function selectTask(id, push = true, reportView = true, persist = true) {
  if (reportView && id && eveIsWindowVisible("tasks")) reportChatUiEvent("viewed_task", id, "查看工单");
  if (state.selected === id) return;
  state.selected = id;
  selectedTaskTab = eveAssistantFirst() ? taskTabsById.get(id) ?? "overview" : storedTaskTab(id);
  try {
    if (persist && !eveAssistantFirst()) {
      if (id) localStorage.setItem("ascendfirst.taskSelection", id);
      else localStorage.removeItem("ascendfirst.taskSelection");
    }
  } catch { /* Task navigation remains usable without storage. */ }
  if (persist && isDesktopApp()) evePersistState();
  state.task = null;
  state.detailError = "";
  state.usage = null;
  state.usageError = "";
  usageRequest = null;
  if (push && id) history.pushState(null, "", `#task=${encodeURIComponent(id)}`);
  renderList();
  renderDetail();
  if (typeof chatSelectionChanged === "function") chatSelectionChanged();
  if (id && selectedTaskTab === "overview") chatSchedule(0);
}

function openTask(id, {push = true, tab = null, reportView = true, persist = true} = {}) {
  if (!id) return;
  eveOpenWindow("tasks", null, {persist});
  selectTask(id, push, reportView, persist);
  if (tab) changeTaskTab(tab, false, persist);
  else restoreTaskPanelScroll();
  if (eveAssistantFirst() || matchMedia("(max-width: 760px)").matches && !eveDesktop.queueCollapsed) eveSetQueueCollapsed(true, persist);
  return refresh();
}

async function refreshUsage(id) {
  if (usageRequest?.id === id) return;
  const request = {id};
  usageRequest = request;
  const previousUsage = JSON.stringify(state.usage);
  const previousError = state.usageError;
  try {
    const result = await api(`/tasks/${encodeURIComponent(id)}/usage`);
    if (usageRequest !== request) return;
    // Only retain fields rendered by the panel so its snapshot stays stable between idle polls.
    const keys = ["planner_calls_claimed", "model_calls_claimed", "model_calls_with_usage", "model_calls_without_receipt",
      "model_wait_seconds", "planner_token_usage", "token_usage", "coding_calls_claimed", "coding_calls_with_usage",
      "coding_calls_without_receipt", "coding_wait_seconds", "coding_token_usage", "npu_lease_seconds",
      "settled_device_lease_seconds", "lease_count", "open_device_leases", "resource_wait_seconds", "device_worker_stage_seconds",
      "wall_seconds", "experiment_runs", "model_receipts", "engineering_metrics"];
    state.usage = Object.fromEntries(keys.map((key) => [key, result[key]]));
    state.usageError = "";
  } catch (error) {
    if (usageRequest !== request) return;
    state.usageError = error.message;
  } finally {
    if (usageRequest === request) usageRequest = null;
  }
  if (previousUsage !== JSON.stringify(state.usage) || previousError !== state.usageError) {
    const panel = taskDetail.querySelector("#task-usage");
    if (!panel) return;
    captureTaskPanel();
    const active = document.activeElement;
    const focus = panel.contains(active) ? taskFocusKey(active) : null;
    panel.replaceWith(renderWorkspaceUsage(state.usage, state.usageError));
    restoreTaskPanel();
    restoreTaskFocus(focus);
  }
}

async function refreshMetrics() {
  if (!eveIsWindowVisible("project") || metricsRequest || Date.now() - metricsUpdatedAt < metricsRefreshInterval) return;
  metricsRequest = true;
  try {
    state.metrics = await api("/metrics");
    state.metricsError = "";
  } catch (error) {
    state.metricsError = error.message;
  } finally {
    metricsUpdatedAt = Date.now();
    metricsRequest = false;
  }
  renderEngineeringOverview();
}

function observeDesktopTasks(tasks) {
  if (!desktopSession) return;
  const workspaceId = desktopSession.workspaceId;
  const previous = desktopTaskSnapshot?.workspaceId === workspaceId ? desktopTaskSnapshot.tasks : null;
  const snapshot = previous ?? new Map();
  desktopTaskSnapshot = {workspaceId, tasks: snapshot};
  const notify = previous && (document.hidden || !document.hasFocus());
  const terminalTones = {completed: "success", incomplete: "warn", failed: "error", blocked: "error"};
  for (const task of tasks) {
    const {id, status} = task;
    const attention = task.attention_count ?? 0;
    const before = previous?.get(id);
    snapshot.set(id, {status, attention});
    if (!notify) continue;
    const title = task.title || id;
    const send = (body, tone, tab = null, anchor = null) => {
      void desktopInvoke("desktop_notify", {title, body, taskId: id, tone, tab, anchor}).catch(() => {});
    };
    if (attention > (before?.attention ?? 0)) {
      const scope_key = `${id.startsWith("J-") ? "continuous_job" : "ticket"}:${id}`;
      void api(`/chat/attention?${new URLSearchParams({scope_key, limit: "1"})}`, undefined, undefined, AbortSignal.timeout(5000))
        .then(result => result.items?.[0]).catch(() => null).then(item => {
          if (desktopSession?.workspaceId === workspaceId) {
            const anchor = !item ? "task-attention" : id.startsWith("J-") ? attentionAnchor(item) : `attention-${item.attention_id}`;
            send(`${attention} 项待人工决定`, "warn", "overview", anchor);
          }
        });
    }
    if (!attention && status === "waiting_human" && status !== before?.status) {
      send(statusLabel(status), "warn", "overview", id.startsWith("J-") ? "task-detail-heading" : "task-preflight");
    }
    if (status !== before?.status && Object.hasOwn(terminalTones, status)) {
      send(statusLabel(status), terminalTones[status]);
    }
  }
}

async function refresh({background = false} = {}) {
  if (isDesktopApp() && !desktopPreferencesReady) return;
  const refreshId = ++state.refreshId;
  if (!background && eveIsWindowVisible("project")) void refreshMetrics();
  try {
    const { tasks } = await api("/tasks", undefined, undefined, AbortSignal.timeout(8000));
    if (refreshId !== state.refreshId) return;
    state.tasks = tasks;
    state.listError = "";
    state.loaded = true;
    observeDesktopTasks(tasks);
    if (desktopSession && !state.connected) {
      showDesktopConnection("online");
      if (preferenceChanges.size) void flushDesktopPreferences();
    }
    setConnection(true);
    if (background) return;
    chatTasksChanged(tasks);
    if (!eveAssistantFirst() && !selectedFromUrl() && !tasks.some(task => task.id === state.selected)) {
      selectTask(tasks[0]?.id || "", false, false);
    }
  } catch (error) {
    if (refreshId !== state.refreshId) return;
    setConnection(false);
    state.listError = error.message;
    if (desktopSession) showDesktopConnection("error", error.message);
    if (background) return;
  }
  renderList();
  chatSelectionChanged();
  if (!state.selected || !state.connected) {
    renderDetail();
    return;
  }
  const listed = state.tasks.find((task) => task.id === state.selected);
  if (listed && state.task?.id === listed.id && state.task.status === "completed" &&
      state.task.updated_at === listed.updated_at && !state.detailError) {
    renderDetail();
    if (!state.usage || state.usageError || state.usage.open_device_leases) void refreshUsage(state.selected);
    return;
  }
  try {
    const task = await api(`/tasks/${encodeURIComponent(state.selected)}`, undefined, undefined, AbortSignal.timeout(8000));
    if (refreshId !== state.refreshId) return;
    state.task = task;
    state.detailError = "";
    renderList();
    chatRefreshLiveCards();
  } catch (error) {
    if (refreshId !== state.refreshId) return;
    state.detailError = error.message;
  }
  renderDetail();
  if (state.task?.id === state.selected) void refreshUsage(state.selected);
}

function mode() {
  return fields.mode.value;
}

function workspaceGrant(name) {
  return preview?.workspace_grants?.includes(name) ?? false;
}

function syncForm() {
  const local = mode() === "local";
  const agent = mode() === "agent";
  const projectRun = local || agent;
  const evidence = mode() === "evidence";
  $("#evidence-fields").hidden = !evidence;
  $("#local-fields").hidden = !projectRun;
  $("#local-receipt-field").hidden = !local;
  $("#agent-fields").hidden = !agent;
  $("#export-field").hidden = agent;
  fields.manifest_path.disabled = !evidence;
  fields.evidence_run_id.disabled = !evidence;
  fields.candidate_manifest_path.disabled = !evidence;
  const canPair = evidence && Boolean(fields.candidate_manifest_path.value.trim());
  $("#paired-record-field").hidden = !canPair;
  fields.paired_record_path.disabled = !canPair;
  for (const name of ["project_dir", "trusted_config", "cache_eviction_bytes", "allow_local"]) fields[name].disabled = !projectRun;
  for (const name of ["agent_completion_mode", "agent_improvement", "allow_agent_model"]) {
    fields[name].disabled = !agent;
  }
  $("#approval-field").hidden = !projectRun || !preview || workspaceGrant("allow_local");
  $("#agent-model-approval-field").hidden = !agent || workspaceGrant("allow_agent_model");
  for (const name of taskModelFields) fields[name].disabled = !agent || !modelProfiles.size || formPending;
  $("#configure-task-model").disabled = formPending;
  const plannerProfile = modelProfiles.get(fields.model_profile.value) ?? plannerDefaultProfile;
  const followsPlanner = Boolean(fields.model_profile.value) || !codingDefaultProfile;
  const codingFallback = followsPlanner ? plannerProfile : codingDefaultProfile;
  const codingProfile = fields.coding_model_profile.value === "__same__" ? plannerProfile
    : modelProfiles.get(fields.coding_model_profile.value) ?? codingFallback;
  const codingDefault = fields.coding_model_profile.options[0];
  codingDefault.text = followsPlanner ? "默认 · 随规划者" : `工作台执行默认 · ${modelProfileLabel(codingDefaultProfile)}`;
  $("#model-profile-status").textContent = taskModelStatus(plannerProfile);
  $("#coding-model-profile-status").textContent = taskModelStatus(codingProfile);
  fields.agent_continue_from_ticket.disabled = !agent || formPending;
  fields.agent_all_sources.disabled = !agent || !preview || fields.agent_source.options.length < 2 || formPending;
  if (fields.agent_source.options.length < 2) fields.agent_all_sources.checked = false;
  fields.agent_source.disabled = !agent || !preview;
  $("#agent-source-field").hidden = !agent || !fields.agent_source.options.length;
  fields.manifest_path.required = evidence && !fields.evidence_run_id.value.trim();
  fields.project_dir.required = projectRun;
  $("#preview").hidden = !projectRun;
  $("#preview").disabled = formPending;
  const research = local ? preview?.research : null;
  const localAuthorized = fields.allow_local.checked || workspaceGrant("allow_local");
  const modelAuthorized = fields.allow_agent_model.checked || workspaceGrant("allow_agent_model");
  const canResearch = Boolean(research?.variants?.length && localAuthorized);
  const canGenerate = local && Boolean(preview?.research?.editable_files?.length
    || preview?.editable_files?.length);
  const autonomous = canGenerate && fields.research_autonomous.checked && !fields.candidate_receipt_path.value.trim();
  fields.research_autonomous.disabled = !canGenerate || formPending || Boolean(fields.candidate_receipt_path.value.trim());
  const autoPaired = autonomous && (research?.candidate_pairing ?? research?.paired);
  $("#experiment-pairs-field").hidden = !autoPaired;
  fields.research_pairs.disabled = !autoPaired || formPending;
  if (!autoPaired) fields.research_pairs.checked = false;
  $("#experiment-pairing-details").textContent = autoPaired?.policy === "full_case_ab_ba"
    ? `在 ${Object.keys(autoPaired.case_weights).length} 个用例上完成 ${autoPaired.pair_count} 组配对。各组加权耗时均须改善，降幅中位数须达 ${autoPaired.min_improvement_percent}%，每个用例每组回退不超过 ${autoPaired.max_regression_percent}%。`
    : autoPaired ? `全局指标初测改善后完成 ${autoPaired.pair_count} 组交替配对。每组均须更快，且降幅中位数达到 ${autoPaired.min_median_improvement_percent}% 才能采用候选。` : "";
  $("#experiment-generate").hidden = autonomous;
  $("#experiment-proposal").hidden = !canGenerate;
  $("#experiment-generate").disabled = formPending || !fields.research_file.value;
  fields.research_file.disabled = formPending;
  fields.candidate_receipt_path.disabled = formPending || !local;
  for (const button of desktopPathButtons) button.disabled = formPending || fields[button.dataset.desktopPath].disabled;
  const researching = canResearch && fields.allow_research.checked;
  $("#research-fields").hidden = !research || autonomous;
  $("#research-preview").hidden = !researching;
  const domainRanking = research?.planner === domainCostPlanner;
  const paired = researching && !domainRanking ? research.paired : null;
  $("#paired-research-field").hidden = !paired;
  $("#paired-research-details").textContent = paired
    ? `完成 ${paired.pair_count} 组交替配对。候选须每组更快且配对降幅中位数达到 ${paired.min_median_improvement_percent}%。`
    : "";
  fields.allow_research.disabled = !canResearch || formPending;
  fields.allow_paired_research.disabled = !paired || formPending;
  const integration = researching && domainRanking && preview?.integration && !(paired && fields.allow_paired_research.checked);
  if (!integration) fields.allow_integration.checked = false;
  $("#integration-field").hidden = !integration;
  fields.allow_integration.disabled = !integration || formPending;
  $("#incumbent-field").hidden = !integration || !fields.allow_integration.checked;
  fields.incumbent_ticket.disabled = !integration || !fields.allow_integration.checked || formPending;
  for (const selector of ["#ascend-sample", "#research-sample"]) $(selector).disabled = formPending;
  if (researching) renderResearchPreview(research);
  const hasManifest = Boolean(fields.manifest_path.value.trim());
  const hasRun = Boolean(fields.evidence_run_id.value.trim());
  let blocker = "";
  if (formPending) blocker = "正在处理，请稍候。";
  else if (!fields.title.value.trim() || !fields.objective.value.trim()) blocker = "请填写任务名称和目标。";
  else if (projectRun && !fields.project_dir.value.trim()) blocker = "请选择工程或填写工程目录。";
  else if (!proposalForm && projectRun && !preview) blocker = "请先核对工程的运行范围。";
  else if (!proposalForm && projectRun && !localAuthorized) blocker = "请先勾选本地执行授权。";
  else if (!proposalForm && agent && !modelAuthorized) blocker = "请先勾选模型参与授权。";
  else if (!proposalForm && agent && !fields.agent_source.value) blocker = "请选择可修改的算子源码。";
  else if (!proposalForm && local && fields.candidate_receipt_path.value.trim() && !(research?.source_candidate && researching)) {
    blocker = "请核对候选回执并开启候选研究授权。";
  } else if (evidence && hasManifest === hasRun) {
    blocker = hasManifest ? "请只保留运行清单或运行编号其中一项。" : "请填写运行清单或运行编号。";
  }
  const submit = $("#submit-task");
  submit.textContent = proposalForm ? "更新提案预览" : "提交任务";
  submit.disabled = Boolean(blocker);
  $("#create-blocker").textContent = blocker;
  for (const selector of ["#close-dialog", "#cancel-dialog"]) $(selector).disabled = formPending;
}

function resetPreview() {
  preview = null;
  fields.allow_local.checked = false;
  fields.allow_agent_model.checked = false;
  fields.agent_all_sources.checked = false;
  fields.agent_source.replaceChildren();
  fields.allow_research.checked = false;
  fields.allow_paired_research.checked = false;
  fields.allow_integration.checked = false;
  fields.research_file.replaceChildren();
  fields.research_autonomous.checked = false;
  $("#experiment-outcome").textContent = "";
  $("#approval-field").hidden = true;
  $("#local-preview").hidden = true;
  $("#local-preview").replaceChildren();
}

function clearCreationProject() {
  if (!dialog.open) return;
  ++creationRevision;
  $("#registered-project").value = "";
  for (const name of ["project_dir", "trusted_config", "cache_eviction_bytes", "candidate_receipt_path",
    "agent_continue_from_ticket", "incumbent_ticket"]) fields[name].value = "";
  resetPreview();
  showFormMessage();
  syncForm();
}

function localPayload() {
  const payload = {
    project_dir: fields.project_dir.value.trim(),
    trusted_config: fields.trusted_config.value.trim(),
  };
  if (fields.cache_eviction_bytes.value !== "") payload.cache_eviction_bytes = Number(fields.cache_eviction_bytes.value);
  if (mode() === "local") {
    if (fields.candidate_receipt_path.value.trim()) payload.candidate_receipt_path = fields.candidate_receipt_path.value.trim();
  }
  if (mode() === "agent") payload.completion_mode = fields.agent_completion_mode.value;
  return payload;
}

function cacheProtocolLabel(size) {
  return size ? `冷 L2（驱逐 ${size / 1048576} MiB）` : "热缓存（关闭驱逐）";
}

function renderResearchPreview(research) {
  const summary = node("dl", "field-pairs");
  const domainRanking = research.planner === domainCostPlanner;
  const metric = metricLabels[research.metric] ?? research.metric;
  if (domainRanking) {
    pair(summary, "初测顺序", "优先实测命中基线耗时较高输入的受信候选。");
  } else {
    pair(summary, "筛选指标", `${metric} · ${research.direction === "min" ? "越低越好" : "越高越好"}`);
  }
  const variants = node("ul", "fact-list");
  for (const { id, files, input_attributes } of research.variants) {
    const variant = node("li");
    variant.append(node("strong", null, id), " · ", node("code", null, files.join(", ")));
    if (domainRanking) variant.append(` · ${attributeSelector(input_attributes) || "未声明输入匹配条件"}`);
    variants.append(variant);
  }
  $("#research-preview").replaceChildren(summary, variants);
}

function renderPreview(data, input = {}) {
  const summary = node("dl", "field-pairs");
  pair(summary, "目标环境", targetLabel(data.target));
  pair(summary, "源码目录", data.project_dir, true);
  pair(summary, "受信配置", data.trusted_config, true);
  pair(summary, "源码 SHA-256", data.source_sha256, true);
  pair(summary, "配置 SHA-256", data.config_sha256, true);
  if (data.cache_eviction_bytes != null) pair(summary, "计时缓存", cacheProtocolLabel(data.cache_eviction_bytes));
  if (mode() === "agent") pair(summary, "任务结束方式", completionLabels[input.completion_mode]);
  const granted = {allow_local: "运行本工程版本的受信命令", allow_agent_model: "模型参与自主研发"};
  if (data.workspace_grants?.length) pair(summary, "工作台已有授权", data.workspace_grants.map(key => granted[key]).filter(Boolean));
  const commands = node("div", "command-list");
  for (const [name, argv] of Object.entries(data.commands ?? {})) {
    const command = node("div");
    command.append(node("strong", null, `${kinds[name] ?? name} · 最多 ${data.stage_timeouts[name]} 秒`));
    command.append(node("pre", null, Array.isArray(argv) ? argv.map((value) => JSON.stringify(value)).join(" ") : format(argv)));
    commands.append(command);
  }
  const container = $("#local-preview");
  container.replaceChildren(summary, commands);
  const editable = data.research?.editable_files ?? data.editable_files ?? [];
  fields.research_file.replaceChildren(...editable.map(path => new Option(path, path)));
  if (mode() === "agent") {
    const declared = editable.length ? editable : [...new Set((data.research?.variants ?? []).flatMap(variant => variant.files))];
    fields.agent_source.replaceChildren(...declared.map(path => new Option(path, path)));
    if (!declared.length) {
      container.append(node("p", "run-error", "受信配置尚未声明可改的业务源码。接入工程时请选择允许研究的文件。"));
    }
  }
  const selectedProject = sampleProjects[$("#registered-project").value];
  const cacheOverride = fields.cache_eviction_bytes.value !== "" && selectedProject?.trusted_config === data.trusted_config;
  if (["native-ascendc", "registered-source-reuse", "generated-operator"].includes(selectedProject?.adapter) && selectedProject.source_sha256 === data.source_sha256 &&
      (selectedProject.config_sha256 === data.config_sha256 || cacheOverride) && editable.length === 1) {
    fields.research_autonomous.checked = true;
  }
  const receipt = data.research?.source_candidate;
  if (receipt) {
    pair(summary, "源码候选", receipt.variant_id);
    pair(summary, "候选回执 SHA-256", receipt.sha256, true);
    const generation = receipt.provenance?.generation;
    if (generation) {
      pair(summary, "改动依据", generation.source_path + " 第 " + generation.line +
        " 行 · " + (generation.hypothesis ?? receipt.variant_id));
      if (generation.trace) pair(summary, "既有设备轨迹", generation.trace.kernel + " · " +
        generation.trace.cases.join("、") + " · " + generation.trace.run_id);
    }
    for (const change of receipt.changes ?? []) {
      container.append(node("strong", null, change.path), node("pre", null, "原文\n" + change.find + "\n\n候选\n" + change.replace));
    }
  }
  if (data.research_error) container.append(node("p", "run-error", `候选配置无法使用。${data.research_error}`));
  container.hidden = false;
  $("#approval-field").hidden = false;
}

function loadSampleProjects() {
  projectsRequest ??= fetchSampleProjects().finally(() => { projectsRequest = null; });
  return projectsRequest;
}

async function fetchSampleProjects() {
  try {
    const [{ ascend_sample, research_sample }, { projects }] = await Promise.all([session(), api("/projects")]);
    sampleProjects = { ...sampleProjects, ascend_sample, research_sample };
    registeredProjects = projects;
    $("#ascend-sample").hidden = !ascend_sample;
    $("#research-sample").hidden = !research_sample;
    $("#project-samples").hidden = !ascend_sample && !research_sample;
    const select = $("#registered-project");
    const selection = select.value;
    const options = [new Option("选择已有工程…", "")];
    for (const project of projects) {
      const key = "registered-" + project.id;
      sampleProjects[key] = project;
      const shortHash = project.source_sha256?.slice(0, 8);
      options.push(new Option(shortHash ? `${project.title} · ${shortHash}` : project.title, key));
    }
    select.replaceChildren(...options);
    if (options.some(option => option.value === selection)) select.value = selection;
    $("#registered-project-field").hidden = !projects.length;
    renderRegisteredProjects();
    chatSelectionChanged();
  } catch (error) {
    renderRegisteredProjects(error.message);
    if (dialog.open) showFormMessage(error.message);
  }
}

function modelProfileLabel(profile) {
  return `${profile.id} · ${profile.model} · ${profile.endpoint_host}`;
}

function modelCredentialStatus(profile) {
  if (profile.api_key_configured || profile.api_key_source === "saved" || profile.api_key_source === "env") return "API 凭据已配置";
  if (!profile.api_key_env && ["localhost", "127.0.0.1", "::1"].includes(profile.endpoint_host)) return "使用本机模型端点";
  return profile.api_key_env ? `服务进程缺少 API 凭据（${profile.api_key_env}）` : "缺少 API 凭据配置";
}

const taskModelFields = ["model_profile", "thinking_mode", "reasoning_effort",
  "coding_model_profile", "coding_thinking_mode", "coding_reasoning_effort"];
const thinkingModeLabels = {auto: "自动", enabled: "开启", disabled: "关闭"};
const reasoningEffortLabels = {auto: "自动", none: "无", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高"};

function taskModelStatus(profile) {
  if (!deploymentLoaded) return "正在读取模型配置…";
  return profile ? modelCredentialStatus(profile) : "请配置或选择 HTTP 模型。";
}

function roleDefaultId(catalog, role) {
  return catalog?.[`${role}_default_profile`] ?? catalog?.default_profile;
}

function renderTaskModelProfiles(catalog) {
  modelProfiles = new Map((catalog?.profiles ?? []).filter(profile =>
    profile.endpoint_host && ["openai_compatible", "anthropic"].includes(profile.protocol)
  ).map(profile => [profile.id, profile]));
  plannerDefaultProfile = modelProfiles.get(roleDefaultId(catalog, "planner"));
  codingDefaultProfile = modelProfiles.get(roleDefaultId(catalog, "coding"));

  for (const name of ["model_profile", "coding_model_profile"]) {
    const select = fields[name];
    const selected = select.value;
    if (name === "model_profile") {
      select.replaceChildren(new Option(plannerDefaultProfile
        ? `工作台规划默认 · ${modelProfileLabel(plannerDefaultProfile)}` : "工作台规划默认", ""));
    } else {
      select.replaceChildren(new Option("工作台执行默认", ""), new Option("与规划者相同", "__same__"));
    }
    for (const profile of modelProfiles.values()) select.add(new Option(modelProfileLabel(profile), profile.id));
    if ([...select.options].some(option => option.value === selected)) select.value = selected;
  }

  const summary = $("#workspace-environment");
  summary.replaceChildren();
  for (const [role, profile] of [["规划", plannerDefaultProfile], ["执行", codingDefaultProfile]]) {
    pair(summary, `${role} 默认模型`, profile
      ? `${modelProfileLabel(profile)} · ${modelCredentialStatus(profile)}`
      : catalog ? "未配置 HTTP 模型" : "配置读取失败");
  }
  pair(summary, "910C SSH 评测", remoteEvalWorker?.configured
    ? `已配置 · ${remoteEvalWorker.alias} · ${remoteEvalWorker.remote_env}`
    : remoteEvalWorker ? "未启用" : deploymentLoaded ? "配置读取失败" : "正在读取…");
  const mastSsh = $("#mast-ssh");
  if (mastSsh) {
    mastSsh.dataset.state = remoteEvalWorker?.configured ? "configured" : "idle";
    iconLabel(mastSsh, "ssh", remoteEvalWorker?.configured ? "910C SSH 已配置" : "910C SSH 未启用");
    mastSsh.title = mastSsh.textContent;
  }
  syncForm();
}

async function loadModelProfiles() {
  const revision = modelCatalogRevision;
  const catalog = await api("/model-providers").catch(() => null);
  remoteEvalWorker = catalog?.remote_eval_worker;
  deploymentLoaded = true;
  renderTaskModelProfiles((revision === modelCatalogRevision && catalog) || modelSettingsCatalog);
}

const modelProtocolLabels = {openai_compatible: "OpenAI 兼容", anthropic: "Anthropic Messages", local_cli: "本地命令行"};

function setModelSettingsStatus(message = "", isError = false) {
  const status = $("#model-settings-status");
  status.hidden = !message;
  status.textContent = message;
  status.dataset.error = String(isError);
}

function setModelListStatus(message = "", isError = false) {
  const status = $("#model-list-status");
  status.hidden = !message;
  status.textContent = message;
  status.dataset.error = String(isError);
}

function syncModelListSelection() {
  const select = $("#model-settings-model-select");
  const model = modelSettingsFields.model.value.trim();
  select.value = [...select.options].some(option => option.value === model) ? model : "__custom__";
}

function renderModelChoices(models = []) {
  const select = $("#model-settings-model-select");
  select.replaceChildren(new Option("手动填写模型名", "__custom__"));
  for (const model of new Set([...suggestedModels, ...models])) {
    if (typeof model === "string" && model && model !== "__custom__") select.add(new Option(model, model));
  }
  syncModelListSelection();
}

function matchesModelEndpoint(preset) {
  return preset.protocol === modelSettingsFields.protocol.value
    && preset.base_url?.replace(/\/+$/, "") === modelSettingsFields.base_url.value.trim().replace(/\/+$/, "");
}

function resetModelChoices() {
  const presets = selectedModelPreset && matchesModelEndpoint(selectedModelPreset)
    ? [selectedModelPreset] : (modelSettingsCatalog?.presets ?? []).filter(matchesModelEndpoint);
  suggestedModels = [...new Set(presets.flatMap(preset => preset.suggested_models ?? []))];
  renderModelChoices();
  setModelListStatus(suggestedModels.length ? `预设推荐 ${suggestedModels.length} 个模型。` : "");
}

function syncModelProtocolControls() {
  const openai = modelSettingsFields.protocol.value === "openai_compatible";
  for (const name of ["structured_output", "streaming", "thinking_param"]) modelSettingsFields[name].disabled = !openai;
  $("#model-thinking-param-field").hidden = !openai;
}

function syncModelSettingsControls() {
  const busy = modelSettingsPending || modelSettingsLoading;
  const unavailable = busy || !modelSettingsAvailable;
  for (const selector of ["#model-settings-editor", "#test-model-settings", "#save-model-settings"]) {
    $(selector).disabled = unavailable;
  }
  for (const button of modelSettingsDialog.querySelectorAll("#model-presets button, #model-settings-profiles button")) {
    button.disabled = busy;
  }
  for (const selector of ["#close-model-settings", "#cancel-model-settings"]) {
    $(selector).disabled = modelSettingsPending;
  }
}

function setModelKeyVisibility(visible) {
  const toggle = $("#toggle-model-key");
  modelSettingsFields.api_key.type = visible ? "text" : "password";
  toggle.setAttribute("aria-pressed", String(visible));
  toggle.setAttribute("aria-label", visible ? "隐藏 API Key" : "显示 API Key");
}

function fillModelSettings(profile = {}, editing = false) {
  const hasSavedKey = editing && profile.api_key_source === "saved";
  const savedKeyHint = profile.api_key_hint && profile.api_key_hint !== "已保存" ? `（${profile.api_key_hint}）` : "";
  selectedModelPreset = editing ? null : profile;
  modelSettingsForm.reset();
  modelSettingsFields.id.value = profile.id ?? "";
  modelSettingsFields.id.readOnly = editing;
  modelSettingsFields.id.setCustomValidity("");
  modelSettingsFields.protocol.value = profile.protocol ?? "openai_compatible";
  modelSettingsFields.base_url.value = profile.base_url ?? "";
  modelSettingsFields.model.value = profile.model ?? "";
  resetModelChoices();
  modelSettingsFields.thinking_mode.value = profile.thinking_mode ?? "auto";
  modelSettingsFields.reasoning_effort.value = profile.reasoning_effort ?? "auto";
  modelSettingsFields.thinking_param.value = profile.thinking_param ?? profile.capabilities?.thinking_param ?? "auto";
  modelSettingsFields.api_key_env.value = profile.api_key_env ?? "";
  modelSettingsFields.timeout_seconds.value = profile.timeout_seconds ?? 600;
  modelSettingsFields.timeout_seconds.setCustomValidity("");
  modelSettingsFields.structured_output.value = profile.structured_output ?? profile.capabilities?.structured_output ?? "auto";
  modelSettingsFields.streaming.checked = profile.streaming ?? profile.capabilities?.streaming === true;
  syncModelProtocolControls();
  modelSettingsFields.api_key.disabled = false;
  $("#toggle-model-key").disabled = false;
  setModelKeyVisibility(false);
  $("#clear-model-key-field").hidden = !hasSavedKey;
  $("#model-key-hint").textContent = hasSavedKey
    ? `已保存${savedKeyHint}。留空保留当前 Key。`
    : "可留空，然后在高级设置中填写环境变量名。";
  $("#model-settings-advanced").open = Boolean(profile.api_key_env)
    || modelSettingsFields.timeout_seconds.valueAsNumber !== 600
    || modelSettingsFields.structured_output.value !== "auto" || modelSettingsFields.streaming.checked
    || modelSettingsFields.thinking_param.value !== "auto";
  $("#model-editor-title").textContent = editing ? `编辑 ${profile.id}` : "新增模型";
  $("#new-model-profile").hidden = !editing;
  setModelSettingsStatus();
}

function modelSettingsButton(label, onClick, className = "button small secondary") {
  const button = node("button", className, label);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

function renderModelSettings(catalog) {
  modelSettingsCatalog = catalog;
  modelSettingsAvailable = true;
  modelCatalogRevision++;
  renderTaskModelProfiles(catalog);
  const presets = $("#model-presets");
  presets.replaceChildren(...catalog.presets.map(preset => modelSettingsButton(preset.label, () => {
    fillModelSettings(preset);
    modelSettingsFields.api_key.focus();
  }, "button secondary model-preset")));

  const profiles = $("#model-settings-profiles");
  profiles.replaceChildren();
  const empty = $("#model-settings-empty");
  empty.hidden = Boolean(catalog.profiles.length);
  empty.textContent = "暂无模型配置。";
  for (const profile of catalog.profiles) {
    const plannerDefault = profile.id === roleDefaultId(catalog, "planner");
    const codingDefault = profile.id === roleDefaultId(catalog, "coding");
    const item = node("li", "model-profile-card");
    const heading = node("div", "model-profile-heading");
    heading.append(node("strong", null, profile.id));
    if (plannerDefault && codingDefault) heading.append(node("span", "badge", "默认"));
    else if (plannerDefault) heading.append(node("span", "badge", "规划默认"));
    else if (codingDefault) heading.append(node("span", "badge", "执行默认"));
    if (!profile.editable) heading.append(node("span", "badge", "只读"));
    const info = node("dl", "model-profile-facts");
    pair(info, "协议", modelProtocolLabels[profile.protocol] ?? profile.protocol);
    pair(info, "模型", profile.model);
    pair(info, "域名", profile.endpoint_host ?? "—");
    const credentials = {saved: "已保存", env: "环境变量", none: "未配置"};
    const keySource = credentials[profile.api_key_source] ?? "未知";
    const hint = profile.api_key_hint ?? (profile.api_key_source === "env" ? profile.api_key_env : null);
    pair(info, "Key 来源", hint && hint !== keySource ? `${keySource} · ${hint}` : keySource);
    item.append(heading, info);
    if (profile.editable) {
      const actions = node("div", "model-profile-actions");
      if (!plannerDefault) actions.append(modelSettingsButton("设为规划默认", () => changeModelSettings("default", profile, "planner")));
      if (!codingDefault) actions.append(modelSettingsButton("设为执行默认", () => changeModelSettings("default", profile, "coding")));
      actions.append(modelSettingsButton("编辑", () => {
        fillModelSettings(profile, true);
        modelSettingsFields.base_url.focus();
      }), modelSettingsButton("删除", () => changeModelSettings("delete", profile)));
      item.append(actions);
    }
    profiles.append(item);
  }
  syncModelSettingsControls();
}

async function withModelSettingsRequest(operation, progress, failureMessage, setStatus = setModelSettingsStatus, {readOnly = false} = {}) {
  if (modelSettingsPending || modelSettingsLoading) return;
  if (readOnly) modelSettingsLoading = true;
  else modelSettingsPending = true;
  syncModelSettingsControls();
  setStatus(progress);
  try {
    await operation();
  } catch (error) {
    setStatus(error.status ? error.message : failureMessage, true);
  } finally {
    if (readOnly) modelSettingsLoading = false;
    else modelSettingsPending = false;
    syncModelSettingsControls();
  }
}

function openModelSettings() {
  const menu = $("#theme-menu");
  if (menu && !menu.hidden) {
    menu.hidden = true;
    $("#rail-theme").setAttribute("aria-expanded", "false");
  }
  modelSettingsAvailable = false;
  $("#model-presets").replaceChildren();
  $("#model-settings-profiles").replaceChildren();
  $("#model-settings-empty").hidden = true;
  fillModelSettings();
  modelSettingsDialog.showModal();
  return withModelSettingsRequest(async () => {
    const catalog = await api(modelSettingsPath);
    renderModelSettings(catalog);
    setModelSettingsStatus();
  }, "正在读取模型配置…", "无法读取模型配置，请关闭后重试。", setModelSettingsStatus, {readOnly: true});
}

function readModelSettingsForm({saving = false, fetchingModels = false} = {}) {
  const { id, protocol, base_url, model, api_key_env, timeout_seconds, structured_output, streaming,
    api_key, clear_api_key, set_default, thinking_mode, reasoning_effort, thinking_param } = modelSettingsFields;
  id.required = saving;
  model.required = !fetchingModels;
  const profileId = id.value.trim();
  const exists = modelSettingsCatalog?.profiles.some(profile => profile.id === profileId);
  id.setCustomValidity(exists && !id.readOnly ? "该配置 ID 已存在，请更换 ID 或编辑已有配置。" : "");
  timeout_seconds.setCustomValidity(timeout_seconds.valueAsNumber === 0 ? "请求超时必须大于 0 秒。" : "");
  if (!api_key_env.validity.valid || !timeout_seconds.validity.valid) $("#model-settings-advanced").open = true;
  const valid = modelSettingsForm.reportValidity();
  id.required = true;
  model.required = true;
  if (!valid) return null;
  const modelName = model.value.trim();
  const payload = {protocol: protocol.value, base_url: base_url.value.trim(),
    api_key_env: api_key_env.value.trim(), timeout_seconds: timeout_seconds.valueAsNumber,
    api_key: api_key.value, clear_api_key: clear_api_key.checked,
    thinking_mode: thinking_mode.value, reasoning_effort: reasoning_effort.value};
  if (!fetchingModels || modelName) payload.model = modelName;
  if (protocol.value === "openai_compatible") {
    payload.structured_output = structured_output.value;
    payload.streaming = streaming.checked;
    payload.thinking_param = thinking_param.value;
  }
  if (selectedModelPreset?.capabilities && matchesModelEndpoint(selectedModelPreset)) {
    payload.capabilities = selectedModelPreset.capabilities;
  }
  if (profileId) payload.id = profileId;
  if (saving) payload.set_default = set_default.checked;
  return payload;
}

function changeModelSettings(action, profile, role) {
  if (action === "delete" && !window.confirm(`删除模型配置「${profile.id}」？`)) return;
  return withModelSettingsRequest(async () => {
    const payload = role ? {profile_id: profile.id, role} : {id: profile.id};
    const catalog = await api(`${modelSettingsPath}/${action}`, payload);
    renderModelSettings(catalog);
    if (action === "delete" && modelSettingsFields.id.readOnly && modelSettingsFields.id.value === profile.id) fillModelSettings();
    const roleLabel = role === "planner" ? "规划" : "执行";
    setModelSettingsStatus(action === "delete" ? "已删除模型配置。" : `已更新${roleLabel}默认模型。`);
  }, "正在更新模型配置…", "无法更新模型配置，请重试。");
}

$("#open-model-settings")?.addEventListener("click", openModelSettings);
$("#menu-model-settings")?.addEventListener("click", openModelSettings);

{
  const path = "/extensions/skills";
  const dialog = $("#skills-dialog");
  const input = $("#skills-path");
  const install = $("#skills-install");
  const accept = $("#skills-accept-stripped");
  const previewOutput = $("#skills-preview");
  const isolationLabels = {
    windows_readonly: "轻量只读子进程（Windows Job Object）",
    linux_readonly: "只读子进程（Linux 进程组）",
    linux_landlock: "只读子进程（Linux Landlock）",
    linux_seccomp: "只读子进程（Linux seccomp）",
    linux_landlock_seccomp: "只读子进程（Linux Landlock + seccomp）",
  };
  let preview;
  let busy = false;

  function label(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  function sync() {
    input.disabled = busy;
    $("#skills-import button[type=submit]").disabled = busy;
    install.disabled = busy || !preview || preview.status === "rejected" ||
      (preview.requires_confirmation && !accept.checked);
    for (const button of $("#skills-catalog").querySelectorAll("button")) button.disabled = busy;
  }

  function status(message) {
    const target = $("#skills-status");
    target.textContent = message;
    target.hidden = !message;
  }

  function resetPreview() {
    preview = null;
    accept.checked = false;
    $("#skills-stripped-option").hidden = true;
    previewOutput.replaceChildren();
    sync();
  }

  function describeReview(review) {
    const conflicts = review.stage1_report?.conflicts?.map(item =>
      `第 ${item.line} 行 ${item.kind === "execution" ? "执行冲突" : "流程冲突"}`).join("，");
    const findings = review.stage1_report?.reason || conflicts || review.stage1_report?.findings ||
      review.stage2_report?.reason || "";
    const item = label("li", [review.target_id, review.verdict_code,
      typeof findings === "string" ? findings : JSON.stringify(findings),
      review.revoked ? "已撤销" : ""].filter(Boolean).join(" · "));
    if (review.stripped_doc_md) {
      const content = document.createElement("details");
      content.append(label("summary", "查看审查保留的正文"), label("pre", review.stripped_doc_md));
      item.appendChild(content);
    }
    return item;
  }

  async function refresh() {
    const [packages, reviews] = await Promise.all([api(path), api(path + "/reviews")]);
    $("#skills-isolation").textContent = packages.find(item => item.isolation)?.isolation.label || "";
    $("#skills-reviews").replaceChildren(...reviews.map(describeReview));
    $("#skills-catalog").replaceChildren(...packages.map(item => {
      const builtin = item.origin_kind === "builtin";
      const state = builtin ? "内置，只读" : item.revoked ? "已撤销" : item.enabled ? "已启用" : "已禁用";
      const actualIsolation = isolationLabels[item.last_isolation?.mode];
      const row = label("li", [item.package_id, item.license, state, actualIsolation].filter(Boolean).join(" · "));
      if (builtin || item.revoked) return row;
      const endpoint = path + "/" + item.tree_sha256;
      const toggle = label("button", item.enabled ? "禁用" : "启用");
      const revoke = label("button", "撤销");
      for (const button of [toggle, revoke]) {
        button.type = "button";
        button.className = "button secondary small";
      }
      toggle.addEventListener("click", () => transact(async () => {
        await api(endpoint + "/toggle", {enabled: !item.enabled});
        await refresh();
      }));
      revoke.addEventListener("click", () => {
        if (!window.confirm(`撤销 ${item.package_id} 并拦截在途调用？`)) return;
        return transact(async () => {
          await api(endpoint + "/revoke", {});
          await refresh();
        });
      });
      row.append(" ", toggle, " ", revoke);
      return row;
    }));
  }

  async function transact(operation) {
    if (busy) return;
    busy = true;
    status("正在处理…");
    sync();
    try {
      status(await operation() || "");
    } catch (error) {
      status(error.message || "工作台无法处理扩展 Skill 请求");
    } finally {
      busy = false;
      sync();
    }
  }

  $("#menu-skills")?.addEventListener("click", () => {
    $("#theme-menu").hidden = true;
    $("#rail-theme").setAttribute("aria-expanded", "false");
    resetPreview();
    dialog.showModal();
    transact(refresh);
  });
  input.addEventListener("input", resetPreview);
  accept.addEventListener("change", sync);
  $("#skills-import").addEventListener("submit", event => {
    event.preventDefault();
    return transact(async () => {
      resetPreview();
      preview = await api(path + "/install", {path: input.value.trim(), preview_only: true});
      const files = Array.isArray(preview.manifest.files)
        ? preview.manifest.files.map(file => typeof file === "string" ? file : file.path)
        : Object.keys(preview.manifest.files || {});
      const fileList = label("ul", "");
      fileList.append(...files.map(file => label("li", file)));
      const tools = label("ul", "");
      tools.append(...(preview.manifest.tools || []).map(tool => label("li", tool.tool_id + " · " + tool.capability)));
      const reviewList = label("ul", "");
      reviewList.append(...preview.reviews.map(describeReview));
      previewOutput.append(label("h3", [preview.package_id, preview.license].filter(Boolean).join(" · ")),
        fileList, tools, reviewList);
      $("#skills-stripped-option").hidden = !preview.requires_confirmation;
    });
  });
  install.addEventListener("click", () => transact(async () => {
    const result = await api(path + "/install", {path: input.value.trim(), accept_stripped: accept.checked,
      expected_tree_sha256: preview.tree_sha256});
    if (!result.installed) return "审查结果需要重新确认";
    resetPreview();
    await refresh();
    return "Skill 已安装并启用";
  }));
}

{
  const path = "/knowledge";
  const dialog = $("#knowledge-dialog");
  const content = dialog.querySelector(".form-content");
  const list = $("#knowledge-cards");
  const status = $("#knowledge-status");
  const operations = $("#knowledge-operations");
  const packList = $("#knowledge-operator-packs");
  const packStatus = $("#knowledge-packs-status");
  const editForm = $("#knowledge-edit-form");
  const editButton = $("#knowledge-edit");
  const importFile = $("#knowledge-import-file");
  const reviewLabels = {auto_published: "自动发布", human_reviewed: "人工审阅",
    needs_reverification: "待复验", superseded: "已替代"};
  const jobLabels = {queued: "排队中", running: "整理中", succeeded: "成功",
    failed: "失败", skipped_no_new_evidence: "无新增证据"};
  const applicationLabels = {consulted: "已参考", supported_here: "实测支持",
    contradicted_here: "实测反例", inconclusive: "结果未定"};
  const relationLabels = {supports: "支持", conflicts_with: "冲突", supersedes: "替代",
    derived_from: "派生自", links_to: "关联"};
  const roleLabels = {support: "支持", counterexample: "反例"};
  const applicationReasons = {build_failed: "构建失败", correctness_failed: "正确性失败",
    paired_no_gain: "配对未观察到收益", paired_accepted: "通过配对复验", champion_benchmark: "晋升冠军",
    no_conclusive_target_evidence: "目标工单暂无明确实测结论"};
  let selected;
  let cursor;
  let busy = false;
  let dreamEnabled = false;

  function message(text = "") {
    status.textContent = text;
    status.hidden = !text;
  }

  function sync() {
    for (const control of content.querySelectorAll("button, input, select, textarea")) control.disabled = busy;
    $("#knowledge-dream").disabled = busy || !dreamEnabled;
    $("#knowledge-dream-ticket").disabled = busy || !dreamEnabled;
  }

  async function transact(operation, pending = "正在读取经验记忆…") {
    if (busy) return;
    busy = true;
    sync();
    message(pending);
    try {
      message(await operation());
    } catch (error) {
      message(error.message || "工作台无法处理经验记忆请求");
    } finally {
      busy = false;
      sync();
    }
  }

  function cardPath(id) {
    return `${path}/cards/${encodeURIComponent(id)}`;
  }

  function setEditing(open) {
    editForm.hidden = !open;
    editButton.setAttribute("aria-expanded", String(open));
    editButton.textContent = open ? "取消编辑" : "编辑卡片";
    $("#knowledge-card-body").hidden = open;
  }

  function showSelection() {
    for (const button of list.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.cardId === selected?.card_id));
    }
  }

  function recordList(title, entries, describe) {
    const details = node("details", "knowledge-fold");
    const records = node("ul", "knowledge-records");
    details.append(node("summary", null, `${title}（${entries.length}）`));
    if (!entries.length) {
      details.append(node("p", "muted", "暂无记录。"));
    } else {
      for (const entry of entries) {
        const item = node("li");
        item.append(...describe(entry));
        records.append(item);
      }
      details.append(records);
    }
    return details;
  }

  function sourceLink(ticketId, evidenceId, candidateId) {
    const label = evidenceId || ticketId || "证据";
    if (!ticketId || !chatTicketPattern.test(ticketId)) return node("code", null, label);
    const link = node("a", null, label);
    link.href = `#task=${encodeURIComponent(ticketId)}`;
    link.addEventListener("click", event => {
      event.preventDefault();
      dialog.close();
      const anchors = evidenceId ? [`lineage-evidence-${evidenceId}`] : [];
      if (candidateId) anchors.push(`lineage-${candidateId}`);
      chatNavigateTask(ticketId, evidenceId || candidateId ? "lineage" : "evidence", anchors);
    });
    return link;
  }

  async function openCard(id, focus = true) {
    const card = await api(cardPath(id));
    selected = card;
    const {frontmatter: meta, head_rev: rev} = card;
    $("#knowledge-select-card").hidden = true;
    $("#knowledge-card-detail").hidden = false;
    const title = $("#knowledge-card-title");
    title.textContent = meta.title;
    $("#knowledge-card-summary").textContent = meta.summary;
    const scope = meta.scope?.operator || meta.scope?.project_id || (meta.scope?.kind === "platform" ? "平台" : "");
    const target = [meta.target?.soc || meta.target?.arch, meta.target?.cann && `CANN ${meta.target.cann}`].filter(Boolean).join(" / ");
    $("#knowledge-card-meta").textContent = [meta.concept_id, scope, target, `修订 ${rev}`,
      reviewLabels[card.review_state] ?? card.review_state, card.enabled ? "已启用" : "已禁用", "软先验"].filter(Boolean).join(" · ");
    $("#knowledge-card-body").textContent = card.body_md;
    $("#knowledge-toggle").textContent = card.enabled ? "禁用卡片" : "恢复卡片";
    setEditing(false);
    const provenance = recordList("证据溯源", card.provenance ?? [], source => [
      sourceLink(source.ticket_id, source.evidence_id, source.candidate_id),
      ` · ${roleLabels[source.role] ?? source.role} · SHA-256 `, node("code", null, source.artifact_sha256),
    ]);
    provenance.open = true;
    const stats = card.transfer_stats;
    const transferSummary = stats?.win_rate == null ? "迁移应用" :
      `迁移应用 · ${stats.supported_projects} 个支持工程 · ${stats.contradicted_projects} 个反例工程 · 胜率 ${Math.round(stats.win_rate * 100)}%`;
    const applications = recordList(transferSummary, card.experience_applications ?? card.applications ?? [], item => [
      sourceLink(item.target_ticket_id, item.target_evidence_id),
      ` · ${item.target_project_id} · 修订 ${item.rev} · ${applicationLabels[item.outcome] ?? item.outcome}`,
      item.note ? ` · ${applicationReasons[item.note] ?? item.note}` : "",
    ]);
    const relations = recordList("关联卡片", card.relations ?? [], relation => {
      const outgoing = relation.from_card === card.card_id;
      const id = outgoing ? relation.to_card : relation.from_card;
      const revision = outgoing ? relation.to_rev : relation.from_rev;
      const link = node("button", "button secondary small", id);
      link.type = "button";
      link.addEventListener("click", () => transact(() => openCard(id)));
      return [link, ` · 修订 ${revision} · ${relationLabels[relation.relation] ?? relation.relation}${outgoing ? "" : "（反向）"}`];
    });
    const revisions = recordList("修订历史", card.revisions ?? [], item => [
      `修订 ${item.rev} · ${reviewLabels[item.review_state] ?? item.review_state} · ${item.created_at}`,
    ]);
    $("#knowledge-card-records").replaceChildren(provenance, applications, relations, revisions);
    showSelection();
    if (focus) title.focus();
  }

  async function loadCards(append = false) {
    const form = $("#knowledge-filter");
    const params = new URLSearchParams(append ? form.dataset.query : undefined);
    if (append) params.set("cursor", cursor);
    else {
      for (const [key, element] of [["query", "#knowledge-query"], ["scope_kind", "#knowledge-scope"], ["enabled", "#knowledge-enabled"]]) {
        const value = $(element).value.trim();
        if (value) params.set(key, value);
      }
    }
    const result = await api(path + "/cards?" + params);
    dreamEnabled = result.features.dream;
    $("#knowledge-dream-disabled").hidden = dreamEnabled;
    $("#knowledge-map").textContent = result.memory_md || "";
    cursor = result.cursor;
    if (!append) {
      form.dataset.query = params.toString();
      list.replaceChildren();
    }
    for (const card of result.cards) {
      const item = node("li");
      const button = node("button", "knowledge-card-link", card.title);
      button.type = "button";
      button.dataset.cardId = card.card_id;
      button.addEventListener("click", () => transact(() => openCard(card.card_id)));
      button.append(node("small", "muted", [card.enabled ? "已启用" : "已禁用", card.one_line_summary].filter(Boolean).join(" · ")));
      item.append(button);
      list.append(item);
    }
    showSelection();
    $("#knowledge-empty").hidden = list.childElementCount > 0;
    $("#knowledge-more").hidden = !cursor;
    return result.status === "index_unavailable" ? "经验索引暂不可用。" : "";
  }

  async function loadJobs() {
    const {jobs, log_md: log} = await api(path + "/dream-jobs");
    $("#knowledge-jobs").replaceChildren(...jobs.map(job => {
      const usage = job.usage ?? {};
      const counts = usage.total_tokens ?? ((usage.input_tokens || 0) + (usage.output_tokens || 0));
      return node("li", null, [job.ticket_id, jobLabels[job.status] ?? job.status,
        `${counts} tokens`, job.updated_at, job.summary?.reason].filter(Boolean).join(" · "));
    }));
    if (!jobs.length) $("#knowledge-jobs").append(node("li", "muted", "暂无整理记录。"));
    $("#knowledge-log").textContent = log || "";
  }

  async function loadOperatorPacks() {
    if (packList.getAttribute("aria-busy") === "true") return;
    packList.setAttribute("aria-busy", "true");
    packStatus.textContent = "正在读取算子包…";
    try {
      const {external_root_configured: hasExternalRoot, packs, total_entries: totalEntries} = await api("/operator-packs");
      packList.replaceChildren(...packs.map(pack => {
        const item = node("li", "operator-pack-item");
        const facts = node("dl", "field-pairs");
        const source = {builtin: "内置", external: "外部"}[pack.source] ?? pack.source;
        pair(facts, "来源", source);
        pair(facts, "修订", pack.revision, true);
        pair(facts, "条目", pack.entry_count);
        pair(facts, "冲突", pack.conflict_count);
        pair(facts, "撤销", pack.revocation_count);
        pair(facts, "目标架构", pack.targets.join("、") || "未记录");
        pair(facts, "清单格式", pack.schema_version, true);
        item.append(node("strong", null, pack.pack_id), facts);
        return item;
      }));
      const counts = packs.length ? `${packs.length} 个算子包 · ${totalEntries} 条记录` : "暂无已加载的算子包";
      packStatus.textContent = `${counts} · ${hasExternalRoot ? "已配置外部包目录" : "未配置外部包目录"}`;
    } catch (error) {
      packList.replaceChildren();
      packStatus.textContent = `无法读取算子包。${error.message || ""}`;
    } finally {
      packList.setAttribute("aria-busy", "false");
    }
  }

  $("#menu-knowledge").addEventListener("click", () => {
    if (busy) return;
    $("#theme-menu").hidden = true;
    $("#rail-theme").setAttribute("aria-expanded", "false");
    selected = null;
    $("#knowledge-select-card").hidden = false;
    $("#knowledge-card-detail").hidden = true;
    setEditing(false);
    importFile.value = "";
    dialog.showModal();
    transact(async () => {
      content.hidden = true;
      const notice = await loadCards();
      content.hidden = false;
      if (operations.open) {
        void loadOperatorPacks();
        await loadJobs();
      }
      $("#knowledge-query").disabled = false;
      $("#knowledge-query").focus();
      return notice;
    });
  });
  $("#knowledge-filter").addEventListener("submit", event => {
    event.preventDefault();
    transact(() => loadCards());
  });
  $("#knowledge-more").addEventListener("click", () => transact(() => loadCards(true)));
  editButton.addEventListener("click", () => {
    if (!editForm.hidden) {
      setEditing(false);
      return;
    }
    $("#knowledge-edit-title").value = selected.frontmatter.title;
    $("#knowledge-edit-summary").value = selected.frontmatter.summary;
    $("#knowledge-edit-body").value = selected.body_md;
    setEditing(true);
    $("#knowledge-edit-title").focus();
  });
  editForm.addEventListener("submit", event => {
    event.preventDefault();
    transact(async () => {
      const frontmatter = {...selected.frontmatter, title: $("#knowledge-edit-title").value.trim(),
        summary: $("#knowledge-edit-summary").value.trim()};
      const body_md = $("#knowledge-edit-body").value;
      if (new TextEncoder().encode(body_md).length > 48 * 1024) throw new Error("Markdown 正文最多 48 KiB。");
      const {card_id, rev} = await api(cardPath(selected.card_id) + "/edit", {expected_rev: selected.head_rev, body_md, frontmatter});
      await loadCards();
      await openCard(card_id);
      return `已保存修订 ${rev}。`;
    }, "正在保存新修订…");
  });
  $("#knowledge-toggle").addEventListener("click", () => transact(async () => {
    const {card_id, enabled} = selected;
    await api(cardPath(card_id) + "/toggle", {enabled: !enabled});
    await loadCards();
    await openCard(card_id);
    return enabled ? "经验卡已禁用。" : "经验卡已恢复。";
  }));
  operations.addEventListener("toggle", () => {
    if (!operations.open || !dialog.open) return;
    void loadOperatorPacks();
    transact(loadJobs);
  });
  $("#knowledge-refresh-jobs").addEventListener("click", () => transact(loadJobs));
  $("#knowledge-refresh-packs").addEventListener("click", loadOperatorPacks);
  $("#knowledge-dream-form").addEventListener("submit", event => {
    event.preventDefault();
    transact(async () => {
      const ticketId = $("#knowledge-dream-ticket").value.trim();
      const result = await api(path + "/dream", ticketId ? {ticket_id: ticketId} : {});
      await loadJobs();
      await loadCards();
      if (selected) await openCard(selected.card_id, false);
      if (!result.jobs.length) return "暂无需要整理的新增证据。";
      return result.jobs.map(job => jobLabels[job.status] ?? job.status).join(" · ");
    }, "正在整理经验记忆…");
  });
  $("#knowledge-export").addEventListener("click", () => transact(async () => {
    const {archive_base64: archive} = await api(path + "/export", {});
    const bytes = Uint8Array.from(atob(archive), character => character.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], {type: "application/zip"}));
    const link = node("a");
    link.href = url;
    link.download = "AscendFIRst-OKF.zip";
    dialog.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    return "已生成 OKF 知识包。";
  }, "正在导出知识包…"));
  $("#knowledge-import").addEventListener("submit", event => {
    event.preventDefault();
    transact(async () => {
      const file = importFile.files[0];
      if (!file || file.size > 4 * 1024 * 1024) throw new Error("请选择 4 MiB 以内的 OKF ZIP 知识包。");
      const bytes = new Uint8Array(await file.arrayBuffer());
      const parts = [];
      for (let offset = 0; offset < bytes.length; offset += 8192) {
        parts.push(String.fromCharCode(...bytes.subarray(offset, offset + 8192)));
      }
      const result = await api(path + "/import", {format: "okf/v0.2", archive_base64: btoa(parts.join(""))});
      importFile.value = "";
      await loadCards();
      if (selected) await openCard(selected.card_id, false);
      return `已处理 ${result.cards.length} 张经验卡。`;
    }, "正在导入知识包…");
  });
}

$("#configure-task-model")?.addEventListener("click", openModelSettings);
for (const selector of ["#close-model-settings", "#cancel-model-settings"]) {
  $(selector).addEventListener("click", () => modelSettingsDialog.close());
}
modelSettingsDialog.addEventListener("cancel", event => {
  if (modelSettingsPending) event.preventDefault();
});
modelSettingsDialog.addEventListener("close", () => {
  modelSettingsFields.api_key.value = "";
  setModelKeyVisibility(false);
});
$("#new-model-profile").addEventListener("click", () => {
  fillModelSettings();
  modelSettingsFields.id.focus();
});
$("#toggle-model-key").addEventListener("click", () => setModelKeyVisibility(modelSettingsFields.api_key.type === "password"));
modelSettingsFields.clear_api_key.addEventListener("change", () => {
  const clearing = modelSettingsFields.clear_api_key.checked;
  if (clearing) modelSettingsFields.api_key.value = "";
  modelSettingsFields.api_key.disabled = clearing;
  $("#toggle-model-key").disabled = clearing;
  setModelKeyVisibility(false);
});
modelSettingsFields.protocol.addEventListener("change", syncModelProtocolControls);
$("#model-settings-model-select").addEventListener("change", event => {
  if (event.target.value === "__custom__") {
    modelSettingsFields.model.focus();
    modelSettingsFields.model.select();
  } else {
    modelSettingsFields.model.value = event.target.value;
  }
});
modelSettingsForm.addEventListener("input", event => {
  setModelSettingsStatus();
  const {name} = event.target;
  if (name === "model") syncModelListSelection();
  if (["protocol", "base_url", "id", "api_key", "api_key_env", "clear_api_key"].includes(name)) {
    resetModelChoices();
  }
});
modelSettingsForm.addEventListener("submit", event => {
  event.preventDefault();
  if (modelSettingsPending || !modelSettingsAvailable) return;
  const payload = readModelSettingsForm({saving: true});
  if (!payload) return;
  return withModelSettingsRequest(async () => {
    const catalog = await api(modelSettingsPath, payload);
    renderModelSettings(catalog);
    const profile = catalog.profiles.find(profile => profile.id === payload.id);
    if (profile?.editable) fillModelSettings(profile, true);
    else fillModelSettings();
    setModelSettingsStatus("已保存模型配置。");
  }, "正在保存模型配置…", "无法保存模型配置，请重试。");
});
$("#test-model-settings").addEventListener("click", () => {
  if (modelSettingsPending || !modelSettingsAvailable) return;
  const payload = readModelSettingsForm();
  if (!payload) return;
  return withModelSettingsRequest(async () => {
    const result = await api(`${modelSettingsPath}/test`, payload);
    if (result.ok) setModelSettingsStatus(`连接成功，用时 ${result.latency_ms} 毫秒。`);
    else setModelSettingsStatus(result.message || "连接失败，请核对模型配置后重试。", true);
  }, "正在测试连接…", "无法完成连接测试，请重试。");
});
$("#fetch-model-list").addEventListener("click", () => {
  if (modelSettingsPending || !modelSettingsAvailable) return;
  const payload = readModelSettingsForm({fetchingModels: true});
  if (!payload) return;
  setModelSettingsStatus();
  return withModelSettingsRequest(async () => {
    const result = await api(`${modelSettingsPath}/models`, payload);
    if (result.ok) {
      renderModelChoices(result.models);
      setModelListStatus(result.count ? `获取到 ${result.count} 个模型，用时 ${result.elapsed_ms} 毫秒。` : "服务返回了空模型列表，可手动填写模型名。");
    } else {
      setModelListStatus(result.message || "无法获取模型列表，可手动填写模型名。", true);
    }
  }, "正在获取模型列表…", "无法获取模型列表，请重试或手动填写模型名。", setModelListStatus);
});

function fillProjectSample(key, title, objective, taskMode = mode() === "agent" ? "agent" : "local") {
  const sample = sampleProjects[key];
  if (!sample || formPending) return;
  fields.mode.value = taskMode;
  fields.project_dir.value = sample.project_dir;
  fields.trusted_config.value = sample.trusted_config;
  fields.cache_eviction_bytes.value = "";
  fields.candidate_receipt_path.value = "";
  if (!fields.title.value.trim()) fields.title.value = title;
  if (!fields.objective.value.trim()) fields.objective.value = objective;
  syncForm();
  void previewLocal({ focusApproval: false });
}

$("#registered-project").addEventListener("change", (event) => {
  const key = event.target.value;
  const project = sampleProjects[key];
  if (project) fillProjectSample(key, project.title, "在当前设备按此工程的受信配置验证输入并记录基线。");
});

async function previewLocal({ focusApproval = true } = {}) {
  const taskMode = mode();
  if (formPending || !["agent", "local"].includes(taskMode)) return;
  if (!fields.project_dir.reportValidity()) return;
  resetPreview();
  showFormMessage();
  const input = localPayload();
  const revision = creationRevision;
  const current = () => revision === creationRevision && mode() === taskMode &&
    JSON.stringify(input) === JSON.stringify(localPayload());
  formPending = true;
  syncForm();
  try {
    const data = await api("/local-preview", taskMode === "agent" ? {...input, mode: "agent"} : input);
    if (!current()) return;
    renderPreview(data, input);
    preview = data;
    if (focusApproval && !workspaceGrant("allow_local")) fields.allow_local.focus();
  } catch (error) {
    if (current()) showFormMessage(error.message);
  } finally {
    formPending = false;
    syncForm();
  }
}

function prefillCreation({ project, proposal, title, objective, taskMode, completionMode }) {
  const draft = proposal?.draft ?? {};
  const initialMode = taskMode ?? (draft.mode || (project?.requires_agent || project?.agent_contract ? "agent" : project ? "local" : ""));
  if (initialMode) fields.mode.value = initialMode;
  const projectId = draft.project_id || project?.id;
  const recorded = project || sampleProjects["registered-" + projectId];
  const source = proposal?.preview ?? {};
  const values = {
    title: title ?? draft.title ?? recorded?.title,
    objective: objective ?? draft.objective ?? (recorded ? "在当前设备核验工程输入并记录可复核的基线证据。" : undefined),
    project_dir: recorded?.project_dir ?? draft.project_dir ?? source.project_dir,
    trusted_config: recorded?.trusted_config ?? draft.trusted_config ?? source.trusted_config,
    cache_eviction_bytes: draft.cache_eviction_bytes,
    export: draft.export,
    manifest_path: draft.manifest_path,
    evidence_run_id: draft.evidence_run_id,
    agent_continue_from_ticket: draft.continue_from_ticket,
    agent_completion_mode: completionMode ?? source.completion_mode ?? draft.completion_mode,
    agent_improvement: draft.minimum_improvement == null ? undefined : Number(draft.minimum_improvement) * 100,
  };
  for (const [name, value] of Object.entries(values)) {
    if (value != null) fields[name].value = String(value);
  }
  if (draft.model_profile && modelProfiles.has(draft.model_profile)) fields.model_profile.value = draft.model_profile;
  if (projectId) $("#registered-project").value = "registered-" + projectId;
}

function preloadDesktopIntake(path) {
  const intake = $("#project-intake");
  intake.open = true;
  intake.dispatchEvent(new CustomEvent("desktop-project-path", {detail: path}));
}

function moveProjectIntake(slot) {
  const intake = $("#project-intake");
  if (!slot || intake.parentElement === slot) return;
  slot.append(intake);
  const draftPanel = $("#operator-draft-panel");
  if (draftPanel) slot.append(draftPanel);
  intake.dispatchEvent(new Event("project-intake-context"));
}

function openAssistantIntake(path = null, forceOpen = false) {
  const main = workspaceChat.mainUi;
  if (!main || dialog.open) return;
  eveOpenWindow("assistant");
  moveProjectIntake(main.intakeSlot);
  const intake = $("#project-intake");
  if (path) preloadDesktopIntake(path);
  else intake.open = forceOpen || !intake.open;
  main.intakeButton.setAttribute("aria-expanded", String(intake.open));
  if (intake.open && !path) intake.querySelector("summary").focus({preventScroll: true});
}

function showClassicIntake(path) {
  const intakeDialog = $("#classic-intake-dialog");
  moveProjectIntake($("#classic-drop-intake-slot"));
  if (!intakeDialog.open) intakeDialog.showModal();
  preloadDesktopIntake(path);
}

async function openCreation({ project, proposal, title, objective, taskMode, completionMode } = {}) {
  if (dialog.open || formPending) return;
  const revision = ++creationRevision;
  moveProjectIntake(workspaceChat.mainUi?.intakeSlot);
  form.reset();
  proposalForm = proposal ?? null;
  submittedForm = null;
  resetPreview();
  prefillCreation({ project, proposal, title, objective, taskMode, completionMode });
  const intake = $("#project-intake");
  moveProjectIntake($("#classic-intake-slot"));
  const wasOpen = intake.open;
  if (!eveAssistantFirst()) intake.open = !project && !proposal?.draft?.project_id && (wasOpen || registeredProjects.length === 0);
  showFormMessage();
  syncForm();
  dialog.showModal();
  const current = () => dialog.open && creationRevision === revision;
  const models = loadModelProfiles().then(() => {
    const id = proposal?.draft?.model_profile;
    if (current() && id && modelProfiles.has(id) && !fields.model_profile.value) {
      fields.model_profile.value = id;
      syncForm();
    }
  });
  await loadSampleProjects();
  if (!current()) return;
  if (!eveAssistantFirst() && registeredProjects.length && !wasOpen) intake.open = false;
  const projectId = proposal?.draft?.project_id || project?.id;
  if (projectId && !$("#registered-project").value) {
    const key = "registered-" + projectId;
    const registered = sampleProjects[key];
    $("#registered-project").value = key;
    if (registered && !fields.project_dir.value.trim()) {
      fields.project_dir.value = registered.project_dir;
      fields.trusted_config.value = registered.trusted_config;
      syncForm();
    }
  }
  if (["agent", "local"].includes(mode()) && fields.project_dir.value.trim() && !preview) {
    await previewLocal({ focusApproval: false });
  }
  await models;
}

function openCreationFromUrl() {
  if (location.hash !== "#new-task") return false;
  if (isDesktopApp() && !desktopPreferencesReady) return true;
  let path;
  if (isDesktopApp()) {
    try {
      const key = "ascendfirst.desktop.intake";
      const saved = sessionStorage.getItem(key);
      sessionStorage.removeItem(key);
      const target = desktopDropTarget(JSON.parse(saved));
      if (target.kind === "project") path = target.path;
    } catch { /* Continue with the ordinary creation form if the handoff is unavailable. */ }
  }
  if (path) $("#project-intake").open = true;
  void openCreation();
  if (path && dialog.open) preloadDesktopIntake(path);
  if (dialog.open) history.replaceState(history.state, "", location.pathname + location.search);
  return true;
}

async function saveProposalDraft(proposal) {
  const value = (name) => fields[name].value.trim() || null;
  const taskMode = mode();
  const projectRun = ["agent", "local"].includes(taskMode);
  const agent = taskMode === "agent";
  const evidence = taskMode === "evidence";
  const registered = sampleProjects[$("#registered-project").value];
  const registeredBinding = projectRun && registered && registered.project_dir === value("project_dir")
    && (registered.trusted_config || null) === value("trusted_config");
  const patch = {
    title: value("title"), objective: value("objective"), mode: taskMode,
    project_id: registeredBinding ? registered.id : null,
    project_dir: projectRun && !registeredBinding ? value("project_dir") : null,
    trusted_config: projectRun && !registeredBinding ? value("trusted_config") : null,
    cache_eviction_bytes: projectRun && value("cache_eviction_bytes") != null ? Number(value("cache_eviction_bytes")) : null,
    export: agent ? "zip" : value("export"),
    model_profile: agent ? value("model_profile") : null,
    completion_mode: agent ? fields.agent_completion_mode.value : null,
    minimum_improvement: agent ? roundPercent(fields.agent_improvement.value) : null,
    continue_from_ticket: agent ? value("agent_continue_from_ticket") : null,
    manifest_path: evidence ? value("manifest_path") : null,
    evidence_run_id: evidence ? value("evidence_run_id") : null,
  };
  formPending = true;
  showFormMessage();
  syncForm();
  try {
    const result = await api(`/chat/proposals/${proposal.id}/preview`, {
      version: proposal.version, digest: proposal.digest, patch,
    });
    dialog.close();
    chatProposalUpdated(result);
  } catch (error) {
    if (error.details?.proposal) proposalForm = error.details.proposal;
    showFormMessage(error.message);
  } finally {
    formPending = false;
    syncForm();
  }
}

function roundPercent(value) {
  return Number((Number(value) / 100).toFixed(10));
}

async function submitTask(event) {
  event.preventDefault();
  if (formPending || $("#submit-task").disabled) return;
  if (proposalForm) {
    await saveProposalDraft(proposalForm);
    return;
  }
  const payload = {
    title: fields.title.value.trim(),
    objective: fields.objective.value.trim(),
    mode: mode(),
    export: fields.export.value,
  };
  const permissions = [payload.mode === "local"
    ? "按核对后的源码与配置执行一次本地基线。"
    : "复核所选运行清单及其关联证据。"];
  permissions.push(payload.export === "zip" ? "生成包含报告、源码与运行证据的本地交付。" : "生成本地交付报告。");
  payload.mandate = permissions.join("");
  if (!payload.title || !payload.objective) {
    showFormMessage("请输入任务名称和目标。");
    return;
  }
  if (payload.mode === "agent") {
    if (!preview || !(fields.allow_local.checked || workspaceGrant("allow_local"))
      || !(fields.allow_agent_model.checked || workspaceGrant("allow_agent_model")) || !fields.agent_source.value) return;
    Object.assign(payload, {
      ...localPayload(),
      project_dir: preview.project_dir,
      trusted_config: preview.trusted_config,
      source_sha256: preview.source_sha256,
      config_sha256: preview.config_sha256,
      source_file: fields.agent_source.value,
      minimum_improvement: roundPercent(fields.agent_improvement.value),
      export: "zip",
    });
    if (!workspaceGrant("allow_local")) payload.allow_local = true;
    if (!workspaceGrant("allow_agent_model")) payload.allow_agent_model = true;
    for (const name of taskModelFields) {
      if (fields[name].value) payload[name] = fields[name].value;
    }
    payload.coding_adapter = "native";
    if (fields.agent_continue_from_ticket.value.trim()) {
      payload.continue_from_ticket = fields.agent_continue_from_ticket.value.trim();
    }
    if (fields.agent_all_sources.checked) payload.source_files = [...fields.agent_source.options].map(option => option.value);
    const editable = payload.source_files ?? [payload.source_file];
    const editableNames = editable.join("、");
    const editableScope = editableNames.length <= 240 ? `可改文件为 ${editableNames}。` : `可改范围为任务所列 ${editable.length} 份业务源码。`;
    const planner = payload.model_profile ?? "工作台默认模型";
    const coding = payload.coding_model_profile === "__same__" || (!payload.coding_model_profile && payload.model_profile)
      ? "与规划者相同" : payload.coding_model_profile ?? "工作台默认模型";
    payload.mandate = `授权规划者（${planner}）使用选定工程获准读取的源码、测试契约、公开资料和本工单实验反馈进行自主研究。`
      + "授权模型规划实验顺序和依证据安排阶段交付。"
      + `允许执行者（${coding}）通过原生编程引擎根据编码任务、可编辑源码和筛选后的反馈编写候选。`
      + editableScope;

  } else if (payload.mode === "local") {
    if (!preview || !(fields.allow_local.checked || workspaceGrant("allow_local"))) return;
    Object.assign(payload, localPayload(), {
      source_sha256: preview.source_sha256, config_sha256: preview.config_sha256,
    });
    if (!workspaceGrant("allow_local")) payload.allow_local = true;
    if (fields.research_autonomous.checked && !fields.research_autonomous.disabled) {
      payload.allow_research = true;
      payload.research_planner = "operator-research";
      payload.research_source_file = fields.research_file.value;
      if (fields.research_pairs.checked && !fields.research_pairs.disabled) {
        payload.allow_paired_research = true;
        const protocol = preview.research.candidate_pairing ?? preview.research.paired;
        payload.mandate += `按工程声明额外授权 ${protocol.pair_count} 组配对复验。`;
      }
      payload.mandate += "基线核验后，在选定文件内按证据生成并隔离验证候选。";
    } else if (preview.research && fields.allow_research.checked) {
      payload.allow_research = true;
      if (preview.research.source_candidate) {
        payload.candidate_receipt_sha256 = preview.research.source_candidate.sha256;
        payload.mandate += "按已核对的源码候选回执运行实验。";
      }
      if (!fields.allow_integration.disabled && fields.allow_integration.checked) {
        payload.allow_integration = true;
        if (fields.incumbent_ticket.value.trim()) payload.integration_incumbent_ticket_id = fields.incumbent_ticket.value.trim();
        payload.mandate += "允许整合候选，并在完整输入集复验整合源码。";
      }
      const domainRanking = preview.research.planner === domainCostPlanner;
      payload.mandate += domainRanking
        ? "按输入属性匹配本次基线逐例实测，确定受信候选的初测顺序。"
        : "初测受信候选，在需要时独立复测入选候选与基线。";
      if (!domainRanking && preview.research.paired && fields.allow_paired_research.checked) {
        payload.allow_paired_research = true;
        payload.mandate += `达到复测门槛后，允许本地完成 ${preview.research.paired.pair_count} 组配对计时。`;
      }
    }
  } else {
    if (fields.evidence_run_id.value.trim()) payload.evidence_run_id = fields.evidence_run_id.value.trim();
    else payload.manifest_path = fields.manifest_path.value.trim();
    const candidate = fields.candidate_manifest_path.value.trim();
    if (candidate) {
      payload.candidate_manifest_path = candidate;
      payload.mandate += "复核候选运行清单，并按现有证据对比基线。";
      const pairedRecord = fields.paired_record_path.value.trim();
      if (pairedRecord) {
        payload.paired_record_path = pairedRecord;
        payload.mandate += "核验已有配对实测记录，按其支持的结论选择交付版本。";
      }
    }
  }
  formPending = true;
  showFormMessage();
  syncForm();
  try {
    const formText = JSON.stringify(payload);
    if (!submittedForm || submittedForm.text !== formText) {
      submittedForm = {text: formText, key: crypto.randomUUID().replaceAll("-", "")};
    }
    const task = await api("/tasks", payload, submittedForm.key);
    chatSchedule(0);
    showConsoleView("workbench");
    selectTask(task.id, true, false);
    state.task = task;
    state.filter = "all";
    renderFilters();
    dialog.close();
    showNotice("任务已提交。");
    renderDetail();
    await refresh();
  } catch (error) {
    showFormMessage(error.message);
  } finally {
    formPending = false;
    syncForm();
  }
}

async function runDemo() {
  const button = $("#demo");
  if (button.disabled) return;
  button.disabled = true;
  showNotice();
  try {
    const task = await api("/demo", {});
    chatSchedule(0);
    showConsoleView("workbench");
    selectTask(task.id, true, false);
    state.task = task;
    state.filter = "all";
    renderFilters();
    renderDetail();
    showNotice("示例任务已打开。");
    await refresh();
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function requestAmendText(title) {
  const modal = $("#research-instruction-dialog");
  const field = $("#research-instruction");
  $("#research-instruction-title").textContent = title;
  field.value = "";
  modal.returnValue = "";
  return new Promise(resolve => {
    modal.addEventListener("close", () => resolve(modal.returnValue === "save" ? field.value.trim() : ""), {once: true});
    modal.showModal();
  });
}

async function changeStatus(action, {attentionId, attentionDecision, retryTarget} = {}) {
  if (!state.task || state.task.read_only || state.pendingAction) return;
  const id = state.task.id;
  if (action === "cancel" && !state.task.continuous && !window.confirm("取消这项任务并停止后续步骤？已有运行记录将保留。")) return;
  if (action === "retry") {
    if (!retryTarget) return;
    if (state.task.status === "blocked" && !window.confirm("请先确认上次启动的进程和子任务均已停止。确认后按原授权重试当前步骤。")) return;
  }
  const directive = action.startsWith("amend-") ? action.slice(6) : null;
  const payload = directive ? {action: directive, expected_version: state.task.mandate.version}
    : action === "retry" ? {expected_retry_target: retryTarget} : {};
  if (directive?.startsWith("approve_preflight-")) {
    payload.action = "approve_preflight";
    payload.inputs = {[directive.slice("approve_preflight-".length)]: true};
  }
  if (directive === "note") {
    const note = await requestAmendText("记录任务备注");
    if (!note || state.task?.id !== id) return;
    payload.note = note;
  }
  if (["update_objective", "add_constraint", "suggest_research"].includes(directive)) {
    const text = await requestAmendText(amendmentLabels[directive]);
    if (!text || state.task?.id !== id) return;
    payload.text = text;
  }
  if (directive === "update_preferences") {
    const detail = await requestAmendText("报告展示偏好（例如简要说明、展示详细技术证据）");
    if (!detail || state.task?.id !== id) return;
    payload.user_preferences = {report_detail: detail};
  }
  if (directive === "resolve_attention") {
    payload.attention_id = attentionId;
    payload.decision = attentionDecision;
  }
  state.pendingAction = action;
  showNotice();
  renderDetail();
  try {
    const task = await api(`/tasks/${encodeURIComponent(id)}/${directive ? "amend" : action}`, payload);
    chatSchedule(0);
    if (state.selected === id) state.task = task;
    if (directive === "finish_with_evidence") showNotice("已收紧授权。当前运行可以结算，后续只处理交付所需的基线和证据。");
    else if (directive === "resolve_attention") showNotice(attentionDecision === "retain_baseline"
      ? "已记录保留基线的决定。" : "待处理事项已解决。");
    else if (directive) showNotice("任务指令已记录。");
    await refresh();
  } catch (error) {
    showNotice(error.message, true);
    if (directive || (action === "retry" && error.status === 409)) await refresh();
  } finally {
    state.pendingAction = "";
    renderDetail();
  }
}

function renderFilters() {
  for (const button of $("#filters").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.filter === state.filter));
  }
  renderList();
}

$("#demo").addEventListener("click", runDemo);
$(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  eveOpenWindow("tasks");
  taskDetail.focus();
});
$("#open-create").addEventListener("click", () => void openCreation());
$("#toggle-task-queue")?.addEventListener("click", () => eveSetQueueCollapsed(
  !(eveAssistantFirst() ? assistantPilot.queueCollapsed : eveDesktop.queueCollapsed)));
$("#ascend-sample").addEventListener("click", () => fillProjectSample("ascend_sample", "核验昇腾运行样例",
  "构建并运行 CANN ACLNN 向量加法，核对实际设备、正确性和计时。", "local"));
$("#research-sample").addEventListener("click", () => fillProjectSample("research_sample", "研究 CPU 向量加法候选",
  "验证向量加法的正确性，研究可降低时延的实现并保留运行工件。"));
for (const selector of ["#close-dialog", "#cancel-dialog"]) {
  $(selector).addEventListener("click", () => dialog.close());
}
dialog.addEventListener("cancel", (event) => {
  if (formPending) event.preventDefault();
});
$("#classic-intake-close").addEventListener("click", () => $("#classic-intake-dialog").close());
$("#classic-intake-dialog").addEventListener("close", () => {
  if (!dialog.open) moveProjectIntake($("#classic-intake-slot"));
});
dialog.addEventListener("close", () => {
  if (eveAssistantFirst()) moveProjectIntake(workspaceChat.mainUi?.intakeSlot);
});
dialog.addEventListener("close", () => {
  ++creationRevision;
  proposalForm = null;
  if (eveIsWindowVisible("project")) void loadSampleProjects();
});
form.addEventListener("input", (event) => {
  if (["mode", "project_dir", "trusted_config", "cache_eviction_bytes"].includes(event.target.name)) fields.candidate_receipt_path.value = "";
  if (["mode", "project_dir", "trusted_config", "cache_eviction_bytes", "candidate_receipt_path", "agent_completion_mode"].includes(event.target.name)) {
    resetPreview();
    showFormMessage();
  }
  if (event.target.name === "allow_local" && !fields.allow_local.checked) fields.allow_research.checked = false;
  if (!fields.allow_research.checked) fields.allow_paired_research.checked = false;
  syncForm();
});
form.addEventListener("submit", submitTask);
$("#preview").addEventListener("click", previewLocal);
$("#experiment-generate").addEventListener("click", async () => {
  if (formPending || !preview) return;
  const start = preview;
  const request = {...localPayload(),
    source_sha256: start.source_sha256, config_sha256: start.config_sha256, source_file: fields.research_file.value};
  formPending = true;
  syncForm();
  $("#experiment-outcome").textContent = "正在本地匹配源码并核验改动范围…";
  try {
    const result = await api("/experiment-proposal", request);
    if (preview !== start || mode() !== "local") return;
    if (result.status !== "proposed") {
      $("#experiment-outcome").textContent = result.reason;
      return;
    }
    fields.candidate_receipt_path.value = result.candidate_receipt_path;
    resetPreview();
    const input = localPayload();
    const data = await api("/local-preview", input);
    if (mode() !== "local" || JSON.stringify(input) !== JSON.stringify(localPayload())) return;
    if (data.research?.source_candidate?.sha256 !== result.candidate_receipt_sha256) {
      throw new Error(data.research_error ?? "候选回执与生成时的指纹不一致");
    }
    renderPreview(data);
    preview = data;
    $("#experiment-outcome").textContent = request.source_file + " 第 " + result.line + " 行已生成实验。请核对改动并授权研究。";
  } catch (error) { showFormMessage(error.message); }
  finally { formPending = false; syncForm(); }
});
$("#filters").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-filter]");
  if (button) {
    state.filter = button.dataset.filter;
    renderFilters();
  }
});
taskList.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-task-id]");
  if (button) {
    showNotice();
    void openTask(button.dataset.taskId);
  }
});
taskDetail.addEventListener("click", (event) => {
  const marker = event.target.closest("button[data-attention-target]");
  if (marker) {
    const id = marker.dataset.attentionTarget;
    if (selectedTaskTab !== "overview") changeTaskTab("overview");
    document.getElementById(`attention-${id}`)?.focus();
    return;
  }
  const button = event.target.closest("button[data-action]");
  if (button) void changeStatus(button.dataset.action, button.dataset);
});
window.addEventListener("hashchange", () => {
  if (openCreationFromUrl()) return;
  const target = taskTargetFromUrl();
  if (target) void openTaskTarget(target, {push: false});
  else if (eveAssistantFirst() && assistantPilot.drawer?.id === "tasks") closePilotDrawer();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && (!isDesktopApp() || desktopSession)) refresh();
});

function schedulePolling() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, eventStreamOpen && state.connected ? 15000 : 2000);
}

async function poll() {
  pollTimer = 0;
  if (!polling && (!document.hidden || desktopSession)) {
    polling = true;
    try { await refresh({background: document.hidden}); }
    finally { polling = false; }
  }
  if (!pollTimer) schedulePolling();
}

function scheduleEventTaskRefresh() {
  eventTasksChanged = true;
  if (eventTaskTimer || eventTasksRefreshing) return;
  eventTaskTimer = setTimeout(async () => {
    eventTaskTimer = 0;
    eventTasksChanged = false;
    eventTasksRefreshing = true;
    try { await refresh({background: document.hidden}); }
    finally {
      eventTasksRefreshing = false;
      if (eventTasksChanged) scheduleEventTaskRefresh();
    }
  }, 120);
}

function stopEventStream() {
  eventStream?.close();
  eventStream = null;
  eventStreamOpen = false;
  clearTimeout(eventRetryTimer);
  clearTimeout(eventTaskTimer);
  eventRetryTimer = 0;
  eventTaskTimer = 0;
  eventTasksChanged = false;
  schedulePolling();
}

function retryEventStream() {
  eventRetryTimer = setTimeout(() => {
    eventRetryTimer = 0;
    startEventStream();
  }, eventRetryDelay);
  eventRetryDelay = Math.min(eventRetryDelay * 2, 15000);
}

function startEventStream() {
  if (eventStream || eventRetryTimer || typeof EventSource !== "function" || (isDesktopApp() && !desktopPreferencesReady)) return;
  let source;
  try { source = new EventSource(apiUrl("/api/events")); }
  catch {
    retryEventStream();
    return;
  }
  eventStream = source;
  source.onopen = () => {
    if (eventStream !== source) return;
    eventStreamOpen = true;
    eventRetryDelay = 1000;
    schedulePolling();
    scheduleEventTaskRefresh();
    chatSchedule(0);
    scheduleDesktopUiSync();
    if (eveAssistantFirst()) schedulePilotRefresh();
  };
  source.onmessage = ({data}) => {
    if (eventStream !== source) return;
    let event;
    try { event = JSON.parse(data); }
    catch { return; }
    switch (event?.kind) {
      case "tasks": scheduleEventTaskRefresh(); break;
      case "chat": chatSchedule(0); break;
      case "ui": scheduleDesktopUiSync(); break;
    }
  };
  source.onerror = () => {
    if (eventStream !== source) return;
    const wasOpen = eventStreamOpen;
    source.close();
    eventStream = null;
    eventStreamOpen = false;
    if (wasOpen) {
      schedulePolling();
      chatSchedule(0);
    }
    retryEventStream();
  };
}

function restartEventStream() {
  stopEventStream();
  eventRetryDelay = 1000;
  startEventStream();
}

const workspaceChat = {
  scopes: new Map(), scope: "", topic: null, settings: null, episodes: [],
  mainUi: null, threadUi: null, activeThread: "", memoryOpen: false,
  timer: null, polling: false, refreshPending: false, settingBusy: false,
  retiredProposals: new Set(),
  liveTickets: new Map(), taskSnapshots: new Map(), milestones: new Map(), digest: null,
  decisionsSummary: null, activeDecisions: [], decisionAlerts: [], focusBoundary: null,
  memory: {records: [], plannerRecords: [], pinned: null, hasMore: false, loading: false, loaded: false, error: "", busy: new Set(), retracted: new Set()},
};
const chatScopePattern = /^(?:ticket:[TJ]-[0-9a-f]{16}|project:[A-Za-z0-9][A-Za-z0-9_.-]{0,79}|ep:[0-9a-f]{16})$/;
const chatDraftScopePattern = /^draft:[A-Za-z0-9_-]{4,48}$/;
const chatEpisodePattern = /^ep:[0-9a-f]{16}$/;
const chatTicketPattern = /^[TJ]-[0-9a-f]{16}$/;
function chatIsDraftScope(key) {
  return chatDraftScopePattern.test(key || "");
}
const chatSyncableStatuses = new Set(["queued", "running", "waiting_resource", "paused"]);
const chatDateFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "long", day: "numeric",
});
const chatClockFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", hour12: false,
});
const chatTimestampFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "medium", timeStyle: "medium", hour12: false,
});
const chatAssistantName = "AscendFIRst 助手";
const chatActions = {
  ...amendmentLabels, create_task: "创建任务", pause: "暂停任务", resume: "恢复任务", retry: "重试任务",
  cancel: "取消任务", stop_continuous: "停止持续研究", preserve_interface: "保留接口",
  verify: "补充验证", verify_mechanism: "验证机制", verify_variant: "验证变体",
  approve_preflight_local: "授予本地执行权限", approve_preflight_model: "授予模型权限", resolve_attention: "处理待决事项",
};
const chatGrantLabels = {
  allow_local: "允许在该工程本地执行构建及验证", allow_agent_model: "允许本任务使用模型开展自主研发",
};
const chatDraftLabels = {
  mode: "模式", title: "标题", objective: "目标", mandate: "任务授权", project_id: "登记工程",
  project_dir: "工程路径", trusted_config: "受信配置", source_sha256: "源码指纹", config_sha256: "配置指纹",
  original_config_sha256: "原始配置指纹", manifest_sha256: "清单指纹",
  manifest_path: "运行清单", model_profile: "规划模型",
  total_timeout_seconds: "总时限（秒）", cache_eviction_bytes: "缓存驱逐（字节）", cache_state: "缓存状态",
  minimum_improvement: "最低改善比例", continue_from_ticket: "继承来源", evidence_run_id: "运行证据",
  research_source_file: "研究源码", attention_id: "待决事项", decision: "决定", text: "内容", export: "导出",
};
const chatModeLabels = {local: "本地验证", agent: "自主研发", evidence: "证据复核"};
const chatProposalCore = ["mode", "project_id", "model_profile",
  "minimum_improvement", "continue_from_ticket", "decision"];

function chatScope(key) {
  if (!workspaceChat.scopes.has(key)) {
    workspaceChat.scopes.set(key, {
      key, title: "", messages: new Map(), proposals: new Map(), grants: new Map(), expandedMessages: new Set(),
      draft: "", draftVersion: 0, reply: null, actionScope: null, scroll: null, cursor: 0, oldestHistoryId: null,
      hasHistory: false, episode: null, citedRefs: [], stages: new Map(),
      loaded: false, reading: false, historyPending: false, sending: false, retry: null, feedback: "", error: "",
      proposalBusy: new Set(), proposalErrors: new Map(), proposalEdits: new Map(), sentDrafts: new Map(),
    });
  }
  return workspaceChat.scopes.get(key);
}

function chatButton(label, action, className = "button secondary small") {
  const button = node("button", className, label);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function chatRequestKey() {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function chatCanonicalScopeKey(key) {
  if (!key) return "";
  if (chatEpisodePattern.test(key)) {
    const match = workspaceChat.episodes.find(item => item.id === key || item.scope_key === key);
    if (match?.scope_key) return match.scope_key;
  }
  return key;
}

function chatAllEpisodes() {
  const byId = new Map();
  for (const episode of workspaceChat.episodes) {
    const id = chatEpisodeIdentity(episode) ?? episode.scope_key;
    if (id) byId.set(id, {...byId.get(id), ...episode});
  }
  return [...byId.values()];
}

function chatStoreEpisode(episode) {
  if (!episode || !chatScopePattern.test(episode.scope_key)) return;
  const chat = workspaceChat;
  const scope = chatScope(episode.scope_key);
  const previous = scope.episode;
  if (previous && (episode.revision < previous.revision
      || episode.revision === previous.revision && episode.updated_at < previous.updated_at)) return;
  const sameRevision = episode.revision === previous?.revision;
  scope.episode = {...(sameRevision ? previous : {}), ...episode};
  if (episode.id && episode.scope_key !== episode.id && chat.activeThread === episode.id) {
    chat.activeThread = episode.scope_key;
  }
  const {draft, chunks, ...listItem} = scope.episode;
  const index = chat.episodes.findIndex(item => item.id === listItem.id);
  if (index < 0) chat.episodes.unshift(listItem);
  else chat.episodes[index] = listItem;
  chat.episodes.sort((left, right) => (right.updated_at || "").localeCompare(left.updated_at || ""));
}

async function chatOpenEpisodeById(id) {
  if (!chatEpisodePattern.test(id)) return;
  try {
    let episode = workspaceChat.episodes.find(item => item.id === id);
    if (!episode) {
      const result = await api(`/chat/episodes?${new URLSearchParams({episode_id: id})}`);
      episode = result.episode;
      chatStoreEpisode(episode);
    }
    if (episode) openChatScope(episode.scope_key, episode.title);
  } catch (error) {
    chatScope("").feedback = error.message;
    chatRenderComposer(workspaceChat.mainUi);
  }
}

function chatViewScope(view) {
  if (!view || view.kind === "main") return chatScope("");
  return workspaceChat.activeThread ? chatScope(workspaceChat.activeThread) : null;
}

function chatThreadCurrent() {
  return workspaceChat.activeThread ? chatScope(workspaceChat.activeThread) : null;
}

function chatViewVisible(view) {
  if (!view || document.hidden) return false;
  if (view.kind === "main") return eveIsWindowVisible("assistant");
  return Boolean(eveIsWindowVisible("thread") && workspaceChat.activeThread);
}

function chatVisible() {
  return chatViewVisible(workspaceChat.mainUi) || chatViewVisible(workspaceChat.threadUi);
}

function chatSaveScroll(view = null) {
  const views = view ? [view] : [workspaceChat.mainUi, workspaceChat.threadUi];
  for (const target of views) {
    if (!chatViewVisible(target)) continue;
    const scope = chatViewScope(target);
    if (!scope) continue;
    const {scrollTop, scrollHeight, clientHeight} = target.stream;
    if (scrollHeight - clientHeight - scrollTop < 28) {
      scope.scroll = null;
      continue;
    }
    const top = target.stream.getBoundingClientRect().top;
    const anchor = [...target.stream.children].find(item => item.id && item.getBoundingClientRect().bottom > top);
    scope.scroll = {scrollTop, id: anchor?.id, offset: anchor ? anchor.getBoundingClientRect().top - top : 0};
  }
}

function chatRestoreScroll(view = null) {
  const views = view ? [view] : [workspaceChat.mainUi, workspaceChat.threadUi];
  for (const target of views) {
    if (!chatViewVisible(target)) continue;
    const scope = chatViewScope(target);
    if (!scope) continue;
    const saved = scope.scroll;
    const anchor = saved?.id ? target.stream.querySelector(`[id="${CSS.escape(saved.id)}"]`) : null;
    if (anchor) {
      const offset = anchor.getBoundingClientRect().top - target.stream.getBoundingClientRect().top;
      target.stream.scrollTop += offset - saved.offset;
    } else {
      target.stream.scrollTop = saved?.scrollTop ?? target.stream.scrollHeight;
    }
  }
}

function syncAssistantToggles() {
  const open = eveIsWindowVisible("assistant");
  $("#assistant-toggle")?.setAttribute("aria-expanded", String(open));
}

function openChatScope(scope = "", title = "") {
  if (!workspaceChat.mainUi) return;
  if (!scope) {
    eveOpenWindow("assistant");
    chatRender(true);
    chatRestoreScroll(workspaceChat.mainUi);
    chatSchedule(0);
    return;
  }
  const isDraft = chatIsDraftScope(scope);
  if (!isDraft && !chatScopePattern.test(scope)) return;
  const canonical = isDraft ? scope : chatCanonicalScopeKey(scope);
  const chat = workspaceChat;
  if (chat.activeThread && chat.activeThread !== canonical) {
    chatSaveScroll(chat.threadUi);
    if (chatIsDraftScope(chat.activeThread) && !chatScope(chat.activeThread).draft.trim()) {
      chat.scopes.delete(chat.activeThread);
    }
  }
  chat.activeThread = canonical;
  const target = chatScope(canonical);
  if (title && !target.title) target.title = title;
  if (isDraft) target.loaded = true;
  eveOpenWindow("thread");
  chatRender(true);
  chatRestoreScroll(chat.threadUi);
  chatSchedule(0);
  if (isDraft || !target.messages.size) chat.threadUi?.input?.focus({preventScroll: true});
}

function chatSelectionChanged() {
  if (workspaceChat.mainUi) chatRenderContext();
}

function liveTicketState(id) {
  const listed = workspaceChat.liveTickets.get(id);
  const detail = state.task?.id === id ? state.task : null;
  const latest = detail && (!listed || Date.parse(detail.updated_at) >= Date.parse(listed.updated_at)) ? detail : listed;
  if (!latest) return null;
  const briefing = latest.ticket_briefing ?? listed?.ticket_briefing;
  return {
    status: latest.status ?? briefing?.status,
    progress: latest.progress ?? briefing?.progress,
    progress_kind: latest.progress_kind ?? briefing?.progress_kind,
    research_progress: latest.research_progress ?? briefing?.research_progress,
    attention: latest.attention_count ?? briefing?.attention_count,
    stage: latest.research_state?.current ?? briefing?.stage,
    updated_at: latest.updated_at ?? briefing?.updated_at,
    project_id: briefing?.project_id ?? latest.project_id ?? detail?.mandate?.input?.project_id,
    hasDelivery: latest.research_progress?.deliveries?.has_delivery ?? latest.ticket_briefing?.has_delivery
      ?? (latest === detail ? Boolean(detail.delivery) : briefing?.has_delivery),
  };
}

function chatRefreshLiveCards() {
  if (!chatVisible()) return;
  chatSaveScroll();
  if (chatViewVisible(workspaceChat.mainUi)) chatRenderStream(workspaceChat.mainUi);
  if (chatViewVisible(workspaceChat.threadUi)) chatRenderStream(workspaceChat.threadUi);
  chatRestoreScroll();
}

function chatTasksChanged(tasks) {
  const chat = workspaceChat;
  chat.liveTickets = new Map(tasks.map(task => [task.id, task]));
  const terminal = new Set(["completed", "succeeded", "failed", "incomplete", "cancelled", "stopped"]);
  for (const task of tasks) {
    const status = task.continuous_phase ?? task.status;
    const attention = task.attention_count ?? 0;
    const previous = chat.taskSnapshots.get(task.id);
    chat.taskSnapshots.set(task.id, {status, attention});
    const observed = task.updated_at ?? task.created_at;
    if (terminal.has(status) && previous && previous.status !== status) {
      chat.milestones.set(`${task.id}:status`, {task, observed, label: statuses[status] ?? status});
    }
    if (attention > 0 && attention !== previous?.attention) {
      chat.milestones.set(`${task.id}:attention`, {task, observed, label: `${attention} 项待决事项`, attention: true});
    } else if (previous?.attention && attention === 0) {
      chat.milestones.delete(`${task.id}:attention`);
    }
  }
  if (chat.mainUi && chatVisible()) {
    chatRenderContext();
    chatRefreshLiveCards();
  }
  if (eveAssistantFirst()) {
    const signature = JSON.stringify(tasks.map(task => [task.id, task.updated_at, task.status, task.attention_count,
      task.continuous_live?.active_ticket_id, task.continuous_live?.round, task.research_progress?.summary_line]));
    if (signature !== assistantPilot.tasksSignature) {
      assistantPilot.tasksSignature = signature;
      renderPilotDock();
      schedulePilotRefresh();
    }
  }
}

function chatPath(path, scope, query = {}) {
  const params = new URLSearchParams(query);
  if (scope.key) params.set("scope_key", scope.key);
  return `${path}${params.size ? "?" + params : ""}`;
}

function chatAcceptTopic(result) {
  const chat = workspaceChat;
  const previousId = chat.topic;
  const id = result.session?.topic_id;
  if (id == null || (chat.topic != null && id < chat.topic)) return false;
  if (chat.topic != null && id > chat.topic) {
    chat.retiredProposals.clear();
    for (const scope of chat.scopes.values()) {
      scope.messages.clear();
      scope.proposals.clear();
      scope.grants.clear();
      scope.expandedMessages.clear();
      scope.proposalErrors.clear();
      scope.stages.clear();
      Object.assign(scope, {loaded: false, cursor: 0, oldestHistoryId: null, hasHistory: false, reply: null, citedRefs: [],
        episode: null, episodeEditor: null, episodeBusy: "", episodeError: "", foldSelection: null,
        scroll: null, retry: null, error: ""});
    }
    chat.episodes = [];
    chat.activeThread = "";
    chat.focusBoundary = null;
    chat.digest = null;
    chat.decisionsSummary = null;
    chat.activeDecisions = [];
    chat.decisionAlerts = [];
    Object.assign(chat.memory, {loaded: false, records: [], plannerRecords: [], pinned: null, hasMore: false});
    chat.memory.retracted.clear();
    if (eveDesktop.ready) eveCloseWindow("thread", true);
  }
  chat.topic = id;
  if (id !== previousId && eveAssistantFirst()) schedulePilotRefresh();
  return true;
}

function chatMerge(result, scope, kind = "write") {
  const chat = workspaceChat;
  const previousTopic = chat.topic;
  if (!chatAcceptTopic(result)) return false;
  if (result.settings && (result.cursor ?? 0) >= (chat.settingsCursor ?? 0)) {
    chat.settings = result.settings;
    chat.settingsCursor = result.cursor ?? 0;
  }
  if (result.episode) chatStoreEpisode(result.episode);
  if (!scope.key && (result.cursor ?? 0) >= (chat.topicsCursor ?? 0)) {
    for (const episode of result.episodes ?? []) chatStoreEpisode(episode);
    if (Object.hasOwn(result, "digest")) chat.digest = result.digest;
    if (result.decisions_summary) chat.decisionsSummary = result.decisions_summary;
    if (Array.isArray(result.active_decisions)) chat.activeDecisions = result.active_decisions;
    if (Array.isArray(result.decision_alerts)) chat.decisionAlerts = result.decision_alerts;
    if (Object.hasOwn(result, "focus_boundary_message_id")) chat.focusBoundary = result.focus_boundary_message_id;
    if (result.episodes || result.deep_topics) chat.topicsCursor = result.cursor ?? 0;
  }
  for (const stage of result.turn_stages ?? []) {
    const previous = scope.stages.get(stage.turn_id);
    if (!previous || stage.updated_at >= previous.updated_at) scope.stages.set(stage.turn_id, stage);
  }
  for (const [key, current] of [["messages", scope.messages], ["proposals", scope.proposals]]) {
    for (const item of result[key] ?? []) {
      if (item.topic_id !== chat.topic) continue;
      const previous = current.get(item.id);
      if (key === "proposals" && item.status === "pending" && chat.retiredProposals.has(item.id)) continue;
      if (!previous || (item.version ?? 0) > (previous.version ?? 0) || item.updated_at >= previous.updated_at) {
        current.set(item.id, item);
      }
      if (key === "messages") chatRestoreFailedDraft(scope, item);
    }
  }
  if (kind === "initial" || kind === "history") {
    scope.hasHistory = Boolean(result.has_more);
    const pageIds = (result.messages ?? []).filter(item => item.topic_id === chat.topic).map(item => item.id);
    if (pageIds.length) {
      const pageMin = Math.min(...pageIds);
      scope.oldestHistoryId = scope.oldestHistoryId == null ? pageMin : Math.min(scope.oldestHistoryId, pageMin);
    }
  }
  if (kind === "initial" || (kind === "changes" && chat.topic === previousTopic)) {
    scope.loaded = true;
    scope.cursor = Math.max(scope.cursor, result.cursor);
  }
  return true;
}

function chatProposalUpdated(result) {
  if (!workspaceChat.mainUi) return;
  const scope = chatScope(result.scope_key ?? result.proposal?.scope_key ?? "");
  const proposal = result.proposal;
  if (proposal) scope.proposalErrors.delete(proposal.id);
  if (chatMerge(result, scope)) chatRender();
  chatSchedule(0);
}

function chatPending(scope) {
  return scope.sending || [...scope.messages.values()].some(message => message.status === "pending");
}

function chatOverviewVisible() {
  return Boolean(eveIsWindowVisible("tasks") && state.selected && selectedTaskTab === "overview");
}

function chatSchedule(delay) {
  const chat = workspaceChat;
  clearTimeout(chat.timer);
  if (!chat.mainUi || document.hidden || (isDesktopApp() && !desktopSession)) return;
  if (chatVisible() || chatOverviewVisible() || [...chat.scopes.values()].some(chatPending)) {
    if (chat.polling) {
      if (delay === 0) chat.refreshPending = true;
      return;
    }
    chat.timer = setTimeout(chatPoll, delay);
  }
}

async function chatPollScope(scope) {
  if (scope.reading || chatIsDraftScope(scope.key)) return;
  scope.reading = true;
  const connectedSession = desktopSession;
  try {
    const kind = scope.loaded ? "changes" : "initial";
    const path = kind === "changes" ? chatPath("/chat/changes", scope, {after: scope.cursor}) : chatPath("/chat", scope);
    const result = await api(path, undefined, undefined, AbortSignal.timeout(8000));
    if (connectedSession !== desktopSession) return;
    if (chatMerge(result, scope, kind)) scope.error = "";
    return kind === "changes" && result.has_more;
  } catch (error) {
    if (connectedSession === desktopSession) scope.error = error.message;
  } finally {
    scope.reading = false;
  }
}

async function chatPoll() {
  const chat = workspaceChat;
  chat.polling = true;
  chat.refreshPending = false;
  const main = chatScope("");
  const thread = chatThreadCurrent();
  const scopes = new Set();
  if (chatViewVisible(chat.mainUi) || chatOverviewVisible() || chatPending(main)) scopes.add(main);
  if (thread && !chatIsDraftScope(thread.key) && (chatViewVisible(chat.threadUi) || chatPending(thread))) scopes.add(thread);
  for (const scope of chat.scopes.values()) {
    if (!chatIsDraftScope(scope.key) && chatPending(scope)) scopes.add(scope);
  }
  const remaining = await Promise.all([...scopes].map(chatPollScope));
  chat.polling = false;
  chatRender();
  const pending = [...chat.scopes.values()].some(chatPending);
  chatSchedule(chat.refreshPending || remaining.some(Boolean) ? 0 : eventStreamOpen ? 15000 : pending ? 1000 : 3000);
}

async function chatHistory(scope) {
  if (!scope || chatIsDraftScope(scope.key) || scope.historyPending || !scope.hasHistory) return false;
  const before = scope.oldestHistoryId ?? (scope.messages.size ? Math.min(...scope.messages.keys()) : null);
  if (!before) return false;
  scope.historyPending = true;
  let accepted = false;
  chatRender();
  try {
    const result = await api(chatPath("/chat/history", scope, {before, limit: 50}));
    accepted = chatMerge(result, scope, "history");
    if (accepted) scope.error = "";
  } catch (error) {
    scope.error = error.message;
  } finally {
    scope.historyPending = false;
    chatRender();
  }
  return accepted && (scope.oldestHistoryId ?? before) < before;
}

async function chatJump(messageId, view = workspaceChat.mainUi) {
  if (!view) return;
  const scope = chatViewScope(view);
  if (!scope) return;
  const scopeKey = scope.key;
  while (chatViewScope(view)?.key === scopeKey && !scope.messages.has(messageId) && await chatHistory(scope)) {}
  if (chatViewScope(view)?.key !== scopeKey) return;
  const episodeId = chatFoldedEpisodeId(scope.messages.get(messageId) ?? {});
  const target = view.stream.querySelector(`[id="${CSS.escape(`${view.kind}-msg-${messageId}`)}"]`) ??
    (episodeId ? [...view.stream.querySelectorAll("[data-folded-episode]")].find(anchor => anchor.dataset.foldedEpisode === episodeId) : null);
  if (target) {
    target.focus({preventScroll: true});
    target.scrollIntoView({block: "center"});
    target.classList.add("task-highlight");
    setTimeout(() => target.classList.remove("task-highlight"), 1800);
  } else {
    scope.feedback = "这条消息已不在当前话题中。";
    chatRenderComposer(view);
  }
}

function applyTaskHighlight() {
  if (!taskHighlight) return;
  const {id, tab, anchors} = taskHighlight;
  if (state.selected !== id || selectedTaskTab !== tab) {
    taskHighlight = null;
    return;
  }
  if (state.task?.id !== id) return;
  const target = anchors.map(anchor => document.getElementById(anchor)).find(element => element && taskDetail.contains(element))
    ?? (anchors[0].startsWith("attention-") ? taskDetail.querySelector("#task-attention") : null)
    ?? document.getElementById(`task-panel-${tab}`);
  if (!target) return;
  taskHighlight = null;
  const enclosingDetails = target.closest("details");
  if (enclosingDetails) enclosingDetails.open = true;
  const previous = taskDetail.querySelector(".task-highlight");
  previous?.classList.remove("task-highlight");
  target.classList.add("task-highlight");
  target.tabIndex = -1;
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "nearest"});
  setTimeout(() => target.classList.remove("task-highlight"), 2200);
}

function chatNavigateTask(id, tab = "overview", anchors = []) {
  void openTaskTarget({id, tab, anchor: anchors[0], fallbackAnchors: anchors.slice(1)});
}

function chatTab(kind) {
  if (kind === "lineage") return "lineage";
  if (kind === "event") return "audit";
  if (["dual_timing", "profiling", "comparison", "run"].includes(kind)) return "evidence";
  return "overview";
}

function chatReference(ref, className = "button secondary small", anchors = []) {
  const label = ref.label ?? ref.title ?? ref.id;
  const ticket = ref.ticket_id ?? ref.id;
  if (ticket && chatTicketPattern.test(ticket)) {
    const link = node("a", className, label);
    const anchor = ref.anchor ?? anchors[0] ?? ({delivery: "task-stage-deliveries", comparison: "task-comparison",
      dual_timing: "task-dual-timing", profiling: "task-profiling"}[ref.kind]);
    const tab = ref.tab || taskTabForAnchor(anchor) || chatTab(ref.kind);
    const target = {id: ticket, tab, anchor, fallbackAnchors: anchors.slice(1)};
    link.href = taskTargetHash(target);
    link.title = [ref.title, ref.run_id, ticket].filter(Boolean).join(" · ");
    link.addEventListener("click", event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      void openTaskTarget(target);
    });
    return link;
  }
  if (ref.project_id && chatScopePattern.test(`project:${ref.project_id}`)) {
    return chatButton(ref.title ? `${label} · ${ref.title}` : label, () => openChatScope(`project:${ref.project_id}`, ref.title));
  }
  if (ref.kind === "workspace") return chatButton(label, () => openChatScope());
  return node("span", "muted", label);
}

function chatReceipt(receipt) {
  const item = node("div", "chat-receipt");
  const before = statuses[receipt.before_status] ?? receipt.before_status;
  const after = statuses[receipt.after_status] ?? receipt.after_status;
  const status = [before, after].filter(Boolean).join(" → ");
  item.append(node("strong", null, chatActions[receipt.action] ?? "操作回执"));
  if (status) item.append(node("span", "muted", status));
  if (receipt.ticket_id) item.append(chatReference({ticket_id: receipt.ticket_id, title: receipt.title ?? receipt.ticket_id}, "chat-receipt-link"));
  return item;
}

function chatGroupSummary(summary, glyph, label, count, hasPending, pendingLabel) {
  const caption = count != null ? `${label} ${count}` : label;
  iconLabel(summary, glyph, caption);
  if (hasPending) {
    const dot = node("span", "chat-pending-dot");
    dot.title = pendingLabel;
    dot.setAttribute("aria-hidden", "true");
    summary.append(dot);
  }
  summary.setAttribute("aria-label", hasPending ? `${caption} · ${pendingLabel}` : caption);
}

function chatRenderGroups() {
  const ui = workspaceChat.mainUi;
  if (!ui) return;
  ui.memoryButton.setAttribute("aria-expanded", String(workspaceChat.memoryOpen));
  ui.memoryPanel.hidden = !workspaceChat.memoryOpen;
}

async function chatLoadDecisions(append = false) {
  const memory = workspaceChat.memory;
  if (memory.loading) return;
  memory.loading = true;
  memory.error = "";
  chatRenderMemory();
  try {
    const before = append ? memory.records.at(-1)?.id : null;
    const result = await api(before ? `/chat/decisions?before=${before}` : "/chat/decisions");
    memory.records = [...(append ? memory.records : []), ...(result.decisions ?? [])];
    if (!append) memory.plannerRecords = result.planner_decisions ?? [];
    memory.hasMore = Boolean(result.has_more);
    memory.loaded = true;
  } catch (error) {
    memory.error = error.message;
  } finally {
    memory.loading = false;
    chatRender();
  }
}

async function chatLookupDecision(id) {
  if (!Number.isSafeInteger(id) || id < 1) return null;
  const {decisions} = await api(`/chat/decisions?before=${id + 1}&limit=1`);
  return decisions?.find(record => record.id === id) ?? null;
}

async function chatOpenDecisionEpisode(id) {
  try {
    const decision = await chatLookupDecision(id);
    if (decision?.episode_id) await chatOpenEpisodeById(decision.episode_id);
  } catch (error) {
    chatScope("").feedback = error.message;
    chatRenderComposer(workspaceChat.mainUi);
  }
}

function chatChangeDecision(path, payload, onSuccess) {
  const memory = workspaceChat.memory;
  if (memory.busy.has(path)) return Promise.resolve();
  memory.busy.add(path);
  return api(path, payload).then(async () => {
    onSuccess?.();
    if (memory.loaded || workspaceChat.memoryOpen) await chatLoadDecisions();
    chatSchedule(0);
  }).finally(() => {
    memory.busy.delete(path);
  });
}

function chatDecisionForm(record, onDone) {
  const form = node("form", "chat-memory-form");
  const title = node("input");
  const body = node("textarea");
  Object.assign(title, {required: true, maxLength: 120, value: record?.title ?? ""});
  Object.assign(body, {required: true, maxLength: 2400, rows: 2, value: record?.decision ?? ""});
  const kind = node("select");
  kind.add(new Option("长期约定", "standing_constraint"));
  kind.add(new Option("工作备忘", "working_note"));
  for (const [label, control] of [...(record ? [] : [["类型", kind]]), ["标题", title], ["内容", body]]) {
    const field = node("label", "field", label);
    field.append(control);
    form.append(field);
  }
  const globalLabel = node("label", "chat-proposal-check");
  const globalScope = node("input");
  globalScope.type = "checkbox";
  const needsGlobalConfirmation = Boolean(record?.steer_planner && !record.entity_refs?.length);
  globalScope.required = needsGlobalConfirmation;
  globalLabel.append(globalScope, node("span", null, "应用到整个工作区的规划"));
  const syncGlobalOption = () => {
    globalLabel.hidden = record ? !needsGlobalConfirmation : kind.value !== "standing_constraint";
    if (globalLabel.hidden) globalScope.checked = false;
  };
  kind.addEventListener("change", syncGlobalOption);
  syncGlobalOption();
  form.append(globalLabel);
  const actions = node("div", "chat-tools");
  const save = node("button", "button primary small", "保存");
  save.type = "submit";
  const cancel = chatButton("取消", onDone);
  actions.append(save, cancel);
  const feedback = node("p", "chat-feedback");
  feedback.setAttribute("role", "status");
  form.append(actions, feedback);
  let request = null;
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const values = {title: title.value.trim(), decision: body.value.trim()};
    if (!values.title || !values.decision || save.disabled) return;
    if (record) values.revision = record.revision;
    else values.kind = kind.value;
    if (!globalLabel.hidden && globalScope.checked) {
      values.steer_planner = true;
      values.confirm_global_scope = true;
    }
    const fingerprint = JSON.stringify(values);
    if (request?.fingerprint !== fingerprint) request = {fingerprint, key: chatRequestKey()};
    save.disabled = cancel.disabled = true;
    feedback.textContent = "";
    try {
      await chatChangeDecision(record ? `/chat/decisions/${record.id}/update` : "/chat/decisions",
        {...values, request_key: request.key}, onDone);
    } catch (error) {
      feedback.textContent = error.message;
    } finally {
      save.disabled = cancel.disabled = false;
    }
  });
  return form;
}

function chatDecisionReferences(record) {
  const refs = node("div", "chat-ref-list");
  for (const entity of record.entity_refs ?? []) {
    refs.append(chatReference(entity.kind === "project" ? {...entity, project_id: entity.id} : {...entity, ticket_id: entity.id}));
  }
  return refs;
}

const chatDecisionOrigins = {deep_chat: "深入讨论", main_chat: "主线对话", planner: "任务规划"};
const chatDecisionConfirmers = {user: "用户确认", assistant_auto: "助手自动记忆", planner: "规划器记录", runtime: "运行时确认"};
const chatDecisionAuthorities = {advisory: "仅供参考", steering: "引导规划", mandate_bound: "已纳入任务授权", evidence_verified: "证据已核实"};
const chatDecisionStatuses = {active: "有效", superseded: "已替代", retracted: "已撤销"};
const chatDecisionScopes = {global: "全局", ticket: "工单", continuous_job: "持续任务", project: "工程"};
const chatDispositionStatuses = {delivered: "已送达规划", adopted: "规划已采纳", deferred: "规划已暂缓",
  blocked: "规划受阻", mandate_applied: "已写入任务授权"};

function chatDecisionScopeLabel(record) {
  if (!record.scope) return "";
  const scopes = Array.isArray(record.scope) ? record.scope : [record.scope];
  return scopes.map(scope => {
    const [kind, id] = scope.split(":");
    const ref = record.entity_refs?.find(entity => entity.kind === kind && entity.id === id);
    return [chatDecisionScopes[kind] ?? kind, ref?.label ?? id].filter(Boolean).join(" ");
  }).join(" · ");
}

function chatDecisionTags(record) {
  const tags = node("div", "chat-decision-tags");
  const steering = record.steer_planner ? "供后续规划" : record.origin === "planner" ? "仅作记录" : "仅主线";
  const labels = [
    ["来源", chatDecisionOrigins[record.origin] ?? record.origin],
    ["确认方式", chatDecisionConfirmers[record.confirmed_by] ?? record.confirmed_by],
    ["效力", chatDecisionAuthorities[record.authority] ?? record.authority],
    ["状态", chatDecisionStatuses[record.status] ?? record.status],
    ["后续规划", typeof record.steer_planner === "boolean" ? steering : ""],
    ["作用范围", chatDecisionScopeLabel(record)],
  ];
  for (const [name, label] of labels) {
    if (!label) continue;
    const tag = node("span", "chat-decision-tag", label);
    tag.title = `${name} · ${label}`;
    tag.setAttribute("aria-label", tag.title);
    tags.append(tag);
  }
  return tags;
}

function chatDecisionDisposition(disposition, title = "") {
  const item = node("li", "chat-decision-disposition");
  const status = node("strong", "chat-decision-disposition-status",
    chatDispositionStatuses[disposition.status] ?? disposition.status);
  status.dataset.status = disposition.status;
  item.append(status);
  if (title) item.append(node("span", null, title));
  if (disposition.ticket_id) item.append(chatReference({ticket_id: disposition.ticket_id, label: disposition.ticket_id}, "chat-card-link"));
  if (disposition.plan_version != null) item.append(node("span", "chat-status", `计划版本 ${disposition.plan_version}`));
  if (disposition.deferred_count > 1) item.append(node("span", "chat-status", `暂缓 ${disposition.deferred_count} 次`));
  if (disposition.reason) item.append(node("p", "chat-decision-reason", disposition.reason));
  return item;
}

function chatDecisionMetadata(parent, record) {
  const tags = chatDecisionTags(record);
  if (tags.childNodes.length) parent.append(tags);
  if (record.dispositions?.length) {
    const list = node("ul", "chat-decision-dispositions");
    for (const disposition of record.dispositions) list.append(chatDecisionDisposition(disposition));
    parent.append(list);
  }
}

async function chatRetractDecision(record) {
  if (record?.status !== "active") return false;
  const memory = workspaceChat.memory;
  const path = `/chat/decisions/${record.id}/retract`;
  if (memory.busy.has(path)) return false;
  await chatChangeDecision(path, {revision: record.revision, request_key: chatRequestKey()}, () => {
    memory.retracted.add(record.id);
    workspaceChat.decisionAlerts = workspaceChat.decisionAlerts.filter(alert => alert.decision_id !== record.id);
    chatRender();
  });
  return true;
}

function chatRenderMemory() {
  const {mainUi: ui, memory, decisionsSummary, activeDecisions} = workspaceChat;
  if (!ui) return;
  const live = new Map(activeDecisions.map(record => [record.id, record]));
  const available = [...memory.records, ...memory.plannerRecords];
  const records = available.map(record => live.get(record.id) ?? record)
    .filter(record => record.status === "active" && !memory.retracted.has(record.id));
  if (memory.pinned && !memory.retracted.has(memory.pinned.id) && !available.some(record => record.id === memory.pinned.id)) {
    records.unshift(live.get(memory.pinned.id) ?? memory.pinned);
  }
  const count = memory.loaded && !memory.hasMore ? records.length : decisionsSummary?.count ?? records.length;
  chatGroupSummary(ui.memoryButton, "pin", "约定", count);
  ui.memoryStatus.textContent = memory.error || (memory.loading ? "正在读取记忆…" : !records.length && memory.loaded ? "暂无有效约定或备忘。" : "");
  ui.memoryMore.hidden = !memory.hasMore;
  ui.memoryMore.disabled = memory.loading;
  const signature = JSON.stringify(records);
  if (ui.memorySignature === signature) return;
  ui.memorySignature = signature;
  const entries = new Map([...ui.memoryList.querySelectorAll("[data-decision-id]")].map(item => [item.dataset.decisionId, item]));
  for (const [list, isNote] of [[ui.memoryDecisions, false], [ui.memoryNotes, true]]) {
    const current = records.filter(record => (record.kind === "working_note") === isNote);
    list.hidden = !current.length;
    const rows = list.querySelector("ul");
    const keep = new Set();
    for (const [index, record] of current.entries()) {
      const key = String(record.id);
      let item = entries.get(key);
      if (!item) {
        item = node("li", "chat-memory-entry");
        item.dataset.decisionId = key;
        const title = node("strong", "chat-memory-title");
        const revision = node("code", "chat-status chat-memory-revision");
        const summary = node("p", "chat-memory-summary");
        const metadata = node("div", "chat-memory-metadata");
        const actions = node("div", "chat-tools");
        const editor = node("div");
        const status = node("p", "chat-feedback");
        status.setAttribute("role", "status");
        const edit = chatButton("编辑", () => {
          if (editor.firstChild) return;
          const form = chatDecisionForm(record, () => {
            editor.replaceChildren();
            if (edit.isConnected) edit.focus();
          });
          editor.append(form);
          form.querySelector("input").focus();
        }, "chat-quiet-button");
        const retract = chatButton("撤销", async () => {
          retract.disabled = true;
          status.textContent = "";
          try { await chatRetractDecision(record); }
          catch (error) { status.textContent = error.message; }
          finally { retract.disabled = false; }
        }, "chat-quiet-button");
        if (Number.isSafeInteger(record.id)) actions.append(edit, retract);
        item.append(title, " ", revision, summary, metadata, chatDecisionReferences(record), actions, editor, status);
      }
      const recordSignature = JSON.stringify(record);
      if (item.dataset.signature !== recordSignature) {
        item.dataset.signature = recordSignature;
        item.querySelector(".chat-memory-title").textContent = record.title;
        item.querySelector(".chat-memory-revision").textContent = `v${record.revision}`;
        item.querySelector(".chat-memory-summary").textContent = record.decision;
        const metadata = item.querySelector(".chat-memory-metadata");
        metadata.replaceChildren();
        chatDecisionMetadata(metadata, record);
      }
      keep.add(item);
      if (rows.children[index] !== item) rows.insertBefore(item, rows.children[index] ?? null);
    }
    for (const item of [...rows.children]) if (!keep.has(item)) item.remove();
  }
}

function chatMemoryReceipt(receipt) {
  const id = receipt.decision_id ?? receipt.id;
  const record = {...receipt, ...chatResolveDecisionRecord(id)};
  const title = record.title || "长期约定";
  const line = node("div", "chat-memory-receipt");
  const state = workspaceChat.memory.retracted.has(id) ? "retracted"
    : receipt.status === "superseded" || receipt.status === "retracted" ? receipt.status : record.status;
  if (state === "retracted" || state === "superseded") {
    line.append(node("span", null, `${chatDecisionStatuses[state]}约定 · ${title}`));
    return line;
  }
  const label = node("span", null, `已记住约定 · ${title}`);
  label.title = label.textContent;
  line.append(label);
  const status = node("span");
  status.setAttribute("role", "status");
  const act = async (button, operation) => {
    button.disabled = true;
    status.textContent = "";
    try {
      const current = await chatLookupDecision(id);
      if (current?.status !== "active") {
        if (current) Object.assign(receipt, current);
        chatRender();
        return;
      }
      await operation(current);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
  const retract = chatButton("撤销", () => void act(retract, chatRetractDecision), "chat-quiet-button");
  line.append(retract);
  for (const target of receipt.sync_amendment_targets ?? []) {
    const sync = chatButton(`同步到 ${target.ticket_id}`,
      () => void act(sync, record => chatRequestDecision(record, target)), "chat-quiet-button");
    line.append(sync);
  }
  line.append(status);
  return line;
}

function chatDecisionConstraint(record) {
  return [record.decision, ...(record.constraints ?? []), record.next_intent].filter(Boolean).join("，")
    .replace(/[。！？!?；;\n\r]+/g, "，").slice(0, 800);
}

function chatRequestDecision(record, target = null) {
  const title = (record.title || "延续已采纳决议").replace(/[：:；;\r\n]+/g, " ").trim().slice(0, 100);
  const constraint = chatDecisionConstraint(record);
  openChatScope();
  if (target) {
    if (!chatTicketPattern.test(target.ticket_id)) return;
    void chatSend(workspaceChat.mainUi, {text: `追加约束：${constraint || title}`, action_scope: chatTaskActionScope(target.ticket_id)});
    return;
  }
  const settings = workspaceChat.settings;
  const smart = settings?.mode === "smart" && settings.model_available;
  const text = smart ? `请根据已采纳决议「${title}」起草待确认的新任务提案。决议：${constraint}` : `创建任务：${title}`;
  void chatSend(workspaceChat.mainUi, {text});
}

function chatShowEpisodeCreation(title = "", ticketId = "", options = {}) {
  if (!workspaceChat.mainUi) return;
  const anchorMessage = options.anchorMessage ?? null;
  const key = `draft:${chatRequestKey().replace(/[^A-Za-z0-9_-]/g, "").slice(0, 16)}`;
  const scope = chatScope(key);
  const effectiveTicket = chatTicketPattern.test(ticketId) ? ticketId : (anchorMessage?.selected_ticket ?? "");
  scope.title = (title || "").trim().slice(0, 120) || (anchorMessage ? `围绕 #${anchorMessage.id}` : "新深入讨论");
  scope.pendingCreate = {
    anchorMessageId: anchorMessage?.id ?? null,
    ticketId: effectiveTicket,
    suggestedTitle: (title || "").trim().slice(0, 120),
  };
  if (anchorMessage) {
    scope.citedRefs = [{kind: "message", message_id: anchorMessage.id, title: `主线 #${anchorMessage.id}`}];
  }
  openChatScope(key, scope.title);
}

function chatMatchesTask(record, ticketId, projectId) {
  return (record.entity_refs ?? []).some(ref =>
    (["ticket", "continuous_job"].includes(ref.kind) && ref.id === ticketId) ||
    (ref.kind === "project" && projectId && ref.id === projectId));
}

function chatRelatedEpisodes(ticketId, projectId) {
  return workspaceChat.episodes.filter(episode => chatMatchesTask(episode, ticketId, projectId));
}

function chatTaskRelations(task) {
  const projectId = liveTicketState(task.id)?.project_id;
  return {
    decisions: workspaceChat.activeDecisions.filter(record =>
      !workspaceChat.memory.retracted.has(record.id) && chatMatchesTask(record, task.id, projectId)),
    episodes: chatRelatedEpisodes(task.id, projectId),
  };
}

async function chatOpenLinkedDecision(record) {
  if (record.episode_id) {
    await chatOpenEpisodeById(record.episode_id);
    return;
  }
  eveOpenWindow("assistant");
  const {mainUi: ui, memory, topic} = workspaceChat;
  workspaceChat.memoryOpen = true;
  chatRenderGroups();
  try {
    const current = Number.isSafeInteger(record.id) ? await chatLookupDecision(record.id) : record;
    if (workspaceChat.topic !== topic) return;
    if (current?.status !== "active") {
      memory.retracted.add(record.id);
      chatRender();
      return;
    }
    memory.pinned = current;
    chatRenderMemory();
    (ui.memoryList.querySelector(`[data-decision-id="${CSS.escape(String(record.id))}"] button`) ?? ui.memoryButton)?.focus();
    if (!memory.loaded) void chatLoadDecisions();
  } catch (error) {
    chatScope("").feedback = error.message;
    chatRenderComposer(ui);
  }
}

function renderTaskChatRelations(task, {decisions, episodes}) {
  const create = chatButton("+ 新建本工单深聊", () => chatShowEpisodeCreation(task.title, task.id));
  create.dataset.focusKey = "task-create-episode";
  const panel = section("关联约定与深入讨论", create);
  panel.id = "task-chat-relations";
  panel.classList.add("task-chat-relations");

  const revisions = task.continuous?.revisions
    ?? (task.events ?? []).filter(event => event.type === "MANDATE_AMENDED").map(event => event.payload).filter(Boolean);
  const storedConstraints = new Set(revisions.flatMap(revision => revision.changes ?? [revision])
    .filter(change => change.action === "add_constraint").map(change => change.text));
  const notes = [];
  for (const record of decisions) {
    const row = node("div", "task-chat-record");
    const header = node("div", "task-chat-record-heading");
    const open = chatButton(record.title, () => void chatOpenLinkedDecision(record), "chat-card-link");
    open.dataset.focusKey = `task-decision-${record.id}`;
    header.append(open, node("code", "chat-status", `v${record.revision}`));
    row.append(header, node("p", "task-chat-record-summary", record.decision));
    if (record.kind === "working_note") {
      notes.push(row);
      continue;
    }
    if (storedConstraints.has(chatDecisionConstraint(record).trim())) {
      header.append(node("span", "chat-status", "已写入工单约束"));
    } else if (Number.isSafeInteger(record.id) && chatSyncableStatuses.has(task.status) && task.available_amendments?.includes("add_constraint")) {
      const sync = chatButton("同步为修订提案", () => chatRequestDecision(record, {ticket_id: task.id}), "chat-quiet-button");
      sync.dataset.focusKey = `task-sync-decision-${record.id}`;
      header.append(sync);
    }
    panel.append(row);
  }
  if (notes.length) {
    const history = fold(`工作备忘（${notes.length}）`, "task-chat-notes");
    history.append(...notes);
    panel.append(history);
  }
  if (episodes.length) {
    const list = node("ul", "task-chat-episodes");
    for (const episode of episodes) {
      const id = chatEpisodeIdentity(episode);
      const open = chatButton(episode.title, () => void chatOpenEpisodeById(id), "chat-card-link");
      open.dataset.focusKey = `task-episode-${id}`;
      const row = node("li", "task-chat-record-heading");
      row.append(open, node("span", "chat-status", chatEpisodeStates[episode.status] ?? episode.status));
      list.append(row);
    }
    panel.append(node("h4", "workspace-subheading", `深入讨论（${episodes.length}）`), list);
  }
  if (!decisions.length && !episodes.length) {
    panel.append(node("p", "muted", "暂无关联约定或深入讨论。"));
  }
  return panel;
}


function chatRenderTopics() {
  /* Deep discussions live directly on the main chat timeline; no separate session directory needed. */
}

function chatSelectedTicket(scope) {
  if (scope.key.startsWith("ticket:")) return scope.key.slice(7);
  const id = scope.actionScope?.id;
  return chatTicketPattern.test(id) ? id : "";
}

function chatTaskActionScope(id) {
  if (!chatTicketPattern.test(id ?? "")) return null;
  return {kind: id.startsWith("J-") ? "continuous_job" : "ticket", id};
}

function chatScopeLabel(task) {
  const title = task.title || task.id;
  if (!isLegacyTask(task)) return title;
  const round = task.continuous?.round ?? task.continuous_live?.round ?? task.progress?.total;
  return task.id.startsWith("J-") && round > 0 ? `${title} · 第 ${round} 轮` : title;
}

function chatRenderScopeChoice(view, scope) {
  const field = view.scopeChoice;
  const entries = state.tasks.map(task => [JSON.stringify(chatTaskActionScope(task.id)), `${chatScopeLabel(task)}（${task.id}）`]);
  for (const project of registeredProjects) {
    if (project.id) entries.push([JSON.stringify({kind: "project", id: project.id}), `${project.title || project.id}（${project.id}）`]);
  }
  const value = scope.actionScope ? JSON.stringify(scope.actionScope) : "";
  if (value && !entries.some(([id]) => id === value)) entries.push([value, scope.actionScope.id]);
  const signature = JSON.stringify([value, entries]);
  if (field.dataset.signature === signature) return;
  field.dataset.signature = signature;
  field.replaceChildren(new Option("整个工作台", ""), ...entries.map(([id, label]) => new Option(label, id)));
  field.value = value;
  view.scopeClear.hidden = !value;
}

function chatBuildScopeChoice(view) {
  const bar = node("div", "chat-scope-bar");
  const label = node("label", "chat-scope-chip", "范围");
  view.scopeChoice = node("select");
  view.scopeChoice.setAttribute("aria-label", "对话操作范围");
  view.scopeChoice.addEventListener("change", () => {
    const scope = chatViewScope(view);
    if (!scope) return;
    scope.actionScope = view.scopeChoice.value ? JSON.parse(view.scopeChoice.value) : null;
    chatRenderContext();
  });
  view.scopeClear = chatButton("清除", () => {
    const scope = chatViewScope(view);
    if (!scope) return;
    scope.actionScope = null;
    chatRenderContext();
    view.scopeChoice.focus({preventScroll: true});
  }, "chat-quiet-button");
  label.append(view.scopeChoice);
  bar.append(label, view.scopeClear);
  return bar;
}

function chatRenderThreadChrome() {
  const ui = workspaceChat.threadUi;
  if (!ui) return;
  const scope = chatThreadCurrent();
  const episode = scope?.episode;
  const isDraft = chatIsDraftScope(scope?.key);
  const title = scope ? (episode?.title || scope.title || scope.key.split(":")[1] || "深入讨论") : "深入讨论";
  const msgCount = episode?.message_count ?? scope?.messages?.size ?? 0;
  const chromeSignature = JSON.stringify([
    workspaceChat.activeThread, title, isDraft, msgCount,
    episode?.revision, episode?.status, scope?.episodeBusy, Boolean(scope?.episodeEditor), scope ? chatPending(scope) : false,
  ]);
  if (ui.chromeSignature === chromeSignature) return;
  ui.chromeSignature = chromeSignature;

  iconLabel(ui.title, "thread", title);
  ui.title.title = title;
  const fsTitle = $("#eve-fs-title");
  if (eveFullscreenId() === "thread" && fsTitle) fsTitle.textContent = title;

  ui.subbar.replaceChildren();
  if (!scope) {
    ui.subbar.hidden = true;
    return;
  }
  ui.subbar.hidden = false;
  const info = node("div", "thread-subbar-info");
  const statusText = episode
    ? (episode.status === "active" ? "独立上下文 · 不占用主线" : (chatEpisodeStates[episode.status] ?? episode.status))
    : "独立上下文 · 发出首条后挂入主线";
  const status = node("span", "chat-episode-status", statusText);
  status.dataset.status = episode?.status ?? "active";
  info.append(status);

  const actions = node("div", "thread-subbar-actions");
  if (episode) {
    if (episode.status === "active" && msgCount > 0 && !scope.episodeEditor) {
      const bringBack = chatButton(scope.episodeBusy === "draft" ? "生成摘要…" : "带回主线", () => {
        void chatEpisodeStartDraft(scope);
      }, "button primary small thread-bring-back");
      bringBack.disabled = Boolean(scope.episodeBusy || chatPending(scope));
      bringBack.title = "把这段讨论的结论或纠偏带回主聊天";
      actions.append(bringBack);
    }
    const more = node("details", "thread-more-menu");
    const summary = node("summary", "chat-quiet-button thread-more-trigger", "···");
    summary.title = "更多操作";
    summary.setAttribute("aria-label", "更多操作");
    const menu = node("div", "thread-more-list");
    const cite = chatButton("在主对话本轮引用", () => {
      more.open = false;
      chatCiteEpisode(episode);
    }, "chat-quiet-button");
    menu.append(cite);
    if (episode.status !== "concluded") {
      const action = episode.status === "active" ? "archive" : "reopen";
      const toggle = chatButton(action === "archive" ? "归档此分支" : "重新激活", () => {
        more.open = false;
        void chatEpisodeTransition(scope, action);
      }, "chat-quiet-button chat-episode-transition");
      toggle.disabled = Boolean(scope.episodeBusy || scope.episodeEditor || chatPending(scope));
      menu.append(toggle);
    }
    more.append(summary, menu);
    actions.append(more);
  }
  ui.subbar.append(info, actions);
}

function chatRenderContext() {
  const ui = workspaceChat.mainUi;
  if (!ui) return;
  const main = chatScope("");
  chatRenderScopeChoice(ui, main);
  const thread = chatThreadCurrent();
  if (thread && workspaceChat.threadUi) chatRenderScopeChoice(workspaceChat.threadUi, thread);
  const ticket = chatSelectedTicket(main);
  const task = state.tasks.find(item => item.id === ticket);
  const signature = JSON.stringify([ticket, task?.title]);
  if (ui.contextSignature !== signature) {
    ui.contextSignature = signature;
    iconLabel(ui.title, "assistant", chatAssistantName);
    ui.title.title = chatAssistantName;
    ui.taskBar.replaceChildren();
    if (chatTicketPattern.test(ticket)) {
      const label = node("span", "chat-task-bar-label", `关联 · ${task?.title ?? ticket}`);
      label.title = task?.title ? `${task.title}（${ticket}）` : ticket;
      const discuss = chatButton("深聊", () => openChatScope(`ticket:${ticket}`, task?.title), "chat-quiet-button chat-task-bar-action");
      discuss.title = `开侧聊围绕「${task?.title ?? ticket}」单独讨论（发出首条消息才记入主线）`;
      ui.taskBar.append(icon("workbench"), label, discuss);
      ui.taskBar.hidden = false;
    } else {
      ui.taskBar.hidden = true;
    }
  }
  const alerts = workspaceChat.decisionAlerts.filter(alert => !workspaceChat.memory.retracted.has(alert.decision_id));
  const alertSignature = JSON.stringify(alerts);
  if (ui.decisionAlerts.dataset.signature !== alertSignature) {
    ui.decisionAlerts.dataset.signature = alertSignature;
    ui.decisionAlerts.hidden = !alerts.length;
    ui.decisionAlertSummary.textContent = `待处理的规划回执 ${alerts.length} 项`;
    ui.decisionAlertList.replaceChildren(...alerts.map(alert => chatDecisionDisposition(alert, alert.title)));
  }
  chatRenderThreadChrome();
}

function chatSetReply(message, view = workspaceChat.mainUi) {
  if (!view) return;
  const scope = chatViewScope(view);
  if (!scope) return;
  scope.reply = message;
  chatRenderComposer(view);
  view.input.focus();
}

const chatModelDiagnostics = {
  model_unavailable: "当前没有可用的对话模型。",
  authentication: "对话模型鉴权失败。", timeout: "对话模型响应超时。", rate_limit: "对话模型服务限制了当前请求。",
  mode_changed: "当前使用纯规则对话。",
};

function chatRestoreFailedDraft(scope, message) {
  if (message.role !== "assistant" || message.status === "pending") return;
  const sent = scope.sentDrafts.get(message.turn_id);
  if (!sent) return;
  scope.sentDrafts.delete(message.turn_id);
  const diagnostic = message.diagnostic ?? message.metadata?.diagnostic;
  if (!Object.hasOwn(chatModelDiagnostics, diagnostic)) return;
  scope.modelDiagnostic = diagnostic;
  scope.feedback = chatModelDiagnostics[diagnostic];
  if (!scope.draft && scope.draftVersion === sent.version + 1) {
    scope.draft = sent.value;
    scope.draftVersion++;
    if (chatViewScope(sent.view) === scope) sent.view.input.value = sent.value;
  }
}

function chatBuildFeedback(view) {
  view.feedback = node("div", "chat-feedback");
  view.feedbackText = node("span");
  view.feedbackText.setAttribute("role", "status");
  view.configureModel = chatButton("配置对话模型", () => {
    if (workspaceChat.settings?.relay_read_only_secrets) {
      openChatScope();
      if (workspaceChat.mainUi.settings.hidden) chatSettingsToggle();
    } else void openModelSettings();
  }, "chat-quiet-button");
  view.feedback.append(view.feedbackText, view.configureModel);
  return view.feedback;
}

function chatRenderComposer(view = null) {
  const views = view ? [view] : [workspaceChat.mainUi, workspaceChat.threadUi];
  for (const target of views) {
    if (!target) continue;
    const scope = chatViewScope(target);
    if (!scope) continue;
    const disabledReason = target.kind === "thread" ? chatRenderEpisodeComposer(target, scope) : "";
    target.input.disabled = Boolean(disabledReason);
    if (target.kind === "thread") {
      target.input.placeholder = scope.episode && scope.episode.status !== "active"
        ? "继续追问（发送后自动续聊）"
        : "在此展开深入讨论（Shift + Enter 换行）";
    }
    target.feedbackText.textContent = scope.feedback;
    target.feedback.hidden = !scope.feedback;
    target.configureModel.hidden = !scope.modelDiagnostic;
    target.send.disabled = scope.sending || Boolean(disabledReason) || !target.input.value.trim();
    const id = scope.reply?.id ?? "";
    const refs = chatReadCitations(scope);
    const signature = JSON.stringify([scope.key, id, refs]);
    if (target.reply.dataset.signature === signature) continue;
    target.reply.dataset.signature = signature;
    target.reply.hidden = !id && !refs.length;
    target.reply.replaceChildren();
    if (scope.reply) {
      const excerpt = scope.reply.text.replace(/\s+/g, " ").slice(0, 80);
      target.reply.append(chatButton(`回复 #${id} · ${excerpt}`, () => void chatJump(id, target)),
        chatButton("取消回复", () => {
          scope.reply = null;
          chatRenderComposer(target);
          target.input.focus();
        }));
    }
    if (refs.length) target.reply.append(chatRenderCitations(target, scope));
  }
}

async function chatSend(view = workspaceChat.mainUi, retryMessage = null) {
  if (!view) return false;
  let scope = chatViewScope(view);
  if (!scope) return false;
  const text = retryMessage?.text ?? view.input.value.trim();
  if (!text || scope.sending || chatEpisodeInputLock(scope)) return false;
  if (!retryMessage) scope.draft = view.input.value;
  const sentTopic = workspaceChat.topic;
  let sentDraftVersion = scope.draftVersion;
  scope.sending = true;
  scope.feedback = "";
  scope.modelDiagnostic = "";
  chatRenderComposer(view);
  try {
    // 1. Lazy zero-form creation for draft side-chat tabs on first sent message
    if (view.kind === "thread" && chatIsDraftScope(scope.key)) {
      const draftKey = scope.key;
      const meta = scope.pendingCreate ?? {};
      const autoTitle = (text.length >= 6 ? text : (meta.suggestedTitle || text))
        .replace(/\s+/g, " ").trim().slice(0, 28) || "深入讨论";
      const createPayload = {
        title: autoTitle,
        entity_refs: chatEpisodeEntityRefs(meta.ticketId),
        ...(meta.anchorMessageId ? {anchor_message_id: meta.anchorMessageId} : {}),
      };
      const {episode} = await api("/chat/episodes", createPayload);
      if (workspaceChat.topic != null && sentTopic != null && workspaceChat.topic !== sentTopic) {
        scope.sending = false;
        return false;
      }
      const prevDraft = scope.draft;
      const prevRefs = [...(scope.citedRefs ?? [])];
      scope.sending = false;
      chatStoreEpisode(episode);
      const promoted = chatScope(episode.scope_key);
      promoted.title = episode.title;
      promoted.draft = prevDraft;
      promoted.draftVersion++;
      sentDraftVersion = promoted.draftVersion;
      promoted.citedRefs = prevRefs;
      promoted.actionScope = scope.actionScope;
      promoted.sending = true;
      if (workspaceChat.activeThread === draftKey) workspaceChat.activeThread = episode.scope_key;
      workspaceChat.scopes.delete(draftKey);
      scope = promoted;
    }

    // 2. Seamless auto-reopen when typing a follow-up in a concluded/archived/paused sub-thread
    if (view.kind === "thread" && scope.episode && scope.episode.status !== "active") {
      const reopened = await api(chatEpisodePath(scope.episode, "reopen"), {revision: scope.episode.revision});
      if (reopened?.episode) chatStoreEpisode(reopened.episode);
    }

    const {key} = scope;
    const retryMetadata = retryMessage?.metadata ?? {};
    let actionScope = scope.actionScope;
    if (retryMessage) {
      actionScope = Object.hasOwn(retryMessage, "action_scope") ? retryMessage.action_scope
        : Object.hasOwn(retryMetadata, "action_scope") ? retryMetadata.action_scope : chatTaskActionScope(retryMessage.selected_ticket);
    }
    const payload = {text, scope_key: key, action_scope: actionScope ?? null};
    const reply = retryMessage ? retryMessage.reply_to_message_id : scope.reply?.id;
    if (reply) payload.reply_to_message_id = reply;
    const refs = retryMessage ? (retryMessage.cited_refs ?? []).map(ref =>
      typeof ref === "string" ? {kind: "episode", episode_id: ref} : ref)
      .filter(ref => typeof ref === "object" && ((ref.kind === "episode" && chatEpisodePattern.test(ref.episode_id))
        || (ref.kind === "message" && Number.isSafeInteger(ref.message_id) && ref.message_id > 0)))
      : chatReadCitations(scope);
    if (refs.length) payload.cited_refs = refs;
    const fingerprint = JSON.stringify(payload);
    const requestId = chatRequestKey();
    payload.client_turn_id = scope.retry?.fingerprint === fingerprint ? scope.retry.requestId : requestId;
    scope.retry = {fingerprint, requestId: payload.client_turn_id};

    const result = await api("/chat/turns", payload);
    if (workspaceChat.topic != null && sentTopic != null && workspaceChat.topic !== sentTopic) return false;
    const sent = result.messages?.find(message => message.role === "user");
    if (!retryMessage && sent?.turn_id) scope.sentDrafts.set(sent.turn_id, {value: scope.draft, version: sentDraftVersion, view});
    chatMerge(result, scope);
    scope.retry = null;
    if (!retryMessage && !scope.modelDiagnostic && scope.draftVersion === sentDraftVersion && scope.draft.trim() === text) {
      scope.draft = "";
      scope.draftVersion++;
      if (chatViewScope(view) === scope) view.input.value = "";
    }
    if (scope.reply?.id === reply) scope.reply = null;
    if (!retryMessage) chatClearCitations(scope, refs);
    chatRender();
    if (chatViewScope(view) === scope && chatViewVisible(view)) {
      scope.scroll = null;
      chatRestoreScroll(view);
    }
    if (result.messages?.some(message => message.receipt)) void refresh();
    return true;
  } catch (error) {
    scope.feedback = error.message;
    return false;
  } finally {
    scope.sending = false;
    if (chatViewScope(view) === scope) {
      chatRenderContext();
      chatRenderComposer(view);
    }
    chatSchedule(0);
  }
}

async function chatApplyProposal(scope, proposal, action, extra = {}) {
  if (scope.proposalBusy.has(proposal.id) || (proposal.action === "create_task" && assistantPilot.retiringProject &&
      proposal.draft?.project_id === assistantPilot.retiringProject)) return;
  scope.proposalBusy.add(proposal.id);
  scope.proposalErrors.delete(proposal.id);
  chatRender();
  try {
    const result = await api(`/chat/proposals/${proposal.id}/${action}`, {
      version: proposal.version, digest: proposal.digest, ...extra,
    });
    chatProposalUpdated(result);
    if (action === "preview") scope.proposalEdits.delete(proposal.id);
    if (action === "confirm" && result.proposal?.status === "confirmed") void refresh();
    return result.proposal;
  } catch (error) {
    const returned = error.details?.proposal ?? error.payload?.proposal;
    if (returned?.id === proposal.id && returned.scope_key === scope.key && returned.topic_id === workspaceChat.topic) {
      scope.proposals.set(proposal.id, returned);
    }
    const reason = error.details?.reason ?? error.payload?.reason;
    scope.proposalErrors.set(proposal.id, reason ? `${error.message} ${reason}` : error.message);
  } finally {
    scope.proposalBusy.delete(proposal.id);
    chatRender();
  }
}

function pendingProjectProposal(scope, projectId) {
  return [...scope.proposals.values()].reverse().find(item =>
    item.action === "create_task" && item.status === "pending" && item.draft?.project_id === projectId);
}

async function createPilotProjectProposal({project, objective}) {
  if (!eveAssistantFirst() || project.status !== "ready_for_preview" || !project.id || !project.trusted_config) return;
  if (assistantPilot.retiringProject === project.id) throw new Error("正在关闭该工程的普通任务提案。");
  if (project.workspace_id !== assistantPilot.workspace) throw new Error("工作台已切换。请在当前工作台重新登记材料。");
  const workspace = assistantPilot.workspace;
  const scope = chatScope("");
  const prior = pendingProjectProposal(scope, project.id);
  if (prior) {
    $("#project-intake").open = false;
    const message = [...scope.messages.values()].find(message => message.turn_id === prior.turn_id && message.role === "assistant");
    if (message) void chatJump(message.id);
    return;
  }
  const title = project.title.trim().replace(/\s+/g, " ").slice(0, 120);
  if (!objective.trim() || objective.length > 800) throw new Error("普通任务目标须在 800 字以内。请调整输入框中的目标后再预览。");
  const payload = {scope_key: "", action_scope: {kind: "project", id: project.id}, text: `创建任务：${title}\n目标：${objective}`};
  const key = JSON.stringify([workspace, payload]);
  if (assistantPilot.intakeRequest?.key !== key) assistantPilot.intakeRequest = {key, id: chatRequestKey()};
  const request = assistantPilot.intakeRequest;
  const result = await api("/chat/turns", {...payload, client_turn_id: request.id});
  if (assistantPilot.intakeRequest !== request || workspace !== assistantPilot.workspace || !chatMerge(result, scope)) return;
  assistantPilot.intakeRequest = null;
  const message = result.messages?.find(message => message.role === "assistant");
  if (!pendingProjectProposal(scope, project.id)) throw new Error(message?.text || "当前工程未能生成普通任务提案。");
  $("#project-intake").open = false;
  chatRender();
  if (message) void chatJump(message.id);
  chatSchedule(0);
}

async function openPilotContinuous({project, objective, proposal, title} = {}) {
  if (project && project.workspace_id !== assistantPilot.workspace) throw new Error("工作台已切换。请在当前工作台重新登记材料。");
  const scope = chatScope("");
  const current = proposal ?? (project && pendingProjectProposal(scope, project.id));
  const edits = current && scope.proposalEdits.get(current.id);
  const draft = current?.draft ?? {};
  const registered = project ?? sampleProjects[`registered-${draft.project_id}`];
  const source = registered || (draft.project_id && current?.preview?.trusted_config && {
    id: draft.project_id, project_dir: current.preview.project_dir, trusted_config: current.preview.trusted_config,
  });
  if (!source?.id || !source.trusted_config) throw new Error("请先从已登记且受信的工程发起持续研究。");
  const goal = edits?.objective ?? objective ?? draft.objective;
  if (dialog.open || formPending || assistantPilot.retiringProject) return;
  if ([...workspaceChat.scopes.values()].some(view => [...view.proposalBusy].some(id => {
    const item = view.proposals.get(id);
    return item?.action === "create_task" && item.draft?.project_id === source.id;
  }))) throw new Error("请等该工程的普通任务提案处理完成后再继续。");
  const workspace = assistantPilot.workspace;
  assistantPilot.retiringProject = source.id;
  chatRender();
  try {
    if (workspaceChat.topic == null) {
      const result = await api("/chat", undefined, undefined, AbortSignal.timeout(8000));
      if (assistantPilot.workspace !== workspace || !eveAssistantFirst()) return;
      chatMerge(result, scope, "initial");
    }
    const topic_id = workspaceChat.topic;
    const expected_proposal = current && {id: current.id, version: current.version, digest: current.digest};
    const {dismissed_ids} = await api("/chat/proposals/retire-project", {
      topic_id, project_id: source.id, ...(expected_proposal ? {expected_proposal} : {}),
    });
    if (assistantPilot.workspace !== workspace || workspaceChat.topic !== topic_id || !eveAssistantFirst()) return;
    const dismissed = new Set(dismissed_ids);
    if (expected_proposal) dismissed.add(expected_proposal.id);
    for (const id of dismissed) workspaceChat.retiredProposals.add(id);
    for (const view of workspaceChat.scopes.values()) {
      for (const id of dismissed) {
        const item = view.proposals.get(id);
        if (item?.status === "pending") view.proposals.set(id, {...item, status: "dismissed"});
      }
    }
    await openCreation({project: source, title: edits?.title ?? title ?? draft.title, objective: goal,
      taskMode: "agent", completionMode: "until_stopped"});
  } finally {
    assistantPilot.retiringProject = null;
    chatRender();
    chatSchedule(0);
  }
}

function chatProposalCard(scope, proposal) {
  const draft = proposal.draft ?? {};
  const preview = proposal.preview ?? {};
  const title = chatActions[proposal.action] ?? "任务操作";
  if (proposal.status !== "pending") {
    const settled = node("div", "chat-proposal-settled");
    const status = {confirmed: "已确认", dismissed: "已放弃"}[proposal.status] ?? proposal.status;
    settled.dataset.status = proposal.status;
    settled.append(node("span", null, `${status} · ${title}`));
    const ticket = proposal.receipt?.ticket_id;
    if (ticket) {
      const label = proposal.receipt.title ?? ticket;
      settled.append(chatReference({ticket_id: ticket, title: label}, "chat-receipt-link"));
    } else if (draft.title) {
      const subject = node("span", "chat-settled-subject", draft.title);
      subject.title = draft.title;
      settled.append(subject);
    }
    return settled;
  }

  const card = node("section", "chat-proposal");
  card.dataset.status = proposal.status;
  const retired = proposal.action === "create_task" && draft.mode && !Object.hasOwn(chatModeLabels, draft.mode);
  const head = node("div", "chat-proposal-head");
  head.append(iconLabel(node("h4", "heading-label"), "contract", title),
    iconLabel(node("span", "chat-status chat-contract-status"), "warning", retired ? "历史提案" : "待确认"));
  card.append(head);
  if (proposal.target) {
    const target = node("div", "chat-proposal-head");
    target.append(chatReference(proposal.target, "chat-receipt-link"),
      node("span", "chat-status", statuses[proposal.target.status] ?? proposal.target.status));
    card.append(target);
  }
  if (preview.retry_reason) card.append(node("p", "chat-text", preview.retry_reason));
  const retry = proposal.target?.retry;
  if (retry?.run_id) card.append(chatReference({kind: "event", ticket_id: retry.active_ticket_id ?? proposal.target.id,
    label: `失败运行 ${retry.run_id}`, anchor: retry.failure_event_id == null ? null : `event-${retry.failure_event_id}`}, "chat-card-link"));
  const editInline = eveAssistantFirst() && proposal.action === "create_task" && !retired;
  if (!editInline && draft.title) card.append(node("strong", null, draft.title));
  if (!editInline && (draft.objective || draft.text)) card.append(node("p", "chat-text", draft.objective ?? draft.text));
  const values = {...draft, ...preview};
  const core = node("dl", "chat-values chat-proposal-core");
  if (preview.completion_mode) pair(core, "任务结束方式", completionLabels[preview.completion_mode]);
  for (const key of chatProposalCore) {
    const value = values[key];
    pair(core, chatDraftLabels[key], key === "mode" ? chatModeLabels[value] ?? value : value);
  }
  if (core.childNodes.length) card.append(core);
  const details = fold("配置与指纹", `proposal-${proposal.id}-${proposal.version}`, "chat-proposal-details");
  const definition = node("dl", "chat-values");
  for (const [key, value] of Object.entries(values)) {
    if (!(key in chatDraftLabels) || ["title", "objective", "text"].includes(key) || chatProposalCore.includes(key)) continue;
    pair(definition, chatDraftLabels[key], value, key.endsWith("sha256"));
  }
  pair(definition, "提案版本", proposal.version);
  pair(definition, "提案指纹", proposal.digest, true);
  details.append(definition);
  card.append(details);

  for (const issue of preview.issues ?? []) card.append(node("p", "chat-feedback", issue));
  const actions = node("div", "chat-proposal-actions");
  const blocked = scope.proposalBusy.has(proposal.id) || (proposal.action === "create_task" &&
    Boolean(assistantPilot.retiringProject && draft.project_id === assistantPilot.retiringProject));
  const grants = retired ? [] : preview.workspace_grants ?? [];
  const missing = retired ? [] : (preview.required_authorizations ?? []).filter(grant => !grants.includes(grant));
  const confirm = chatButton(proposal.action === "create_task" ? "确认创建任务" : "确认执行", () => {
    const explicit = Object.fromEntries(missing.map(grant => [grant, true]));
    void chatApplyProposal(scope, proposal, "confirm", explicit);
  }, "button primary small chat-proposal-confirm");
  const persisted = scope.grants.get(proposal.id);
  const selected = persisted?.version === proposal.version ? persisted.grants : new Set();
  const edits = scope.proposalEdits.get(proposal.id) ?? {title: draft.title ?? "", objective: draft.objective ?? ""};
  const modified = () => edits.title.trim() !== (draft.title ?? "") || edits.objective.trim() !== (draft.objective ?? "");
  const syncConfirm = () => { confirm.disabled = blocked || (editInline && modified()) || !preview.ready || missing.some(grant => !selected.has(grant)); };
  let advance;
  if (editInline) {
    const editor = node("div", "pilot-proposal-edit");
    const recheck = chatButton("更新预览", () => {
      const patch = {title: edits.title.trim(), objective: edits.objective.trim()};
      void chatApplyProposal(scope, proposal, "preview", {patch});
    });
    const sync = () => {
      recheck.disabled = blocked || !edits.title.trim() || !edits.objective.trim();
      syncConfirm();
    };
    for (const [key, label, maxLength] of [["title", "标题", 120], ["objective", "目标", 800]]) {
      const field = node("label", "field", label);
      const input = node(key === "title" ? "input" : "textarea");
      Object.assign(input, {value: edits[key], maxLength, disabled: blocked});
      input.dataset.chatFocus = `proposal-${proposal.id}-${key}`;
      input.addEventListener("input", () => {
        edits[key] = input.value;
        scope.proposalEdits.set(proposal.id, edits);
        sync();
      });
      field.append(input);
      editor.append(field);
    }
    editor.append(recheck);
    card.insertBefore(editor, core.parentNode === card ? core : details);
    sync();
  }
  for (const grant of missing) {
    const label = node("label", "chat-proposal-check");
    const check = node("input");
    check.type = "checkbox";
    check.checked = selected.has(grant);
    check.disabled = blocked || !preview.ready;
    check.addEventListener("change", () => {
      if (check.checked) selected.add(grant); else selected.delete(grant);
      scope.grants.set(proposal.id, {version: proposal.version, grants: selected});
      syncConfirm();
    });
    label.append(check, chatGrantLabels[grant] ?? grant);
    card.append(label);
  }
  for (const grant of grants) {
    card.append(node("span", "chat-status", `沿用工作台授权 · ${chatGrantLabels[grant] ?? grant}`));
  }
  syncConfirm();
  confirm.dataset.chatFocus = `confirm-${proposal.id}`;
  if (proposal.action === "create_task" && !retired) {
    if (editInline && !scope.key && draft.project_id) {
      advance = chatButton("改为持续研究…", () => {
        void openPilotContinuous({proposal}).catch(error => showNotice(error.message, true));
      });
      advance.disabled = blocked;
      actions.append(advance);
    } else if (!editInline) {
      const edit = chatButton("在表单中微调", () => openCreation({proposal}));
      edit.disabled = blocked;
      actions.append(edit);
      const recheck = chatButton("重新预览", () => void chatApplyProposal(scope, proposal, "preview", {patch: {}}));
      recheck.disabled = blocked;
      actions.append(recheck);
    }
  }
  const dismiss = chatButton("放弃提案", () => void chatApplyProposal(scope, proposal, "dismiss"));
  dismiss.disabled = blocked;
  actions.append(dismiss);
  if (!retired) card.append(confirm);
  card.append(actions);
  if (scope.proposalErrors.has(proposal.id)) {
    const error = node("p", "chat-feedback", scope.proposalErrors.get(proposal.id));
    error.setAttribute("role", "status");
    card.append(error);
  }
  return card;
}

function chatMessageText(view, scope, message) {
  if (message.status === "pending") {
    const detail = scope.stages.get(message.turn_id)?.stage_detail || "正在等候回复…";
    const stage = node("p", "chat-pending-stage");
    stage.append(node("span", "chat-stage-dot"), detail);
    stage.setAttribute("role", "status");
    return [stage];
  }
  const text = message.text ?? "";
  const body = node("p", "chat-text", text);
  if (scope.key || message.role !== "assistant") return [body];

  const characters = Array.from(text);
  const lines = text.split(/\r\n?|\n/);
  const truncate = characters.length > 480 || lines.length > 8;
  const excerpt = truncate ? `${Array.from(lines.slice(0, 8).join("\n")).slice(0, 479).join("").trimEnd()}…` : text;
  body.id = `${view.kind}-text-${message.id}`;
  body.dataset.chatPreview = String(truncate);
  const toggle = chatButton("展开全文", () => {
    if (scope.expandedMessages.has(message.id)) scope.expandedMessages.delete(message.id);
    else scope.expandedMessages.add(message.id);
    sync();
    chatUpdateTextPreviews(view);
  }, "chat-quiet-button chat-expand");
  toggle.setAttribute("aria-controls", body.id);
  toggle.dataset.chatFocus = `expand-${message.id}`;
  const sync = () => {
    const expanded = scope.expandedMessages.has(message.id);
    body.classList.toggle("chat-text-preview", !expanded);
    body.textContent = expanded ? text : excerpt;
    toggle.textContent = expanded ? "收起" : "展开全文";
    toggle.setAttribute("aria-expanded", String(expanded));
  };
  sync();
  return [body, toggle];
}

function chatUpdateTextPreviews(view = workspaceChat.mainUi) {
  if (!view || !chatViewVisible(view)) return;
  for (const body of view.stream.querySelectorAll("[data-chat-preview]")) {
    const toggle = body.nextElementSibling;
    const contentTruncated = body.dataset.chatPreview === "true";
    toggle.hidden = !contentTruncated && toggle.getAttribute("aria-expanded") === "false"
      && body.scrollHeight <= body.clientHeight + 1;
  }
}

function chatResolveDecisionRecord(decisionId) {
  if (decisionId == null) return null;
  return workspaceChat.activeDecisions?.find(record => record.id === decisionId)
    ?? workspaceChat.decisionsSummary?.latest?.find(record => record.id === decisionId)
    ?? workspaceChat.memory.records.find(record => record.id === decisionId)
    ?? workspaceChat.memory.plannerRecords.find(record => record.id === decisionId)
    ?? null;
}

function chatMessage(view, scope, message, proposals, ticketChanged, fastForwardEpisodeId) {
  const stamp = new Date(message.created_at);
  const exact = Number.isNaN(stamp.getTime()) ? "" : chatTimestampFormat.format(stamp);
  if (message.receipt && !proposals?.length) {
    const line = node("div", "chat-system-receipt");
    line.id = `${view.kind}-msg-${message.id}`;
    line.dataset.role = message.role;
    line.tabIndex = -1;
    if (exact) line.title = exact;
    line.append(chatReceipt(message.receipt));
    return line;
  }
  const item = node("article", `chat-message chat-message-${message.role === "user" ? "user" : "assistant"}`);
  item.id = `${view.kind}-msg-${message.id}`;
  item.dataset.role = message.role;
  item.tabIndex = -1;
  item.setAttribute("aria-label", message.role === "user" ? "你的消息" : "助手回复");
  if (exact) item.title = exact;
  const milestone = message.metadata?.kind === "milestone" ? message.metadata : message.kind === "milestone" ? message : null;
  if (milestone) {
    item.classList.add("chat-milestone");
    item.setAttribute("aria-label", "任务简报");
    const tag = {human_block: "待处理", stage_delivery: "阶段交付", champion_upgrade: "冠军晋升",
      research_wait: "等待新证据",
      completion: "任务完成", failure: "任务失败"}[milestone.milestone_kind] ?? "任务进展";
    const head = node("div", "chat-milestone-head");
    head.append(node("strong", null, tag));
    if (milestone.occurred_at) head.append(time(milestone.occurred_at));
    if (milestone.parent_job_id) head.append(chatReference({ticket_id: milestone.parent_job_id, label: "持续研究"}, "chat-card-link"));
    if (milestone.owner_ticket_id) {
      const evidence = milestone.evidence_refs ?? message.evidence_refs ?? [];
      const attentionId = milestone.attention_id ?? evidence.find(ref => ref.attention_id)?.attention_id;
      head.append(chatReference({ticket_id: milestone.owner_ticket_id, label: milestone.round ? `第 ${milestone.round} 轮` : "查看任务",
        anchor: attentionId ? `attention-${attentionId}` : milestone.milestone_kind === "human_block" ? "task-preflight" : "task-detail-heading"}, "chat-card-link"));
      for (const ref of evidence) {
        if (["comparison", "delivery"].includes(ref.kind)) head.append(chatReference(ref, "chat-card-link"));
        if (ref.kind === "run") head.append(chatReference({...ref, tab: "audit",
          anchor: `event-${milestone.source_event_id}`}, "chat-card-link"));
      }
    }
    item.append(head);
  }
  const source = {rule: "规则", model: "模型", fallback: "规则回退"}[message.source];
  if (ticketChanged) {
    const id = message.selected_ticket;
    const task = id && state.tasks.find(entry => entry.id === id);
    const note = node("div", "chat-context-note", id ? `关联 · ${task?.title ?? id}` : "未关联工单");
    note.title = task?.title ? `${note.textContent}（${id}）` : note.textContent;
    item.append(note);
  }
  if (message.reply_to_message_id) {
    item.append(chatButton(`引用 #${message.reply_to_message_id}`, () => void chatJump(message.reply_to_message_id, view), "chat-quiet-button"));
  }
  item.append(...chatMessageText(view, scope, message));
  if (message.status === "interrupted") {
    const original = [...scope.messages.values()].find(entry => entry.turn_id === message.turn_id && entry.role === "user");
    if (original) item.append(chatButton("重新发送", () => void chatSend(view, original)));
  }
  if (message.receipt) item.append(chatReceipt(message.receipt));
  if (message.choices?.length) {
    const choices = node("div", "chat-ref-list");
    for (const choice of message.choices) {
      const actionScope = choice.kind === "project" ? {kind: "project", id: choice.id} : chatTaskActionScope(choice.id);
      if (!actionScope) continue;
      const button = chatButton(`引用 ${choice.title}`, () => {
        scope.actionScope = actionScope;
        chatSetReply(message, view);
        chatRenderContext();
      });
      choices.append(button);
    }
    item.append(choices);
  }
  const pending = proposals?.find(proposal => proposal.status === "pending");
  const card = message.card ?? message.metadata?.card;
  if (pending) item.append(chatProposalCard(scope, pending));
  else if (card) {
    const decisionId = card.id ?? card.decision_id ?? message.decision_id ?? message.metadata?.decision_id;
    const decision = card.type === "decision_card" ? chatResolveDecisionRecord(decisionId) : null;
    const isHistorical = card.status === "superseded" || card.status === "retracted";
    const record = decision && !isHistorical ? {...card, ...decision} : card;
    const rendered = chatRenderCard(workspaceChat.memory.retracted.has(decisionId) ? {...record, status: "retracted"} : record, `card-${message.id}`, {
      createdAt: message.created_at,
      episodeId: card.episode_id ?? decision?.episode_id,
      fastForwarded: Boolean(fastForwardEpisodeId),
      diagnosisEntry: ticketId => chatShowEpisodeCreation(card.suggested_episode_title, ticketId),
    });
    if (rendered) item.append(rendered);
    if (fastForwardEpisodeId) {
      const reopen = chatButton("返回原讨论", () => void chatOpenEpisodeById(fastForwardEpisodeId), "chat-card-link");
      reopen.dataset.chatFocus = `discussion-${message.id}`;
      item.append(reopen);
    }
  }
  for (const proposal of proposals ?? []) {
    if (proposal.status !== "pending") item.append(chatProposalCard(scope, proposal));
  }
  const manifest = message.manifest_summary ?? message.metadata?.manifest_summary;
  if (manifest || source || message.model_meta || message.diagnostic || message.referenced_tickets?.length || message.evidence_refs?.length) {
    const meta = message.model_meta ?? {};
    const count = message.evidence_refs?.length ?? 0;
    const summary = [count ? `依据 ${count} 项${scope.key ? "证据" : ""}` : "详情"];
    if (scope.key) {
      if (meta.model) summary.push(meta.model);
      if (Number.isFinite(meta.total_tokens)) summary.push(`${meta.total_tokens} tokens`);
      if (Number.isFinite(meta.elapsed_ms)) summary.push(`${(meta.elapsed_ms / 1000).toFixed(1)}s`);
    }
    const details = fold(manifest || summary.filter(Boolean).join(" · "), `message-${message.id}`, "chat-refs");
    const references = node("div", "chat-ref-list");
    for (const ref of [...(message.referenced_tickets ?? []), ...(message.evidence_refs ?? [])]) references.append(chatReference(ref));
    if (references.childNodes.length) details.append(references);
    if (source || message.model_meta || message.diagnostic) {
      const model = node("dl", "chat-values");
      pair(model, "来源", source);
      pair(model, "模型", meta.model);
      pair(model, "模型配置", meta.profile_id);
      pair(model, "耗时（毫秒）", meta.elapsed_ms);
      pair(model, "输入 Token", meta.input_tokens);
      pair(model, "输出 Token", meta.output_tokens);
      pair(model, "总 Token", meta.total_tokens);
      pair(model, "诊断", message.diagnostic);
      details.append(model);
    }
    item.append(details);
  }
  for (const receipt of message.memory_receipts ?? message.metadata?.memory_receipts ?? []) {
    if (!receipt.kind || receipt.kind === "standing_constraint") item.append(chatMemoryReceipt(receipt));
  }
  if (message.status !== "pending") {
    const reply = chatButton("回复", () => chatSetReply(message, view), "chat-quiet-button chat-message-reply");
    reply.dataset.chatFocus = `reply-${message.id}`;
    item.dataset.replyAvailable = "true";
    const actions = node("div", "chat-message-tools");
    actions.append(reply);
    if (!scope.key && message.status === "completed" && !chatFoldedEpisodeId(message)) {
      const excerpt = (message.text ?? "").replace(/\s+/g, " ").trim().slice(0, 24);
      const branch = chatButton("深聊", () => {
        chatShowEpisodeCreation(excerpt || `围绕 #${message.id} 的深入讨论`,
          milestone?.owner_ticket_id ?? milestone?.parent_job_id ?? message.selected_ticket ?? "", {anchorMessage: message});
      }, "chat-quiet-button chat-message-branch");
      branch.title = "从这条消息分叉开启一段深入讨论";
      branch.dataset.chatFocus = `branch-${message.id}`;
      actions.append(branch);
    }
    const foldControl = chatFoldControl(scope, message);
    if (foldControl) actions.append(foldControl);
    item.append(actions);
  }
  return item;
}

function chatDecisionEpisodeId(message) {
  const card = message?.card ?? message?.metadata?.card;
  if (card?.type !== "decision_card") return null;
  const id = card.id ?? card.decision_id ?? message.decision_id ?? message.metadata?.decision_id;
  return card.episode_id ?? chatResolveDecisionRecord(id)?.episode_id ?? null;
}

function chatEpisodeDecisionMessageId(episodeId, mainMessages) {
  if (!episodeId || !mainMessages?.length) return null;
  for (let i = mainMessages.length - 1; i >= 0; i--) {
    const msg = mainMessages[i];
    if (chatDecisionEpisodeId(msg) === episodeId) return msg.id;
  }
  return null;
}

function chatRenderThreadAnchor(episode, {foldedCount = 0, partial = false, anchorMsgId = null, branched = false, mainMessages = []} = {}) {
  const id = chatEpisodeIdentity(episode) ?? episode.scope_key;
  const canonical = chatCanonicalScopeKey(episode.scope_key ?? id);
  const isOpen = eveIsWindowVisible("thread") && workspaceChat.activeThread === canonical;
  const pill = node("aside", `chat-thread-anchor${foldedCount ? " chat-folded-anchor" : ""}${branched ? " is-branch" : ""}`);
  if (anchorMsgId) pill.id = `main-msg-${anchorMsgId}`;
  else pill.id = `main-episode-${id}`;
  if (foldedCount) pill.dataset.foldedEpisode = id;
  pill.dataset.status = episode.status ?? "active";
  pill.dataset.openInSide = String(isOpen);
  pill.tabIndex = -1;

  const openThread = () => {
    if (chatEpisodePattern.test(id)) void chatOpenEpisodeById(id);
    else openChatScope(canonical, episode.title);
  };

  const countParts = [];
  if (foldedCount) countParts.push(`${partial ? "已载 " : ""}折叠 ${foldedCount} 条`);
  if (Number.isFinite(episode.message_count) && episode.message_count > 0) countParts.push(`${episode.message_count} 条`);
  if (episode.status === "concluded") countParts.push("已带回");
  else if (episode.status === "archived_without_conclusion") countParts.push("已归档");
  const tooltipParts = [episode.title || "深入讨论"];
  if (Number.isFinite(episode.est_tokens) && episode.est_tokens > 0) tooltipParts.push(`~${episode.est_tokens} tok`);
  const stamp = episode.created_at ?? episode.updated_at;
  if (stamp && Number.isFinite(Date.parse(stamp))) tooltipParts.push(chatTimestampFormat.format(new Date(stamp)));

  const mainBtn = chatButton("", openThread, "chat-thread-pill-btn");
  mainBtn.dataset.chatFocus = `anchor-open-${id}`;
  mainBtn.title = tooltipParts.join(" · ");
  const glyph = episode.status === "concluded" ? "state-done" : "thread";
  mainBtn.append(icon(glyph), node("span", "chat-thread-pill-title", episode.title || "深入讨论"));
  if (countParts.length) mainBtn.append(node("span", "chat-thread-pill-meta", countParts.join(" · ")));
  if (episode.has_draft || episode.has_pending_proposal) {
    const dot = node("span", "chat-pending-dot");
    dot.title = episode.has_draft ? "有待审结论" : "有待确认提案";
    mainBtn.append(dot);
  }
  mainBtn.append(icon("chevron"));

  const hoverActions = node("div", "chat-thread-pill-actions");
  if (chatEpisodePattern.test(id)) {
    const cite = chatButton("引用", () => chatCiteEpisode(episode), "chat-quiet-button");
    cite.dataset.chatFocus = `anchor-cite-${id}`;
    cite.title = "让主聊天助手本轮读取该深入讨论";
    hoverActions.append(cite);
  }
  if (episode.status === "concluded") {
    const decMsgId = chatEpisodeDecisionMessageId(id, mainMessages);
    if (decMsgId) {
      hoverActions.append(chatButton("看结论", () => void chatJump(decMsgId, workspaceChat.mainUi), "chat-quiet-button"));
    }
  }
  pill.append(mainBtn);
  if (hoverActions.childNodes.length) pill.append(hoverActions);
  return pill;
}

function chatRenderStream(view) {
  if (!view) return;
  const scope = chatViewScope(view);
  if (!scope) {
    view.historyButton.hidden = true;
    view.stream.replaceChildren(node("p", "chat-status", "从主聊天时间线点击任意深入讨论，即可在此并排展开。"));
    view.streamSignature = "__empty_thread__";
    return;
  }
  const isMain = view.kind === "main";
  const messages = [...scope.messages.values()].sort((a, b) => a.id - b.id);
  const proposals = [...scope.proposals.values()];
  const now = Date.now();
  const today = chatDateFormat.format(now);
  const boundary = isMain && workspaceChat.focusBoundary;
  const cards = messages.map(message => message.card ?? message.metadata?.card).filter(Boolean);
  const allEpisodes = isMain ? chatAllEpisodes() : [];
  const signature = JSON.stringify([view.kind, eveAssistantFirst(), scope.key, scope.loaded, today, messages, proposals,
    [...scope.proposalBusy], assistantPilot.retiringProject, [...scope.proposalErrors], scope.error, [...scope.stages], boundary,
    scope.foldSelection, isMain ? allEpisodes : null,
    isMain ? workspaceChat.activeThread : null, isMain ? eveIsWindowVisible("thread") : null,
    workspaceChat.activeDecisions, workspaceChat.memory.records, [...workspaceChat.memory.retracted],
    workspaceChat.decisionsSummary?.latest, chatLiveCardSignature(cards)]);
  view.historyButton.hidden = !scope.hasHistory;
  view.historyButton.disabled = scope.historyPending;
  view.historyButton.textContent = scope.historyPending ? "正在加载更早消息…" : "加载更早消息";
  if (view.streamSignature === signature) return;
  view.streamSignature = signature;
  const folds = view.foldStates.get(scope.key) ?? new Map();
  const focused = view.stream.contains(document.activeElement) ? document.activeElement.dataset.chatFocus : null;
  const group = new Map();
  for (const proposal of proposals) {
    if (!group.has(proposal.message_id)) group.set(proposal.message_id, []);
    group.get(proposal.message_id).push(proposal);
  }

  // Classify episodes for main timeline placement
  const foldedEpisodeIds = new Set();
  const branchesByMsg = new Map();
  const fastForwarded = new Map();
  const standaloneEpisodes = [];
  if (isMain) {
    for (const msg of messages) {
      const fid = chatFoldedEpisodeId(msg);
      if (chatEpisodePattern.test(fid)) foldedEpisodeIds.add(fid);
    }
    const loadedMsgIds = new Set(messages.map(msg => msg.id));
    const visibleMessages = messages.filter(msg => !chatEpisodeIdPattern.test(chatFoldedEpisodeId(msg)));
    const nextVisible = new Map(visibleMessages.slice(1).map((msg, i) => [visibleMessages[i].id, msg]));
    const earliestMsgTime = messages.length ? Date.parse(messages[0].created_at) : NaN;
    for (const ep of allEpisodes) {
      const id = chatEpisodeIdentity(ep);
      if (!id || foldedEpisodeIds.has(id)) continue;
      if (ep.anchor_message_id && loadedMsgIds.has(ep.anchor_message_id)) {
        const next = nextVisible.get(ep.anchor_message_id);
        if (ep.status === "concluded" && chatDecisionEpisodeId(next) === id
            && !group.get(next.id)?.some(proposal => proposal.status === "pending")) {
          fastForwarded.set(next.id, id);
          continue;
        }
        if (!branchesByMsg.has(ep.anchor_message_id)) branchesByMsg.set(ep.anchor_message_id, []);
        branchesByMsg.get(ep.anchor_message_id).push(ep);
      } else if (!ep.anchor_message_id) {
        const epTime = Date.parse(ep.created_at ?? ep.updated_at ?? "");
        if (messages.length && scope.hasHistory && Number.isFinite(earliestMsgTime) && Number.isFinite(epTime) && epTime < earliestMsgTime) {
          continue;
        }
        standaloneEpisodes.push(ep);
      }
    }
    for (const list of branchesByMsg.values()) {
      list.sort((a, b) => (a.created_at || "").localeCompare(b.created_at || "") || String(a.id).localeCompare(String(b.id)));
    }
    standaloneEpisodes.sort((a, b) => (a.created_at || "").localeCompare(b.created_at || "") || String(a.id).localeCompare(String(b.id)));
  }

  const fragment = document.createDocumentFragment();
  if (scope.error) fragment.append(node("p", "chat-feedback", scope.error));
  if (!messages.length && !standaloneEpisodes.length && !scope.error) {
    const emptyText = scope.loaded
      ? (isMain ? "发送消息开始对话。" : "直接输入即可展开独立讨论，不会干扰主线上下文。")
      : "正在读取对话…";
    fragment.append(node("p", "chat-status", emptyText));
  }

  let previousDate = "";
  let previousStamp = null;
  let previousTicket = "";
  const yesterday = chatDateFormat.format(now - 86400000);
  const appendDateStamp = (iso) => {
    const date = new Date(iso);
    const dateLabel = Number.isNaN(date.getTime()) ? "" : chatDateFormat.format(date);
    if (!dateLabel) return;
    if (previousDate !== dateLabel || date - previousStamp >= 5 * 60 * 1000) {
      const day = dateLabel === today ? "今天" : dateLabel === yesterday ? "昨天" : dateLabel;
      const clock = chatClockFormat.format(date);
      const segment = node("time", "chat-date", previousDate === dateLabel ? clock : `${day} ${clock}`);
      segment.dateTime = iso;
      segment.title = chatTimestampFormat.format(date);
      fragment.append(segment);
    }
    previousDate = dateLabel;
    previousStamp = date;
  };

  let showBoundary = boundary !== false && boundary != null && (!scope.hasHistory || messages.some(message => message.id <= boundary));
  const appendBoundary = () => {
    fragment.append(node("div", "chat-focus-boundary", "新的关注焦点"));
    showBoundary = false;
  };

  let epCursor = 0;
  const flushStandaloneBefore = (msgIso) => {
    if (!isMain) return;
    const msgTime = Date.parse(msgIso);
    while (epCursor < standaloneEpisodes.length) {
      const ep = standaloneEpisodes[epCursor];
      const epIso = ep.created_at ?? ep.updated_at ?? "";
      const epTime = Date.parse(epIso);
      if (Number.isFinite(msgTime) && Number.isFinite(epTime) && epTime > msgTime) break;
      if (epIso) appendDateStamp(epIso);
      fragment.append(chatRenderThreadAnchor(ep, {mainMessages: messages}));
      epCursor++;
    }
  };

  const renderedBranches = new Set();
  for (const message of messages) {
    flushStandaloneBefore(message.created_at);
    if (showBoundary && message.id > boundary) appendBoundary();
    const folded = isMain ? chatFoldedAnchor(scope, message, messages) : false;
    if (folded) {
      if (folded !== true) {
        fragment.append(folded);
        const fid = chatFoldedEpisodeId(message);
        for (const orig of messages) {
          if (chatFoldedEpisodeId(orig) !== fid) continue;
          for (const branch of branchesByMsg.get(orig.id) ?? []) {
            const bid = chatEpisodeIdentity(branch);
            if (renderedBranches.has(bid)) continue;
            renderedBranches.add(bid);
            fragment.append(chatRenderThreadAnchor(branch, {branched: true, mainMessages: messages}));
          }
        }
      }
      continue;
    }
    appendDateStamp(message.created_at);
    const ticket = message.selected_ticket ?? "";
    const user = isMain && message.role === "user";
    const bubble = chatMessage(view, scope, message, group.get(message.id), user && ticket !== previousTicket, fastForwarded.get(message.id));
    if (chatFoldSelected(scope, message)) bubble.dataset.foldSelected = "true";
    fragment.append(bubble);
    if (user) previousTicket = ticket;
    if (isMain && branchesByMsg.has(message.id)) {
      for (const branch of branchesByMsg.get(message.id)) {
        const bid = chatEpisodeIdentity(branch);
        if (renderedBranches.has(bid)) continue;
        renderedBranches.add(bid);
        fragment.append(chatRenderThreadAnchor(branch, {branched: true, mainMessages: messages}));
      }
    }
  }
  while (epCursor < standaloneEpisodes.length) {
    const ep = standaloneEpisodes[epCursor++];
    const epIso = ep.created_at ?? ep.updated_at ?? "";
    if (epIso) appendDateStamp(epIso);
    fragment.append(chatRenderThreadAnchor(ep, {mainMessages: messages}));
  }
  if (showBoundary) appendBoundary();
  const selection = isMain ? chatFoldSelectionForm(scope) : null;
  if (selection) fragment.append(selection);
  for (const detail of fragment.querySelectorAll("details[data-fold]")) {
    if (folds.has(detail.dataset.fold)) detail.open = folds.get(detail.dataset.fold);
    detail.addEventListener("toggle", () => {
      if (!detail.isConnected) return;
      folds.set(detail.dataset.fold, detail.open);
    });
  }
  view.foldStates.set(scope.key, folds);
  view.stream.replaceChildren(fragment);
  if (isMain) chatUpdateTextPreviews(view);
  if (focused) [...view.stream.querySelectorAll("[data-chat-focus]")]
    .find(element => element.dataset.chatFocus === focused)?.focus({preventScroll: true});
}

const chatContextTokenLimit = 131072;

function chatRenderSettings() {
  const chat = workspaceChat;
  const ui = chat.mainUi;
  if (!ui) return;
  const settings = chat.settings;
  let modelText = "模型设置";
  let modelTitle = "正在读取对话设置";
  if (settings) {
    const model = settings.active_model?.model || "智能对话";
    modelText = model;
    modelTitle = `${model} · 打开对话设置`;
    if (settings.mode === "smart" && !settings.model_available) modelTitle += " · 模型不可用时回退到规则";
  }
  iconLabel(ui.settingsButton, "model", modelText);
  ui.settingsButton.title = modelTitle;
  ui.settingsButton.setAttribute("aria-label", modelTitle);
  ui.settingsButton.disabled = !settings;
  if (!ui.settings.hidden) {
    ui.settingFields.disabled = chat.settingBusy || !settings;
    ui.modelSettingsButton.hidden = Boolean(settings?.relay_read_only_secrets);
    ui.relayStatus.hidden = !settings?.relay_read_only_secrets;
    const profiles = [...modelProfiles.values()];
    const active = settings?.active_model;
    if (active && !modelProfiles.has(active.id)) profiles.push(active);
    const signature = JSON.stringify(profiles.map(profile => [profile.id, profile.label, profile.model]));
    if (signature !== ui.profileSignature) {
      const value = ui.settingProfile.value || settings?.model_profile_id || "";
      ui.profileSignature = signature;
      ui.settingProfile.replaceChildren(new Option("工作台默认模型", ""), ...profiles.map(profile =>
        new Option(profile.label ? `${profile.label} · ${profile.model}` : profile.model || profile.id, profile.id)));
      if (value && ![...ui.settingProfile.options].some(option => option.value === value)) {
        ui.settingProfile.add(new Option(`${value}（当前不可用）`, value));
      }
      ui.settingProfile.value = value;
    }
  }
}

function chatSettingsToggle() {
  const ui = workspaceChat.mainUi;
  const settings = workspaceChat.settings;
  ui.settings.hidden = !ui.settings.hidden;
  ui.settingsButton.setAttribute("aria-expanded", String(!ui.settings.hidden));
  if (ui.settings.hidden || !settings) return;
  workspaceChat.memoryOpen = false;
  chatRenderGroups();
  ui.settingNotice.textContent = "";
  ui.profileSignature = null;
  chatRenderSettings();
  ui.settingMode.value = settings.mode;
  ui.settingProfile.value = settings.model_profile_id;
  ui.settingMainBudget.value = Math.max(512, Math.min(chatContextTokenLimit, settings.main_input_budget ?? 32768));
  ui.settingDeepBudget.value = Math.max(512, Math.min(chatContextTokenLimit, settings.deep_input_budget ?? 65536));
  ui.settingExpand.checked = Boolean(settings.allow_auto_expand);
  ui.settingExpandBudget.value = Math.max(0, Math.min(chatContextTokenLimit, settings.auto_expand_max_tokens ?? 6000));
  ui.settingExpandBudget.disabled = !ui.settingExpand.checked;
  ui.settingAdvanced.open = false;
  ui.settingProfile.focus();
}

async function chatUpdateSettings(path, payload) {
  const chat = workspaceChat;
  const ui = chat.mainUi;
  if (chat.settingBusy) return;
  chat.settingBusy = true;
  ui.settingNotice.textContent = "";
  chatRenderSettings();
  try {
    const result = await api(`/chat/${path}`, payload);
    chatMerge(result, chatScope(""));
    ui.settingNotice.textContent = path === "reset" ? "已切换关注焦点。" : "对话设置已保存。";
    chatRender();
  } catch (error) {
    ui.settingNotice.textContent = error.message;
  } finally {
    chat.settingBusy = false;
    chatRenderSettings();
    chatSchedule(0);
  }
}

function chatBuildSettings(ui) {
  ui.settings = node("form", "chat-settings");
  ui.settings.id = "chat-settings";
  ui.settings.hidden = true;
  ui.settingFields = node("fieldset", "chat-setting-fields");
  ui.settingProfile = node("select");
  const model = node("label", "field", "对话模型");
  model.append(ui.settingProfile);
  ui.settingFields.append(model);
  ui.settingAdvanced = node("details", "chat-settings-advanced");
  ui.settingAdvanced.append(node("summary", "", "高级设置"));
  const advancedBody = node("div", "chat-settings-advanced-body");
  ui.settingMainBudget = node("input");
  Object.assign(ui.settingMainBudget, {type: "number", min: "512", max: chatContextTokenLimit, step: "1", required: true});
  ui.settingDeepBudget = node("input");
  Object.assign(ui.settingDeepBudget, {type: "number", min: "512", max: chatContextTokenLimit, step: "1", required: true});
  for (const [label, control] of [["主聊上下文长度（Token）", ui.settingMainBudget], ["深聊上下文长度（Token）", ui.settingDeepBudget]]) {
    const field = node("label", "field", label);
    field.append(control);
    advancedBody.append(field);
  }
  const autoExpand = node("label", "chat-proposal-check");
  ui.settingExpand = node("input");
  ui.settingExpand.type = "checkbox";
  autoExpand.append(ui.settingExpand, "允许助手按需展开折叠上下文");
  const budget = node("label", "field", "单轮自动展开长度（Token）");
  ui.settingExpandBudget = node("input");
  Object.assign(ui.settingExpandBudget, {type: "number", min: "0", max: chatContextTokenLimit, step: "1", required: true, disabled: true});
  budget.append(ui.settingExpandBudget);
  ui.settingExpand.addEventListener("change", () => { ui.settingExpandBudget.disabled = !ui.settingExpand.checked; });
  const mode = node("label", "field", "对话模式");
  ui.settingMode = node("select");
  ui.settingMode.add(new Option("智能对话", "smart"));
  ui.settingMode.add(new Option("离线纯规则", "rule_only"));
  mode.append(ui.settingMode);
  for (const control of [ui.settingMainBudget, ui.settingDeepBudget, ui.settingExpandBudget]) {
    control.addEventListener("invalid", () => { ui.settingAdvanced.open = true; });
  }
  advancedBody.append(autoExpand, budget, mode);
  ui.settingAdvanced.append(advancedBody);
  ui.settingFields.append(ui.settingAdvanced);
  const actions = node("div", "chat-tools");
  const save = node("button", "button primary small", "保存设置");
  save.type = "submit";
  ui.modelSettingsButton = chatButton("管理工作台模型", openModelSettings);
  actions.append(save, chatButton("切换关注焦点", () => {
    if (window.confirm("在主线建立新的焦点边界，不再默认带入此前闲聊。历史消息、深聊与有效约定仍完整保留并可追溯或引用。")) {
      void chatUpdateSettings("reset", {});
    }
  }), ui.modelSettingsButton);
  ui.relayStatus = node("p", "chat-status", "中继连接可选用现有模型。模型凭据由工作台本机管理。");
  ui.relayStatus.hidden = true;
  ui.settingNotice = node("p", "chat-feedback");
  ui.settingNotice.setAttribute("role", "status");
  ui.settingFields.append(actions);
  ui.settings.append(ui.settingFields, ui.relayStatus, ui.settingNotice);
  ui.settings.addEventListener("submit", event => {
    event.preventDefault();
    void chatUpdateSettings("settings", {
      mode: ui.settingMode.value, model_profile_id: ui.settingProfile.value,
      main_input_budget: ui.settingMainBudget.valueAsNumber, deep_input_budget: ui.settingDeepBudget.valueAsNumber,
      allow_auto_expand: ui.settingExpand.checked,
      ...(ui.settingExpand.checked ? {auto_expand_max_tokens: ui.settingExpandBudget.valueAsNumber} : {}),
    });
  });
}

function chatRender(scopeChanged = false) {
  if (chatOverviewVisible()) renderDetail();
  const chat = workspaceChat;
  if (!chat.mainUi) return;
  if (!scopeChanged) chatSaveScroll();
  if (scopeChanged) {
    const main = chatScope("");
    if (chat.mainUi.input.value !== main.draft) chat.mainUi.input.value = main.draft;
    const thread = chatThreadCurrent();
    if (chat.threadUi) chat.threadUi.input.value = thread?.draft ?? "";
  }
  chatRenderContext();
  chatRenderSettings();
  chatRenderTopics();
  chatRenderMemory();
  chatRenderGroups();
  if (chatViewVisible(chat.mainUi)) {
    chatRenderStream(chat.mainUi);
    chatRenderComposer(chat.mainUi);
  }
  if (chat.threadUi && eveIsWindowVisible("thread")) {
    chatRenderStream(chat.threadUi);
    chatRenderComposer(chat.threadUi);
  }
  chatRestoreScroll();
}

function chatMakeWindowHeader(windowId, glyph, titleText, titleId, alignIcon, {minimizable = true} = {}) {
  const header = node("header", "chat-header eve-win-bar");
  const lead = node("div", "eve-win-lead");
  const title = iconLabel(node("h2", "chat-heading heading-label eve-win-title"), glyph, titleText);
  title.id = titleId;
  const winControls = node("div", "eve-win-controls");
  const alignBtn = node("button", "eve-win-btn eve-win-layout");
  alignBtn.type = "button";
  alignBtn.dataset.winLayoutFor = windowId;
  alignBtn.title = "窗口摆放（全屏 / 左侧对齐 / 右侧对齐 / 居中 / 自由浮窗）";
  alignBtn.setAttribute("aria-label", "窗口摆放");
  alignBtn.setAttribute("aria-haspopup", "menu");
  alignBtn.setAttribute("aria-expanded", "false");
  alignBtn.replaceChildren(icon(alignIcon));
  winControls.append(alignBtn);
  if (minimizable) {
    const minBtn = node("button", "eve-win-btn eve-win-min");
    minBtn.type = "button";
    minBtn.dataset.winMinimize = windowId;
    minBtn.title = "最小化到左侧栏";
    minBtn.setAttribute("aria-label", `最小化${titleText}窗口`);
    minBtn.replaceChildren(icon("win-min"));
    winControls.append(minBtn);
  }
  const closeBtn = node("button", "eve-win-btn eve-win-close");
  closeBtn.type = "button";
  closeBtn.dataset.winClose = windowId;
  closeBtn.title = minimizable ? `关闭${titleText}窗口` : "收起到主时间线";
  closeBtn.setAttribute("aria-label", minimizable ? `关闭${titleText}窗口` : "收起深入讨论");
  closeBtn.replaceChildren(icon("close"));
  winControls.append(closeBtn);
  header.append(lead, title, winControls);
  return {header, title};
}

function chatBindComposer(view, composer) {
  composer.addEventListener("submit", event => {
    event.preventDefault();
    if (!view.composing) void chatSend(view);
  });
  view.input.addEventListener("input", () => {
    const scope = chatViewScope(view);
    if (!scope) return;
    scope.draft = view.input.value;
    scope.draftVersion++;
    chatRenderComposer(view);
  });
  view.input.addEventListener("compositionstart", () => { view.composing = true; });
  view.input.addEventListener("compositionend", () => { view.composing = false; });
  view.input.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229 || view.composing) return;
    event.preventDefault();
    composer.requestSubmit();
  });
}

function startWorkspaceChat() {
  const chat = workspaceChat;
  if (chat.mainUi) return;

  // 1. Main Chat Window (#task-dialogue) — always pure Main Timeline
  const main = chat.mainUi = {
    kind: "main", root: $("#task-dialogue"), toggle: $("#assistant-toggle"), foldStates: new Map(),
  };
  const mainHead = chatMakeWindowHeader("assistant", "assistant", chatAssistantName, "chat-title", "align-right");
  main.title = mainHead.title;

  main.settingsButton = chatButton("对话设置", chatSettingsToggle, "button secondary small chat-model-button");
  main.settingsButton.title = "对话设置与模型切换";
  main.settingsButton.setAttribute("aria-controls", "chat-settings");
  main.settingsButton.setAttribute("aria-expanded", "false");

  main.memoryButton = chatButton("约定 0", () => {
    workspaceChat.memoryOpen = !workspaceChat.memoryOpen;
    if (workspaceChat.memoryOpen) {
      main.settings.hidden = true;
      main.settingsButton.setAttribute("aria-expanded", "false");
      void chatLoadDecisions();
    }
    chatRenderGroups();
  }, "button secondary small chat-subbar-pill");
  main.memoryButton.setAttribute("aria-controls", "chat-memory-panel");
  main.memoryButton.setAttribute("aria-expanded", "false");
  main.memoryButton.title = "查看与管理长期约定与工作备忘";

  const subbar = node("div", "chat-subbar");
  subbar.append(main.settingsButton, main.memoryButton);

  chatBuildSettings(main);

  // Compact Memory Drawer (toggled from subbar pin button)
  main.memoryPanel = node("section", "chat-drawer chat-memory-drawer");
  main.memoryPanel.id = "chat-memory-panel";
  main.memoryPanel.hidden = true;
  main.memoryStatus = node("p", "chat-status");
  main.memoryStatus.setAttribute("role", "status");
  main.memoryList = node("div", "chat-memory-list");
  for (const [key, label] of [["memoryDecisions", "有效决议与长期约定"], ["memoryNotes", "静默工作备忘"]]) {
    const list = main[key] = node("section");
    list.hidden = true;
    list.append(node("h3", null, label), node("ul"));
    main.memoryList.append(list);
  }
  main.memoryMore = chatButton("加载更多记忆", () => void chatLoadDecisions(true));
  const memoryCreate = node("div");
  const addMemory = chatButton("+ 新增约定/备忘", () => {
    if (memoryCreate.firstChild) return;
    const form = chatDecisionForm(null, () => {
      memoryCreate.replaceChildren();
      addMemory.focus();
    });
    memoryCreate.append(form);
    form.querySelector("input").focus();
  });
  main.memoryPanel.append(main.memoryStatus, main.memoryList, main.memoryMore, addMemory, memoryCreate);

  main.decisionAlerts = node("details", "chat-decision-alerts");
  main.decisionAlerts.hidden = true;
  main.decisionAlerts.open = true;
  main.decisionAlertSummary = node("summary");
  main.decisionAlertList = node("ul", "chat-decision-dispositions");
  main.decisionAlerts.append(main.decisionAlertSummary, main.decisionAlertList);

  const history = node("section", "chat-history");
  history.setAttribute("aria-label", "对话记录");
  main.stream = node("div", "chat-stream");
  main.stream.tabIndex = 0;
  main.historyButton = chatButton("加载更早消息", () => void chatHistory(chatScope("")));
  main.historyButton.hidden = true;
  history.append(main.historyButton, main.stream);

  const composer = node("form", "chat-compose");
  const intakeRow = node("div", "pilot-compose-tools");
  main.intakeButton = chatButton("＋ 接入材料", () => openAssistantIntake(), "button secondary small");
  main.intakeButton.setAttribute("aria-controls", "project-intake");
  main.intakeButton.setAttribute("aria-expanded", "false");
  intakeRow.append(main.intakeButton);
  main.intakeSlot = node("div", "assistant-intake-slot");
  main.taskBar = node("div", "chat-task-bar");
  main.taskBar.hidden = true;
  main.reply = node("div", "chat-reply");
  main.reply.hidden = true;
  main.input = node("textarea", "chat-composer");
  Object.assign(main.input, {id: "task-question", rows: 1, maxLength: 8000, placeholder: "输入消息（Shift + Enter 换行）"});
  main.input.setAttribute("aria-label", "对话消息");
  const actions = node("div", "chat-compose-actions");
  main.send = node("button", "button primary", "发送");
  main.send.type = "submit";
  actions.append(chatBuildFeedback(main), main.send);
  const composeBox = node("div", "chat-compose-box");
  composeBox.append(main.input, actions);
  composer.append(intakeRow, chatBuildScopeChoice(main), main.taskBar, main.reply, composeBox);
  chatBindComposer(main, composer);

  main.root.setAttribute("aria-labelledby", main.title.id);
  main.root.replaceChildren(mainHead.header, buildPilotDock(), subbar, main.settings, main.memoryPanel, main.decisionAlerts, history, main.intakeSlot, composer);
  new ResizeObserver(() => chatUpdateTextPreviews(main)).observe(main.stream);

  // 2. Ephemeral Subagent-Style Side-Chat Window (#chat-thread-window)
  const threadRoot = $("#chat-thread-window");
  if (threadRoot) {
    const thread = chat.threadUi = {
      kind: "thread", root: threadRoot, foldStates: new Map(),
    };
    const threadHead = chatMakeWindowHeader("thread", "thread", "深入讨论", "thread-title", "win-align", {minimizable: false});
    thread.title = threadHead.title;
    thread.subbar = node("div", "thread-subbar");
    thread.subbar.hidden = true;

    const threadHistory = node("section", "chat-history");
    threadHistory.setAttribute("aria-label", "深入讨论记录");
    thread.stream = node("div", "chat-stream");
    thread.stream.tabIndex = 0;
    thread.historyButton = chatButton("加载更早消息", () => void chatHistory(chatThreadCurrent()));
    thread.historyButton.hidden = true;
    threadHistory.append(thread.historyButton, thread.stream);

    const threadComposer = node("form", "chat-compose");
    chatBuildEpisodeComposer(thread, threadComposer);
    thread.reply = node("div", "chat-reply");
    thread.reply.hidden = true;
    thread.input = node("textarea", "chat-composer");
    Object.assign(thread.input, {id: "thread-question", rows: 1, maxLength: 8000, placeholder: "在此展开深入讨论（Shift + Enter 换行）"});
    thread.input.setAttribute("aria-label", "深入讨论消息");
    const tActions = node("div", "chat-compose-actions");
    thread.send = node("button", "button primary", "发送");
    thread.send.type = "submit";
    tActions.append(chatBuildFeedback(thread), thread.send);
    const tBox = node("div", "chat-compose-box");
    tBox.append(thread.input, tActions);
    threadComposer.append(chatBuildScopeChoice(thread), thread.reply, tBox);
    chatBindComposer(thread, threadComposer);

    thread.root.setAttribute("aria-labelledby", thread.title.id);
    thread.root.replaceChildren(threadHead.header, thread.subbar, threadHistory, threadComposer);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      chatSchedule(0);
      if (eveAssistantFirst() && assistantPilot.syncQueued) schedulePilotRefresh();
    }
  });
}


const chatCardTitles = {
  task_briefing: "工单简报", comparison_card: "证据对照", digest_card: "工作台摘要",
  diagnosis_card: "诊断证据", decision_card: "决策卡",
};

const chatComparisonLabels = {
  same_scope: "同口径", different: "有差异", unknown: "口径未知", same: "相同",
};

const chatComparisonDimensions = {
  project_id: "工程", candidate_or_run: "候选或运行", input_scope: "输入范围",
  hardware: "硬件", cache_state: "缓存状态", measurement_basis: "测量依据",
};

const chatDigestSections = [
  ["needs_attention", "需要关注"], ["newly_finished", "最近完成"], ["active", "进行中"],
];

function chatCardMeasure(value, unit, multiplier = 1) {
  return Number.isFinite(value) ? measuredValue(value * multiplier, unit) : null;
}

function chatCardBadge(label, tone) {
  const item = node("span", "chat-card-badge", label);
  item.dataset.tone = tone;
  if (["same_scope", "same"].includes(tone)) iconLabel(item, "shield", label);
  else if (tone === "different") iconLabel(item, "warning", label);
  return item;
}

function chatCardFields(parent, fields) {
  const values = node("dl", "chat-card-fields");
  for (const [label, value, numeric] of fields) {
    const description = format(value);
    if (!description) continue;
    const row = node("div", "chat-card-field");
    row.append(node("dt", null, label), node("dd", numeric ? "chat-card-number" : null, description));
    values.append(row);
  }
  if (values.childNodes.length) parent.append(values);
}

function chatCardList(parent, label, values = []) {
  if (!values.length) return;
  const list = node("ul", "chat-card-list");
  for (const value of values) list.append(node("li", null, value));
  parent.append(node("h5", "chat-card-subheading", label), list);
}

function chatCardTable(parent, label, columns, rows) {
  if (!rows.length) return;
  const wrap = node("div", "chat-card-table-wrap");
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", label);
  const table = node("table", "chat-card-table");
  const titles = node("tr");
  for (const [heading, , numeric] of columns) {
    const cell = node("th", numeric ? "chat-card-number" : null, heading);
    cell.scope = "col";
    titles.append(cell);
  }
  const header = node("thead");
  header.append(titles);
  const body = node("tbody");
  for (const row of rows) {
    const line = node("tr");
    for (const [index, [, value, numeric]] of columns.entries()) {
      const cell = node(index === 0 ? "th" : "td", numeric ? "chat-card-number" : null);
      if (index === 0) cell.scope = "row";
      cell.append(value(row) ?? "—");
      line.append(cell);
    }
    body.append(line);
  }
  table.append(header, body);
  wrap.append(table);
  parent.append(node("h5", "chat-card-subheading", label), wrap);
}

function chatCardTicket(ticket, kind = "task", label = ticket?.title ?? ticket?.ticket_id, anchors = ["task-detail-heading"]) {
  return chatReference({...ticket, kind, label}, "chat-card-link", anchors);
}

function chatCardLiveStatus(parent, ticket, {showProgress = true} = {}) {
  const current = liveTicketState(ticket.ticket_id);
  const status = current?.status ?? ticket.status;
  if (status) parent.append(badge(status));
  if (ticket.status && statusLabel(ticket.status) !== statusLabel(status)) {
    parent.append(node("span", "chat-status", `快照 ${statusLabel(ticket.status)} → 当前 ${statusLabel(status)}`));
  }
  if (!showProgress) return;
  const nonlinear = isNonlinearTask(current) || isNonlinearTask(ticket);
  const progress = nonlinear ? (current?.research_progress ?? ticket.research_progress)?.summary_line
    : chatProgressText(current?.progress ?? ticket.progress);
  if (progress) parent.append(node("span", "chat-card-progress", nonlinear ? progress : `进度 ${progress}`));
}

function chatProgressText(progress) {
  return Number.isFinite(progress?.completed) && Number.isFinite(progress?.total)
    ? `${progress.completed} / ${progress.total}` : null;
}

function chatCardUpdateLink(parent, ticket, createdAt, anchors, foldKey) {
  const live = liveTicketState(ticket.ticket_id);
  if (!(Date.parse(live?.updated_at) > Date.parse(createdAt))) return;
  const link = chatReference({...ticket, kind: "comparison", label: "工单有更新 · 查看最新"}, "chat-card-update", anchors);
  link.dataset.chatFocus = `${foldKey}-update-${ticket.ticket_id}`;
  link.title = `查看更新后的工单证据 · ${chatTimestampFormat.format(new Date(live.updated_at))}`;
  parent.append(link);
}

function chatLiveCardSignature(cards) {
  const ids = new Set();
  for (const card of cards) {
    for (const list of [card.tickets, card.sync_amendment_targets, card.needs_attention, card.newly_finished, card.active]) {
      for (const row of list ?? []) if (row.ticket_id) ids.add(row.ticket_id);
    }
  }
  return [...ids].map(id => [id, liveTicketState(id)]);
}

function chatCardAcceptance(parent, acceptance = {}) {
  const labels = {
    objective_met: "已达成目标", user_stopped: "用户已结束",
    stage_delivered: "阶段交付", unresolved: "待验收", unrecorded: "未记录",
  };
  chatCardFields(parent, [
    ["验收状态", labels[acceptance.state] ?? acceptance.state], ["达成目标", acceptance.objective_met],
    ["最低改善要求", chatCardMeasure(acceptance.min_improvement_percent, "%"), true],
  ]);
  chatCardList(parent, "待补验收项", acceptance.missing);
}

function chatTaskBriefingBody(parent, card, foldKey) {
  for (const ticket of card.tickets ?? []) {
    const item = node("section", "chat-card-section");
    const heading = node("div", "chat-card-item-title");
    heading.append(node("h4", null, ticket.title ?? ticket.ticket_id));
    if (card.tickets.length > 1) chatCardLiveStatus(heading, ticket, {showProgress: false});
    item.append(heading);
    const live = liveTicketState(ticket.ticket_id);
    const nonlinear = isNonlinearTask(ticket) || isNonlinearTask(live);
    const projected = live?.research_progress ?? ticket.research_progress;
    const stepCount = nonlinear ? null : chatProgressText(live?.progress ?? ticket.progress);
    const stage = nonlinear ? null : live ? live.stage : ticket.stage;
    const attention = live?.attention ?? ticket.attention_count ?? ticket.attention ?? ticket.pending_attention;
    chatCardFields(item, [["目标", ticket.objective], ["规划与探索动态", nonlinear ? projected?.summary_line : null],
      ["步骤进度", stepCount, true], ["阶段", kinds[stage] ?? stage],
      ["算子", ticket.operator], ["需关注", attention]]);
    if (!nonlinear) chatCardFields(item, [
      ["冠军候选", ticket.champion_candidate_id],
      ["纯核耗时", chatCardMeasure(ticket.best_kernel_us, " μs"), true],
      ["端到端耗时", chatCardMeasure(ticket.best_e2e_us, " μs"), true],
      ["中位降幅", chatCardMeasure(ticket.median_reduction_percent, "%"), true],
      ["缓存状态", ticket.cache_state == null ? null : chatCardCache(ticket.cache_state)],
    ]);
    chatCardAcceptance(item, card.briefings?.find(row => row.ticket_id === ticket.ticket_id)?.acceptance);
    const actions = node("div", "chat-card-actions");
    const locate = chatCardTicket(ticket, "task", "定位工单");
    const focusPrefix = `${foldKey}-${ticket.ticket_id}`;
    locate.dataset.chatFocus = `${focusPrefix}-locate`;
    actions.append(locate);
    const episodes = chatRelatedEpisodes(ticket.ticket_id, live?.project_id ?? ticket.project_id);
    const episode = episodes.find(item =>
      item.entity_refs.some(ref => ref.kind === "ticket" && ref.id === ticket.ticket_id)) ?? episodes[0];
    const discuss = chatButton("进入深入讨论", () => {
      if (episode) void chatOpenEpisodeById(chatEpisodeIdentity(episode));
      else chatShowEpisodeCreation(ticket.title, ticket.ticket_id);
    });
    discuss.dataset.chatFocus = `${focusPrefix}-discuss`;
    actions.append(discuss);
    if (nonlinear ? projected?.deliveries?.has_delivery
      : (live?.status ?? ticket.status) === "completed" && (live?.hasDelivery || ticket.has_delivery)) {
      const delivery = chatCardTicket(ticket, "task", "查看交付", ["task-delivery", "task-stage-deliveries"]);
      delivery.dataset.chatFocus = `${focusPrefix}-delivery`;
      actions.append(delivery);
    }
    if (attention > 0) {
      const pending = chatCardTicket(ticket, "task", "查看待处理事项", ["task-attention"]);
      pending.dataset.chatFocus = `${focusPrefix}-pending`;
      actions.append(pending);
    }
    item.append(actions);
    parent.append(item);
  }
}

function chatCardCache(value) {
  if (value === true) return "已驱逐";
  if (value === false) return "未驱逐";
  return {cold_l2_evicted: "L2 已驱逐", warm_no_eviction: "热缓存 · 未驱逐", cold: "冷缓存", warm: "热缓存"}[value]
    ?? (value === "unknown" || value == null ? "未知" : format(value));
}

function chatCardBasis(value) {
  return {paired: "配对计时", independent: "独立计时", unknown: "未知"}[value] ?? format(value);
}

function chatComparisonBody(parent, card, createdAt, foldKey) {
  const tickets = new Map((card.tickets ?? []).map(ticket => [ticket.ticket_id, ticket]));
  const roleLabels = {baseline: "基线", candidate: "候选", unknown: "角色未知"};
  const rowLabel = row => `${tickets.get(row.ticket_id)?.title ?? row.ticket_id} · ${roleLabels[row.role] ?? row.role}`;
  const anchors = ["task-dual-timing", "task-comparison"];
  for (const ticket of tickets.values()) {
    const entry = node("div", "chat-card-item-title");
    entry.append(chatCardTicket(ticket, "dual_timing", undefined, anchors));
    chatCardLiveStatus(entry, ticket);
    chatCardUpdateLink(entry, ticket, createdAt, anchors, foldKey);
    parent.append(entry);
  }
  const ticketLink = (row, label) => chatCardTicket({ticket_id: row.ticket_id}, "dual_timing", label, anchors);
  const times = card.rows ?? [];
  chatCardTable(parent, "各侧计时", [
    ["工单与角色", row => ticketLink(row, rowLabel(row))], ["缓存", row => chatCardCache(row.timing?.cache_state ?? row.context?.cache_state)],
    ["纯核", row => chatCardMeasure(row.timing?.device_kernel_us, " μs"), true],
    ["端到端", row => chatCardMeasure(row.timing?.e2e_us, " μs"), true],
    ["计时差额（来源待判）", row => chatCardMeasure(row.timing?.timing_delta_us, " μs"), true],
    ["差额 / 端到端耗时", row => chatCardMeasure(row.timing?.timing_delta_ratio, "%", 100), true],
  ], times);
  if (!times.length) parent.append(node("p", "chat-status", "暂无已记录的各侧计时。"));
  chatCardTable(parent, "工单计时摘要", [
    ["工单", row => ticketLink(row, tickets.get(row.ticket_id)?.title ?? row.ticket_id)],
    ["测量依据", row => chatCardBasis(row.measurement_basis) || null], ["配对序号", row => row.pair, true],
    ["纯核加速", row => chatCardMeasure(row.kernel_speedup, "×"), true],
    ["端到端加速", row => chatCardMeasure(row.e2e_speedup, "×"), true],
    ["中位降幅", row => chatCardMeasure(row.median_reduction_percent, "%"), true],
    ["对照通过", row => row.accepted == null ? null : format(row.accepted)],
  ], card.timing_summaries ?? []);
  const dimensions = Object.entries(card.comparability?.dimensions ?? {});
  const comparedRows = card.compared_rows ?? [];
  chatCardTable(parent, "比较口径", [
    ["维度", ([key]) => chatComparisonDimensions[key] ?? key],
    ["匹配情况", ([, dimension]) => chatCardBadge(chatComparisonLabels[dimension.status] ?? "未知", dimension.status)],
    ...comparedRows.map((row, index) => [rowLabel(row), ([key, dimension]) => {
      const value = dimension.values?.[index];
      if (key === "cache_state") return chatCardCache(value);
      if (key === "measurement_basis") return chatCardBasis(value) || "未知";
      return value == null || value === "unknown" ? "未知" : format(value);
    }]),
  ], dimensions);
}

function chatDigestBody(card, milestones = []) {
  const body = node("div", "chat-card-body chat-digest-body");
  const digest = card ?? {};
  for (const [key, label] of chatDigestSections) {
    const tickets = digest[key] ?? [];
    if (!tickets.length) continue;
    const entries = node("ul", "chat-card-list chat-digest-list");
    for (const ticket of tickets) {
      const entry = node("li");
      entry.append(chatCardTicket(ticket));
      chatCardLiveStatus(entry, ticket);
      entries.append(entry);
    }
    body.append(node("h5", "chat-card-subheading", `${label} · ${tickets.length}`), entries);
  }
  if (digest.completed_older_count > 0) {
    body.append(node("p", "chat-status", `更早完成 ${digest.completed_older_count} 项`));
  }
  if (milestones.length) {
    const entries = node("ul", "chat-card-list chat-digest-list");
    for (const {task, label, attention, observed} of milestones) {
      const entry = node("li");
      entry.append(chatButton(`${task.title ?? task.id} · ${label}`,
        () => chatNavigateTask(task.id, attention ? "audit" : "overview"), "chat-card-link"));
      if (observed) entry.append(time(observed));
      entries.append(entry);
    }
    body.append(node("h5", "chat-card-subheading", "任务动态"), entries);
  }
  if (!body.childNodes.length) body.append(node("p", "chat-status", "暂无工单动态。"));
  return body;
}

function chatDiagnosisBody(parent, card, {episodeId, diagnosisEntry, createdAt, foldKey}) {
  const tickets = new Map((card.tickets ?? []).map(ticket => [ticket.ticket_id, ticket]));
  for (const row of card.diagnoses ?? []) {
    const item = node("section", "chat-card-section");
    const ticket = tickets.get(row.ticket_id) ?? {ticket_id: row.ticket_id};
    const heading = node("h4", "chat-card-item-title");
    heading.append(chatCardTicket(ticket, "lineage", undefined, ["task-lineage"]));
    chatCardLiveStatus(heading, ticket);
    chatCardUpdateLink(heading, ticket, createdAt, ["task-diagnosis", "task-profiling"], foldKey);
    item.append(heading);
    const diagnosis = row.diagnosis ?? {};
    chatCardFields(item, [["状态", statuses[diagnosis.status] ?? diagnosis.status], ["判据", diagnosis.criterion],
      ["假设", diagnosis.hypothesis], ["下一步", diagnosis.action]]);
    chatCardAcceptance(item, row.acceptance);
    chatCardTable(item, "性能采集 Top 任务", [
      ["操作", profile => profile.operation],
      ["任务总耗时", profile => chatCardMeasure(profile.task_duration_us, " μs"), true],
      ["AI Core 耗时", profile => chatCardMeasure(profile.aicore_time_us, " μs"), true],
      ["AIV Vector", profile => chatCardMeasure(profile.aiv_vec_ratio, "%", 100), true],
      ["AIV MTE2", profile => chatCardMeasure(profile.aiv_mte2_ratio, "%", 100), true],
      ["访存瓶颈", profile => profile.memory_bound == null ? null : format(profile.memory_bound), true],
    ], row.profiling ?? []);
    chatCardTable(item, "候选谱系", [
      ["候选", candidate => {
        const value = node("span", "chat-card-candidate", candidate.id);
        if (candidate.is_champion) value.append(chatCardBadge("冠军", "same"));
        return value;
      }], ["父本", candidate => candidate.parent_candidate_id], ["源码摘要", candidate => candidate.source_hash_prefix],
      ["假设", candidate => [candidate.hypothesis_id, candidate.hypothesis].filter(Boolean).join(" · ") || null],
    ], row.candidates ?? []);
    if (episodeId || diagnosisEntry) {
      item.append(chatButton("进入深入讨论", () => {
        if (episodeId) void chatOpenEpisodeById(episodeId);
        else void diagnosisEntry(row.ticket_id, ticket);
      }));
    }
    parent.append(item);
  }
}

function chatDecisionBody(parent, card, episodeId, foldKey, fastForwarded) {
  chatDecisionMetadata(parent, card);
  chatCardFields(parent, [["决定", card.decision]]);
  chatCardList(parent, "约束", card.constraints);
  chatCardList(parent, "待解决问题", card.open_questions);
  chatCardFields(parent, [["下一步意向", card.next_intent]]);
  const mayReturn = !fastForwarded && (episodeId || (card.kind === "decision" && Number.isSafeInteger(card.id) && card.id > 0));
  if (card.entity_refs?.length || mayReturn) {
    const links = node("div", "chat-ref-list");
    for (const ref of card.entity_refs ?? []) {
      if (ref.kind === "ticket" || ref.kind === "continuous_job") {
        const target = card.sync_amendment_targets?.find(item => item.ticket_id === ref.id);
        links.append(chatCardTicket({ticket_id: ref.id, title: ref.label ?? target?.title ?? ref.id}));
      }
      if (ref.kind === "project") links.append(chatReference({project_id: ref.id, label: ref.label ?? ref.id}));
    }
    if (mayReturn && episodeId) links.append(chatButton("返回原讨论", () => void chatOpenEpisodeById(episodeId)));
    else if (mayReturn) {
      links.append(chatButton("返回原讨论", () => void chatOpenDecisionEpisode(card.id)));
    }
    parent.append(links);
  }
  if (!Number.isSafeInteger(card.id) || card.id <= 0 || ["retracted", "superseded"].includes(card.status)) return;
  const actions = node("div", "chat-card-actions");
  const draft = chatButton("按此起草新任务", () => void chatRequestDecision(card));
  draft.dataset.chatFocus = `${foldKey}-draft`;
  actions.append(draft);
  for (const target of card.sync_amendment_targets ?? []) {
    const row = node("div", "chat-card-target");
    const button = chatButton("同步为工单修订提案", () => void chatRequestDecision(card, target));
    button.setAttribute("aria-label", `同步为工单修订提案 · ${target.title ?? target.ticket_id}`);
    button.dataset.chatFocus = `${foldKey}-amend-${target.ticket_id}`;
    row.append(chatCardTicket(target));
    chatCardLiveStatus(row, target);
    const current = liveTicketState(target.ticket_id);
    button.disabled = Boolean(current && !chatSyncableStatuses.has(current.status));
    row.append(button);
    actions.append(row);
  }
  parent.append(actions);
}

function chatRenderCard(card, foldKey, options = {}) {
  const title = card && Object.hasOwn(chatCardTitles, card.type) ? chatCardTitles[card.type] : null;
  if (!title) return null;
  const details = fold(title, foldKey, `chat-card chat-card-${card.type}`);
  const summary = details.firstElementChild;
  summary.dataset.chatFocus = foldKey;
  const heading = node("span", "chat-card-heading");
  const glyph = {task_briefing: "workbench", comparison_card: "shield", digest_card: "overview",
    diagnosis_card: "evidence", decision_card: "audit"}[card.type];
  heading.append(iconLabel(node("strong", "heading-label"), glyph, title));
  let preview = (card.tickets ?? []).map(ticket => ticket.title ?? ticket.ticket_id).filter(Boolean).join(" · ");
  const body = node("div", "chat-card-body");
  switch (card.type) {
    case "task_briefing":
      if (card.tickets?.length === 1) chatCardLiveStatus(heading, card.tickets[0], {showProgress: false});
      preview = (card.tickets ?? []).map(ticket => {
        const title = ticket.title ?? ticket.ticket_id;
        const current = liveTicketState(ticket.ticket_id);
        const summary = (isNonlinearTask(current) || isNonlinearTask(ticket))
          ? (current?.research_progress ?? ticket.research_progress)?.summary_line : null;
        return [title, summary].filter(Boolean).join(" · ");
      }).filter(Boolean).join(" · ");
      chatTaskBriefingBody(body, card, foldKey);
      break;
    case "comparison_card": {
      const status = card.comparability?.status ?? "unknown";
      heading.append(chatCardBadge(chatComparisonLabels[status] ?? chatComparisonLabels.unknown, status));
      chatComparisonBody(body, card, options.createdAt, foldKey);
      break;
    }
    case "digest_card":
      preview = chatDigestSections.map(([key, label]) => `${label} ${card[key]?.length ?? 0}`).join(" · ");
      break;
    case "diagnosis_card":
      chatDiagnosisBody(body, card, {...options, foldKey, episodeId: options.episodeId ?? card.episode_id});
      break;
    case "decision_card":
      preview = card.title === title ? card.decision : card.title || card.decision;
      chatDecisionBody(body, card, options.episodeId ?? card.episode_id, foldKey, options.fastForwarded);
      break;
  }
  summary.replaceChildren(heading);
  if (preview) summary.append(node("span", "chat-card-preview", preview));
  if (card.type === "digest_card") details.append(chatDigestBody(card));
  else {
    const refs = (card.evidence_refs ?? []).filter(ref => ref && typeof ref === "object" && ref.kind !== "task");
    if (refs.length) {
      const evidence = node("div", "chat-ref-list");
      evidence.append(...refs.map(ref => chatReference(ref, "chat-card-link")));
      body.append(evidence);
    }
    details.append(body);
  }
  return details;
}

const chatEpisodeStates = {
  active: "进行中", paused: "已暂停", concluded: "已发布结论", archived_without_conclusion: "无结论归档",
};
const chatEpisodeIdPattern = /^ep:[0-9a-f]{16}$/;

function chatEpisodeIdentity(episode) {
  return episode?.episode_id ?? episode?.id;
}

function chatEpisodePath(episode, action) {
  return `/chat/episodes/${encodeURIComponent(chatEpisodeIdentity(episode))}/${action}`;
}

function chatEpisodeInputLock(scope) {
  if (!scope.key || chatIsDraftScope(scope.key)) return "";
  if (!scope.episode && chatEpisodeIdPattern.test(scope.key)) return "正在读取深聊…";
  if (scope.episodeEditor) return "完成或取消带回主线编辑后继续输入。";
  if (scope.episodeBusy) return "正在更新…";
  return "";
}

async function chatEpisodeRun(scope, action, operation) {
  if (scope.episodeBusy) return;
  const topic = workspaceChat.topic;
  scope.episodeBusy = action;
  scope.episodeError = "";
  chatRender();
  try {
    await operation(() => topic === workspaceChat.topic);
  } catch (error) {
    if (topic === workspaceChat.topic) scope.episodeError = error.message;
  } finally {
    if (topic === workspaceChat.topic) {
      scope.episodeBusy = "";
      chatRender();
      chatSchedule(0);
    }
  }
}

async function chatEpisodeTransition(scope, action) {
  const episode = scope?.episode;
  if (!episode || chatPending(scope) || scope.episodeEditor) return;
  await chatEpisodeRun(scope, action, async current => {
    const result = await api(chatEpisodePath(episode, action), {revision: episode.revision});
    if (current()) chatStoreEpisode(result.episode);
  });
  if (action === "reopen" && scope === chatThreadCurrent() && scope.episode?.status === "active") {
    workspaceChat.threadUi?.input?.focus({preventScroll: true});
  }
}

function chatEpisodeEditableFields(draft) {
  const steeringScope = chatEpisodeSteeringScope(draft);
  return {
    title: draft.title ?? "", decision: draft.decision ?? "",
    constraints: (draft.constraints ?? []).join("\n"), next_intent: draft.next_intent ?? "",
    steer_planner: Boolean(steeringScope && steeringScope !== "global" && (draft.steer_planner ?? true)),
  };
}

function chatEpisodeSteeringScope(draft) {
  if (!["decision", "standing_constraint"].includes(draft?.kind)) return "";
  const kinds = ["ticket", "continuous_job", "project"];
  const scopes = Array.isArray(draft.scope) ? draft.scope : [draft.scope];
  const associations = [...(draft.entity_refs ?? []).map(ref => ref.kind), ...scopes.map(scope => scope?.split(":")[0])];
  return associations.includes("project") ? "project" : associations.find(kind => kinds.includes(kind)) ?? "global";
}

async function chatEpisodeStartDraft(scope) {
  const episode = scope?.episode;
  if (episode?.status !== "active" || chatPending(scope)) return;
  await chatEpisodeRun(scope, "draft", async current => {
    let draft = episode.draft;
    if (!draft || draft.covered_through_message_id !== episode.last_message_id) {
      const result = await api(chatEpisodePath(episode, "draft"), {revision: episode.revision});
      if (!current()) return;
      chatStoreEpisode(result.episode);
      draft = result.draft;
    }
    scope.episodeEditor = {draft, fields: chatEpisodeEditableFields(draft), publishPayload: null};
  });
  if (scope === chatThreadCurrent() && scope.episodeEditor) workspaceChat.threadUi?.episodeControls?.decision?.focus();
}

function chatEpisodeDecisionFields(editor) {
  const {draft, fields} = editor;
  return {
    kind: draft.kind, title: fields.title.trim(), decision: fields.decision.trim(),
    constraints: fields.constraints.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
    next_intent: fields.next_intent.trim(), open_questions: draft.open_questions,
    evidence_refs: draft.evidence_refs, source_message_refs: draft.source_message_refs, entity_refs: draft.entity_refs,
    steer_planner: fields.steer_planner,
  };
}

async function chatEpisodePublish(scope) {
  const editor = scope?.episodeEditor;
  const episode = scope?.episode;
  if (!editor || !episode || scope.episodeBusy) return;
  const fields = chatEpisodeDecisionFields(editor);
  if (!fields.title || !fields.decision || fields.constraints.length > 24 || fields.constraints.some(value => value.length > 480)) {
    scope.episodeError = !fields.title || !fields.decision ? "请填写标题和结论。" : "约束最多 24 条，每条不超过 480 字。";
    chatRender();
    return;
  }
  await chatEpisodeRun(scope, "publish", async current => {
    if (!editor.publishPayload) {
      const stale = editor.draft.revision !== episode.revision || editor.draft.covered_through_message_id !== episode.last_message_id;
      const changed = ["title", "decision", "constraints", "next_intent", "steer_planner"].some(
        key => JSON.stringify(fields[key]) !== JSON.stringify(editor.draft[key]));
      if (changed || stale) {
        const result = await api(chatEpisodePath(episode, "draft"), {revision: episode.revision, draft: fields});
        if (!current()) return;
        chatStoreEpisode(result.episode);
        editor.draft = result.draft;
      }
      editor.publishPayload = {
        revision: editor.draft.revision, draft_id: editor.draft.id, request_key: chatRequestKey(),
        covered_through_message_id: editor.draft.covered_through_message_id,
        steer_planner: fields.steer_planner,
        ...(fields.steer_planner && chatEpisodeSteeringScope(editor.draft) === "global" ? {confirm_global_scope: true} : {}),
      };
    }
    let result;
    try {
      result = await api(chatEpisodePath(episode, "publish"), editor.publishPayload);
    } catch (error) {
      if (error.status >= 400 && error.status < 500) editor.publishPayload = null;
      throw error;
    }
    if (!current()) return;
    chatStoreEpisode(result.episode);
    scope.episodeEditor = null;
    const main = chatScope("");
    if (result.message?.topic_id === workspaceChat.topic) main.messages.set(result.message.id, result.message);
    if (result.decision && !workspaceChat.activeDecisions.some(item => item.id === result.decision.id)) {
      workspaceChat.activeDecisions.unshift(result.decision);
    }
    if (workspaceChat.memory.loaded || workspaceChat.memoryOpen) void chatLoadDecisions();
    // Seamlessly close the ephemeral side-chat once the conclusion/correction lands on main timeline
    if (workspaceChat.activeThread === scope.key) eveCloseWindow("thread", true);
    chatRender();
    if (result.message && chatViewVisible(workspaceChat.mainUi)) {
      void chatJump(result.message.id, workspaceChat.mainUi);
    }
  });
}

function chatBuildEpisodeComposer(ui, composer) {
  ui.episodeTools = node("section", "chat-episode-tools");
  ui.episodeTools.hidden = true;
  ui.episodeEditor = node("section", "chat-episode-editor");
  ui.episodeEditor.append(node("strong", null, "带回主线结论"));
  ui.episodeEditor.setAttribute("aria-label", "带回主线结论草稿");
  const fields = node("div", "chat-episode-fields");
  const more = node("details", "chat-episode-more");
  more.append(node("summary", null, "调整标题、约束或下一步"));
  const moreFields = node("div", "chat-episode-more-fields");
  ui.episodeControls = {};
  for (const [key, label, maxLength] of [["decision", "结论摘要", 2400], ["title", "标题", 120],
    ["constraints", "约束（每行一条）", 11543], ["next_intent", "下一步", 800]]) {
    const control = ui.episodeControls[key] = node(key === "title" ? "input" : "textarea");
    control.maxLength = maxLength;
    if (key === "title") {
      control.type = "text";
      control.addEventListener("keydown", event => {
        if (event.key === "Enter") event.preventDefault();
      });
    } else control.rows = key === "decision" ? 3 : 2;
    const field = node("label", "field", label);
    field.append(control);
    control.addEventListener("input", () => {
      const editor = chatThreadCurrent()?.episodeEditor;
      if (editor) editor.fields[key] = control.value;
    });
    if (key === "decision") fields.append(field);
    else moreFields.append(field);
  }
  more.append(moreFields);
  fields.append(more);
  ui.episodeSteer = node("input");
  ui.episodeSteer.type = "checkbox";
  ui.episodeSteer.addEventListener("change", () => {
    const editor = chatThreadCurrent()?.episodeEditor;
    if (editor) editor.fields.steer_planner = ui.episodeSteer.checked;
  });
  ui.episodeSteerLabel = node("label", "chat-proposal-check chat-episode-steer");
  ui.episodeSteerText = node("span");
  ui.episodeSteerLabel.append(ui.episodeSteer, ui.episodeSteerText);
  fields.append(ui.episodeSteerLabel);
  const actions = node("div", "chat-tools chat-episode-actions");
  ui.episodePublish = chatButton("确认带回主线", () => void chatEpisodePublish(chatThreadCurrent()), "button primary small");
  ui.episodeCancel = chatButton("取消", () => {
    const scope = chatThreadCurrent();
    if (!scope) return;
    scope.episodeEditor = null;
    scope.episodeError = "";
    chatRender();
    ui.input?.focus({preventScroll: true});
  });
  actions.append(ui.episodePublish, ui.episodeCancel);
  ui.episodeEditor.append(fields, actions);
  ui.episodeNotice = node("p", "chat-feedback");
  ui.episodeNotice.setAttribute("role", "status");
  ui.episodeTools.append(ui.episodeEditor, ui.episodeNotice);
  composer.append(ui.episodeTools);
}

function chatRenderEpisodeComposer(ui, scope) {
  const episode = scope?.episode;
  const editor = scope?.episodeEditor;
  const busy = Boolean(scope?.episodeBusy);
  const locked = scope ? chatEpisodeInputLock(scope) : "";
  if (!ui?.episodeTools) return locked;
  const showNotice = Boolean(scope?.episodeError || (locked && !editor));
  ui.episodeTools.hidden = !editor && !showNotice;
  ui.episodeEditor.hidden = !editor;
  if (editor && ui.renderedEpisodeEditor !== editor) {
    for (const [key, control] of Object.entries(ui.episodeControls)) control.value = editor.fields[key];
  }
  ui.renderedEpisodeEditor = editor;
  const steeringScope = chatEpisodeSteeringScope(editor?.draft);
  ui.episodeSteerLabel.hidden = !steeringScope;
  ui.episodeSteerText.textContent = steeringScope === "global" ? "应用到整个工作区的规划"
    : steeringScope === "project" ? "对工程生效，供后续规划继承" : "同时供关联任务下次规划参考";
  ui.episodeSteer.checked = Boolean(editor?.fields.steer_planner);
  ui.episodeSteer.disabled = busy || Boolean(editor?.publishPayload);
  for (const control of Object.values(ui.episodeControls)) control.disabled = busy || Boolean(editor?.publishPayload);
  ui.episodePublish.disabled = busy || Boolean(editor && episode?.status !== "active" && !editor.publishPayload);
  ui.episodePublish.textContent = scope?.episodeBusy === "publish" ? "正在带回…" : editor?.publishPayload ? "重试带回" : "确认带回主线";
  ui.episodeCancel.disabled = busy;
  ui.episodeNotice.dataset.error = String(Boolean(scope?.episodeError));
  ui.episodeNotice.textContent = scope?.episodeError || (editor ? "" : locked);
  ui.episodeNotice.hidden = !ui.episodeNotice.textContent;
  return locked;
}

function chatEpisodeEntityRefs(ticket) {
  const actionScope = chatTaskActionScope(ticket);
  return actionScope ? [actionScope] : [];
}

function chatReadCitations(scope) {
  return (scope.citedRefs ?? []).map(ref => ref.kind === "message"
    ? {kind: "message", message_id: ref.message_id}
    : {kind: "episode", episode_id: ref.episode_id});
}

function chatClearCitations(scope, sentRefs = []) {
  const sentEp = new Set(sentRefs.filter(r => r.kind === "episode").map(r => r.episode_id));
  const sentMsg = new Set(sentRefs.filter(r => r.kind === "message").map(r => r.message_id));
  scope.citedRefs = (scope.citedRefs ?? []).filter(ref =>
    ref.kind === "message" ? !sentMsg.has(ref.message_id) : !sentEp.has(ref.episode_id));
}

function chatCiteEpisode(episode) {
  const id = chatEpisodeIdentity(episode);
  if (!chatEpisodeIdPattern.test(id)) return;
  const main = chatScope("");
  main.citedRefs ??= [];
  if (!main.citedRefs.some(ref => ref.kind === "episode" && ref.episode_id === id)) {
    if (main.citedRefs.length >= 8) main.feedback = "一轮最多引用 8 项内容。";
    else main.citedRefs.push({kind: "episode", episode_id: id, title: episode.title || id});
  }
  eveOpenWindow("assistant");
  chatRenderComposer(workspaceChat.mainUi);
  workspaceChat.mainUi?.input?.focus({preventScroll: true});
}

function chatRenderCitations(view, scope) {
  const refs = scope.citedRefs ?? [];
  if (!refs.length) return null;
  const list = node("div", "chat-cited-refs");
  for (const ref of refs) {
    const label = ref.title || (ref.kind === "message" ? `主线 #${ref.message_id}` : ref.episode_id);
    const capsule = node("span", "chat-cited-ref");
    const remove = chatButton("×", () => {
      scope.citedRefs = (scope.citedRefs ?? []).filter(item => item !== ref);
      chatRenderComposer(view);
      view.input.focus({preventScroll: true});
    }, "chat-quiet-button");
    remove.setAttribute("aria-label", `移除引用 ${label}`);
    capsule.append(node("span", null, `本轮引用 · ${label}`), remove);
    list.append(capsule);
  }
  return list;
}

function chatFoldedEpisodeId(message) {
  return message.folded_into_episode_id ?? message.metadata?.folded_into_episode_id;
}

function chatFoldEligible(message, pendingTurns) {
  return message.status === "completed" && !message.decision_id && !message.metadata?.decision_id
    && !chatFoldedEpisodeId(message) && !pendingTurns.has(message.turn_id);
}

function chatFoldControl(scope, message) {
  if (scope.key || !chatFoldEligible(message, new Set())) return null;
  for (const item of scope.messages.values()) {
    if (item.turn_id === message.turn_id && item.status === "pending") return null;
  }
  const button = chatButton("收进深聊", () => {
    if (scope.foldSelection?.busy) return;
    scope.foldSelection = {anchor: message.id, first: message.id, last: message.id, title: "", error: "", busy: false};
    chatRender();
    workspaceChat.mainUi.stream.querySelector(".chat-fold-selection input")?.focus();
  }, "chat-quiet-button chat-message-fold");
  button.dataset.chatFocus = `fold-${message.id}`;
  return button;
}

function chatFoldSelected(scope, message) {
  const range = scope.foldSelection;
  return Boolean(range && message.id >= range.first && message.id <= range.last);
}

function chatFoldedAnchor(scope, message, messages) {
  if (scope.key) return false;
  const id = chatFoldedEpisodeId(message);
  if (!chatEpisodeIdPattern.test(id)) return false;
  const originals = messages.filter(entry => chatFoldedEpisodeId(entry) === id);
  if (originals[0]?.id !== message.id) return true;
  const known = chatAllEpisodes().find(episode => chatEpisodeIdentity(episode) === id);
  const episode = known ?? {id, scope_key: id, title: "深入讨论", status: "active"};
  const partial = scope.hasHistory && known?.anchor_message_id !== message.id && messages[0]?.id === message.id;
  return chatRenderThreadAnchor(episode, {
    foldedCount: originals.length,
    partial,
    anchorMsgId: message.id,
    mainMessages: messages,
  });
}

function chatFoldRange(scope, anchor) {
  const messages = [...scope.messages.values()].sort((a, b) => a.id - b.id);
  const pending = new Set(messages.filter(item => item.status === "pending").map(item => item.turn_id));
  const center = messages.findIndex(message => message.id === anchor && chatFoldEligible(message, pending));
  if (center < 0) return [];
  let first = center;
  let last = center;
  while (first > 0 && center - first < 49 && chatFoldEligible(messages[first - 1], pending)) first--;
  while (last + 1 < messages.length && last - center < 49 && chatFoldEligible(messages[last + 1], pending)) last++;
  return messages.slice(first, last + 1);
}

function chatFoldSelectionForm(scope) {
  const selection = scope.foldSelection;
  if (scope.key || !selection) return null;
  const candidates = chatFoldRange(scope, selection.anchor);
  const firstIndex = candidates.findIndex(message => message.id === selection.first);
  const lastIndex = candidates.findIndex(message => message.id === selection.last);
  const center = candidates.findIndex(message => message.id === selection.anchor);
  const valid = firstIndex >= 0 && lastIndex >= firstIndex;
  const form = node("form", "chat-fold-selection");
  form.setAttribute("aria-label", "收进深聊的消息范围");
  const title = node("input");
  Object.assign(title, {type: "text", value: selection.title, maxLength: 120, required: true, disabled: selection.busy,
    placeholder: "深聊标题"});
  title.dataset.chatFocus = "fold-title";
  title.setAttribute("aria-label", "深聊标题");
  title.addEventListener("input", () => { selection.title = title.value; });
  const range = node("div", "chat-fold-range");
  for (const [key, caption, start, end] of [["first", "起始消息", Math.max(0, lastIndex - 49), center],
    ["last", "结束消息", center, Math.min(candidates.length - 1, firstIndex + 49)]]) {
    const select = node("select");
    const field = node("label", "field", caption);
    select.dataset.chatFocus = `fold-${key}`;
    select.disabled = selection.busy || !valid;
    for (const message of candidates.slice(Math.max(0, start), end + 1)) {
      const excerpt = message.text?.replace(/\s+/g, " ").slice(0, 42) || "消息";
      select.add(new Option(`#${message.id} · ${excerpt}`, String(message.id)));
    }
    select.value = String(selection[key]);
    select.addEventListener("change", () => {
      selection[key] = Number(select.value);
      selection.error = "";
      chatRender();
    });
    field.append(select);
    range.append(field);
  }
  const submit = node("button", "button primary small", selection.busy ? "正在折叠…" : `确认收进深聊${valid ? ` · ${lastIndex - firstIndex + 1} 条` : ""}`);
  submit.type = "submit";
  submit.disabled = selection.busy || !valid;
  const cancel = chatButton("取消", () => {
    scope.foldSelection = null;
    chatRender();
    workspaceChat.mainUi.stream.querySelector(`[data-chat-focus="fold-${selection.anchor}"]`)?.focus();
  });
  cancel.disabled = selection.busy;
  const actions = node("div", "chat-tools");
  actions.append(submit, cancel);
  const error = node("p", "chat-feedback", selection.error || (!valid ? "所选范围已变化，请重新选择。" : ""));
  error.setAttribute("role", "status");
  error.dataset.error = "true";
  form.append(title, range, actions, error);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!valid || selection.busy) return;
    void chatFoldSubmit(scope, selection);
  });
  return form;
}

async function chatFoldSubmit(scope, selection) {
  if (!selection.title.trim()) {
    selection.error = "请输入深聊标题。";
    chatRender();
    return;
  }
  const topic = workspaceChat.topic;
  selection.busy = true;
  selection.error = "";
  chatRender();
  try {
    const {episode, folded_message_ids: ids} = await api("/chat/episodes/fold", {
      title: selection.title.trim(), first_message_id: selection.first, last_message_id: selection.last,
      entity_refs: chatEpisodeEntityRefs(chatSelectedTicket(scope)),
    });
    if (topic !== workspaceChat.topic) return;
    chatStoreEpisode(episode);
    for (const id of ids) {
      const message = scope.messages.get(id);
      if (!message) continue;
      scope.messages.set(id, {...message, folded_into_episode_id: chatEpisodeIdentity(episode), updated_at: episode.updated_at});
    }
    scope.foldSelection = null;
    chatRender();
    document.getElementById(`main-msg-${episode.anchor_message_id}`)?.focus({preventScroll: true});
  } catch (error) {
    selection.error = error.message;
  } finally {
    selection.busy = false;
    chatRender();
    chatSchedule(0);
  }
}

const engineDiagnosticsDialog = $("#engine-diagnostics-dialog");
let engineDiagnosticsData = null;
let engineDiagnosticsRequest;

function engineDiagnosticsFeedback(message = "", error = false) {
  const feedback = $("#engine-diagnostics-feedback");
  feedback.textContent = message;
  feedback.dataset.error = String(error);
  feedback.hidden = !message;
}

function renderEngineDiagnostics(data) {
  engineDiagnosticsData = data;
  const status = $("#engine-diagnostics-status");
  status.dataset.state = data.connected ? "online" : "offline";
  status.textContent = data.connected ? "引擎已连接" : "引擎未连接";

  const details = $("#engine-diagnostics-details");
  details.replaceChildren();
  for (const [label, value] of [
    ["连接来源", data.connected && (data.reused ? "已接管现有引擎" : "本次启动")],
    ["进程归属", data.connected && (data.owned ? "由当前桌面端启动" : "由其他进程启动")],
    ["进程 PID", data.pid], ["端口", data.port], ["服务地址", data.url],
    ["工作区 ID", data.workspace_id], ["Python", data.python_executable],
    ["工程目录", data.project_root], ["数据目录", data.state_dir], ["日志文件", data.log_path],
  ]) pair(details, label, value || "—", true);

  const count = $("#engine-diagnostics-task-count");
  count.textContent = Number.isInteger(data.active_count) ? `共 ${data.active_count} 项` : "无法读取活跃任务";
  const tasks = $("#engine-diagnostics-tasks");
  tasks.replaceChildren(...(data.active_tasks ?? []).map(task => {
    const status = task.status && (statuses[task.status] || task.status);
    const mode = task.mode === "continuous_research" ? "持续研究" : chatModeLabels[task.mode] ?? task.mode;
    const details = [task.title, task.id, status, mode].filter(Boolean);
    return node("li", null, [...new Set(details)].join(" · "));
  }));
  tasks.hidden = !tasks.childElementCount;

  const log = $("#engine-diagnostics-log");
  log.textContent = data.log_tail || "暂无日志。";
  $("#engine-diagnostics-copy").disabled = !data.log_tail;
  $("#engine-diagnostics-open-log").disabled = !data.log_path;
  $("#engine-diagnostics-open-data").disabled = !data.state_dir;
  const lastError = $("#engine-diagnostics-last-error");
  lastError.textContent = data.last_error ? `最近错误 · ${data.last_error}` : "";
  lastError.hidden = !data.last_error;
}

function refreshEngineDiagnostics() {
  if (engineDiagnosticsRequest) return engineDiagnosticsRequest;
  const refresh = $("#engine-diagnostics-refresh");
  refresh.disabled = true;
  engineDiagnosticsRequest = desktopInvoke("desktop_engine_diagnostics").then(data => {
    renderEngineDiagnostics(data);
    return data;
  }).catch(error => {
    engineDiagnosticsFeedback(error?.message || String(error), true);
    if (!engineDiagnosticsData) $("#engine-diagnostics-status").textContent = "无法读取诊断";
    return null;
  }).finally(() => {
    refresh.disabled = false;
    engineDiagnosticsRequest = null;
  });
  return engineDiagnosticsRequest;
}

function openEngineDiagnostics(restart = false) {
  if (!engineDiagnosticsDialog.open) {
    engineDiagnosticsFeedback();
    $("#engine-restart-confirmation").hidden = true;
    engineDiagnosticsDialog.showModal();
  }
  if (restart) void restartDesktopEngine();
  else void refreshEngineDiagnostics();
}

async function restartDesktopEngine(force = false) {
  const confirmation = $("#engine-restart-confirmation");
  if (force && confirmation.hidden) return;
  if (desktopConnecting) {
    engineDiagnosticsFeedback("正在连接或重启引擎。", true);
    return;
  }
  desktopConnecting = true;
  const start = $("#engine-diagnostics-restart");
  confirmation.hidden = true;
  start.disabled = true;
  engineDiagnosticsFeedback("正在请求重启引擎…");
  try {
    await flushDesktopPreferences();
    await adoptDesktopSession(await desktopInvoke("desktop_restart_engine", {force}));
    if (engineDiagnosticsRequest) await engineDiagnosticsRequest;
    await refreshEngineDiagnostics();
    engineDiagnosticsFeedback("引擎已重启，工作台已重新连接。");
  } catch (error) {
    const message = error?.message || String(error);
    if (!force && /^仍有\s+\d+\s+项活跃研究任务/.test(message)) {
      engineDiagnosticsFeedback();
      $("#engine-restart-warning").textContent = message;
      confirmation.hidden = false;
      $("#engine-restart-cancel").focus();
      void refreshEngineDiagnostics();
    } else {
      if (engineDiagnosticsRequest) await engineDiagnosticsRequest;
      const data = await refreshEngineDiagnostics();
      if (data?.connected === false) resetDesktopConnection();
      if (!desktopSession) showDesktopConnection("error", message);
      engineDiagnosticsFeedback(message, true);
    }
  } finally {
    desktopConnecting = false;
    start.disabled = !confirmation.hidden;
  }
}

function startEngineDiagnostics() {
  const connection = $("#connection");
  connection.disabled = false;
  connection.title = "打开本地引擎诊断";
  connection.setAttribute("aria-haspopup", "dialog");
  connection.setAttribute("aria-controls", engineDiagnosticsDialog.id);
  connection.addEventListener("click", () => openEngineDiagnostics());
  $("#desktop-diagnostics").addEventListener("click", () => openEngineDiagnostics());
  $("#desktop-restart").addEventListener("click", () => openEngineDiagnostics(true));
  $("#engine-diagnostics-restart").addEventListener("click", () => void restartDesktopEngine());
  $("#engine-restart-force").addEventListener("click", () => void restartDesktopEngine(true));
  const dismissConfirmation = () => {
    $("#engine-restart-confirmation").hidden = true;
    if (!desktopConnecting) $("#engine-diagnostics-restart").disabled = false;
  };
  $("#engine-restart-cancel").addEventListener("click", () => {
    dismissConfirmation();
    $("#engine-diagnostics-restart").focus();
  });
  engineDiagnosticsDialog.addEventListener("close", dismissConfirmation);
  $("#engine-diagnostics-refresh").addEventListener("click", () => {
    engineDiagnosticsFeedback();
    void refreshEngineDiagnostics();
  });
  for (const [id, action] of [
    ["engine-diagnostics-copy", () => desktopCopy(engineDiagnosticsData?.log_tail)],
    ["engine-diagnostics-open-log", () => desktopInvoke("desktop_open_path", {path: engineDiagnosticsData.log_path})],
    ["engine-diagnostics-open-data", () => desktopInvoke("desktop_open_path", {path: engineDiagnosticsData.state_dir})],
  ]) {
    $(`#${id}`).addEventListener("click", async () => {
      engineDiagnosticsFeedback();
      try { await action(); }
      catch (error) { engineDiagnosticsFeedback(error?.message || String(error), true); }
    });
  }
}

function startDesktopBridge() {
  if (!isDesktopApp()) return;
  document.documentElement.dataset.desktop = "true";
  setDesktopBackdropState("solid");
  applyBackdrop(getStoredValue(backdropKey));
  for (const button of document.querySelectorAll("[data-backdrop-choice]")) {
    button.addEventListener("click", () => applyBackdrop(button.dataset.backdropChoice, true));
  }
  $("#desktop-retry").addEventListener("click", () => void connectDesktop());
  $("#desktop-exit").addEventListener("click", () => void quitDesktop("detach_if_active"));
  showDesktopConnection("connecting");
  startDesktopPathPickers();
  startEngineDiagnostics();
  $("#desktop-stop-confirm").addEventListener("click", () => void quitDesktop("stop_all"));
  startDesktopEvents();
  const win = desktopWindow();
  const maxButton = $("#win-maximize");
  const updateMaxState = async () => {
    if (!win) return;
    try {
      const maximized = Boolean(await win.isMaximized());
      if (maxButton) {
        maxButton.setAttribute("aria-pressed", String(maximized));
        maxButton.setAttribute("aria-label", maximized ? "还原窗口" : "最大化");
        maxButton.title = maximized ? "还原窗口" : "最大化";
        maxButton.replaceChildren(icon(maximized ? "win-restore" : "win-max"));
      }
    } catch { /* Ignore if window query unavailable. */ }
  };
  $("#win-minimize")?.addEventListener("click", () => { void win?.minimize(); });
  maxButton?.addEventListener("click", async () => {
    if (!win) return;
    await win.toggleMaximize();
    void updateMaxState();
  });
  $("#win-close")?.addEventListener("click", () => { void win?.hide(); });
  const masthead = $(".masthead-inner");
  masthead?.addEventListener("dblclick", async (event) => {
    if (!win || event.target.closest("button, a, input, select, textarea, [role='button']")) return;
    await win.toggleMaximize();
    void updateMaxState();
  });
  window.addEventListener("resize", () => { void updateMaxState(); });
  void updateMaxState();
}

async function quitDesktop(mode) {
  const stopDialog = $("#desktop-stop-dialog");
  const feedback = $("#desktop-stop-error");
  const confirm = $("#desktop-stop-confirm");
  if (confirm.disabled) return;
  confirm.disabled = true;
  try {
    await flushDesktopPreferences();
    await desktopInvoke("desktop_quit_app", {mode});
    if (stopDialog.open) stopDialog.close();
  } catch (error) {
    const message = error?.message || String(error);
    if (stopDialog.open) {
      feedback.textContent = message;
      feedback.hidden = false;
    } else showDesktopConnection("error", message);
  } finally {
    confirm.disabled = false;
  }
}

function startDesktopPathPickers() {
  let picking = false;
  for (const button of desktopPathButtons) {
    button.hidden = false;
    const name = button.dataset.desktopPath;
    const input = fields[name];
    button.addEventListener("click", async () => {
      if (picking || formPending || input.disabled) return;
      picking = true;
      const revision = creationRevision;
      const title = button.getAttribute("aria-label");
      const value = input.value.trim();
      const defaultPath = absoluteLocalPath(value) ? value : undefined;
      try {
        const path = name === "project_dir"
          ? await desktopInvoke("desktop_pick_folder", {title, defaultPath})
          : await pickDesktopFile(title, "JSON", ["json"], defaultPath);
        if (!path || !dialog.open || revision !== creationRevision || input.disabled || formPending) return;
        if (name === "project_dir" && path !== value) clearCreationProject();
        if (name === "trusted_config" && path !== value) $("#registered-project").value = "";
        input.value = path;
        input.dispatchEvent(new Event("input", {bubbles: true}));
        input.dispatchEvent(new Event("change", {bubbles: true}));
      } catch (error) {
        desktopContextFeedback(error?.message || String(error), true);
      } finally {
        picking = false;
      }
    });
  }
}

function desktopDropTarget(payload) {
  const paths = Array.isArray(payload?.paths) ? payload.paths : [];
  if (paths.length !== 1) return {error: "每次请拖入一个文件或工程目录。"};
  const [path] = paths;
  if (!absoluteLocalPath(path)) return {error: "请选择本机的文件或工程目录。"};
  if (payload.is_directory === true) return {kind: "project", path};
  const extension = /\.([^.\\/]+)$/.exec(path)?.[1].toLowerCase();
  if (desktopWallpaperExtensions.includes(extension)) return {kind: "wallpaper", path};
  if (desktopProjectExtensions.includes(extension)) return {kind: "project", path};
  return {error: "支持背景图片、算子源码、ZIP／JSON 题包或工程目录。"};
}

function updateDesktopDragOverlay(payload) {
  const overlay = $("#desktop-drop-overlay");
  if (!payload?.active) {
    if (!overlay.hidden) overlay.hidePopover?.();
    overlay.hidden = true;
    return;
  }
  const target = desktopDropTarget(payload);
  const wallpaper = target.kind === "wallpaper";
  const glyph = target.error ? "warning" : wallpaper ? "wallpaper" : "project";
  $("#desktop-drop-icon").setAttribute("href", `#ico-${glyph}`);
  $("#desktop-drop-title").textContent = target.error ? "无法接收拖入的内容"
    : wallpaper ? "松开鼠标设为自定义壁纸" : "松开鼠标检查工程材料";
  $("#desktop-drop-detail").textContent = target.error || target.path.split(/[\\/]/).filter(Boolean).at(-1);
  overlay.dataset.error = String(Boolean(target.error));
  if (overlay.hidden) {
    overlay.hidden = false;
    overlay.showPopover?.();
  }
}

function startDesktopEvents() {
  const listen = window.__TAURI__?.event?.listen;
  if (!listen) return;
  const stopDialog = $("#desktop-stop-dialog");
  const feedback = $("#desktop-stop-error");
  const handlers = {
    "desktop://open-engine-diagnostics": () => { openEngineDiagnostics(); return engineDiagnosticsDialog.open; },
    "desktop://open-new-task": () => {
      if (!desktopPreferencesReady) return false;
      void openCreation();
      return dialog.open;
    },
    "desktop://focus-task": (payload) => {
      if (!desktopPreferencesReady) return false;
      void openTaskTarget(payload);
      return true;
    },
    "desktop://confirm-stop-all-quit": (payload) => {
      const tasks = Array.isArray(payload?.active_tasks) ? payload.active_tasks : [];
      $("#desktop-stop-summary").textContent = tasks.length
        ? `将向以下 ${tasks.length} 个任务发送停止请求，然后退出工作台。`
        : "当前没有活跃任务。确认后将退出工作台。";
      $("#desktop-stop-tasks").hidden = !tasks.length;
      $("#desktop-stop-tasks").replaceChildren(...tasks.map((task) => {
        const details = [task.title, task.id, task.status && statusLabel(task.status)].filter(Boolean);
        return node("li", null, [...new Set(details)].join(" · "));
      }));
      feedback.hidden = true;
      if (!stopDialog.open) stopDialog.showModal();
      return stopDialog.open;
    },
  };
  const handledKey = "ascendfirst.desktop.events.handled";
  const handled = new Set();
  try {
    for (const id of JSON.parse(sessionStorage.getItem(handledKey) || "[]")) {
      if (typeof id === "string") handled.add(id);
    }
  } catch { /* A fresh page can still deduplicate live and queued events. */ }
  const queued = new Map();
  const acknowledged = new Set();
  let stopped = false;
  let snapshotReady = false;
  let draining = false;
  let drainAgain = false;
  async function drain() {
    if (stopped || switchingShell || !snapshotReady) return;
    if (draining) {
      drainAgain = true;
      return;
    }
    draining = true;
    try {
      const ordered = [...queued].sort(([a], [b]) => a.length - b.length || a.localeCompare(b));
      for (const [id, {event, payload}] of ordered) {
        if (stopped || switchingShell) break;
        try {
          if (!handled.has(id)) {
            if (!handlers[event](payload)) continue;
            handled.add(id);
            try { sessionStorage.setItem(handledKey, JSON.stringify([...handled].slice(-64))); }
            catch { /* The server can redeliver an unacknowledged event after navigation. */ }
          }
          await desktopInvoke("desktop_ack_event", {id});
          acknowledged.add(id);
          queued.delete(id);
        } catch { /* The event stays queued when either delivery or acknowledgment fails. */ }
      }
    } finally {
      draining = false;
      if (drainAgain) {
        drainAgain = false;
        void drain();
      }
    }
  }
  function enqueue(envelope) {
    if (!stopped && typeof envelope?.id === "string" && Object.hasOwn(handlers, envelope.event) && !acknowledged.has(envelope.id)) {
      queued.set(envelope.id, envelope);
      void drain();
    }
  }
  resumeDesktopEvents = () => void drain();
  const subscriptions = Object.keys(handlers).map(event => listen(event, ({payload}) => enqueue(payload)));
  subscriptions.push(listen("desktop://drag-hover", ({payload}) => {
    if (!stopped && !switchingShell) updateDesktopDragOverlay(payload);
  }));
  subscriptions.push(listen("desktop://drag-drop", ({payload}) => {
    if (stopped || switchingShell) return;
    updateDesktopDragOverlay();
    const {kind, path, error} = desktopDropTarget(payload);
    if (error) desktopContextFeedback(error, true);
    else if (kind === "wallpaper") void saveDesktopWallpaper(path);
    else if (formPending) desktopContextFeedback("请等当前表单操作完成后再拖入工程。", true);
    else if (eveAssistantFirst() && !dialog.open) openAssistantIntake(path);
    else if (dialog.open) preloadDesktopIntake(path);
    else showClassicIntake(path);
  }));
  subscriptions.push(listen("desktop://error", ({payload}) => {
    if (!stopped && !switchingShell) showNotice(String(payload), true);
  }));
  let cleanup;
  stopDesktopEvents = () => {
    stopped = true;
    cleanup ??= Promise.allSettled(subscriptions.map(async subscription => (await subscription)?.()));
    return cleanup;
  };
  void Promise.allSettled(subscriptions).then(async () => {
    if (stopped) return;
    const events = await desktopInvoke("desktop_events_ready");
    if (Array.isArray(events)) for (const event of events) enqueue(event);
  }).catch(() => {}).finally(() => {
    snapshotReady = true;
    void drain();
  });
}

const eveWindowIds = ["tasks", "assistant", "project", "thread"];
const evePlacements = new Set(["free", "left", "right", "center", "full"]);
const eveWindowMeta = {
  tasks: {title: "任务", icon: "workbench"},
  assistant: {title: "工作台助手", icon: "assistant"},
  project: {title: "工程", icon: "project"},
  thread: {title: "深入讨论", icon: "thread"},
};

function eveCreateDefaultWindows() {
  return {
    tasks: {lifecycle: "open", placement: "left", prevPlacement: "left", rect: null},
    assistant: {lifecycle: "open", placement: "right", prevPlacement: "right", rect: null},
    project: {lifecycle: "closed", placement: "center", prevPlacement: "center", rect: null},
    thread: {lifecycle: "closed", placement: "free", prevPlacement: "free", rect: null},
  };
}

const eveDesktop = {
  windows: eveCreateDefaultWindows(),
  zOrder: ["thread", "project", "assistant", "tasks"],
  focused: "tasks",
  queueCollapsed: false,
  showDesktopSnapshot: null,
  menuTarget: null,
  menuOpener: null,
  menuPos: {x: 0, y: 0},
  contextPos: {x: 0, y: 0},
  ready: false,
};

const assistantPilot = {
  workspace: "", mode: "classic", drawer: null, queueCollapsed: true,
  classicBrowsing: null, thread: "", tasksSignature: "", refreshTimer: 0,
  retiringProject: null,
  syncQueued: false, syncRunning: false, attentionRequest: 0, attention: null,
  attentionError: "", attentionBusy: new Set(), attentionPage: null,
};
const pilotNarrow = matchMedia("(max-width: 900px)");

function eveAssistantFirst() {
  return assistantPilot.mode === "assistant-first";
}

function pilotPreferenceKey(id) {
  return `ascendfirst.uiMode.${id}`;
}

function snapshotClassicWindows() {
  const {windows, zOrder, focused, queueCollapsed, showDesktopSnapshot} = eveDesktop;
  return structuredClone({windows, zOrder, focused, queueCollapsed, showDesktopSnapshot});
}

function adoptWorkspaceUiMode(id, savedLayout = null) {
  if (typeof id !== "string" || !id || assistantPilot.workspace === id) return;
  assistantPilot.workspace = id;
  workspaceChat.retiredProposals.clear();
  const migrationKey = "ascendfirst.uiMode.legacyOwner";
  const legacyOwner = getStoredValue(migrationKey);
  const cachedOwner = getStoredValue(desktopWorkspaceKey);
  const legacy = legacyOwner === id || (!legacyOwner && (!isDesktopApp() || !cachedOwner || cachedOwner === id) &&
    Boolean(desktopCache?.windows || storedTaskSelection()));
  if (legacy && !legacyOwner) setStoredValue(migrationKey, id);
  const savedMode = getStoredValue(pilotPreferenceKey(id));
  const mode = savedMode === "classic" || savedMode === "assistant-first" ? savedMode
    : savedLayout?.windows || legacy ? "classic" : "assistant-first";
  setWorkspaceUiMode(mode, {restoreTarget: true});
  const toggle = $("#ui-mode-toggle");
  if (toggle) toggle.disabled = false;
}

function setWorkspaceUiMode(mode, {persist = false, restoreTarget = false} = {}) {
  if (persist && assistantPilot.workspace) setStoredValue(pilotPreferenceKey(assistantPilot.workspace), mode);
  const changed = assistantPilot.mode !== mode;
  if (changed) {
    chatSaveScroll();
    captureTaskPanel();
    eveCloseLayoutMenu();
    const browsing = {selected: state.selected, tab: selectedTaskTab, tabs: new Map(taskTabsById),
      hash: !restoreTarget && taskTargetFromUrl() ? location.hash : ""};
    let next;
    if (eveAssistantFirst()) {
      assistantPilot.thread = workspaceChat.activeThread;
      assistantPilot.browsing = browsing;
      if (assistantPilot.classicLayout) Object.assign(eveDesktop, structuredClone(assistantPilot.classicLayout));
      next = assistantPilot.classicBrowsing;
      workspaceChat.activeThread = next?.thread ?? "";
    } else {
      assistantPilot.classicLayout = snapshotClassicWindows();
      assistantPilot.classicBrowsing = {...browsing, thread: workspaceChat.activeThread};
      workspaceChat.activeThread = assistantPilot.thread;
      next = assistantPilot.browsing;
    }
    assistantPilot.mode = mode;
    if (!restoreTarget && (next?.hash || taskTargetFromUrl())) {
      history.replaceState(history.state, "", next?.hash || location.pathname + location.search);
    }
    taskTabsById.clear();
    for (const [id, tab] of next?.tabs ?? []) taskTabsById.set(id, tab);
    selectTask(next?.selected ?? "", false, false, false);
    selectedTaskTab = next?.tab ?? "overview";
    taskHighlight = null;
  }
  const toggle = $("#ui-mode-toggle");
  toggle.textContent = eveAssistantFirst() ? "经典工作台" : "助手优先〔试行〕";
  toggle.setAttribute("aria-pressed", String(eveAssistantFirst()));
  document.documentElement.dataset.uiMode = mode;
  if (changed) {
    if (!eveAssistantFirst()) eveSetQueueCollapsed(eveDesktop.queueCollapsed, false);
    eveSyncWindows(false);
    const slot = eveAssistantFirst() ? workspaceChat.mainUi?.intakeSlot : $("#classic-intake-slot");
    moveProjectIntake(slot);
    renderDetail();
    chatRender(true);
    if (eveAssistantFirst()) {
      renderPilotDock();
      schedulePilotRefresh();
      if (!isDesktopApp() || desktopSession) void loadSampleProjects();
    }
    chatSchedule(0);
  }
  const target = (restoreTarget || changed) && taskTargetFromUrl();
  if (target) void openTaskTarget(target, {push: false, persist: false});
  else if (changed && state.selected) void refresh();
}

function syncPilotWindows() {
  const drawer = assistantPilot.drawer?.id || "";
  document.body.dataset.stageEmpty = "false";
  document.body.dataset.hasFullscreen = "false";
  document.body.dataset.dockPair = "none";
  document.body.dataset.pilotDrawer = drawer;
  for (const id of eveWindowIds) {
    const element = eveWindowElement(id);
    if (!element) continue;
    element.hidden = id !== "assistant" && drawer !== id;
    element.inert = id === "assistant" && Boolean(drawer) && pilotNarrow.matches;
    element.dataset.winFocused = String(id === (drawer || "assistant"));
    element.dataset.winPlacement = id === "assistant" ? "pilot-main" : "pilot-drawer";
  }
  eveSetQueueCollapsed(assistantPilot.queueCollapsed, false);
  $("#eve-fullscreen-tab").hidden = true;
  document.querySelector(".neocom").inert = true;
  $("#eve-notif-dock").inert = true;
}

function buildPilotDock() {
  const dock = node("section", "pilot-dock");
  dock.id = "pilot-live-dock";
  dock.setAttribute("aria-label", "任务动态与待处理事项");
  const top = node("div", "pilot-dock-heading");
  const tasks = chatButton("全部任务", () => {
    eveOpenWindow("tasks");
    eveSetQueueCollapsed(false, false);
  });
  tasks.dataset.pilotFocus = "all-tasks";
  const project = chatButton("工程", () => eveOpenWindow("project"));
  project.dataset.pilotFocus = "project";
  top.append(node("h2", null, "任务动态"), tasks, project);
  const capsuleList = node("div", "pilot-capsules");
  capsuleList.id = "pilot-task-capsules";
  const attention = node("details", "pilot-attention");
  attention.id = "pilot-attention";
  attention.open = true;
  const heading = node("summary", null, "待处理 · 正在读取");
  const actions = node("div", "task-actions");
  const refresh = chatButton("刷新待处理", () => {
    assistantPilot.attentionPage = null;
    renderPilotAttention();
    void loadPilotAttention();
  });
  const more = chatButton("查看全部", () => beginPilotAttentionPage());
  more.id = "pilot-attention-more";
  more.hidden = true;
  actions.append(more, refresh);
  const list = node("ul", "pilot-attention-list");
  list.id = "pilot-attention-list";
  const status = node("p", "muted");
  status.id = "pilot-attention-status";
  status.setAttribute("role", "status");
  attention.append(heading, list, actions, status);
  const updates = node("div", "pilot-recent-changes");
  updates.id = "pilot-recent-changes";
  dock.append(top, capsuleList, attention, updates);
  return dock;
}

function renderPilotDock() {
  const list = $("#pilot-task-capsules");
  if (!eveAssistantFirst() || !list) return;
  const terminal = new Set(["completed", "succeeded", "failed", "incomplete", "cancelled", "stopped"]);
  const tasks = state.tasks.filter(task => !terminal.has(task.continuous_phase ?? task.status) && !task.continuous_parent);
  const signature = JSON.stringify(tasks);
  if (signature !== list.dataset.signature) {
    const focused = document.activeElement?.dataset.pilotFocus;
    list.dataset.signature = signature;
    list.replaceChildren(...tasks.map(task => {
      const capsule = node("article", "pilot-capsule");
      const live = task.continuous ?? task.continuous_live ?? task;
      const open = chatButton(chatScopeLabel(task), () => void openTaskTarget(task.id), "chat-card-link");
      open.dataset.pilotFocus = `capsule-${task.id}`;
      open.title = task.id;
      capsule.append(open);
      const phase = task.continuous_phase ?? task.status;
      const activeTicket = live.active_ticket_id ?? task.active_ticket_id;
      const progress = live.active_round_progress ?? live.active_progress ?? task.active_round_progress ?? task.progress;
      const nonlinear = isNonlinearTask(task);
      const summary = nonlinear ? taskProgressText(task)
        : [phase === "waiting_human" && task.kind === "continuous" ? "等候人工处理" : statusLabel(phase),
          chatProgressText(progress)].filter(Boolean).join(" · ");
      if (summary) capsule.append(node("span", "muted", summary));
      if (!nonlinear && activeTicket) {
        const child = chatButton(`当前轮 ${activeTicket}`, () => void openTaskTarget(activeTicket), "chat-card-link");
        child.dataset.pilotFocus = `round-${activeTicket}`;
        capsule.append(child);
      }
      const reason = live.wait_reason ?? task.wait_reason;
      if (!nonlinear && reason) capsule.append(node("span", "muted", continuousWaitReasons[reason] ?? reason));
      return capsule;
    }));
    if (!tasks.length) list.append(node("span", "muted", state.loaded ? "暂无在途任务" : "正在读取任务…"));
    if (focused) [...list.querySelectorAll("[data-pilot-focus]")].find(element => element.dataset.pilotFocus === focused)?.focus({preventScroll: true});
  }
  const updates = $("#pilot-recent-changes");
  const recent = [...workspaceChat.milestones.values()].filter(item => !item.attention).slice(-3).reverse();
  const changeSignature = JSON.stringify(recent.map(({task, label, observed}) => [task.id, label, observed]));
  if (updates.dataset.signature !== changeSignature) {
    updates.dataset.signature = changeSignature;
    updates.replaceChildren(...recent.map(({task, label}) => {
      const link = chatButton(`${task.title || task.id} · ${label}`, () => void openTaskTarget(task.id), "chat-card-link");
      link.dataset.pilotFocus = `milestone-${task.id}`;
      return link;
    }));
  }
  renderPilotAttention();
}

function pilotAttentionRoundIsCurrent(item) {
  if (!item.parent_job_id) return true;
  const live = state.tasks.find(task => task.id === item.parent_job_id)?.continuous_live;
  return item.is_current && (!live || ((!Object.hasOwn(live, "active_ticket_id") || live.active_ticket_id === item.owner_ticket_id) &&
    (!Object.hasOwn(live, "round") || live.round === item.round)));
}

function pilotAttentionActionAllowed(item) {
  return item.is_pending !== false && !assistantPilot.attentionBusy.has(item.opened_event_id) && pilotAttentionRoundIsCurrent(item);
}

function renderPilotAttention() {
  const panel = $("#pilot-attention");
  if (!panel || !eveAssistantFirst()) return;
  const {attention, attentionPage, attentionError} = assistantPilot;
  const viewAll = $("#pilot-attention-more");
  const count = attention?.total_pending;
  panel.querySelector("summary").textContent = count == null ? "待处理 · 待读取" : `待处理 ${count} 项`;
  const list = $("#pilot-attention-list");
  const page = attentionPage ?? attention;
  const signature = JSON.stringify([attentionError, page?.items?.map(item =>
    [item, pilotAttentionRoundIsCurrent(item), pilotAttentionActionAllowed(item)])]);
  if (list.dataset.signature !== signature) {
    const focused = document.activeElement?.dataset.pilotFocus;
    list.dataset.signature = signature;
    list.replaceChildren(...(page?.items ?? []).map(item => {
      const entry = node("li", "pilot-attention-item");
      const id = item.parent_job_id ?? item.owner_ticket_id;
      const task = state.tasks.find(task => task.id === id);
      const round = item.round ? ` · 第 ${item.round} 轮` : "";
      const link = chatButton(`${task?.title ?? id}${round} · ${item.owner_ticket_id}`, () => {
        void openTaskTarget({id, tab: "overview", anchor: attentionAnchor(item)});
      }, "chat-card-link");
      link.dataset.pilotFocus = `attention-${item.opened_event_id}`;
      const actions = node("div", "task-actions");
      for (const decision of item.actions ?? []) {
        const button = chatButton(attentionActionLabels[decision] ?? decision, () => void resolvePilotAttention(item, decision));
        button.dataset.pilotFocus = `attention-${item.opened_event_id}-${decision}`;
        button.disabled = Boolean(attentionError) || !pilotAttentionActionAllowed(item);
        actions.append(button);
      }
      entry.append(link, node("span", "muted", item.reason || "需要确认"));
      if (!pilotAttentionRoundIsCurrent(item)) entry.append(node("span", "muted", "历史轮次 · 当前轮已变更"));
      if (item.occurred_at) entry.append(time(item.occurred_at));
      if (actions.childElementCount) entry.append(actions);
      return entry;
    }));
    if (focused) [...list.querySelectorAll("[data-pilot-focus]")].find(element => element.dataset.pilotFocus === focused)?.focus({preventScroll: true});
  }
  viewAll.hidden = attentionPage ? !attentionPage.has_more : !attention?.has_more;
  viewAll.disabled = Boolean(attentionPage?.reading);
  viewAll.textContent = attentionPage ? "加载更多待处理" : "查看全部";
  $("#pilot-attention-status").textContent = attentionError || (count === 0 ? "当前没有待处理事项。" : "");
}

function beginPilotAttentionPage() {
  const preview = assistantPilot.attentionPage ?? assistantPilot.attention;
  if (!preview?.has_more || preview.reading) return;
  assistantPilot.attentionPage ??= {...preview, limit: preview.items.length};
  assistantPilot.attentionPage.limit += 20;
  void loadPilotAttention({append: true});
}

async function loadPilotAttention({append = false} = {}) {
  const workspace = assistantPilot.workspace;
  const page = assistantPilot.attentionPage;
  const limit = page?.limit ?? 3;
  const request = ++assistantPilot.attentionRequest;
  if (page) {
    page.reading = true;
    renderPilotAttention();
  }
  const current = () => eveAssistantFirst() && workspace === assistantPilot.workspace &&
    request === assistantPilot.attentionRequest && page === assistantPilot.attentionPage;
  try {
    // Background refreshes rebuild the visible depth so every loaded action is revalidated.
    const items = append ? [...page.items] : [];
    let result = append ? page : null;
    do {
      const query = new URLSearchParams({limit: Math.min(limit - items.length, 100)});
      if (result) {
        query.set("as_of", result.as_of);
        query.set("before", result.next_before);
      }
      result = await api(`/chat/attention?${query}`, undefined, undefined, AbortSignal.timeout(8000));
      if (!current()) return;
      items.push(...result.items);
    } while (result.has_more && result.next_before && items.length < limit);
    const hasMore = items.length > 3 || result.has_more;
    assistantPilot.attention = {...result, items: items.slice(0, 3), has_more: hasMore,
      next_before: hasMore ? items[2]?.opened_event_id : null};
    if (page) Object.assign(page, result, {items});
    assistantPilot.attentionError = "";
  } catch (error) {
    if (current()) assistantPilot.attentionError = error.message;
  } finally {
    if (current()) {
      if (page) page.reading = false;
      renderPilotAttention();
    }
  }
}

async function resolvePilotAttention(item, decision) {
  const {owner_ticket_id: ticket, parent_job_id: job, opened_event_id: eventId} = item;
  if (!/^T-[0-9a-f]{16}$/.test(ticket) || !pilotAttentionActionAllowed(item)) return;
  assistantPilot.attentionBusy.add(eventId);
  renderPilotAttention();
  renderDetail();
  try {
    const round_guard = job ? {job_id: job, round: item.round, expected_active_ticket_id: ticket} : null;
    await api(`/tasks/${encodeURIComponent(ticket)}/attention`, {
      attention_id: item.attention_id, expected_version: item.mandate_version, decision,
      ...(round_guard ? {round_guard} : {}),
    });
    if (assistantPilot.attentionPage) assistantPilot.attentionPage.items = assistantPilot.attentionPage.items.filter(entry => entry.opened_event_id !== eventId);
    showNotice("已处理待办事项。");
  } catch (error) {
    showNotice(error.message, true);
    if (error.status === 409) assistantPilot.attentionPage = null;
  } finally {
    assistantPilot.attentionBusy.delete(eventId);
    renderPilotAttention();
    if (eveAssistantFirst()) void loadPilotAttention();
    void refresh();
  }
}

function schedulePilotRefresh() {
  if (!eveAssistantFirst()) return;
  assistantPilot.syncQueued = true;
  if (assistantPilot.refreshTimer || document.hidden) return;
  assistantPilot.refreshTimer = setTimeout(() => {
    assistantPilot.refreshTimer = 0;
    if (!eveAssistantFirst() || document.hidden) return;
    void loadPilotAttention();
    void syncPilotMilestones();
  }, 120);
}

async function syncPilotMilestones() {
  if (assistantPilot.syncRunning || workspaceChat.topic == null || !assistantPilot.syncQueued) return;
  assistantPilot.syncRunning = true;
  const topic = workspaceChat.topic;
  const workspace = assistantPilot.workspace;
  try {
    let more;
    do {
      assistantPilot.syncQueued = false;
      const result = await api("/chat/milestones/sync", {topic_id: topic}, undefined, AbortSignal.timeout(8000));
      more = result.has_more;
      if (result.created_count) chatSchedule(0);
    } while ((more || assistantPilot.syncQueued) && eveAssistantFirst() && !document.hidden &&
      topic === workspaceChat.topic && workspace === assistantPilot.workspace);
  } catch (error) {
    if (error.status === 409) chatSchedule(0);
  } finally {
    assistantPilot.syncRunning = false;
    if (assistantPilot.syncQueued && eveAssistantFirst()) schedulePilotRefresh();
  }
}

function openPilotDrawer(id) {
  const existing = assistantPilot.drawer;
  if (existing?.id === id) return;
  chatSaveScroll();
  captureTaskPanel();
  const opener = document.activeElement;
  assistantPilot.drawer = {id, opener, focusKey: opener?.dataset.chatFocus ?? opener?.dataset.pilotFocus, previous: existing,
    thread: existing?.id === "thread" ? workspaceChat.activeThread : "",
    task: existing?.id === "tasks" ? {id: state.selected, tab: selectedTaskTab} : null};
  syncPilotWindows();
  if (id === "project") {
    void refreshMetrics();
    void loadSampleProjects();
    void loadModelProfiles();
  } else if (id === "tasks") {
    restoreTaskPanelScroll();
  }
  const element = eveWindowElement(id);
  (element.querySelector("[data-pilot-return]") ?? element).focus({preventScroll: true});
  chatSchedule(0);
}

function closePilotDrawer() {
  const drawer = assistantPilot.drawer;
  if (!drawer) return;
  chatSaveScroll();
  captureTaskPanel();
  assistantPilot.drawer = drawer.previous;
  if (drawer.thread) workspaceChat.activeThread = drawer.thread;
  if (drawer.task) {
    selectTask(drawer.task.id, false, false, false);
    selectedTaskTab = drawer.task.tab;
  }
  syncPilotWindows();
  chatRender(true);
  if (drawer.task) {
    renderDetail();
    void refresh();
  }
  restoreTaskPanelScroll();
  const reopened = drawer.previous ? eveWindowElement(drawer.previous.id) : workspaceChat.mainUi.root;
  const restored = drawer.opener?.isConnected && drawer.opener.getClientRects().length ? drawer.opener
    : drawer.focusKey && [...reopened.querySelectorAll("[data-chat-focus], [data-pilot-focus]")]
      .find(element => (element.dataset.chatFocus ?? element.dataset.pilotFocus) === drawer.focusKey);
  (restored || reopened.querySelector("[data-pilot-return], textarea"))?.focus({preventScroll: true});
  chatSchedule(0);
}

let eveGeoSheet = null;
let eveGeoRuleIndex = -1;
let eveGeoRaf = 0;

function eveFindStyleSheet() {
  if (eveGeoSheet) return eveGeoSheet;
  for (const sheet of document.styleSheets) {
    try {
      if (sheet.cssRules && (!sheet.href || sheet.href.includes("style.css"))) {
        eveGeoSheet = sheet;
        return sheet;
      }
    } catch { /* Ignore cross-origin sheets. */ }
  }
  return null;
}

function eveWindowElement(id) {
  return ({
    tasks: $("#workbench-view"),
    assistant: $("#task-dialogue"),
    project: $("#project-view"),
    thread: $("#chat-thread-window"),
  })[id] ?? null;
}

function eveRailButton(id) {
  return ({
    tasks: $("#rail-tasks"),
    assistant: $("#assistant-toggle"),
    project: $("#rail-projects"),
    thread: null,
  })[id] ?? null;
}

function eveFullscreenId() {
  if (eveAssistantFirst()) return "";
  for (let i = eveDesktop.zOrder.length - 1; i >= 0; i--) {
    const id = eveDesktop.zOrder[i];
    const w = eveDesktop.windows[id];
    if (w?.lifecycle === "open" && w.placement === "full") return id;
  }
  return "";
}

function eveIsWindowVisible(id) {
  if (eveAssistantFirst()) return id === "assistant" || assistantPilot.drawer?.id === id;
  const w = eveDesktop.windows[id];
  if (!w || w.lifecycle !== "open") return false;
  const fs = eveFullscreenId();
  return !fs || fs === id;
}

function eveShellBounds() {
  const rect = $(".shell")?.getBoundingClientRect();
  return rect && rect.width > 0 && rect.height > 0
    ? {left: rect.left, top: rect.top, width: rect.width, height: rect.height}
    : {left: 34, top: 28, width: Math.max(320, window.innerWidth - 34), height: Math.max(240, window.innerHeight - 28)};
}

function eveClampRectForDisplay(rect, minW = 280, minH = 200) {
  const {width: sw, height: sh} = eveShellBounds();
  const effMinW = Math.min(minW, Math.max(200, sw));
  const effMinH = Math.min(minH, Math.max(160, sh));
  const w = Math.max(effMinW, Math.min(Number(rect.w) || effMinW, sw));
  const h = Math.max(effMinH, Math.min(Number(rect.h) || effMinH, sh));
  const keepVisibleX = Math.min(110, Math.floor(w / 2));
  const x = Math.max(-w + keepVisibleX, Math.min(Number(rect.x) || 0, sw - keepVisibleX));
  const y = Math.max(0, Math.min(Number(rect.y) || 0, Math.max(0, sh - 32)));
  return {x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h)};
}

function eveDefaultRect(id) {
  const shell = eveShellBounds();
  const {width: sw, height: sh} = shell;
  const pad = 20;
  if (id === "thread") {
    const w = Math.min(430, Math.max(360, Math.round(sw * 0.3)), sw - pad * 2);
    const h = Math.min(760, sh - 24);
    const assistantEl = eveWindowElement("assistant");
    if (eveIsWindowVisible("assistant") && assistantEl) {
      const box = assistantEl.getBoundingClientRect();
      const leftSpace = box.left - shell.left;
      const rightSpace = shell.left + sw - box.right;
      if (leftSpace >= w + 16) {
        return eveClampRectForDisplay({x: leftSpace - w - 8, y: 12, w, h});
      }
      if (rightSpace >= w + 16) {
        return eveClampRectForDisplay({x: box.right - shell.left + 8, y: 12, w, h});
      }
    }
    return eveClampRectForDisplay({x: Math.max(pad, (sw - w) / 2), y: Math.max(12, (sh - h) / 2), w, h});
  }
  if (id === "assistant") {
    const w = Math.min(430, sw - pad * 2);
    const h = Math.min(680, sh - pad * 2);
    return eveClampRectForDisplay({x: Math.max(pad, sw - w - pad), y: pad, w, h});
  }
  if (id === "project") {
    const w = Math.min(980, sw - pad * 2);
    const h = Math.min(700, sh - pad * 2);
    return eveClampRectForDisplay({x: (sw - w) / 2, y: (sh - h) / 2, w, h});
  }
  const w = Math.min(960, sw - pad * 2);
  const h = Math.min(720, sh - pad * 2);
  return eveClampRectForDisplay({x: pad, y: pad, w, h});
}

function eveRaiseWindow(id) {
  if (!eveWindowIds.includes(id)) return;
  eveDesktop.zOrder = eveDesktop.zOrder.filter((item) => item !== id);
  eveDesktop.zOrder.push(id);
}

function eveTopOpenWindow() {
  for (let i = eveDesktop.zOrder.length - 1; i >= 0; i--) {
    const id = eveDesktop.zOrder[i];
    if (eveDesktop.windows[id]?.lifecycle === "open") return id;
  }
  return "";
}

function eveApplyGeometryNow() {
  eveGeoRaf = 0;
  const sheet = eveFindStyleSheet();
  if (!sheet) return;
  const decls = [
    `--eve-menu-x:${Math.round(eveDesktop.menuPos.x)}px`,
    `--eve-menu-y:${Math.round(eveDesktop.menuPos.y)}px`,
    `--eve-context-x:${Math.round(eveDesktop.contextPos.x)}px`,
    `--eve-context-y:${Math.round(eveDesktop.contextPos.y)}px`,
  ];
  for (const id of eveAssistantFirst() ? [] : eveWindowIds) {
    const w = eveDesktop.windows[id];
    const z = 3 + Math.max(0, eveDesktop.zOrder.indexOf(id));
    decls.push(`--win-${id}-z:${z}`);
    if (w?.rect) {
      const shown = eveClampRectForDisplay(w.rect);
      decls.push(
        `--win-${id}-x:${shown.x}px`,
        `--win-${id}-y:${shown.y}px`,
        `--win-${id}-w:${shown.w}px`,
        `--win-${id}-h:${shown.h}px`
      );
    }
  }
  const rule = `:root{${decls.join(";")}}`;
  try {
    if (eveGeoRuleIndex >= 0 && eveGeoRuleIndex < sheet.cssRules.length) {
      sheet.deleteRule(eveGeoRuleIndex);
    }
    eveGeoRuleIndex = sheet.insertRule(rule, sheet.cssRules.length);
  } catch { /* Ignore if stylesheet unavailable. */ }
}

function eveScheduleGeometry() {
  if (eveGeoRaf) return;
  eveGeoRaf = requestAnimationFrame(eveApplyGeometryNow);
}

function eveCloseLayoutMenu(restoreFocus = false) {
  const menu = $("#eve-layout-menu");
  if (!menu || menu.hidden) return;
  menu.hidden = true;
  for (const btn of document.querySelectorAll("#eve-layout-trigger, [data-win-layout-for]")) {
    btn.setAttribute("aria-expanded", "false");
  }
  const opener = eveDesktop.menuOpener;
  eveDesktop.menuOpener = null;
  eveDesktop.menuTarget = null;
  if (restoreFocus && opener?.getClientRects?.().length) opener.focus({preventScroll: true});
}

function eveSetQueueCollapsed(collapsed, persist = true) {
  if (eveAssistantFirst()) assistantPilot.queueCollapsed = Boolean(collapsed);
  else eveDesktop.queueCollapsed = Boolean(collapsed);
  const win = eveWindowElement("tasks");
  const toggle = $("#toggle-task-queue");
  const label = $("#queue-toggle-label");
  if (win) win.dataset.queueCollapsed = String(Boolean(collapsed));
  if (toggle) toggle.setAttribute("aria-expanded", String(!collapsed));
  if (label) label.textContent = collapsed ? "切换任务" : "任务列表";
  if (persist && eveDesktop.ready) evePersistState();
}

function evePersistState() {
  if (!eveDesktop.ready || eveAssistantFirst()) return;
  const saved = JSON.stringify(eveLayout());
  if (saved === getStoredValue(desktopLayoutKey)) return;
  setStoredValue(desktopLayoutKey, saved);
  queueDesktopPreference("desktop");
}

function eveLayout() {
  const {windows, zOrder, focused, queueCollapsed} = eveDesktop;
  const layout = {windows, zOrder, focused, queueCollapsed};
  if (isDesktopApp()) {
    const before = eveAssistantFirst() ? assistantPilot.classicBrowsing : null;
    const selected = before?.selected ?? state.selected;
    const thread = before?.thread ?? workspaceChat.activeThread;
    layout.taskSelection = chatTicketPattern.test(selected) ? selected : "";
    layout.taskTabs = Object.fromEntries([...(before?.tabs ?? taskTabsById)].filter(([id]) => chatTicketPattern.test(id)).slice(-100));
    layout.activeThread = chatScopePattern.test(thread) ? thread : "";
  }
  return layout;
}

function eveSyncWindows(persist = true) {
  if (eveAssistantFirst()) return syncPilotWindows();
  delete document.body.dataset.pilotDrawer;
  document.querySelector(".neocom").inert = false;
  $("#eve-notif-dock").inert = false;
  const openIds = eveWindowIds.filter((id) => eveDesktop.windows[id].lifecycle === "open");
  const stageEmpty = openIds.length === 0;
  const fsId = eveFullscreenId();
  document.body.dataset.stageEmpty = String(stageEmpty);
  document.body.dataset.hasFullscreen = String(Boolean(fsId));

  if (stageEmpty) {
    eveDesktop.focused = "";
  } else if (fsId) {
    eveDesktop.focused = fsId;
  } else if (!openIds.includes(eveDesktop.focused)) {
    eveDesktop.focused = eveTopOpenWindow();
  }

  const tasksOpenLeft = !fsId && eveDesktop.windows.tasks.lifecycle === "open" && eveDesktop.windows.tasks.placement === "left";
  const assistantOpenRight = !fsId && eveDesktop.windows.assistant.lifecycle === "open" && eveDesktop.windows.assistant.placement === "right";
  const tasksOpenRight = !fsId && eveDesktop.windows.tasks.lifecycle === "open" && eveDesktop.windows.tasks.placement === "right";
  const assistantOpenLeft = !fsId && eveDesktop.windows.assistant.lifecycle === "open" && eveDesktop.windows.assistant.placement === "left";
  document.body.dataset.dockPair = (tasksOpenLeft && assistantOpenRight)
    ? "tasks-left-assistant-right"
    : (assistantOpenLeft && tasksOpenRight)
      ? "assistant-left-tasks-right"
      : "none";

  const modeIconMap = {full: "align-full", left: "align-left", right: "align-right", center: "align-center", free: "win-align"};
  for (const id of eveWindowIds) {
    const w = eveDesktop.windows[id];
    const el = eveWindowElement(id);
    const visible = w.lifecycle === "open" && (!fsId || fsId === id);
    if (visible && w.placement === "free" && !w.rect) w.rect = eveDefaultRect(id);
    if (el) {
      el.hidden = !visible;
      el.inert = false;
      el.dataset.winPlacement = w.placement;
      el.dataset.winFocused = String(visible && eveDesktop.focused === id);
    }
    const layoutBtn = document.querySelector(`[data-win-layout-for="${id}"]`);
    if (layoutBtn) layoutBtn.replaceChildren(icon(modeIconMap[w.placement] ?? "win-align"));

    const railBtn = eveRailButton(id);
    if (railBtn) {
      const stateName = visible && eveDesktop.focused === id
        ? "active"
        : (w.lifecycle === "open" ? "open" : w.lifecycle);
      railBtn.dataset.winState = stateName;
      if (id === "thread") railBtn.hidden = w.lifecycle === "closed";
      if (id === "assistant") railBtn.setAttribute("aria-expanded", String(w.lifecycle === "open"));
      else railBtn.setAttribute("aria-pressed", String(stateName === "active"));
    }
  }

  syncAssistantToggles();

  const fsTab = $("#eve-fullscreen-tab");
  if (fsTab) {
    fsTab.hidden = !fsId;
    const fsMin = $("#eve-minimize-active");
    if (fsMin) fsMin.hidden = fsId === "thread";
    if (fsId) {
      const meta = eveWindowMeta[fsId] ?? eveWindowMeta.tasks;
      $("#eve-fs-icon-slot")?.replaceChildren(icon(meta.icon));
      const titleEl = $("#eve-fs-title");
      if (titleEl) {
        if (fsId === "thread") {
          const ts = chatThreadCurrent();
          titleEl.textContent = ts?.episode?.title || ts?.title || meta.title;
        } else {
          titleEl.textContent = meta.title;
        }
      }
    }
  }

  const railStage = $("#rail-stage");
  if (railStage) {
    const hasRestore = stageEmpty && Boolean(eveDesktop.showDesktopSnapshot?.openIds?.length);
    railStage.setAttribute("aria-pressed", String(stageEmpty));
    railStage.dataset.tooltip = hasRestore ? "恢复桌面 (Alt+M)" : (stageEmpty ? "恢复默认工作台 (Alt+M)" : "显示桌面 (Alt+M)");
    railStage.title = railStage.dataset.tooltip;
  }

  const menu = $("#eve-layout-menu");
  if (menu && eveDesktop.menuTarget) {
    const activePlacement = eveDesktop.windows[eveDesktop.menuTarget]?.placement ?? "free";
    for (const item of menu.querySelectorAll("[data-eve-mode]")) {
      item.setAttribute("aria-checked", String(item.dataset.eveMode === activePlacement));
    }
  }

  eveApplyGeometryNow();
  if (persist) evePersistState();
}

function eveExitAnyFullscreenExcept(keepId = "") {
  for (const id of eveWindowIds) {
    const w = eveDesktop.windows[id];
    if (id !== keepId && w.lifecycle === "open" && w.placement === "full") {
      w.placement = evePlacements.has(w.prevPlacement) && w.prevPlacement !== "full" ? w.prevPlacement : "center";
    }
  }
}

function eveFocusWindow(id) {
  if (eveAssistantFirst()) return;
  if (!eveWindowIds.includes(id)) return;
  const w = eveDesktop.windows[id];
  if (w.lifecycle !== "open") return;
  const alreadyFocused = eveDesktop.focused === id;
  const alreadyTop = eveDesktop.zOrder[eveDesktop.zOrder.length - 1] === id;
  if (alreadyFocused && alreadyTop) return;
  eveDesktop.focused = id;
  eveRaiseWindow(id);
  eveSyncWindows();
}

function eveOpenWindow(id, preferredPlacement = null, {persist = true} = {}) {
  if (!eveWindowIds.includes(id)) return;
  if (eveAssistantFirst()) {
    if (id !== "assistant") openPilotDrawer(id);
    else while (assistantPilot.drawer) closePilotDrawer();
    return;
  }
  eveDesktop.showDesktopSnapshot = null;
  const w = eveDesktop.windows[id];
  const wasOpen = w.lifecycle === "open";
  if (preferredPlacement === "full") {
    if (w.placement !== "full") w.prevPlacement = w.placement;
    eveExitAnyFullscreenExcept(id);
    w.placement = "full";
  } else {
    eveExitAnyFullscreenExcept(id);
    if (preferredPlacement && evePlacements.has(preferredPlacement)) {
      if (w.placement === "full") w.prevPlacement = preferredPlacement;
      w.placement = preferredPlacement;
      if (preferredPlacement === "free" && !w.rect) w.rect = eveDefaultRect(id);
    } else if (w.lifecycle === "closed" && w.placement === "full") {
      w.placement = w.prevPlacement && w.prevPlacement !== "full" ? w.prevPlacement : "center";
    }
  }
  w.lifecycle = "open";
  eveDesktop.focused = id;
  eveRaiseWindow(id);
  eveSyncWindows(persist);
  if (id === "project") {
    void refreshMetrics();
    void loadSampleProjects();
    void loadModelProfiles();
  } else if (id === "assistant" && workspaceChat.mainUi) {
    chatRender(true);
    chatRestoreScroll(workspaceChat.mainUi);
    chatSchedule(0);
  } else if (id === "thread" && workspaceChat.threadUi) {
    chatRender(true);
    chatRestoreScroll(workspaceChat.threadUi);
    chatSchedule(0);
  } else if (id === "tasks") {
    if (!wasOpen && state.selected) reportChatUiEvent("viewed_task", state.selected, "查看工单");
    restoreTaskPanelScroll();
    chatSchedule(0);
  }
}

function eveMinimizeWindow(id) {
  if (eveAssistantFirst()) return;
  if (!eveWindowIds.includes(id)) return;
  const w = eveDesktop.windows[id];
  if (w.lifecycle !== "open") return;
  if (id === "assistant" && workspaceChat.mainUi) chatSaveScroll(workspaceChat.mainUi);
  if (id === "thread" && workspaceChat.threadUi) chatSaveScroll(workspaceChat.threadUi);
  w.lifecycle = "minimized";
  if (eveDesktop.focused === id) eveDesktop.focused = eveTopOpenWindow();
  eveCloseLayoutMenu();
  eveSyncWindows();
  if (id === "assistant" || id === "thread" || id === "tasks") {
    if (id === "thread") chatRender();
    chatSchedule(0);
  }
}

function eveCloseWindow(id, force = false) {
  if (eveAssistantFirst()) {
    if (assistantPilot.drawer?.id === id) closePilotDrawer();
    return;
  }
  if (!eveWindowIds.includes(id)) return;
  const w = eveDesktop.windows[id];
  if (w.lifecycle === "closed") return;
  if (!force && id === "assistant" && workspaceChat.mainUi?.input?.value?.trim()) {
    const ok = window.confirm("助手输入框中还有未发送的文字，确定关闭窗口并清空草稿吗？（点「取消」可改用最小化保留草稿）");
    if (!ok) return;
    workspaceChat.mainUi.input.value = "";
    const main = chatScope("");
    main.draft = "";
    main.draftVersion++;
    chatRenderComposer(workspaceChat.mainUi);
  }
  if (id === "thread") {
    // Ephemeral side-chat closes losslessly back into the main timeline pill (draft preserved in memory; empty drafts cleaned)
    if (workspaceChat.threadUi) chatSaveScroll(workspaceChat.threadUi);
    if (chatIsDraftScope(workspaceChat.activeThread) && !chatScope(workspaceChat.activeThread).draft.trim()) {
      workspaceChat.scopes.delete(workspaceChat.activeThread);
    }
    workspaceChat.activeThread = "";
    if (workspaceChat.threadUi) {
      workspaceChat.threadUi.streamSignature = "";
      workspaceChat.threadUi.chromeSignature = "";
    }
  }
  if (w.placement === "full") {
    w.placement = w.prevPlacement && w.prevPlacement !== "full" ? w.prevPlacement : (id === "thread" ? "free" : "center");
  }
  w.lifecycle = "closed";
  if (eveDesktop.focused === id) eveDesktop.focused = eveTopOpenWindow();
  eveCloseLayoutMenu();
  eveSyncWindows();
  if (id === "assistant" || id === "thread" || id === "tasks") {
    if (id === "thread") chatRender();
    chatSchedule(0);
  }
}

function eveClickRail(id) {
  eveCloseLayoutMenu();
  const w = eveDesktop.windows[id];
  if (!w) return;
  if (w.lifecycle === "open") {
    const fs = eveFullscreenId();
    if (fs && fs !== id) {
      eveOpenWindow(id);
    } else if (eveDesktop.focused === id) {
      eveMinimizeWindow(id);
    } else {
      eveFocusWindow(id);
    }
    return;
  }
  eveOpenWindow(id);
}

function eveToggleFullscreen(id) {
  if (eveAssistantFirst()) return;
  const w = eveDesktop.windows[id];
  if (!w) return;
  if (w.lifecycle === "open" && w.placement === "full") {
    const restore = w.prevPlacement && w.prevPlacement !== "full" ? w.prevPlacement : "center";
    eveOpenWindow(id, restore);
  } else {
    eveOpenWindow(id, "full");
  }
}

function eveToggleShowDesktop() {
  if (eveAssistantFirst()) return;
  if (document.querySelector("dialog[open]")) return;
  eveCloseLayoutMenu();
  const openIds = eveWindowIds.filter((id) => eveDesktop.windows[id].lifecycle === "open");
  if (openIds.length > 0) {
    if (openIds.includes("assistant") && workspaceChat.mainUi) chatSaveScroll(workspaceChat.mainUi);
    if (openIds.includes("thread") && workspaceChat.threadUi) chatSaveScroll(workspaceChat.threadUi);
    eveDesktop.showDesktopSnapshot = {
      openIds,
      focused: eveDesktop.focused,
      zOrder: [...eveDesktop.zOrder],
    };
    for (const id of openIds) eveDesktop.windows[id].lifecycle = "minimized";
    eveDesktop.focused = "";
    eveSyncWindows();
    chatSchedule(0);
    return;
  }
  const snap = eveDesktop.showDesktopSnapshot;
  eveDesktop.showDesktopSnapshot = null;
  if (snap?.openIds?.length) {
    for (const id of snap.openIds) {
      if (eveDesktop.windows[id]) eveDesktop.windows[id].lifecycle = "open";
    }
    eveDesktop.zOrder = snap.zOrder.filter((id) => eveWindowIds.includes(id));
    for (const id of eveWindowIds) {
      if (!eveDesktop.zOrder.includes(id)) eveDesktop.zOrder.unshift(id);
    }
    eveDesktop.focused = snap.focused || eveTopOpenWindow();
  } else {
    eveDesktop.windows.tasks = {...eveDesktop.windows.tasks, lifecycle: "open", placement: "left", prevPlacement: "left"};
    eveDesktop.windows.assistant = {...eveDesktop.windows.assistant, lifecycle: "open", placement: "right", prevPlacement: "right"};
    eveDesktop.focused = "tasks";
    eveRaiseWindow("tasks");
  }
  eveSyncWindows();
  if ((eveIsWindowVisible("assistant") || eveIsWindowVisible("thread")) && workspaceChat.mainUi) {
    chatRender(true);
    chatRestoreScroll();
    chatSchedule(0);
  }
  if (eveIsWindowVisible("project")) void refreshMetrics();
  if (eveIsWindowVisible("tasks")) restoreTaskPanelScroll();
}

function eveResetWindows() {
  if (eveAssistantFirst()) return;
  chatSaveScroll();
  eveDesktop.windows = eveCreateDefaultWindows();
  eveDesktop.zOrder = ["thread", "project", "assistant", "tasks"];
  eveDesktop.focused = "tasks";
  eveDesktop.showDesktopSnapshot = null;
  workspaceChat.activeThread = "";
  eveSetQueueCollapsed(matchMedia("(max-width: 760px)").matches, false);
  eveSyncWindows();
  chatRender(true);
  chatSchedule(0);
  restoreTaskPanelScroll();
}

function eveOpenLayoutMenu(opener, targetId) {
  if (eveAssistantFirst()) return;
  const menu = $("#eve-layout-menu");
  if (!menu) return;
  if (!menu.hidden && eveDesktop.menuOpener === opener) {
    eveCloseLayoutMenu(true);
    return;
  }
  eveCloseLayoutMenu();
  const box = opener.getBoundingClientRect();
  const menuW = 128;
  const x = Math.max(40, Math.min(box.right - menuW, window.innerWidth - menuW - 8));
  const y = Math.max(32, Math.min(box.bottom + 4, window.innerHeight - 176));
  eveDesktop.menuPos = {x, y};
  eveDesktop.menuTarget = eveWindowIds.includes(targetId) ? targetId : (eveDesktop.focused || "tasks");
  eveDesktop.menuOpener = opener;
  const activePlacement = eveDesktop.windows[eveDesktop.menuTarget]?.placement ?? "free";
  for (const item of menu.querySelectorAll("[data-eve-mode]")) {
    item.setAttribute("aria-checked", String(item.dataset.eveMode === activePlacement));
  }
  eveApplyGeometryNow();
  menu.hidden = false;
  opener.setAttribute("aria-expanded", "true");
  menu.querySelector('[aria-checked="true"]')?.focus({preventScroll: true});
}

function eveDetachWindowToFree(id) {
  const w = eveDesktop.windows[id];
  const el = eveWindowElement(id);
  if (!w || !el) return null;
  if (w.placement !== "free") {
    const shell = eveShellBounds();
    const box = el.getBoundingClientRect();
    w.rect = eveClampRectForDisplay({
      x: box.left - shell.left,
      y: box.top - shell.top,
      w: box.width,
      h: box.height,
    });
    w.prevPlacement = "free";
    w.placement = "free";
    eveDesktop.focused = id;
    eveRaiseWindow(id);
    eveApplyGeometryNow();
    eveSyncWindows(false);
  } else if (!w.rect) {
    w.rect = eveDefaultRect(id);
    eveApplyGeometryNow();
  }
  return {...w.rect};
}

function eveDetachFullscreenToFree(id, clientX, clientY) {
  const w = eveDesktop.windows[id];
  const el = eveWindowElement(id);
  if (!w || !el) return null;
  const shell = eveShellBounds();
  const base = (w.rect && (w.rect.w < shell.width - 24 || w.rect.h < shell.height - 24))
    ? w.rect
    : eveDefaultRect(id);
  const maxW = shell.width > 360 ? shell.width - 24 : shell.width;
  const maxH = shell.height > 260 ? shell.height - 24 : shell.height;
  const targetW = Math.max(Math.min(280, shell.width), Math.min(Number(base.w) || maxW, maxW));
  const targetH = Math.max(Math.min(200, shell.height), Math.min(Number(base.h) || maxH, maxH));
  const x = (clientX - shell.left) - targetW / 2;
  const y = Math.max(0, (clientY - shell.top) - 14);
  w.rect = eveClampRectForDisplay({x, y, w: targetW, h: targetH});
  w.prevPlacement = "free";
  w.placement = "free";
  eveDesktop.focused = id;
  eveRaiseWindow(id);
  eveApplyGeometryNow();
  eveSyncWindows(false);
  return {...w.rect};
}

function startEveDragAndResize() {
  const directions = ["n", "s", "e", "w", "ne", "nw", "se", "sw"];
  for (const id of eveWindowIds) {
    const el = eveWindowElement(id);
    if (!el) continue;
    for (const dir of directions) {
      const handle = node("div", `eve-resize-handle eve-resize-${dir}`);
      handle.dataset.resizeDir = dir;
      handle.dataset.resizeWindow = id;
      handle.setAttribute("aria-hidden", "true");
      el.append(handle);
    }
  }

  let session = null;

  const endSession = () => {
    if (!session) return;
    const moved = session.active;
    try { session.captureEl.releasePointerCapture(session.pointerId); } catch { /* Already released. */ }
    delete document.body.dataset.eveDragging;
    session = null;
    eveGestureActive = false;
    if (moved) {
      eveApplyGeometryNow();
      evePersistState();
    }
    if (desktopUiChanged) scheduleDesktopUiSync();
  };

  document.addEventListener("pointerdown", (event) => {
    if (session || eveAssistantFirst() || event.button !== 0 || matchMedia("(max-width: 760px)").matches) return;
    const resizeHandle = event.target.closest("[data-resize-dir]");
    if (resizeHandle) {
      const id = resizeHandle.dataset.resizeWindow;
      const dir = resizeHandle.dataset.resizeDir;
      const w = eveDesktop.windows[id];
      if (!w || w.lifecycle !== "open" || w.placement === "full") return;
      event.preventDefault();
      eveCloseLayoutMenu();
      const startRect = eveDetachWindowToFree(id);
      if (!startRect) return;
      session = {
        kind: "resize", id, dir, active: true,
        pointerId: event.pointerId, captureEl: resizeHandle,
        startX: event.clientX, startY: event.clientY, startRect,
      };
      eveGestureActive = true;
      document.body.dataset.eveDragging = "true";
      try { resizeHandle.setPointerCapture(event.pointerId); } catch { /* Ignore unsupported capture. */ }
      return;
    }

    const fsTab = event.target.closest("#eve-fullscreen-tab");
    if (fsTab) {
      if (event.target.closest("button, a, input, select, textarea, [role='button'], [role='menu']")) return;
      const id = eveFullscreenId();
      const w = eveDesktop.windows[id];
      if (!w || w.lifecycle !== "open" || w.placement !== "full") return;
      event.preventDefault();
      session = {
        kind: "drag", id, fromFullscreen: true, active: false,
        pointerId: event.pointerId, captureEl: fsTab,
        startX: event.clientX, startY: event.clientY, startRect: null,
      };
      eveGestureActive = true;
      return;
    }

    const bar = event.target.closest(".eve-win-bar");
    if (!bar) return;
    if (event.target.closest("button, a, input, select, textarea, [role='button'], [role='menu']")) return;
    const id = bar.closest(".eve-window")?.dataset.window;
    const w = eveDesktop.windows[id];
    if (!w || w.lifecycle !== "open" || w.placement === "full") return;
    eveFocusWindow(id);
    session = {
      kind: "drag", id, fromFullscreen: false, active: false,
      pointerId: event.pointerId, captureEl: bar,
      startX: event.clientX, startY: event.clientY, startRect: null,
    };
    eveGestureActive = true;
  });

  document.addEventListener("pointermove", (event) => {
    if (!session || event.pointerId !== session.pointerId) return;
    const dx = event.clientX - session.startX;
    const dy = event.clientY - session.startY;
    const wObj = eveDesktop.windows[session.id];
    if (session.kind === "drag") {
      if (!session.active) {
        if (Math.hypot(dx, dy) < 4) return;
        eveCloseLayoutMenu();
        if (session.fromFullscreen) {
          session.startRect = eveDetachFullscreenToFree(session.id, event.clientX, event.clientY);
          if (!session.startRect) return;
          session.startX = event.clientX;
          session.startY = event.clientY;
          const winEl = eveWindowElement(session.id);
          session.captureEl = winEl?.querySelector(".eve-win-bar") || winEl || session.captureEl;
          session.active = true;
          document.body.dataset.eveDragging = "true";
          try { session.captureEl.setPointerCapture(session.pointerId); } catch { /* Ignore capture error. */ }
          return;
        }
        session.startRect = eveDetachWindowToFree(session.id);
        if (!session.startRect) return;
        session.active = true;
        document.body.dataset.eveDragging = "true";
        try { session.captureEl.setPointerCapture(session.pointerId); } catch { /* Ignore capture error. */ }
      }
      wObj.rect = eveClampRectForDisplay({
        x: session.startRect.x + dx,
        y: session.startRect.y + dy,
        w: session.startRect.w,
        h: session.startRect.h,
      });
      eveScheduleGeometry();
      return;
    }

    const {width: sw, height: sh} = eveShellBounds();
    const minW = 280;
    const minH = 200;
    const s = session.startRect;
    let {x, y, w, h} = s;
    if (session.dir.includes("e")) {
      w = Math.max(minW, Math.min(s.w + dx, sw - s.x));
    }
    if (session.dir.includes("s")) {
      h = Math.max(minH, Math.min(s.h + dy, sh - s.y));
    }
    if (session.dir.includes("w")) {
      const right = s.x + s.w;
      const minX = Math.min(0, s.x);
      const nextX = Math.max(minX, Math.min(s.x + dx, right - minW));
      x = nextX;
      w = Math.min(sw, right - nextX);
    }
    if (session.dir.includes("n")) {
      const bottom = s.y + s.h;
      const nextY = Math.max(0, Math.min(s.y + dy, bottom - minH));
      y = nextY;
      h = bottom - nextY;
    }
    wObj.rect = {x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h)};
    eveScheduleGeometry();
  });

  document.addEventListener("pointerup", (event) => {
    if (session && event.pointerId === session.pointerId) endSession();
  });
  document.addEventListener("pointercancel", (event) => {
    if (session && event.pointerId === session.pointerId) endSession();
  });
  window.addEventListener("blur", endSession);

  document.addEventListener("dblclick", (event) => {
    const fsTab = event.target.closest("#eve-fullscreen-tab");
    if (fsTab && !event.target.closest("button")) {
      const fs = eveFullscreenId();
      if (fs) eveToggleFullscreen(fs);
      return;
    }
    const bar = event.target.closest(".eve-win-bar");
    if (!bar || event.target.closest("button, a, input, select, textarea, [role='button'], [role='menu']")) return;
    const id = bar.closest(".eve-window")?.dataset.window;
    if (eveWindowIds.includes(id)) eveToggleFullscreen(id);
  });

  window.addEventListener("resize", () => {
    eveCloseLayoutMenu();
    eveScheduleGeometry();
  });
}

function eveRestoreLayout(raw) {
  if (!raw || typeof raw !== "object") return;
  const hasActiveRoute = Boolean(assistantPilot.workspace && selectedFromUrl());
  const thread = isDesktopApp() && chatScopePattern.test(raw.activeThread) ? raw.activeThread : "";
  if (raw.windows) {
    for (const id of eveWindowIds) {
      const src = raw.windows[id];
      if (!src || typeof src !== "object") continue;
      const current = eveDesktop.windows[id];
      const lifecycle = ["open", "minimized", "closed"].includes(src.lifecycle) ? src.lifecycle : current.lifecycle;
      const placement = evePlacements.has(src.placement) ? src.placement : current.placement;
      const prevPlacement = evePlacements.has(src.prevPlacement) && src.prevPlacement !== "full"
        ? src.prevPlacement : (placement === "full" ? "center" : placement);
      const bounds = src.rect;
      const rect = bounds && [bounds.x, bounds.y, bounds.w, bounds.h].every(Number.isFinite)
        ? eveClampRectForDisplay(bounds) : null;
      eveDesktop.windows[id] = {lifecycle: id === "thread" && !thread ? "closed" : lifecycle, placement, prevPlacement, rect};
    }
    const activeThread = eveDesktop.windows.thread.lifecycle !== "closed" ? thread : "";
    if (eveAssistantFirst()) assistantPilot.classicBrowsing.thread = activeThread;
    else workspaceChat.activeThread = activeThread;
  }
  if (Array.isArray(raw.zOrder)) {
    const cleaned = [...new Set(raw.zOrder.filter((id) => eveWindowIds.includes(id)))];
    eveDesktop.zOrder = [...eveWindowIds.filter((id) => !cleaned.includes(id)), ...cleaned];
  }
  if (eveWindowIds.includes(raw.focused)) eveDesktop.focused = raw.focused;
  if (typeof raw.queueCollapsed === "boolean") eveDesktop.queueCollapsed = raw.queueCollapsed;
  if (isDesktopApp() && raw.taskTabs && typeof raw.taskTabs === "object") {
    const tabs = eveAssistantFirst() ? assistantPilot.classicBrowsing.tabs : taskTabsById;
    tabs.clear();
    for (const [id, tab] of Object.entries(raw.taskTabs).slice(-100)) {
      if (chatTicketPattern.test(id) && taskTabIds.includes(tab)) tabs.set(id, tab);
    }
  }
  if (isDesktopApp() && typeof raw.taskSelection === "string") {
    if (eveAssistantFirst()) {
      assistantPilot.classicBrowsing.selected = raw.taskSelection;
      assistantPilot.classicBrowsing.tab = assistantPilot.classicBrowsing.tabs.get(raw.taskSelection) ?? "overview";
    } else if (!hasActiveRoute) selectTask(raw.taskSelection, false, false, false);
  }
  if (!eveAssistantFirst() && !hasActiveRoute && isDesktopApp() && taskTabsById.has(state.selected)) selectedTaskTab = taskTabsById.get(state.selected);
  if (!eveAssistantFirst() && hasActiveRoute) {
    eveExitAnyFullscreenExcept("tasks");
    eveDesktop.windows.tasks.lifecycle = "open";
    eveDesktop.focused = "tasks";
    eveRaiseWindow("tasks");
  }
}

function startEveWindowManager() {
  eveRestoreLayout(desktopCache);
  if (matchMedia("(max-width: 760px)").matches) {
    eveDesktop.queueCollapsed = true;
  }
  eveDesktop.ready = true;
  eveSetQueueCollapsed(eveDesktop.queueCollapsed, false);
  startEveDragAndResize();
  const modeToggle = $("#ui-mode-toggle");
  modeToggle.disabled = true;
  modeToggle.addEventListener("click", () => setWorkspaceUiMode(eveAssistantFirst() ? "classic" : "assistant-first", {persist: true}));
  pilotNarrow.addEventListener("change", () => {
    if (eveAssistantFirst()) syncPilotWindows();
  });
  for (const id of ["tasks", "project", "thread"]) {
    const button = chatButton("返回", closePilotDrawer, "button secondary small pilot-return");
    button.dataset.pilotReturn = id;
    button.setAttribute("aria-label", "返回先前视图");
    eveWindowElement(id).querySelector(".eve-win-bar").append(button);
  }

  for (const id of eveWindowIds) {
    eveRailButton(id)?.addEventListener("click", () => eveClickRail(id));
    const el = eveWindowElement(id);
    el?.addEventListener("pointerdown", () => eveFocusWindow(id));
    el?.addEventListener("focusin", () => eveFocusWindow(id));
  }
  $("#rail-stage")?.addEventListener("click", eveToggleShowDesktop);
  $("#eve-minimize-active")?.addEventListener("click", () => {
    const fs = eveFullscreenId();
    if (fs) eveMinimizeWindow(fs);
  });
  $("#eve-close-active")?.addEventListener("click", () => {
    const fs = eveFullscreenId();
    if (fs) eveCloseWindow(fs);
  });
  $("#eve-layout-trigger")?.addEventListener("click", (event) => {
    const fs = eveFullscreenId();
    if (fs) eveOpenLayoutMenu(event.currentTarget, fs);
  });
  document.addEventListener("click", (event) => {
    const minBtn = event.target.closest("[data-win-minimize]");
    if (minBtn) {
      eveMinimizeWindow(minBtn.dataset.winMinimize);
      return;
    }
    const closeBtn = event.target.closest("[data-win-close]");
    if (closeBtn) {
      eveCloseWindow(closeBtn.dataset.winClose);
      return;
    }
    const layoutBtn = event.target.closest("[data-win-layout-for]");
    if (layoutBtn) {
      eveOpenLayoutMenu(layoutBtn, layoutBtn.dataset.winLayoutFor);
      return;
    }
    const menu = $("#eve-layout-menu");
    if (menu && !menu.hidden && !menu.contains(event.target) && !event.target.closest("#eve-layout-trigger")) {
      eveCloseLayoutMenu();
    }
  });
  $("#eve-layout-menu")?.addEventListener("click", (event) => {
    const modeBtn = event.target.closest("[data-eve-mode]");
    if (modeBtn) {
      eveOpenWindow(eveDesktop.menuTarget || eveDesktop.focused || "tasks", modeBtn.dataset.eveMode);
      eveCloseLayoutMenu(true);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    const key = event.key.toLowerCase();
    if (eveAssistantFirst() && !document.querySelector("dialog[open]")) {
      if (key === "escape" && assistantPilot.drawer && $("#theme-menu").hidden && $("#eve-context-menu").hidden) {
        event.preventDefault();
        closePilotDrawer();
      } else if ((event.altKey && !event.ctrlKey && !event.metaKey && key === "m") || key === "f11") {
        event.preventDefault();
      } else if (event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && ["1", "2", "3"].includes(key)) {
        event.preventDefault();
        if (event.repeat) return;
        if (key === "1") {
          eveOpenWindow("tasks");
          eveSetQueueCollapsed(false, false);
        } else if (key === "2") {
          openChatScope();
          workspaceChat.mainUi.input.focus({preventScroll: true});
        } else eveOpenWindow("project");
      }
      return;
    }
    const menu = $("#eve-layout-menu");
    if (event.key === "Escape" && menu && !menu.hidden) {
      event.preventDefault();
      eveCloseLayoutMenu(true);
      return;
    }
    if (event.altKey && !event.ctrlKey && !event.metaKey && event.key.toLowerCase() === "m") {
      if (document.querySelector("dialog[open]")) return;
      event.preventDefault();
      eveToggleShowDesktop();
    }
  });
  eveSyncWindows(false);
  if (eveIsWindowVisible("assistant") && workspaceChat.mainUi) {
    chatRender(true);
    chatRestoreScroll();
  }
  if (eveIsWindowVisible("project") && (!isDesktopApp() || desktopSession)) {
    void refreshMetrics();
    void loadSampleProjects();
  }
}

function startWallpaperPicker() {
  const img = $("#stage-wallpaper");
  const pickBtn = $("#wallpaper-pick");
  const clearBtn = $("#wallpaper-clear");
  const hintEl = $("#wallpaper-hint");
  const fileInput = $("#wallpaper-file");
  const storageKey = "ascendfirst.wallpaper";
  const maxBytes = 16 * 1024 * 1024;
  let objectUrl = null;
  let savedWallpaperPath = "";
  let opSeq = 0;
  let pendingWrite = Promise.resolve();
  let picking = false;

  const revokePreview = () => {
    if (objectUrl) {
      URL.revokeObjectURL(objectUrl);
      objectUrl = null;
    }
  };

  const applyWallpaper = (src, hint = "", savedPath = "") => {
    savedWallpaperPath = savedPath;
    if (src) {
      img.src = src;
      img.hidden = false;
      clearBtn.hidden = false;
      document.documentElement.dataset.wallpaper = "custom";
      if (hintEl) {
        hintEl.textContent = hint;
        hintEl.hidden = !hint;
      }
    } else {
      img.hidden = true;
      img.removeAttribute("src");
      clearBtn.hidden = true;
      delete document.documentElement.dataset.wallpaper;
      if (hintEl) {
        hintEl.textContent = "";
        hintEl.hidden = true;
      }
    }
  };

  const restoreLocalFallback = () => {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved && saved.startsWith("data:image/")) {
        revokePreview();
        applyWallpaper(saved, "已保存本地壁纸");
        return true;
      }
    } catch { /* Wallpaper still works without storage. */ }
    return false;
  };

  async function applySavedWallpaper(path, token, hint) {
    if (typeof path !== "string" || !path.startsWith("/api/ui/wallpaper")) return;
    if (path === savedWallpaperPath || token !== opSeq) return;
    const session = desktopSession;
    let src = apiUrl(path);
    if (isDesktopApp()) {
      const response = await apiFetch(path, {signal: AbortSignal.timeout(8000)});
      if (!response.ok) throw await readError(response);
      const image = await response.blob();
      if (token !== opSeq || session !== desktopSession) return;
      src = URL.createObjectURL(image);
    }
    if (token !== opSeq) return;
    revokePreview();
    if (isDesktopApp()) objectUrl = src;
    applyWallpaper(src, hint, path);
  }

  async function restoreWallpaper() {
    const before = opSeq;
    const connectedSession = desktopSession;
    await pendingWrite;
    if (before !== opSeq || connectedSession !== desktopSession) return;
    const token = ++opSeq;
    try {
      const meta = await api("/ui/wallpaper/meta", undefined, undefined, AbortSignal.timeout(5000));
      if (token !== opSeq || connectedSession !== desktopSession) return;
      if (meta?.has_wallpaper && meta.url) {
        await applySavedWallpaper(meta.url, token, "已保存自定义壁纸");
        return;
      }
      if (!restoreLocalFallback()) {
        revokePreview();
        applyWallpaper("");
      }
    } catch {
      if (token === opSeq && connectedSession === desktopSession && img.hidden) restoreLocalFallback();
    }
  }

  if (isDesktopApp()) restoreLocalFallback();
  else void restoreWallpaper();

  function saveDesktopWallpaper(path) {
    const token = ++opSeq;
    pendingWrite = pendingWrite.then(async () => {
      if (token !== opSeq) return;
      try {
        const meta = await api("/desktop/wallpaper-from-path", {path});
        if (token !== opSeq) return;
        await applySavedWallpaper(meta.url, token, "已持久保存自定义壁纸");
        if (token === opSeq) {
          try { localStorage.removeItem(storageKey); } catch { /* Ignore storage errors. */ }
        }
      } catch (error) {
        if (token === opSeq) desktopContextFeedback(error?.message || String(error), true);
      }
    });
    return pendingWrite;
  }

  pickBtn.addEventListener("click", async () => {
    if (!isDesktopApp()) {
      fileInput.click();
      return;
    }
    if (picking) return;
    picking = true;
    try {
      const path = await pickDesktopFile("选择背景图片", "背景图片", desktopWallpaperExtensions);
      if (path) await saveDesktopWallpaper(path);
    } catch (error) {
      desktopContextFeedback(error?.message || String(error), true);
    } finally {
      picking = false;
    }
  });
  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    fileInput.value = "";
    if (!file || !file.type.startsWith("image/")) return;
    if (file.size > maxBytes) {
      showNotice("壁纸图片不能超过 16 MB。", true);
      return;
    }
    const token = ++opSeq;
    revokePreview();
    objectUrl = URL.createObjectURL(file);
    applyWallpaper(objectUrl, "正在保存自定义壁纸…");
    pendingWrite = pendingWrite.then(async () => {
      if (token !== opSeq) return;
      try {
        const headers = {Accept: "application/json", "Content-Type": file.type || "application/octet-stream"};
        if (!isDesktopApp()) headers["X-Workspace-Token"] = (await session()).token;
        const response = await apiFetch("/ui/wallpaper", {
          method: "POST",
          cache: "no-store",
          headers,
          body: file,
        });
        if (token !== opSeq) return;
        if (!response.ok) throw await readError(response);
        const meta = await response.json();
        if (token !== opSeq || !meta?.url) return;
        await applySavedWallpaper(meta.url, token, "已持久保存自定义壁纸");
        if (token !== opSeq) return;
        try { localStorage.removeItem(storageKey); } catch { /* ignore */ }
      } catch (error) {
        if (token !== opSeq) return;
        if (file.size <= 3_500_000) {
          const reader = new FileReader();
          reader.onload = () => {
            if (token !== opSeq) return;
            const result = typeof reader.result === "string" ? reader.result : "";
            if (!result) return;
            let savedOk = false;
            try {
              localStorage.setItem(storageKey, result);
              savedOk = true;
            } catch {
              try { localStorage.removeItem(storageKey); } catch { /* ignore */ }
            }
            applyWallpaper(result, savedOk ? "已保存本地壁纸" : "仅本次会话有效");
            revokePreview();
          };
          reader.readAsDataURL(file);
        } else {
          applyWallpaper(objectUrl, "仅本次会话有效（未能写入本机存储）");
          if (error?.message) showNotice(error.message, true);
        }
      }
    });
  });
  clearBtn.addEventListener("click", () => {
    const token = ++opSeq;
    revokePreview();
    applyWallpaper("");
    try { localStorage.removeItem(storageKey); }
    catch { /* Ignore storage errors. */ }
    pendingWrite = pendingWrite.then(async () => {
      if (token !== opSeq) return;
      try { await api("/ui/wallpaper/clear", {}); }
      catch (error) {
        if (isDesktopApp() && token === opSeq) showNotice(`暂时无法清除工作台保存的背景图。${error.message}`, true);
      }
    });
  });
  return {restoreWallpaper, saveDesktopWallpaper};
}

function desktopTextInput(target) {
  if (target instanceof HTMLTextAreaElement) return target;
  if (target instanceof HTMLInputElement && ["text", "search", "url", "tel", "password", "email", "number"].includes(target.type)) return target;
  return null;
}

function startDesktopShortcuts() {
  const annotate = (element, shortcut) => {
    element.title = `${element.title || element.getAttribute("aria-label")} (${shortcut})`;
    element.setAttribute("aria-keyshortcuts", shortcut.replace("Ctrl", "Control"));
    if (element.dataset.tooltip) element.dataset.tooltip += ` (${shortcut})`;
  };
  const shortcuts = new Map([
    ["n", ["#open-create", () => void openCreation()]],
    [",", ["#mast-settings", () => $("#mast-settings").click()]],
    ["1", ["#rail-tasks", () => eveOpenWindow("tasks")]],
    ["2", ["#assistant-toggle", () => openChatScope()]],
    ["3", ["#rail-projects", () => eveOpenWindow("project")]],
  ]);
  for (const [key, [selector]] of shortcuts) annotate($(selector), `Ctrl+${key.toUpperCase()}`);
  const fullscreenControls = "[data-win-layout-for], #eve-layout-trigger, [data-eve-mode='full']";
  for (const element of document.querySelectorAll(fullscreenControls)) {
    if (!element.title && !element.getAttribute("aria-label")) element.title = "全屏";
    annotate(element, "F11");
  }
  document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.altKey || event.metaKey || event.shiftKey) return;
    if (document.querySelector("dialog[open]")) return;
    if (event.ctrlKey && event.target.closest?.("input, textarea, select, [contenteditable]:not([contenteditable='false'])")) return;
    const key = event.key.toLowerCase();
    const run = event.ctrlKey ? shortcuts.get(key)?.[1]
      : key === "f11" && eveDesktop.focused ? () => eveToggleFullscreen(eveDesktop.focused) : null;
    if (!run) return;
    event.preventDefault();
    if (!event.repeat) run();
  });
}

function desktopEditCommand(command, value) {
  try { return document.execCommand(command, false, value); }
  catch { return false; }
}

let contextFeedbackTimer;
function desktopContextFeedback(message, isError = false) {
  const modal = [...document.querySelectorAll("dialog[open]")].at(-1);
  if (!modal) return showNotice(message, isError);
  let feedback = modal.querySelector(".eve-context-feedback");
  if (!feedback) {
    feedback = node("p", "eve-context-feedback");
    feedback.setAttribute("role", "status");
    modal.append(feedback);
  }
  feedback.textContent = message;
  feedback.dataset.error = String(isError);
  clearTimeout(contextFeedbackTimer);
  contextFeedbackTimer = setTimeout(() => feedback.remove(), 4500);
}

async function desktopCopy(text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    desktopContextFeedback("已复制。");
    return;
  } catch { /* Try WebView editing commands when direct clipboard access is unavailable. */ }
  const active = document.activeElement;
  const helper = node("textarea", "eve-clipboard-helper");
  helper.tabIndex = -1;
  helper.value = text;
  (active?.closest("dialog[open]") ?? document.body).append(helper);
  helper.select();
  const copied = desktopEditCommand("copy");
  helper.remove();
  active?.focus({preventScroll: true});
  if (!copied) throw new Error("暂时无法访问剪贴板。请选中文字后按 Ctrl+C。");
  desktopContextFeedback("已复制。");
}

async function desktopPaste(input) {
  let text;
  try { text = await navigator.clipboard.readText(); }
  catch {
    if (document.activeElement === input && desktopEditCommand("paste")) return;
    throw new Error("暂时无法读取剪贴板。请在输入框内按 Ctrl+V。");
  }
  if (!text || document.activeElement !== input) return;
  if (desktopEditCommand("insertText", text)) return;
  if (input.selectionStart == null) throw new Error("请在输入框内按 Ctrl+V 粘贴。");
  const {selectionStart: start, selectionEnd: end, maxLength} = input;
  const pasted = maxLength < 0 ? text : text.slice(0, Math.max(0, maxLength - input.value.length + end - start));
  input.setRangeText(pasted, start, end, "end");
  input.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertFromPaste", data: pasted}));
}

function desktopInputActions(input) {
  const editable = !input.readOnly && !input.disabled;
  const selected = input.selectionStart == null || input.selectionStart !== input.selectionEnd;
  const canCopy = !input.disabled && input.type !== "password" && selected && Boolean(input.value);
  const edit = (command, unavailable) => () => {
    input.focus({preventScroll: true});
    if (!desktopEditCommand(command)) desktopContextFeedback(unavailable, true);
  };
  return [
    ["撤销", edit("undo", "没有可撤销的编辑。"), !editable, "Ctrl+Z"],
    ["重做", edit("redo", "没有可重做的编辑。"), !editable, "Ctrl+Y"],
    ["剪切", edit("cut", "暂时无法剪切。请在输入框内按 Ctrl+X。"), !editable || !canCopy, "Ctrl+X"],
    ["复制", async () => {
      input.focus({preventScroll: true});
      if (input.selectionStart == null) {
        if (!desktopEditCommand("copy")) throw new Error("请在输入框内选择文字后按 Ctrl+C。");
        desktopContextFeedback("已复制。");
      } else await desktopCopy(input.value.slice(input.selectionStart, input.selectionEnd));
    }, !canCopy, "Ctrl+C"],
    ["粘贴", () => { input.focus({preventScroll: true}); return desktopPaste(input); }, !editable, "Ctrl+V"],
    ["全选", () => { input.focus({preventScroll: true}); input.select(); }, input.disabled || !input.value, "Ctrl+A"],
  ];
}

function desktopQuote(text) {
  openChatScope();
  const input = workspaceChat.mainUi?.input;
  if (!input) return;
  const prefix = input.value ? "\n\n" : "";
  const quote = prefix + text.replace(/^/gm, "> ") + "\n\n";
  const available = input.maxLength - input.value.length;
  input.focus({preventScroll: true});
  if (available <= prefix.length + 2) throw new Error("助手输入框已满，请先缩短草稿。");
  input.setRangeText(quote.slice(0, available), input.value.length, input.value.length, "end");
  input.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertText"}));
  if (available < quote.length) desktopContextFeedback("已截取助手输入框能容纳的引用内容。");
}

function desktopTextActions(target) {
  const selection = window.getSelection();
  const block = target.closest("pre, code, .chat-text, .chat-message, .chat-card, .evidence-list li, #task-panel-evidence p, #task-panel-evidence dd, #task-panel-evidence td");
  const selected = selection?.rangeCount && !selection.isCollapsed && selection.containsNode(target, true)
    ? selection.toString() : "";
  const text = selected || (block?.matches(".chat-message") ? block.querySelector(".chat-text")?.textContent : block?.textContent);
  if (!text?.trim()) return [];
  const path = text.trim();
  const absolute = absoluteLocalPath(path);
  const relative = !absolute && target.closest(".evidence-path") && /^[^\r\n\0]+[\\/][^\r\n\0]+$/.test(path);
  const taskId = target.closest("#task-detail") && state.selected;
  const actions = [["复制", () => desktopCopy(text), false, "Ctrl+C"], ["引用到助手", () => desktopQuote(text)]];
  if (absolute || relative) {
    actions.push(["复制本地路径", () => desktopCopy(path)]);
    actions.push(["在资源管理器中打开", () => desktopInvoke("desktop_open_path", absolute ? {path} : {path, taskId}), !absolute && !taskId]);
  }
  return actions;
}

function desktopTaskActions(taskId) {
  const task = state.task?.id === taskId ? state.task : state.tasks.find((entry) => entry.id === taskId);
  if (!task) return [];
  const controls = new Set(taskStatusControls(task).map(([action]) => action));
  const run = async (action) => {
    if (state.task?.id !== taskId) await openTask(taskId);
    if (state.task?.id !== taskId || !taskStatusControls(state.task).some(([control]) => control === action)) {
      throw new Error("任务状态已变化，请重新打开菜单。");
    }
    await changeStatus(action, {retryTarget: task.retry_target});
  };
  return [
    ["讨论此任务", () => openChatScope(`ticket:${taskId}`, task.title)],
    ["暂停任务", () => run("pause"), !controls.has("pause") || Boolean(state.pendingAction)],
    ["恢复任务", () => run("resume"), !controls.has("resume") || Boolean(state.pendingAction)],
    ["重试任务", () => run("retry"), !controls.has("retry") || Boolean(state.pendingAction)],
    ["复制任务 ID", () => desktopCopy(taskId)],
    ["打开任务目录", () => desktopInvoke("desktop_open_path", {taskId})],
  ];
}

function desktopWindowActions(id) {
  if (!eveWindowIds.includes(id)) return [];
  const full = eveDesktop.windows[id].placement === "full";
  const placements = [["左侧对齐", "left"], ["右侧对齐", "right"], ["居中", "center"], ["自由浮窗", "free"]];
  return [
    [full ? "退出全屏" : "全屏", () => eveToggleFullscreen(id), false, "F11"],
    ...placements.map(([label, placement]) => [label, () => eveOpenWindow(id, placement), eveDesktop.windows[id].placement === placement]),
    ["恢复默认摆放", () => {
      const defaults = eveCreateDefaultWindows()[id];
      Object.assign(eveDesktop.windows[id], {rect: defaults.rect, prevPlacement: defaults.prevPlacement});
      eveOpenWindow(id, defaults.placement);
    }],
    ["隐藏窗口", () => eveMinimizeWindow(id)],
  ];
}

function desktopContextActions(target) {
  const input = desktopTextInput(target);
  if (input) return desktopInputActions(input);
  if (target.closest(".eve-win-bar, #eve-fullscreen-tab")) {
    return eveAssistantFirst() ? [] : desktopWindowActions(target.closest("[data-window]")?.dataset.window || eveFullscreenId());
  }
  const text = desktopTextActions(target);
  if (text.length) return text;
  const taskItem = target.closest("[data-task-id], [data-notif-task-id]");
  if (taskItem) return desktopTaskActions(taskItem.dataset.taskId || taskItem.dataset.notifTaskId);
  if (target !== document.body && (!target.closest(".shell") || target.closest(".eve-window"))) return [];
  if (eveAssistantFirst()) return [["接入材料", () => openAssistantIntake()], ["工作台设置", () => $("#mast-settings").click()]];
  return [
    ["新建任务", () => void openCreation(), false, "Ctrl+N"],
    ["显示任务", () => eveOpenWindow("tasks"), false, "Ctrl+1"],
    ["显示工作台助手", () => openChatScope(), false, "Ctrl+2"],
    ["显示工程", () => eveOpenWindow("project"), false, "Ctrl+3"],
    ["重置所有窗口", eveResetWindows],
    ["工作台设置", () => { if ($("#theme-menu").hidden) $("#rail-theme").click(); }, false, "Ctrl+,"],
    ["选择背景图片…", () => $("#wallpaper-pick").click()],
    ["恢复默认背景", () => $("#wallpaper-clear").click(), $("#wallpaper-clear").hidden],
  ];
}

function startDesktopContextMenu() {
  const menu = $("#eve-context-menu");
  let opener;
  const close = (restoreFocus = false) => {
    if (menu.hidden) return;
    menu.hidePopover?.();
    menu.hidden = true;
    if (restoreFocus && opener?.isConnected) opener.focus({preventScroll: true});
    opener = null;
  };
  const open = (target, x, y) => {
    close();
    const actions = desktopContextActions(target);
    if (!actions.length) return;
    opener = target.closest("input, textarea, button, a, [tabindex]") ?? document.activeElement;
    eveCloseLayoutMenu();
    (target.closest("dialog[open]") ?? document.body).append(menu);
    menu.replaceChildren(...actions.map(([label, run, disabled = false, shortcut]) => {
      const button = node("button", "eve-context-item");
      button.type = "button";
      button.tabIndex = -1;
      button.setAttribute("role", "menuitem");
      button.setAttribute("aria-disabled", String(disabled));
      button.append(node("span", null, label));
      if (shortcut) {
        const hint = node("span", "eve-context-shortcut", shortcut);
        hint.setAttribute("aria-hidden", "true");
        button.setAttribute("aria-keyshortcuts", shortcut.replace("Ctrl", "Control"));
        button.append(hint);
      }
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        if (disabled) return;
        close(true);
        try {
          Promise.resolve(run()).catch((error) => desktopContextFeedback(error?.message || String(error), true));
        } catch (error) {
          desktopContextFeedback(error?.message || String(error), true);
        }
      });
      return button;
    }));
    menu.hidden = false;
    menu.showPopover?.();
    const {width, height} = menu.getBoundingClientRect();
    const inset = 6;
    eveDesktop.contextPos = {
      x: Math.max(inset, Math.min(x, document.documentElement.clientWidth - width - inset)),
      y: Math.max(inset, Math.min(y, document.documentElement.clientHeight - height - inset)),
    };
    eveApplyGeometryNow();
    menu.children[0]?.focus({preventScroll: true});
  };
  document.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    if (event.target instanceof Element && !menu.contains(event.target)) open(event.target, event.clientX, event.clientY);
  }, true);
  document.addEventListener("pointerdown", (event) => { if (!menu.contains(event.target)) close(); }, true);
  window.addEventListener("resize", () => close(true));
  window.addEventListener("blur", () => close());
  document.addEventListener("keydown", (event) => {
    const key = event.key;
    if (key === "F5" || ((event.ctrlKey || event.metaKey) && ["r", "p"].includes(key.toLowerCase()))) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    if (event.target instanceof Element && (key === "ContextMenu" || (event.shiftKey && key === "F10"))) {
      event.preventDefault();
      event.stopPropagation();
      const {left, bottom} = event.target.getBoundingClientRect();
      open(event.target, left + 6, bottom + 6);
      return;
    }
    if (menu.hidden) return;
    if (key === "Escape" || key === "Tab") {
      close(true);
      if (key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
      }
      return;
    }
    const entries = [...menu.children];
    const index = entries.indexOf(document.activeElement);
    let next;
    if (key === "ArrowDown") next = (index + 1) % entries.length;
    else if (key === "ArrowUp") next = (index + entries.length - 1) % entries.length;
    else if (key === "Home") next = 0;
    else if (key === "End") next = entries.length - 1;
    else if (key === "Enter" || key === " ") entries[index]?.click();
    else return;
    event.preventDefault();
    event.stopPropagation();
    entries[next]?.focus();
  }, true);
}

const eveNotifState = {logs: [], seenIds: new Set(), seq: 0};

function evePushNotice(message, isError = false) {
  const text = String(message || "").trim();
  if (!text) return;
  const now = new Date().toISOString();
  const top = eveNotifState.logs[0];
  if (top && top.text === text && top.isError === isError) {
    top.time = now;
  } else {
    eveNotifState.logs.unshift({id: `notice-${++eveNotifState.seq}`, text, isError, time: now});
  }
  if (eveNotifState.logs.length > 8) eveNotifState.logs.length = 8;
  eveRenderNotifications();
}

function eveBuildNotifications() {
  const items = [];
  for (const entry of eveNotifState.logs) {
    items.push({
      id: entry.id,
      tone: entry.isError ? "error" : "active",
      icon: entry.isError ? "warning" : "notif",
      title: entry.isError ? "系统提示（异常）" : "系统提示",
      body: entry.text,
      time: entry.time,
      urgent: true,
    });
  }
  const tasks = Array.isArray(state.tasks) ? state.tasks : [];
  for (const task of tasks) {
    if (task.attention_count > 0) {
      items.push({
        id: `attn:${task.id}:${task.attention_count}`,
        tone: "warn",
        icon: "warning",
        title: task.title || task.id,
        body: `${task.attention_count} 项待人工决定`,
        time: task.updated_at,
        taskId: task.id,
        tab: "overview",
        anchor: "task-attention",
        urgent: true,
      });
    } else if (["failed", "blocked", "paused"].includes(task.status)) {
      items.push({
        id: `status:${task.id}:${task.status}`,
        tone: task.status === "paused" ? "warn" : "error",
        icon: `state-${statusTone(task.status)}`,
        title: task.title || task.id,
        body: (isNonlinearTask(task) && taskProgressText(task)) || statusLabel(task.status),
        time: task.updated_at,
        taskId: task.id,
        urgent: true,
      });
    }
  }
  const recent = tasks
    .filter((task) => !items.some((item) => item.taskId === task.id))
    .slice(0, 5);
  for (const task of recent) {
    const st = task.continuous_phase ?? task.status;
    const tone = statusTone(st);
    const progress = taskProgressText(task);
    items.push({
      id: `task:${task.id}:${st}`,
      tone,
      icon: `state-${tone}`,
      title: task.title || task.id,
      body: isNonlinearTask(task) && progress ? progress : [statusLabel(st), progress].filter(Boolean).join(" · "),
      time: task.updated_at,
      taskId: task.id,
      urgent: tone === "active",
    });
  }
  return items;
}

function eveRenderNotifications() {
  const list = $("#eve-notif-list");
  const badgeEl = $("#eve-notif-badge");
  if (!list || !badgeEl) return;
  const items = eveBuildNotifications();
  const unreadItems = items.filter((item) => item.urgent && !eveNotifState.seenIds.has(item.id));
  const unread = unreadItems.length;
  badgeEl.hidden = unread === 0;
  badgeEl.textContent = unread > 9 ? "9+" : (unread ? String(unread) : "");
  $("#eve-notif-btn")?.setAttribute("data-has-unread", String(unread > 0));

  if (!items.length) {
    list.replaceChildren(node("li", "eve-notif-empty", "暂无新通知"));
    return;
  }
  const nodes = items.map((item) => {
    const li = node("li", "eve-notif-item");
    li.dataset.tone = item.tone;
    li.dataset.unread = String(item.urgent && !eveNotifState.seenIds.has(item.id));
    const row = item.taskId ? node("button", "eve-notif-entry") : node("div", "eve-notif-entry");
    if (item.taskId) {
      row.type = "button";
      row.dataset.notifTaskId = item.taskId;
      row.dataset.notifId = item.id;
      if (item.tab) row.dataset.notifTab = item.tab;
      if (item.anchor) row.dataset.notifAnchor = item.anchor;
    }
    const head = node("span", "eve-notif-head");
    head.append(icon(item.icon), node("span", "eve-notif-item-title", item.title));
    if (item.time && Number.isFinite(Date.parse(item.time))) {
      head.append(node("time", "eve-notif-time", queueTime.format(new Date(item.time))));
    }
    row.append(head, node("span", "eve-notif-body", item.body));
    li.append(row);
    return li;
  });
  list.replaceChildren(...nodes);
}

function startEveNotifications() {
  const dock = $("#eve-notif-dock");
  const btn = $("#eve-notif-btn");
  const panel = $("#eve-notif-panel");
  const closeBtn = $("#eve-notif-close");
  const readBtn = $("#eve-notif-read");
  const list = $("#eve-notif-list");
  if (!dock || !btn || !panel) return;
  const close = (restoreFocus = false) => {
    if (panel.hidden) return;
    panel.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (restoreFocus) btn.focus({preventScroll: true});
  };
  const markAllRead = () => {
    for (const item of eveBuildNotifications()) {
      if (item.urgent) eveNotifState.seenIds.add(item.id);
    }
    eveRenderNotifications();
  };
  btn.addEventListener("click", () => {
    if (!panel.hidden) {
      close(true);
      return;
    }
    panel.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    eveRenderNotifications();
  });
  closeBtn?.addEventListener("click", () => close(true));
  readBtn?.addEventListener("click", markAllRead);
  list?.addEventListener("click", (event) => {
    const entry = event.target.closest("[data-notif-task-id]");
    if (!entry) return;
    if (entry.dataset.notifId) eveNotifState.seenIds.add(entry.dataset.notifId);
    const taskId = entry.dataset.notifTaskId;
    close();
    eveRenderNotifications();
    void openTaskTarget({id: taskId, tab: entry.dataset.notifTab, anchor: entry.dataset.notifAnchor});
  });
  document.addEventListener("click", (event) => {
    if (!panel.hidden && !dock.contains(event.target)) close();
  });
  document.addEventListener("keydown", (event) => {
    if (!panel.hidden && event.key === "Escape") {
      event.preventDefault();
      close(true);
    }
  });
  eveRenderNotifications();
}

function startNeocomClock() {
  const clock = $("#neocom-clock");
  if (!clock) return;
  const hmFormat = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
  const tick = () => {
    const now = new Date();
    clock.textContent = hmFormat.format(now);
    clock.dateTime = now.toISOString();
    clock.title = `本地时间 ${dateFormat.format(now)}`;
  };
  tick();
  setInterval(tick, 15000);
}

function startDesktopData() {
  void restoreWallpaper();
  void loadModelProfiles();
  if (dialog.open || eveIsWindowVisible("project")) void loadSampleProjects();
  chatSchedule(0);
  void refresh();
}

startThemePicker();
const {restoreWallpaper, saveDesktopWallpaper} = startWallpaperPicker();
startDesktopBridge();
startWorkspaceChat();
startEveWindowManager();
startEveNotifications();
startNeocomClock();
if (isDesktopApp()) {
  startDesktopContextMenu();
  startDesktopShortcuts();
  requestAnimationFrame(() => setTimeout(() => void connectDesktop(), 0));
} else {
  void initializeBrowserUiMode().finally(() => {
    openCreationFromUrl();
    chatSchedule(0);
    void loadModelProfiles();
    startEventStream();
    poll();
  });
}
window.addEventListener("pagehide", () => {
  stopEventStream();
  void stopDesktopEvents();
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted) {
    switchingShell = false;
    $("#menu-chat-shell").disabled = false;
    $("#shell-switch-status").hidden = true;
    restartEventStream();
    if (isDesktopApp()) startDesktopEvents();
  }
});
if (isDesktopApp()) poll();
