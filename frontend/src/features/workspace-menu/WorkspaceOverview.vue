<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { isWorkspaceId } from '../../api/ids';
import { bindExecutionTarget, listProjects, loadContract, sameExecutionTarget, saveContract,
  type ExecutionTarget, type RegisteredProject } from '../intake/intake';
import IntakeControl from '../intake/IntakeControl.vue';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';
import EnvironmentRegistry from './EnvironmentRegistry.vue';
import '../models/management.css';

const props = defineProps<{ connection: Connection; environmentRevision: number; workspaceRevision?: number; web?: boolean;
  registerAndUse?: boolean }>();
const emit = defineEmits<{ bind: [project: RegisteredProject]; configureEnvironment: [];
  projectsChanged: []; useProject: [project: RegisteredProject]; ticket: [id: string] }>();
interface Target extends ExecutionTarget {
  id?: string;
  name: string;
}
interface TargetForm {
  id?: string;
  name: string;
  type: Target['type'];
  host?: string;
  command?: string;
  python?: string;
  resource_id?: string;
}
const projects = ref<RegisteredProject[]>([]);
const intake = ref<InstanceType<typeof IntakeControl>>();
const registry = ref<InstanceType<typeof EnvironmentRegistry>>();
const targets = ref<Target[]>([]);
const builtinTarget: Target = { id: 'local', type: 'local', name: '本机', active: true };
const choices = computed(() => props.web ? [builtinTarget, ...targets.value.filter(item => item.active !== false)] : targets.value);
const form = ref<TargetForm>({ name: '', type: 'local' });
const environment = ref('');
const replaceEnvironment = ref(false);
const targetFormOpen = ref(false);
const bindingsOpen = ref(false);
let savedTarget = targetSnapshot();
let editing: Target | undefined;
const hasStoredCommand = computed(() => !!form.value.id && form.value.type === 'custom' && editing?.type === 'custom' && !!editing.command);
let editingLocation = '';
const targetId = ref('');
const projectId = ref('');
const busy = ref('');
const saving = ref(false);
const editingBusy = computed(() => !!busy.value || !!intake.value?.webBusy);
const error = ref('');
const notice = ref('');
let active: AbortController | undefined;
let refreshNeeded = false;

async function run(label: string, work: (signal: AbortSignal) => Promise<void>, writing = false) {
  active?.abort();
  const cancel = active = new AbortController();
  busy.value = label;
  saving.value = writing;
  error.value = notice.value = '';
  try { await work(cancel.signal); }
  catch (cause) { if (!cancel.signal.aborted) error.value = messageFor(cause); }
  finally {
    if (active === cancel) {
      busy.value = '';
      saving.value = false;
    }
  }
}
async function load(signal: AbortSignal) {
  const [registered, configuration] = await Promise.all([
    listProjects(props.connection, signal),
    !props.web || targetFormOpen.value || bindingsOpen.value
      ? request<{ targets: Target[] }>('/targets', props.connection, undefined, { signal }) : undefined,
  ]);
  signal.throwIfAborted();
  projects.value = registered.projects.filter(item => isWorkspaceId(item.id) && (!props.web || !item.archived));
  if (configuration) targets.value = configuration.targets;
  if (props.web && targetId.value && !choices.value.some(target => target.id === targetId.value)) {
    targetId.value = '';
  }
}

function refreshWhenIdle() {
  if (!refreshNeeded || editingBusy.value) return;
  refreshNeeded = false;
  void run('正在更新工程与目标…', async signal => {
    await load(signal);
    if (editing && targetSnapshot() === savedTarget) {
      const latest = targets.value.find(item => item.id === editing?.id);
      if (JSON.stringify(latest) !== JSON.stringify(editing)) edit(latest);
    }
    await intake.value?.refreshWebProject(projects.value, signal);
  });
}
function requestRefresh() {
  refreshNeeded = true;
  refreshWhenIdle();
}
watch([() => props.connection, () => props.web ? undefined : props.environmentRevision], ([connection], previous) => {
  if (props.web && sameWorkspace(connection, previous?.[0])) { requestRefresh(); return; }
  if (props.web) {
    targets.value = [];
    targetFormOpen.value = false;
    bindingsOpen.value = false;
    edit();
  }
  refreshNeeded = false;
  void run('正在读取工程与目标…', load);
}, { immediate: true });
watch([() => props.workspaceRevision, () => props.web ? props.environmentRevision : undefined], requestRefresh);
watch(editingBusy, refreshWhenIdle);
onBeforeUnmount(() => active?.abort());

