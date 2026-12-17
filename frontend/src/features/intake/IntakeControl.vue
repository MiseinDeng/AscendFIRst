<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { desktop } from '../../platform/desktop';
import { budgetLabels, continuousResearchLabel, criterionOps, durationText, executionTarget, isBudgetCount, pairedCeiling, secondsFromHours, verificationCriterionLabel,
  type CriterionDraft, type CriterionOp, type TicketBudget } from '../evidence/ticket';
import { isAbsolutePath, isFileDrag, listProjects, loadContract, nativeProjectPath, saveContract,
  type IntakeTarget, type ProjectContract, type RegisteredProject } from './intake';
import { sameWorkspace } from '../settings/unsaved';
import '../models/management.css';

const props = defineProps<{ connection?: Connection; draft: string; web?: boolean; projectBusy?: boolean;
  registerAndUse?: boolean }>();
const emit = defineEmits<{ bind: [target: IntakeTarget]; excerpt: [draft: string]; operatorDraft: [];
  ticket: [id: string]; registered: [project: RegisteredProject, useInChat: boolean] }>();
const panel = ref<HTMLDialogElement>();
const picker = ref<HTMLInputElement>();
const projects = ref<RegisteredProject[]>([]);
const project = ref<RegisteredProject>();
const root = ref('');
const name = ref('');
const source = ref('');
const importedContract = ref('');
const contract = ref<ProjectContract>();
const noContract = ref(false);
const budgetReady = ref(false);
const goal = ref('');
const cycles = ref<number | string>('');
const evals = ref<number | string>('');
const repairs = ref<number | string>('');
const physicalBudget = ref<number | string>('');
const defaultBudget = ref<{ max_cycles: number | null; max_evals: number | null; max_repairs_per_cycle: number | null }>(
  { max_cycles: null, max_evals: null, max_repairs_per_cycle: null },
);
type WorkspaceLimits = TicketBudget & { deadline_at?: number };
const workspaceLimits = ref<WorkspaceLimits>();
const researchHours = ref<number | string>('');
const limitFields = ['max_cycles', 'max_evals', 'max_physical_runs', 'max_model_calls',
  'max_repairs_per_cycle', 'max_model_calls_per_cycle'] as const;
const researchLimits = ref<Partial<Record<(typeof limitFields)[number], number | string>>>({});
const automatic = ref(false);
const continueResearch = ref(false);
const requireVerified = ref(false);
type Row = { id: string; kind: 'metric'; metric: string; op: CriterionOp; value?: number }
  | { id: string; kind: 'text'; requirement: string };
const criteria = ref<Row[]>([]);
let criterionCount = 0;
const busy = ref('');
const saving = ref(false);
const error = ref('');
const notice = ref('');
let pending: AbortController | undefined;
let savedTicketBudget = '';

const pairs = computed(() => contract.value?.acceptance?.paired_pairs ?? 0);
type OrdinaryCount = 'max_cycles' | 'max_evals' | 'max_physical_runs' | 'max_repairs_per_cycle';

function inheritedLimit(key: keyof WorkspaceLimits) {
  const values = [contract.value?.budget?.[key], workspaceLimits.value?.[key]]
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  return values.length ? Math.min(...values) : undefined;
}

function ordinaryCountHint(key: OrdinaryCount) {
  const authorized = inheritedLimit(key);
  if (authorized !== undefined) return `留空沿用授权上限 ${authorized}`;
  const fallback = key === 'max_physical_runs' ? theoretical.value : defaultBudget.value[key];
  return isBudgetCount(fallback, key === 'max_repairs_per_cycle' ? 0 : 1)
    ? `留空沿用${key === 'max_physical_runs' ? '契约推算' : '工作台默认'} ${fallback}` : '留空不另设上限';
}

function extendedCountHint(key: (typeof limitFields)[number]) {
  const limit = props.web ? inheritedLimit(key) : contract.value?.budget?.[key];
  if (limit !== undefined) return props.web ? `留空沿用授权上限 ${limit}` : `沿用工程上限 ${limit}`;
  if (props.web && key === 'max_repairs_per_cycle') return ordinaryCountHint(key);
}

