<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import type { ExecutionTarget } from '../intake/intake';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';

interface EnvironmentRow {
  id: string;
  name: string;
  type: ExecutionTarget['type'];
  active: boolean;
  observed_at?: string | null;
  connection: string;
  inspection_code?: string;
  capabilities: string[];
  occupancy: 'in_use' | 'cleanup_unknown' | 'no_workspace_run' | 'unknown';
}

interface EnvironmentDetails {
  target: EnvironmentRow;
  configuration: ExecutionTarget & { environment_keys?: string[] };
  method?: { method: string; note: string; version: number; saved_at: string } | null;
}

interface EnvironmentHint { id: string; name: string; note: string }

const props = defineProps<{ connection: Connection; revision?: number; disabled?: boolean;
  confirmForget: (id: string, name: string) => boolean }>();
const emit = defineEmits<{ configure: [id?: string]; forgotten: [id: string] }>();
const targets = ref<EnvironmentRow[]>([]);
const selected = ref('');
const detail = ref<EnvironmentDetails>();
const methodOpen = ref(false);
const hintsOpen = ref(false);
const hints = ref<EnvironmentHint[]>();
const busy = ref('');
const saving = ref(false);
const loading = ref(false);
const error = ref('');
const notice = ref('');
const name = ref('');
const renaming = ref(false);
let read: AbortController | undefined;
let write: AbortController | undefined;

const kind = { local: '本地设备', ssh: 'SSH', custom: '自定义启动' };
const occupancy = { in_use: '工作台使用中', cleanup_unknown: '等待核对收尾',
  no_workspace_run: '无工作台作业', unknown: '占用未知' };