function targetSnapshot() {
  const { name, type, host, command, python, resource_id } = form.value;
  return JSON.stringify([name, type, type === 'ssh' ? host || '' : '', type === 'custom' ? command || '' : '',
    type === 'ssh' ? python || '' : '', resource_id || '', environment.value, replaceEnvironment.value]);
}

function chooseTarget(target?: Target) {
  if (!props.web || confirmDiscard(targetSnapshot() !== savedTarget)) edit(target);
}

function edit(target?: Target) {
  editing = target;
  form.value = target ? { id: target.id, name: target.name, type: target.type, host: target.host,
    python: target.python, resource_id: target.resource_id,
    command: props.web ? undefined : Array.isArray(target.command) ? JSON.stringify(target.command) : target.command }
    : { name: '', type: 'local' };
  editingLocation = locationKey();
  environment.value = props.web ? '' : Object.entries(target?.env ?? {}).map(([key, value]) => `${key}=${value}`).join('\n');
  replaceEnvironment.value = false;
  savedTarget = targetSnapshot();
}

function configureWebTarget(id?: string) {
  if (!confirmDiscard(targetSnapshot() !== savedTarget)) return;
  if (!id) {
    edit();
    targetFormOpen.value = true;
    return;
  }
  void run('正在读取详细配置…', async signal => {
    const { targets: rows } = await request<{ targets: Target[] }>('/targets', props.connection, undefined, { signal });
    signal.throwIfAborted();
    const target = rows.find(item => item.id === id);
    if (!target) throw new Error('该目标已被移除。');
    targets.value = rows;
    edit(target);
    targetFormOpen.value = true;
  });
}

function closeWebTarget() {
  if (!confirmDiscard(targetSnapshot() !== savedTarget)) return;
  targetFormOpen.value = false;
  edit();
  if (!bindingsOpen.value) targets.value = [];
}

function confirmForget(id: string, name: string) {
  const dirty = form.value.id === id && targetSnapshot() !== savedTarget;
  const extra = dirty ? ' 未保存的配置也将丢弃。' : '';
  return window.confirm(`忘记“${name}”及其已保存的复用方法？${extra}`);
}

function forgotten(id: string) {
  if (form.value.id === id) {
    targetFormOpen.value = false;
    edit();
  }
  targets.value = targets.value.filter(target => target.id !== id);
  if (targetId.value === id) targetId.value = '';
}

function openBindings(event: Event) {
  bindingsOpen.value = (event.currentTarget as HTMLDetailsElement).open;
  if (bindingsOpen.value) void run('正在读取工程默认目标…', load);
  else if (!targetFormOpen.value) targets.value = [];
}

function locationKey() {
  const value = form.value;
  return [value.type, value.type === 'ssh' ? value.host?.trim() : value.type === 'custom' ? value.command?.trim() : ''].join('/');
}

function changedLocation() {
  const key = locationKey();
  if (!editing || editingLocation === key) return;
  editingLocation = key;
  environment.value = '';
  form.value.python = undefined;
  form.value.resource_id = undefined;
}