const theoretical = computed(() => {
  const effective = evals.value === '' ? inheritedLimit('max_evals') ?? defaultBudget.value.max_evals : evals.value;
  if (!isBudgetCount(effective)) return undefined;
  const ceiling = pairedCeiling(effective, pairs.value);
  return isBudgetCount(ceiling) ? ceiling : undefined;
});
const timed = computed(() => researchHours.value !== '');
const contractDuration = computed(() => contract.value?.budget?.max_seconds);
const inheritedDuration = computed(() => props.web ? inheritedLimit('max_seconds') : contractDuration.value ?? workspaceLimits.value?.max_seconds);
const contractDeadline = computed(() => {
  const seconds = props.web ? inheritedLimit('deadline_at') : contract.value?.budget?.deadline_at;
  const date = new Date((seconds ?? NaN) * 1000);
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '';
});
const explicitBudget = computed(() => timed.value || continueResearch.value || !!contractDeadline.value ||
  !!(props.web ? inheritedDuration.value : contractDuration.value));
const durationNote = computed(() => {
  if (!explicitBudget.value) return '';
  const workspaceDuration = workspaceLimits.value?.max_seconds;
  if (timed.value) {
    const seconds = secondsFromHours(researchHours.value);
    if (props.web) return seconds && inheritedDuration.value && seconds > inheritedDuration.value
      ? `填写的时长超过现有上限 ${durationText(inheritedDuration.value)}。点击「授权并创建」即批准本次时长。` : '';
    return seconds && workspaceDuration && seconds > workspaceDuration
      ? `填写的时长超过主对话自动预授权的 ${durationText(workspaceDuration)}。点击「授权并创建」即批准本次时长。` : '';
  }
  if (props.web) return inheritedDuration.value ? `留空沿用时长上限 ${durationText(inheritedDuration.value)}。`
    : contractDeadline.value ? '' : '未设时长上限。';
  if (contractDuration.value) return `留空沿用工程契约的时长上限 ${durationText(contractDuration.value)}。`;
  if (workspaceDuration) return `留空沿用工作区的时长上限 ${durationText(workspaceDuration)}。`;
  return contractDeadline.value ? '' : '未设时长上限。';
});
const inheritedTotals = computed(() => (['max_cycles', 'max_evals', 'max_physical_runs', 'max_model_calls'] as const)
  .flatMap(key => {
    const limit = workspaceLimits.value?.[key];
    const requested = researchLimits.value[key];
    return isBudgetCount(limit) && (requested === undefined || requested === '') && contract.value?.budget?.[key] === undefined
      ? [`${budgetLabels[key]} ${limit} 次`] : [];
  }).join('、'));
const unsavedContract = computed(() => !!contract.value && source.value !== JSON.stringify(contract.value, null, 2));
const webBusy = computed(() => !!busy.value);
const metrics = computed(() => contract.value?.metrics ?? []);
const unitFor = (metric: string, op: CriterionOp) => op === 'improve_percent' ? '%' : metrics.value.find(item => item.name === metric)?.unit;
watch(() => project.value?.id, () => { criteria.value = []; continueResearch.value = requireVerified.value = false; });

function addCriterion(kind: Row['kind']) {
  const id = `criterion-${++criterionCount}`;
  if (kind === 'text') criteria.value.push({ id, kind, requirement: '' });
  else if (metrics.value.length) criteria.value.push({ id, kind, metric: metrics.value[0].name, op: 'improve_percent' });
}

function current() {
  if (!props.connection) throw new Error('工作台尚未连接。');
  return props.connection;
}

async function operate(label: string, work: (connection: Connection, signal: AbortSignal) => Promise<void>, writing = false) {
  pending?.abort();
  const controller = pending = new AbortController();
  error.value = notice.value = '';
  busy.value = label;
  saving.value = writing;
  try { await work(current(), controller.signal); }
  catch (cause) { if (!controller.signal.aborted) error.value = messageFor(cause); }
  finally {
    if (pending === controller) {
      busy.value = '';
      saving.value = false;
    }
  }
}

function open() {
  if (!panel.value?.open) panel.value?.showModal();
  if (!goal.value) goal.value = props.draft;
  if (!props.connection || busy.value) return;
  void operate('正在读取工程…', async (connection, signal) => {
    const [rows, settings, approval] = await Promise.all([
      listProjects(connection, signal),
      request<typeof defaultBudget.value>('/settings/advanced', connection, undefined, { signal }),
      request<{ budget_grant: WorkspaceLimits }>('/settings/approval', connection, undefined, { signal }),
    ]);
    signal.throwIfAborted();
    projects.value = rows.projects.filter(item => isWorkspaceId(item.id));
    defaultBudget.value = settings;
    workspaceLimits.value = approval.budget_grant;
  });
}

