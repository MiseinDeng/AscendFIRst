<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';
import { protocols, settingsPath, type ModelProfile } from './models';
import './management.css';

const props = defineProps<{ connection: Connection; web?: boolean }>();
const emit = defineEmits<{ updated: [] }>();
const profiles = ref<ModelProfile[]>([]);
const workspaceLimit = ref<number | null>(null);
const workspaceThinking = ref<'auto' | 'off' | 'on' | 'adaptive'>('auto');
const thinkingLabels = { off: '关闭', on: '开启', adaptive: '自适应' };
const error = ref('');
const notice = ref('');
const busy = ref('');
const saving = ref(false);
const models = ref<string[]>([]);
const editing = ref(false);
const key = ref<HTMLInputElement>();
const clearKey = ref(false);
const form = ref<ModelProfile>(blank());
let savedForm = formSnapshot();
let life: AbortController | undefined;

function blank(): ModelProfile {
  return { id: '', model: '', base_url: '', protocol: 'openai_compatible', streaming: true, thinking_mode: 'auto' };
}
function formSnapshot() {
  return JSON.stringify(Object.entries(form.value).filter(([, value]) => value != null && value !== ''));
}
function hasUnsavedChanges() {
  return formSnapshot() !== savedForm || clearKey.value || !!key.value?.value;
}
const selected = computed(() => profiles.value.find(item => editing.value && item.id === form.value.id));
const outputCeiling = computed(() => {
  const model = form.value.max_tokens;
  const global = workspaceLimit.value;
  return model && global ? Math.min(model, global) : model || global || 4096;
});

function fill(profile?: ModelProfile) {
  form.value = profile ? { ...blank(), ...profile } : blank();
  savedForm = formSnapshot();
  editing.value = Boolean(profile);
  clearKey.value = false;
  if (key.value) key.value.value = '';
  models.value = [];
  notice.value = error.value = '';
}

function choose(profile?: ModelProfile) {
  if (!props.web || confirmDiscard(hasUnsavedChanges())) fill(profile);
}

async function load(connection: Connection, signal: AbortSignal) {
  const [catalog, settings] = await Promise.all([
    request<{ models: ModelProfile[] }>(settingsPath, connection, undefined, { signal }),
    request<{ max_output_tokens: number | null; thinking_mode?: typeof workspaceThinking.value }>(
      '/settings/advanced', connection, undefined, { signal }),
  ]);
  profiles.value = catalog.models;
  workspaceLimit.value = settings.max_output_tokens;
  workspaceThinking.value = settings.thinking_mode ?? 'auto';
}

watch(() => props.connection, (connection, previous, cleanup) => {
  const active = life = new AbortController();
  cleanup(() => active.abort());
  if (!props.web || !sameWorkspace(connection, previous) || !hasUnsavedChanges()) fill();
  if (saving.value) error.value = '连接已恢复，请先核对模型配置是否已保存。';
  busy.value = '';
  saving.value = false;
  void load(connection, active.signal).catch(cause => { if (!active.signal.aborted) error.value = messageFor(cause); });
}, { immediate: true });
onBeforeUnmount(() => life?.abort());

async function run(label: string, work: (connection: Connection, signal: AbortSignal) => Promise<void>, writing = false) {
  if (busy.value || !life) return;
  const connection = props.connection;
  const signal = life.signal;
  notice.value = error.value = '';
  busy.value = label;
  saving.value = writing;
  try { await work(connection, signal); }
  catch (cause) { if (!signal.aborted) error.value = messageFor(cause); }
  finally {
    if (props.connection === connection) {
      busy.value = '';
      saving.value = false;
    }
  }
}

function payload(discovery = false) {
  const value = form.value;
  if (!value.base_url.trim() || (!discovery && (!value.id.trim() || !value.model.trim()))) {
    throw new Error('请填写接口地址、配置编号和模型名称。');
  }
  const result: Record<string, unknown> = {
    ...(value.id.trim() ? { id: value.id.trim() } : {}), base_url: value.base_url.trim(),
    model: value.model.trim(), protocol: value.protocol, streaming: value.streaming,
    thinking_mode: value.thinking_mode, api_key_env: value.api_key_env?.trim() || null,
  };
  for (const field of ['context_window', 'max_tokens', 'thinking_budget', 'timeout_seconds'] as const) {
    const number = value[field];
    if (typeof number === 'number' && number > 0) result[field] = number;
    else if (field !== 'timeout_seconds' && selected.value?.[field] !== undefined) result[field] = null;
  }
  if (key.value?.value) result.api_key = key.value.value;
  if (value.protocol === 'openai_compatible' && (value.reasoning_effort || selected.value?.reasoning_effort))
    result.reasoning_effort = value.reasoning_effort?.trim() || null;
  if (clearKey.value) result.clear_api_key = true;
  return result;
}

function save() {
  void run('正在保存…', async (connection, signal) => {
    const saved = await request<ModelProfile>(settingsPath, connection, payload(), { signal });
    signal.throwIfAborted();
    if (props.web) fill(saved);
    await load(connection, signal);
    if (!props.web) fill(saved);
    notice.value = '模型配置已保存。';
    emit('updated');
  }, true);
}

function change(profile: ModelProfile, operation: 'default' | 'delete') {
  if (props.web && operation === 'delete' && selected.value?.id === profile.id && !confirmDiscard(hasUnsavedChanges())) return;
  void run(operation === 'default' ? '正在设为默认…' : '正在删除…', async (connection, signal) => {
    if (operation === 'default') await request(settingsPath + '/default', connection, { id: profile.id }, { signal });
    else {
      await request(settingsPath + '/' + encodeURIComponent(profile.id), connection, undefined, { method: 'DELETE', signal });
      if (selected.value?.id === profile.id) fill();
    }
    await load(connection, signal);
    emit('updated');
  }, true);
}