function save() {
  changedLocation();
  const value = form.value;
  if (!value.name.trim() || (value.type === 'ssh' && !value.host?.trim())) {
    error.value = '请填写名称及对应的连接参数。';
    return;
  }
  const entered = props.web && !replaceEnvironment.value ? '' : environment.value;
  const pairs = entered.split(/\r?\n/).filter(line => line.trim()).map(line => /^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/.exec(line));
  if (pairs.some(pair => !pair)) { error.value = '环境变量每行使用 NAME=value。'; return; }
  const env = Object.fromEntries(pairs.map(pair => [pair![1], pair![2]]));
  let command: string | string[] | undefined = value.command?.trim()
    || (props.web && editing?.type === 'custom' ? editing.command : undefined);
  if (value.type === 'custom' && typeof command === 'string' && command.startsWith('[')) {
    try {
      const parsed = JSON.parse(command);
      if (!Array.isArray(parsed) || parsed.some(item => typeof item !== 'string')) throw new Error();
      command = parsed;
    } catch { error.value = '以 [ 开头的命令参数须为字符串数组。'; return; }
  }
  if (value.type === 'custom') {
    const args = Array.isArray(command) ? command : [command ?? ''];
    if (!args.some(arg => arg.includes('{command}')) && args.indexOf('{argv}') < 1) {
      error.value = '请在命令数组中用一个独立的 {argv} 传入阶段参数。旧版命令可继续使用 {command}。';
      return;
    }
  }
  const actual: Target = { ...(value.id ? { id: value.id } : {}), name: value.name.trim(), type: value.type,
    ...(value.type === 'ssh' ? { host: value.host!.trim() } : {}), ...(value.type === 'custom' ? { command } : {}) };
  const same = sameExecutionTarget(editing, actual);
  const record = { ...(same ? editing : {}), ...actual };
  if (value.resource_id?.trim()) record.resource_id = value.resource_id.trim();
  else delete record.resource_id;
  if (value.python?.trim()) record.python = value.python.trim();
  else delete record.python;
  if (pairs.length) record.env = env;
  else if (!props.web || replaceEnvironment.value || !same) delete record.env;
  void run('正在保存执行目标…', async signal => {
    if (props.web && editing?.id) {
      const { targets: latest } = await request<{ targets: Target[] }>('/targets', props.connection, undefined, { signal });
      if (JSON.stringify(latest.find(item => item.id === editing?.id)) !== JSON.stringify(editing)) {
        throw new Error('执行目标已更新。草稿仍在，请核对最新配置后再保存。');
      }
    }
    await request('/targets', props.connection, record, { signal });
    if (props.web) targetFormOpen.value = false;
    edit();
    await load(signal);
    if (props.web && !bindingsOpen.value) targets.value = [];
    void registry.value?.reload();
    notice.value = '执行目标已保存。';
  }, true);
}

function remove(target: Target) {
  if (!target.id) return;
  if (props.web && form.value.id === target.id && !confirmDiscard(targetSnapshot() !== savedTarget)) return;
  void run('正在删除执行目标…', async signal => {
    await request('/targets/' + encodeURIComponent(target.id!), props.connection, undefined, { method: 'DELETE', signal });
    if (targetId.value === target.id) targetId.value = '';
    if (props.web && form.value.id === target.id) edit();
    await load(signal);
  }, true);
}

function archive(project: RegisteredProject) {
  if (!isWorkspaceId(project.id)) return;
  if (props.web && intake.value?.hasUnsavedWebProject(project.id)) {
    error.value = '请完成当前编辑，或放弃修改后再归档工程。';
    return;
  }
  if (props.web && !window.confirm(`归档工程“${project.name}”？工程文件和已有工单会保留。`)) return;
  void run('正在归档工程…', async signal => {
    await request('/projects/' + project.id, props.connection, undefined, { method: 'DELETE', signal });
    signal.throwIfAborted();
    if (projectId.value === project.id) projectId.value = '';
    if (props.web) {
      projects.value = projects.value.filter(item => item.id !== project.id);
      intake.value?.discardWebProject(project.id);
      emit('projectsChanged');
      notice.value = '工程已归档。';
      return;
    }
    await load(signal);
  }, true);
}

function registered(project: RegisteredProject, useInChat: boolean) {
  projects.value = [...projects.value.filter(item => item.id !== project.id), project]
    .sort((first, second) => first.name.localeCompare(second.name) || first.id.localeCompare(second.id));
  emit('projectsChanged');
  if (useInChat) emit('useProject', project);
}