function close() {
  pending?.abort();
  pending = undefined;
  busy.value = '';
  saving.value = false;
  if (!props.web) panel.value?.close();
}

async function select(item: RegisteredProject, connection: Connection, signal: AbortSignal) {
  project.value = item;
  contract.value = undefined;
  source.value = importedContract.value;
  const saved = await loadContract(connection, item.id, signal);
  signal.throwIfAborted();
  contract.value = saved;
  source.value = importedContract.value || JSON.stringify(saved, null, 2);
  applyBudget(saved);
}

function applyBudget(saved?: ProjectContract) {
  const budget = saved?.budget;
  cycles.value = '';
  evals.value = '';
  repairs.value = props.web ? '' : budget?.max_repairs_per_cycle ?? defaultBudget.value.max_repairs_per_cycle ?? '';
  physicalBudget.value = '';
  researchHours.value = props.web || budget?.max_seconds === undefined ? '' : budget.max_seconds / 3600;
  researchLimits.value = props.web ? {} : Object.fromEntries(
    limitFields.flatMap(key => budget?.[key] === undefined ? [] : [[key, budget[key]]]),
  );
}

function ticketBudgetSnapshot() {
  return JSON.stringify([cycles.value, evals.value, repairs.value, physicalBudget.value, researchHours.value,
    ...limitFields.map(key => researchLimits.value[key] === '' ? undefined : researchLimits.value[key])]);
}

function resetWebTicket() {
  goal.value = '';
  criteria.value = [];
  automatic.value = continueResearch.value = requireVerified.value = false;
  applyBudget(contract.value);
  savedTicketBudget = ticketBudgetSnapshot();
}

function discardWebProject(id?: string) {
  if (id && project.value?.id !== id) return;
  project.value = undefined;
  contract.value = undefined;
  source.value = '';
  noContract.value = false;
  budgetReady.value = false;
  if (props.web) resetWebTicket();
  error.value = notice.value = '';
}

function hasUnsavedWebContract(id: string) {
  return project.value?.id === id && (unsavedContract.value || !contract.value && !!source.value.trim());
}

function hasUnsavedWebTicket() {
  return !!contract.value && (!!goal.value || !!criteria.value.length || automatic.value || continueResearch.value ||
    requireVerified.value || ticketBudgetSnapshot() !== savedTicketBudget);
}

function hasUnsavedWebProject(id: string) {
  return hasUnsavedWebContract(id) || (project.value?.id === id && hasUnsavedWebTicket());
}

function hasUnsavedChanges() {
  return !!root.value || !!name.value || !!(project.value && hasUnsavedWebProject(project.value.id));
}

async function readWebContract(connection: Connection, id: string, signal: AbortSignal) {
  try {
    return await loadContract(connection, id, signal);
  } catch (cause) {
    // A missing file reports its path. An unknown or archived project also returns 404.
    if (cause instanceof WorkspaceError && cause.status === 404 && /ascendfirst\.json/i.test(cause.message)) return undefined;
    throw cause;
  }
}

async function verifyWebContract(connection: Connection, id: string, signal: AbortSignal) {
  if (!contract.value && !noContract.value) throw new Error('未能读取当前规则。请保留草稿并重新查看工程规则。');
  const latest = await readWebContract(connection, id, signal);
  signal.throwIfAborted();
  if (JSON.stringify(latest) !== JSON.stringify(contract.value)) {
    throw new Error('运行契约已在其他操作中更新。草稿仍在，请复制后重新打开规则核对。');
  }
}

async function refreshWebProject(registered: RegisteredProject[], signal: AbortSignal) {
  const selected = project.value;
  if (!selected) return;
  const item = registered.find(row => row.id === selected.id);
  if (!item) {
    if (hasUnsavedWebProject(selected.id)) error.value = '工程已不可用。草稿仍在，可以复制后另存。';
    else discardWebProject(selected.id);
    return;
  }
  if (hasUnsavedWebProject(item.id)) return;
  const saved = await readWebContract(current(), item.id, signal);
  signal.throwIfAborted();
  if (project.value?.id !== item.id || hasUnsavedWebProject(item.id)) return;
  project.value = item;
  contract.value = saved;
  source.value = saved ? JSON.stringify(saved, null, 2) : '';
  noContract.value = !saved;
  resetWebTicket();
}