function probe(purpose: 'discover' | 'test') {
  void run(purpose === 'discover' ? '正在发现模型…' : '正在测试连接…', async (connection, signal) => {
    const options = { timeout: 120000, signal };
    if (purpose === 'discover') {
      models.value = (await request<{ models: string[] }>(settingsPath + '/discover', connection, payload(true), options)).models;
      notice.value = models.value.length ? '请选择模型，或保留手动输入。' : '接口未返回模型列表。';
    } else {
      const result = await request<{ ok: boolean; model: string }>(settingsPath + '/test', connection, payload(), options);
      if (!result.ok) throw new Error('模型连接测试未通过。');
      notice.value = `连接成功：${result.model}`;
    }
  });
}
defineExpose({ hasUnsavedChanges, isSaving: () => saving.value });
</script>

<template>
  <div class="management">
    <ul v-if="profiles.length" class="management-list" aria-label="模型配置">
      <li v-for="item in profiles" :key="item.id" class="management-card">
        <p><strong>{{ item.name || item.id }}</strong> · {{ item.model }} <span v-if="item.default" class="management-muted">默认</span></p>
        <p class="management-meta">{{ protocols[item.protocol] }} · {{ item.api_key_configured ? '凭据已配置' : '未配置凭据' }}</p>
        <div class="management-actions">
          <button type="button" class="secondary" :disabled="!!busy" @click="choose(item)">编辑</button>
          <button v-if="!item.default" type="button" class="text-button" :disabled="!!busy" @click="change(item, 'default')">设为默认</button>
          <button type="button" class="text-button" :disabled="!!busy" @click="change(item, 'delete')">删除配置</button>
        </div>
      </li>
    </ul>
    <p v-else>暂无已配置模型。</p>
    <form class="management-card" @submit.prevent="save">
      <div class="management-actions"><h3>{{ editing ? '编辑模型' : '添加模型' }}</h3>
        <button v-if="editing" type="button" class="text-button" :disabled="!!busy" @click="choose()">新建模型</button></div>
      <fieldset class="management-fields" :disabled="!!busy">
        <label>配置编号<input v-model="form.id" :readonly="editing" required></label>
        <label>协议<select v-model="form.protocol">
          <option v-for="(label, id) in protocols" :key="id" :value="id">{{ label }}</option>
        </select></label>
        <label>接口地址<input v-model="form.base_url" type="url" placeholder="https://api.example.com/v1" required></label>
        <label>模型名称<input v-model="form.model" list="discovered-models" required>
          <datalist id="discovered-models"><option v-for="model in models" :key="model" :value="model" /></datalist>
        </label>
        <label>API Key<input ref="key" type="password" autocomplete="new-password"
          :placeholder="selected?.api_key_configured ? '已配置，留空保留' : '依接口要求填写'"></label>
        <label>凭据环境变量<input v-model="form.api_key_env" spellcheck="false" placeholder="可选"></label>
        <label v-if="selected?.api_key_configured" class="management-check"><input v-model="clearKey" type="checkbox">{{ web
          ? '清除已保存的 API Key，保留环境变量配置' : '清除已保存的 API Key' }}</label>
        <label class="management-check"><input v-model="form.streaming" type="checkbox">流式响应</label>
      </fieldset>
      <details class="management-details">
        <summary>端点能力</summary>
        <fieldset class="management-fields" :disabled="web && !!busy">
          <label>模型上下文容量<input v-model.number="form.context_window" type="number" min="1"></label>
          <label>单次生成上限（含思考）<input v-model.number="form.max_tokens" type="number" min="1"
            :placeholder="String(workspaceLimit ?? 4096)"></label>
          <label>请求超时（秒）<input v-model.number="form.timeout_seconds" type="number" min="1" max="3600"></label>
          <label>思考模式<select v-model="form.thinking_mode">
            <option value="auto">自动</option>
            <option :value="form.thinking_mode === 'disabled' ? 'disabled' : 'off'">关闭</option>
            <option :value="form.thinking_mode === 'enabled' ? 'enabled' : 'on'">开启</option>
            <option v-if="form.protocol === 'anthropic'" value="adaptive">自适应</option>
          </select></label>
          <label v-if="form.protocol === 'openai_compatible'">推理强度<input v-model.trim="form.reasoning_effort" placeholder="留空沿用服务端设置"></label>
          <label v-else-if="form.thinking_mode === 'on' || form.thinking_mode === 'enabled'">思考预算<input v-model.number="form.thinking_budget" type="number" min="1024" required></label>
        </fieldset>
        <p class="muted">单次生成最多 {{ outputCeiling }} Token<span v-if="workspaceLimit">，全局上限为 {{ workspaceLimit }}</span>。思考也占额度，实际可用量还受上下文余量和请求超时影响。</p>
        <p v-if="web && workspaceThinking !== 'auto'" class="management-muted">
          工作区全局思考模式为{{ thinkingLabels[workspaceThinking] }}，实际调用优先使用全局设置。连接测试只检查接口能否调用。
        </p>
      </details>
      <div class="management-actions">
        <button class="send" :disabled="!!busy">保存模型</button>
        <button type="button" class="secondary" :disabled="!!busy" @click="probe('test')">测试连接</button>
        <button type="button" class="secondary" :disabled="!!busy" @click="probe('discover')">发现模型</button>
      </div>
    </form>
    <p v-if="busy || notice" role="status">{{ busy || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </div>
</template>