function assign() {
  const target = choices.value.find(item => item.id === targetId.value);
  const project = projectId.value;
  if (!target || props.web && target.active === false || !isWorkspaceId(project)) return;
  if (props.web && intake.value?.hasUnsavedWebContract(project)) {
    error.value = '此工程有未保存的运行契约，请先保存或关闭规则编辑。';
    return;
  }
  void run('正在保存工程执行目标…', async signal => {
    const [contract, listed] = await Promise.all([
      loadContract(props.connection, project, signal).catch(cause => {
        if (props.web && cause instanceof WorkspaceError && cause.status === 404) {
          throw new Error('此工程尚未保存运行契约。请先为该工程保存「验证规则」。');
        }
        throw cause;
      }),
      props.web && target !== builtinTarget ? request<{ targets: Target[] }>('/targets', props.connection, undefined, { signal }) : undefined,
    ]);
    signal.throwIfAborted();
    if (listed && JSON.stringify(listed.targets.find(item => item.id === target.id)) !== JSON.stringify(target)) {
      targets.value = listed.targets;
      throw new Error('执行目标已更新。请重新核对所选目标后保存。');
    }
    const same = sameExecutionTarget(contract.target, target);
    const saved = await saveContract(props.connection, project,
      { ...contract, target: bindExecutionTarget(contract.target, target, props.web) }, signal);
    signal.throwIfAborted();
    if (props.web) intake.value?.updateWebContract(project, saved);
    notice.value = same ? '已写入运行契约，并保留同一执行位置的工程环境设置。'
      : '已切换执行位置。新工单使用所选目标的环境设置。';
  }, true);
}
defineExpose({ hasUnsavedChanges: () => targetSnapshot() !== savedTarget || !!intake.value?.hasUnsavedChanges()
  || !!registry.value?.hasUnsavedChanges(), isSaving: () => saving.value || !!intake.value?.isSaving()
  || !!registry.value?.isSaving() });
</script>