function editWebProject(item: RegisteredProject) {
  if (project.value && hasUnsavedWebProject(project.value.id)) {
    error.value = '请完成当前编辑，或放弃修改后再查看其他工程。';
    return;
  }
  discardWebProject();
  void operate('正在读取工程规则…', async (connection, signal) => {
    project.value = item;
    await refreshWebProject([item], signal);
    const [settings, approval] = await Promise.all([
      request<typeof defaultBudget.value>('/settings/advanced', connection, undefined, { signal }),
      request<{ budget_grant: TicketBudget }>('/settings/approval', connection, undefined, { signal }),
    ]);
    signal.throwIfAborted();
    defaultBudget.value = settings;
    workspaceLimits.value = approval.budget_grant;
    resetWebTicket();
    budgetReady.value = true;
  });
}

function updateWebContract(id: string, saved: ProjectContract) {
  if (project.value?.id !== id) return;
  const ticketEdited = hasUnsavedWebTicket();
  contract.value = saved;
  source.value = JSON.stringify(saved, null, 2);
  noContract.value = false;
  if (!ticketEdited) resetWebTicket();
}

function choose(id: string) {
  const item = projects.value.find(row => row.id === id);
  if (item) void operate('正在检查工程契约…', (connection, signal) => select(item, connection, signal));
  else { project.value = undefined; contract.value = undefined; source.value = ''; }
}

async function register() {
  if (busy.value || props.projectBusy) return;
  if (!isAbsolutePath(root.value)) { error.value = '请输入工作台所在设备上的绝对工程目录。'; return; }
  const useInChat = !!(props.web && props.registerAndUse);
  let registered: RegisteredProject | undefined;
  await operate('正在登记工程…', async (connection, signal) => {
    const item = await request<RegisteredProject>('/projects', connection,
      { root: root.value.trim(), ...(name.value.trim() ? { name: name.value.trim() } : {}) }, { signal });
    signal.throwIfAborted();
    if (!isWorkspaceId(item.id)) throw new Error('服务端返回了无效的工程编号。');
    if (props.web) {
      if (!sameWorkspace(props.connection, connection)) return;
      root.value = name.value = '';
      notice.value = `已登记「${item.name}」。可在输入框下方选择此工程。`;
      registered = item;
      return;
    }
    projects.value = [...projects.value.filter(old => old.id !== item.id), item];
    await select(item, connection, signal);
  }, true);
  if (registered) emit('registered', registered, useInChat);
}

async function pickFolder() {
  try {
    const path = await desktop.invoke<string | null>('desktop_pick_folder', { title: '选择工程目录' });
    if (path && panel.value?.open) root.value = path;
  } catch (cause) { error.value = messageFor(cause); }
}

function save() {
  const selected = project.value;
  if (!selected) return;
  void operate('正在核对并保存契约…', async (connection, signal) => {
    let value: ProjectContract;
    try { value = JSON.parse(source.value) as ProjectContract; }
    catch { throw new Error('运行契约须为有效的 JSON 对象。'); }
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('运行契约须为 JSON 对象。');
    if (props.web) await verifyWebContract(connection, selected.id, signal);
    const saved = await saveContract(connection, selected.id, value, signal);
    signal.throwIfAborted();
    const resetTicket = props.web && !hasUnsavedWebTicket();
    contract.value = saved;
    if (resetTicket) resetWebTicket();
    noContract.value = false;
    importedContract.value = '';
    source.value = JSON.stringify(contract.value, null, 2);
    notice.value = '运行契约已保存。';
  }, true);
}

function bind() {
  const item = project.value;
  if (!item || !contract.value || unsavedContract.value) return;
  emit('bind', { project_id: item.id, project_name: item.name });
  close();
}