function dateLabel(timestamp: string) {
  const value = new Date(timestamp);
  if (Number.isNaN(value.getTime())) return '时间未知';
  return value.toLocaleString('zh-CN', { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function observed(target: EnvironmentRow) {
  if (!target.observed_at) return '未核对';
  const when = dateLabel(target.observed_at);
  if (target.connection === 'stale') return `${when} · 已过期`;
  if (target.connection === 'responded') return `${when} · 已响应，探测未完成`;
  if (target.connection !== 'verified') return `${when} · 未确认`;
  return when;
}

function path(id: string) { return '/environments/' + encodeURIComponent(id); }

async function load(signal: AbortSignal) {
  const id = selected.value;
  const result = await request<{ targets: EnvironmentRow[] }>('/environments', props.connection, undefined, { signal });
  signal.throwIfAborted();
  targets.value = result.targets;
  if (id && id === selected.value && result.targets.some(target => target.id === id)) {
    const resolved = await request<EnvironmentDetails>(path(id), props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (id === selected.value) detail.value = resolved;
  } else if (id && id === selected.value) {
    selected.value = '';
    detail.value = undefined;
  }
  if (hintsOpen.value) {
    const result = await request<{ hints: EnvironmentHint[] }>('/environment-hints', props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (hintsOpen.value) hints.value = result.hints;
  }
}

async function reload() {
  if (busy.value) return;
  read?.abort();
  const controller = read = new AbortController();
  loading.value = true;
  try { await load(controller.signal); }
  catch (cause) { if (!controller.signal.aborted) error.value = messageFor(cause); }
  finally { if (read === controller) loading.value = false; }
}

async function change(label: string, work: (signal: AbortSignal) => Promise<string>, editing = true) {
  if (busy.value || props.disabled) return;
  read?.abort();
  loading.value = false;
  const controller = write = new AbortController();
  busy.value = label;
  saving.value = editing;
  notice.value = error.value = '';
  try { notice.value = await work(controller.signal); }
  catch (cause) { if (!controller.signal.aborted) error.value = messageFor(cause); }
  finally {
    if (write === controller) {
      busy.value = '';
      saving.value = false;
      if (!controller.signal.aborted) void reload();
    }
  }
}

function dirtyRename() {
  return renaming.value && name.value !== detail.value?.target.name;
}

function toggle(id: string) {
  if (dirtyRename() && !confirmDiscard(true)) return;
  selected.value = id === selected.value ? '' : id;
  renaming.value = false;
  methodOpen.value = false;
  detail.value = undefined;
  error.value = notice.value = '';
  void reload();
}

function toggleHints(event: Event) {
  hintsOpen.value = (event.currentTarget as HTMLDetailsElement).open;
  if (hintsOpen.value) void reload();
}

function refresh(target: EnvironmentRow) {
  void change('正在核对环境…', async signal => {
    const result = await request<{ connection: string; target: EnvironmentRow }>(path(target.id) + '/refresh', props.connection, {},
      { signal, timeout: 60_000 });
    if (result.connection === 'verified') return '已核对主机。设备和实际负载需分别验证。';
    if (result.connection === 'responded') {
      return result.target.inspection_code === 'interpreter_unavailable'
        ? 'SSH 已响应，内置探测未找到可选的 Python。' : 'SSH 已响应，主机探测未完成。';
    }
    if (result.target.inspection_code) return '本次主机探测未完成，其他能力仍可单独核对。';
    return '此目标使用自定义启动步骤，未执行内置探测。';
  }, false);
}

function rename(target: EnvironmentRow) {
  name.value = target.name;
  renaming.value = true;
}

function update(target: EnvironmentRow, values: { name?: string; active?: boolean }) {
  void change('正在保存…', async signal => {
    await request(path(target.id), props.connection, values, { method: 'PUT', signal });
    renaming.value = false;
    return values.name ? '已改名。' : values.active ? '已启用。' : '已停用。';
  });
}

function forget(target: EnvironmentRow) {
  if (dirtyRename() && !confirmDiscard(true)) return;
  if (!props.confirmForget(target.id, target.name)) return;
  void change('正在移除执行目标…', async signal => {
    await request(path(target.id), props.connection, undefined, { method: 'DELETE', signal });
    emit('forgotten', target.id);
    selected.value = '';
    detail.value = undefined;
    methodOpen.value = false;
    return '已忘记。';
  });
}

function forgetHint(hint: EnvironmentHint) {
  if (!window.confirm(`忘记“${hint.name}”的提示？`)) return;
  void change('正在移除提示…', async signal => {
    await request('/environment-hints/' + encodeURIComponent(hint.id), props.connection, undefined, { method: 'DELETE', signal });
    return '已移除提示。';
  });
}

watch([() => props.connection, () => props.revision], ([connection], previous) => {
  if (!sameWorkspace(connection, previous?.[0])) {
    read?.abort();
    write?.abort();
    read = write = undefined;
    busy.value = '';
    saving.value = false;
    targets.value = [];
    selected.value = '';
    detail.value = undefined;
    hints.value = undefined;
    error.value = notice.value = '';
  }
  void reload();
}, { immediate: true });
onBeforeUnmount(() => { read?.abort(); write?.abort(); });
defineExpose({ isSaving: () => saving.value, reload, hasUnsavedChanges: dirtyRename });
</script>

<template>
  <p class="management-muted">这里的环境和已保存的方法可供所有工程复用。每张工单可以单独选择环境。</p>
  <ul v-if="targets.length" class="management-list environment-registry" aria-label="执行目标">
    <li v-for="target in targets" :key="target.id">
      <button type="button" class="environment-row" :aria-expanded="selected === target.id" :disabled="!!busy"
        @click="toggle(target.id)">
        <strong>{{ target.name }} <small v-if="!target.active">已停用</small></strong>
        <span>{{ observed(target) }}</span>
        <span>{{ target.capabilities.join('、') || '能力未核实' }}</span>
        <span :class="{ 'environment-attention': target.occupancy === 'in_use' || target.occupancy === 'cleanup_unknown' }">
          {{ occupancy[target.occupancy] }}
        </span>
      </button>
      <div v-if="selected === target.id" class="environment-details management-stack">
        <p v-if="!detail && loading" role="status">正在读取配置…</p>
        <template v-if="detail">
          <dl class="management-facts">
            <dt>类型</dt><dd>{{ kind[detail.target.type] }} · {{ detail.target.active ? '启用' : '停用' }}</dd>
            <template v-if="detail.configuration.host"><dt>主机或别名</dt><dd><code>{{ detail.configuration.host }}</code></dd></template>
            <template v-if="detail.configuration.python"><dt>Python</dt><dd><code>{{ detail.configuration.python }}</code></dd></template>
            <template v-if="detail.configuration.resource_id"><dt>资源标识</dt><dd><code>{{ detail.configuration.resource_id }}</code></dd></template>
            <template v-if="detail.configuration.environment_keys?.length"><dt>环境变量</dt><dd>{{ detail.configuration.environment_keys.join('、') }}</dd></template>
          </dl>
          <details v-if="detail.method" class="management-details" @toggle="methodOpen = ($event.currentTarget as HTMLDetailsElement).open">
            <summary>查看复用方法（版本 {{ detail.method.version }}）</summary>
            <pre v-if="methodOpen">{{ detail.method.method }}</pre>
          </details>
          <form v-if="renaming" class="management-stack" @submit.prevent="name.trim() && update(target, { name: name.trim() })">
            <label>目标名称<input v-model="name" :disabled="!!busy || disabled" maxlength="96" required></label>
            <div class="management-actions">
              <button type="submit" class="secondary" :disabled="!!busy || disabled || !name.trim()">保存名称</button>
              <button type="button" class="text-button" :disabled="!!busy" @click="renaming = false">取消</button>
            </div>
          </form>
          <div class="management-actions">
            <button type="button" class="secondary" :disabled="!!busy || disabled || !target.active" @click="refresh(target)">核对环境</button>
            <template v-if="target.id !== 'local'">
              <button type="button" class="text-button" :disabled="!!busy || disabled || renaming" @click="rename(target)">改名</button>
              <button type="button" class="text-button" :disabled="!!busy || disabled || renaming" @click="emit('configure', target.id)">详细配置</button>
              <button type="button" class="text-button" :disabled="!!busy || disabled || renaming" @click="update(target, { active: !target.active })">{{ target.active ? '停用' : '启用' }}</button>
              <button type="button" class="text-button management-danger" :disabled="!!busy || disabled || renaming" @click="forget(target)">忘记</button>
            </template>
          </div>
        </template>
      </div>
    </li>
  </ul>
  <p v-else-if="loading" role="status">正在读取执行目标…</p>
  <p v-else-if="!error" class="management-muted">暂无执行目标。</p>
  <div class="management-actions">
    <button type="button" class="text-button" :disabled="!!busy || disabled" @click="emit('configure')">添加执行目标</button>
  </div>
  <details class="environment-hints" @toggle="toggleHints">
    <summary>已保存的环境提示</summary>
    <p v-if="!hints" class="management-muted">{{ error ? '读取未完成。' : '正在读取…' }}</p>
    <p v-else-if="!hints.length" class="management-muted">暂无提示。</p>
    <ul v-else class="management-list">
      <li v-for="hint in hints" :key="hint.id"><strong>{{ hint.name }}</strong><p>{{ hint.note }}</p>
        <button type="button" class="text-button" :disabled="!!busy || disabled" @click="forgetHint(hint)">忘记提示</button>
      </li>
    </ul>
  </details>
  <p v-if="busy || notice" role="status">{{ busy || notice }}</p>
  <p v-if="error" role="alert" class="error">{{ error }}</p>
</template>

<style scoped>
.environment-registry.management-list { gap: 0; border-top: 1px solid var(--line); }
.environment-registry li { border-bottom: 1px solid var(--line); }
.environment-row {
  display: grid; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr) minmax(0, 1fr) minmax(0, .92fr);
  align-items: baseline; gap: .25rem .75rem; text-align: left; cursor: pointer; width: 100%; padding: .7rem .55rem;
  border: 0; border-radius: 0; background: transparent; color: var(--muted); font-size: 12px;
}
.environment-row:hover, .environment-row[aria-expanded='true'] { background: var(--wash); }
.environment-row strong { color: var(--ink); font-size: 14px; }
.environment-row strong small { font-weight: 500; }
.environment-attention { color: var(--ink); font-weight: 650; }
.environment-details { padding: .75rem .55rem; }
.environment-hints summary { cursor: pointer; color: var(--muted); font-size: 13px; }
.environment-hints[open] summary { margin-bottom: .5rem; }
@media (max-width: 900px) {
  .environment-row { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
}
</style>