<template>
  <div class="management">
    <section class="management-card">
      <h3>已登记工程</h3>
      <p v-if="!projects.length" class="management-muted">{{ busy ? '正在读取工程…' : '暂无已登记工程。' }}</p>
      <ul v-else class="management-list">
        <li v-for="project in projects" :key="project.id" class="management-card" :class="{ 'settings-project-row': web }"
          :data-context-path="project.root" tabindex="0">
          <span class="settings-project-identity"><strong>{{ project.name }}</strong><code>{{ project.root }}</code></span>
          <div class="management-actions">
            <button v-if="web" class="secondary" type="button" :disabled="editingBusy" @click="intake?.editWebProject(project)">验证规则</button>
            <button v-else class="secondary" type="button" :disabled="!!busy" @click="emit('bind', { ...project, title: project.name })">绑定到对话</button>
            <button class="text-button management-danger" type="button" :disabled="editingBusy" @click="archive(project)">归档工程</button>
          </div>
        </li>
      </ul>
    </section>
    <IntakeControl v-if="web" ref="intake" web :key="connection.id" :connection="connection" draft=""
      :project-busy="!!busy" :register-and-use="registerAndUse" @registered="registered" @ticket="emit('ticket', $event)" />
    <section class="management-card">
      <h3>执行目标</h3>
      <EnvironmentRegistry v-if="web" ref="registry" :connection="connection" :revision="environmentRevision"
        :disabled="editingBusy" :confirm-forget="confirmForget" @configure="configureWebTarget" @forgotten="forgotten" />
      <ul v-if="!web && targets.length" class="management-list">
        <li v-for="target in targets" :key="target.id" class="management-card">
          <p><strong>{{ target.name }}</strong> · {{ target.type }} <code v-if="target.host">{{ target.host }}</code></p>
          <div class="management-actions">
            <button class="secondary" type="button" :disabled="editingBusy" @click="chooseTarget(target)">编辑</button>
            <button class="text-button" type="button" :disabled="editingBusy" @click="remove(target)">删除</button>
          </div>
        </li>
      </ul>
      <form v-if="!web || targetFormOpen" class="management-stack" :class="{ 'web-target-form': web }" @submit.prevent="save">
        <h4 v-if="web">{{ form.id ? '执行目标详细配置' : '添加执行目标' }}</h4>
        <fieldset class="management-fields" :disabled="editingBusy">
          <label>目标名称<input v-model="form.name" required></label>
          <label>目标类型<select v-model="form.type" @change="changedLocation"><option value="local">本地设备</option><option value="ssh">SSH</option><option value="custom">自定义</option></select></label>
          <label v-if="form.type === 'ssh'">{{ web ? 'SSH 主机或别名' : 'SSH 目标' }}<input v-model="form.host" @change="changedLocation" required></label>
          <label v-if="form.type === 'custom'">命令<input v-model="form.command" @change="changedLocation"
            :placeholder="web && hasStoredCommand ? '留空保留现有命令' : '[&quot;runner&quot;, &quot;{argv}&quot;]'" :required="!web || !hasStoredCommand"></label>
          <label>资源标识<input v-model="form.resource_id" placeholder="可选，用于同设备互斥"></label>
        </fieldset>
        <p v-if="web && form.type === 'ssh'">保存只登记目标。主对话可以按名称检查连接，使用工作台所在机器的 OpenSSH 配置，无需在这里填写密码或私钥。</p>
        <details class="management-stack">
          <summary>工具链与环境变量</summary>
          <fieldset class="management-stack" :disabled="web && saving">
            <label v-if="form.type === 'ssh'">远端 Python<input v-model="form.python" placeholder="python3"></label>
            <label v-if="web" class="management-check"><input v-model="replaceEnvironment" type="checkbox">
              {{ form.id ? '替换已保存的环境变量' : '添加非密环境变量' }}</label>
            <label v-if="!web || replaceEnvironment" class="management-stack">非密环境变量，每行 NAME=value<textarea v-model="environment" rows="4"></textarea></label>
          </fieldset>
        </details>
        <div class="management-actions"><button class="secondary" :disabled="editingBusy">保存目标</button>
          <button v-if="web" class="text-button" type="button" :disabled="editingBusy" @click="closeWebTarget">取消</button>
          <button v-else-if="form.id" class="text-button" type="button" @click="chooseTarget()">添加其他目标</button>
        </div>
      </form>
      <component :is="web ? 'details' : 'div'" v-if="projects.length" :class="web ? 'web-project-binding' : undefined"
        @toggle="web && openBindings($event)">
        <summary v-if="web">配置工程默认目标</summary>
        <form v-if="(!web || bindingsOpen) && choices.length" class="management-stack" @submit.prevent="assign">
        <div class="management-fields">
          <label>工程<select v-model="projectId" :disabled="editingBusy" required><option value="">选择工程</option>
            <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option></select></label>
          <label>执行目标<select v-model="targetId" :disabled="editingBusy" required><option value="">选择目标</option>
            <option v-for="target in choices" :key="target.id" :value="target.id">{{ target.name }}</option></select></label>
        </div>
        <button class="secondary" :disabled="editingBusy || !projectId || !targetId">保存到工程契约</button>
        </form>
      </component>
    </section>
    <p v-if="busy || notice" role="status">{{ busy || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </div>
</template>

<style scoped>
.web-target-form { padding: .75rem .55rem; border-top: 1px solid var(--line); }
.web-project-binding > summary { cursor: pointer; color: var(--muted); font-size: 13px; }
.web-project-binding[open] > summary { margin-bottom: .5rem; }
.settings-project-row { grid-template-columns: minmax(0, 1fr) auto; align-items: center; }
.settings-project-identity { display: grid; gap: .12rem; min-width: 0; }
.settings-project-identity code { color: var(--muted); overflow-wrap: anywhere; }
@media (max-width: 680px) {
  .settings-project-row { grid-template-columns: minmax(0, 1fr); }
}
</style>