function create() {
  const item = project.value;
  if (!item || !contract.value || unsavedContract.value || !goal.value.trim() || (props.web && !budgetReady.value)) return;
  let budget: TicketBudget;
  if (explicitBudget.value) {
    budget = {};
    if (timed.value) {
      const seconds = secondsFromHours(researchHours.value);
      if (seconds === undefined) { error.value = '请输入有效的正数小时。'; return; }
      budget.max_seconds = seconds;
    }
    for (const key of limitFields) {
      const value = researchLimits.value[key];
      if (value === undefined || value === '') continue;
      if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < (key === 'max_repairs_per_cycle' ? 0 : 1)) {
        error.value = '次数上限须为正整数，局部修复次数可为零。';
        return;
      }
      budget[key] = value;
    }
  } else {
    budget = {};
    if (repairs.value !== '') {
      if (!isBudgetCount(repairs.value, 0)) { error.value = '单周期修复次数须为非负整数。'; return; }
      budget.max_repairs_per_cycle = repairs.value;
    }
    const requested = { max_cycles: cycles.value, max_evals: evals.value, max_physical_runs: physicalBudget.value };
    for (const [key, value] of Object.entries(requested) as [keyof typeof requested, number | string][]) {
      if (value === '') continue;
      if (!isBudgetCount(value)) { error.value = '次数上限须为空或正整数。'; return; }
      budget[key] = value;
    }
  }
  const terms: Record<string, CriterionDraft> = {};
  if (requireVerified.value) terms.verified = { op: 'verified' };
  for (const row of criteria.value) {
    if (row.kind === 'text' && row.requirement.trim()) terms[row.id] = { requirement: row.requirement };
    else if (row.kind === 'metric' && typeof row.value === 'number' && Number.isFinite(row.value)
      && metrics.value.some(metric => metric.name === row.metric)) {
      terms[row.id] = { metric: row.metric, op: row.op, value: row.value, unit: unitFor(row.metric, row.op) };
    } else { error.value = '请补全验收条款，或移除空条款。'; return; }
  }
  void operate('正在创建工单…', async (connection, signal) => {
    if (props.web) await verifyWebContract(connection, item.id, signal);
    const ticket = await request<{ id: string }>('/tickets', connection, {
      project_id: item.id, goal: goal.value, options: { distill: automatic.value, criteria: terms,
        continue_research: continueResearch.value, budget_grant: budget },
    }, { signal, timeout: 30000 });
    signal.throwIfAborted();
    if (!isWorkspaceId(ticket.id)) throw new Error('服务端返回了无效的工单编号。');
    if (props.web) {
      resetWebTicket();
      saving.value = false;
    }
    emit('ticket', ticket.id);
    notice.value = `工单已创建：${ticket.id}`;
  }, true);
}

function handleDesktopDrop(payload: unknown) {
  open();
  const path = nativeProjectPath(payload);
  if (!path) { error.value = '请选择一个工程目录。'; return; }
  // The browser cannot reliably infer an absolute project root from a file name.
  root.value = (payload as { is_directory?: boolean }).is_directory === false ? path.replace(/[\\/][^\\/]*$/, '') : path;
}

async function attachFile(file?: File) {
  if (!file) return;
  try {
    if (file.size > 128000) throw new Error('请选用小于 128 KB 的文本或契约。');
    const text = await file.text();
    if (!text.trim() || text.includes('\0')) throw new Error('请选择非空的文本。');
    if (file.name.toLowerCase() === 'ascendfirst.json' || file.name.toLowerCase().endsWith('.json')) {
      importedContract.value = source.value = text;
      notice.value = '已读取契约。请选择或登记工程，再保存。';
    } else {
      const excerpt = `${file.name}\n${text}`;
      if (props.draft.length + excerpt.length + 2 > 8000) throw new Error('对话与材料合计最多 8000 字符。');
      emit('excerpt', excerpt);
      close();
    }
  } catch (cause) { error.value = messageFor(cause); }
}

function handleBrowserDrop(event: DragEvent) {
  if (props.web || !isFileDrag(event) || desktop.available) return;
  event.preventDefault();
  event.stopPropagation();
  open();
  const files = event.dataTransfer?.files;
  if (files?.length === 1) void attachFile(files[0]);
  else error.value = '浏览器无法读取工程的本地绝对路径，请手动填写工程目录。';
}

function attachSelection(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  void attachFile(file);
}

function importRules(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  if (!file) return;
  void operate('正在读取规则…', async (_connection, signal) => {
    if (file.size > 128000) throw new Error('规则文件最多 128,000 字节。');
    const text = await file.text();
    signal.throwIfAborted();
    let value: unknown;
    try { value = JSON.parse(text); }
    catch { throw new Error('运行契约须为有效的 JSON 对象。'); }
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('运行契约须为 JSON 对象。');
    source.value = text;
    notice.value = '已读取规则。请核对内容后保存。';
  });
}

onBeforeUnmount(close);
defineExpose({ open, handleDesktopDrop, handleBrowserDrop, editWebProject, discardWebProject, hasUnsavedWebContract,
  hasUnsavedWebProject, hasUnsavedChanges, isSaving: () => saving.value, updateWebContract, refreshWebProject, webBusy });
</script>

<template>
  <component :is="web ? 'section' : 'dialog'" ref="panel" :aria-labelledby="web ? undefined : 'intake-title'"
    @cancel.prevent="close" @dragover="(event: DragEvent) => { if (!web) event.preventDefault(); }" @drop="handleBrowserDrop">
    <div v-if="!web" class="panel-head"><h2 id="intake-title">登记工程与创建工单</h2>
      <button class="icon-button" type="button" aria-label="关闭工程面板" @click="close">×</button></div>
    <div class="management">
      <form class="management-card" @submit.prevent="register">
        <h3>{{ web ? '登记工程' : '工程根目录' }}</h3>
        <p v-if="!web">请只登记信任的工程。默认允许在当前工程副本自动执行命令，程序可使用本机账户访问其他文件和网络。可在设置中改为逐项确认。</p>
        <fieldset class="management-fields" :disabled="web && saving">
          <label>绝对路径<input v-model="root" required data-project-registration-path placeholder="工作台可访问的工程目录"></label>
          <label>工程名称<input v-model="name" placeholder="可选，缺省使用目录名"></label>
        </fieldset>
        <div class="management-actions">
          <button class="secondary" :disabled="!!busy || projectBusy">{{ web && registerAndUse ? '登记并使用' : '登记工程' }}</button>
          <button v-if="!web && desktop.available" class="text-button" type="button" :disabled="!!busy" @click="pickFolder">选择本地目录</button>
          <template v-if="!web">
            <button class="text-button" type="button" @click="picker?.click()">读取文本或契约</button>
            <input ref="picker" type="file" accept=".json,.md,.txt,.log,.asc,.cpp,.h,.py" hidden @change="attachSelection">
          </template>
        </div>
      </form>
      <label v-if="!web && projects.length" class="management-stack">已登记工程
        <select :value="project?.id ?? ''" :disabled="!!busy" @change="choose(($event.target as HTMLSelectElement).value)">
          <option value="">选择工程</option>
          <option v-for="item in projects" :key="item.id" :value="item.id">{{ item.name }} · {{ item.root }}</option>
        </select>
      </label>
      <form v-if="project" class="management-card" @submit.prevent="save">
        <h3>{{ project.name }} · 运行契约</h3>
        <p v-if="web && noContract" class="management-muted">尚未配置验证规则，仍可在主对话中选择此工程。</p>
        <label class="management-stack">ascendfirst.json
          <textarea v-model="source" rows="7" spellcheck="false" :disabled="web && (!!busy || projectBusy)" required></textarea>
        </label>
        <div class="management-actions">
          <button class="secondary" :disabled="!!busy || projectBusy">保存契约</button>
          <template v-if="web">
            <button class="text-button" type="button" :disabled="!!busy || projectBusy" @click="picker?.click()">导入规则</button>
            <input ref="picker" type="file" accept=".json,application/json" hidden @change="importRules">
            <button class="text-button" type="button" :disabled="!!busy || projectBusy" @click="discardWebProject()">
              {{ hasUnsavedWebProject(project.id) ? '放弃修改' : '关闭规则' }}
            </button>
          </template>
          <button v-else class="text-button" type="button" :disabled="!!busy || !contract || unsavedContract" @click="bind">绑定到当前对话</button>
        </div>
        <p v-if="unsavedContract" class="management-muted">请先保存修改后的运行契约。</p>
      </form>
      <component :is="web ? 'details' : 'div'" v-if="contract" :class="web ? 'management-details' : undefined">
      <summary v-if="web">高级建单</summary>
      <form class="management-card" @submit.prevent="create">
        <fieldset class="management-card" :disabled="web && (!!busy || projectBusy || !budgetReady)">
        <h3 v-if="!web">创建工单</h3>
        <label class="management-stack">研究目标<textarea v-model="goal" rows="2" maxlength="8000" required></textarea></label>
        <dl class="management-facts">
          <dt>执行目标</dt><dd>{{ executionTarget(contract.target) }}</dd>
          <dt>评测阶段</dt><dd>{{ Object.keys(contract.stages ?? {}).join('、') || '未设置' }}</dd>
          <dt>可写范围</dt><dd>{{ contract.writable?.join('、') || '未设置' }}</dd>
          <dt>配对组数</dt><dd>{{ pairs }}</dd>
        </dl>
        <label class="management-check"><input v-model="continueResearch" type="checkbox">{{ continuousResearchLabel }}</label>
        <p v-if="continueResearch" class="management-muted">未设总上限的工单会持续优化和等待，直到叫停。已冻结的阶段版本可随时下载。</p>
        <label class="management-stack">研发时长（小时，可选）
          <input v-model.number="researchHours" type="number" min="0" step="any"
            :placeholder="web ? '留空采用已有额度' : explicitBudget ? '留空沿用已有授权' : '留空沿用次数预算'">
        </label>
        <p v-if="durationNote || contractDeadline" class="management-muted">
          {{ durationNote }}<template v-if="contractDeadline">{{ web ? '最迟执行到' : '工程最迟执行到' }} {{ contractDeadline }}。</template>
        </p>
        <p v-if="explicitBudget" class="management-muted">授权后可关闭界面，保持工作台服务运行即可。<template v-if="timed || contractDuration || contractDeadline || workspaceLimits?.max_seconds">时长上限不代表费用上限。</template></p>
        <details class="management-stack">
          <summary>{{ web || explicitBudget ? '次数上限（可选）' : '次数预算' }}</summary>
          <div v-if="explicitBudget" class="management-fields">
            <label v-for="key in limitFields" :key="key">{{ budgetLabels[key] }}
              <input v-model.number="researchLimits[key]" type="number" :min="key === 'max_repairs_per_cycle' ? 0 : 1" step="1"
                :placeholder="extendedCountHint(key)">
            </label>
          </div>
          <template v-else>
            <div class="management-fields">
              <label>研究周期<input v-model.number="cycles" type="number" min="1" step="1" :placeholder="ordinaryCountHint('max_cycles')"></label>
              <label>逻辑评测<input v-model.number="evals" type="number" min="1" step="1" :placeholder="ordinaryCountHint('max_evals')"></label>
              <label>单周期修复<input v-model.number="repairs" type="number" min="0" step="1" :required="!web"
                :placeholder="web ? ordinaryCountHint('max_repairs_per_cycle') : undefined"></label>
              <label>授权物理运行上限
                <input v-model.number="physicalBudget" type="number" min="1" step="1" :placeholder="ordinaryCountHint('max_physical_runs')">
              </label>
            </div>
            <p v-if="theoretical !== undefined" class="management-muted">按契约推算最多 {{ theoretical }} 次物理运行。</p>
          </template>
        </details>
        <p v-if="!web && explicitBudget && inheritedTotals" class="management-muted">沿用工作区次数上限 {{ inheritedTotals }}。</p>
        <details class="management-stack">
          <summary>验收条款</summary>
          <label class="management-check"><input v-model="requireVerified" type="checkbox">{{ verificationCriterionLabel }}</label>
          <div v-for="(row, index) in criteria" :key="row.id" class="management-card">
            <div v-if="row.kind === 'metric'" class="management-fields">
              <label>指标<select v-model="row.metric"><option v-for="metric in metrics" :key="metric.name" :value="metric.name">{{ metric.name }}</option></select></label>
              <label>条件<select v-model="row.op"><option v-for="(label, op) in criterionOps" :key="op" :value="op">{{ label }}</option></select></label>
              <label>数值 {{ unitFor(row.metric, row.op) }}<input v-model.number="row.value" type="number" step="any"></label>
            </div>
            <label v-else class="management-stack">要保留的原话<input v-model="row.requirement"></label>
            <button type="button" class="text-button" @click="criteria.splice(index, 1)">移除条款</button>
          </div>
          <div class="management-actions">
            <button type="button" class="text-button" :disabled="!metrics.length" @click="addCriterion('metric')">添加指标条件</button>
            <button type="button" class="text-button" @click="addCriterion('text')">添加待核对要求</button>
          </div>
        </details>
        <label class="management-check"><input v-model="automatic" type="checkbox">授权从此工单自动提炼经验</label>
        <div class="management-actions"><button class="send" :disabled="!!busy || projectBusy || unsavedContract || (web && !budgetReady)">授权并创建</button></div>
        </fieldset>
      </form>
      </component>
      <p v-if="busy" role="status">{{ busy }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
    </div>
  </component>
</template>
