<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';
import { normalizeEfforts, protocols, settingsPath, type ModelProfile } from './models';
import CodexConnection from './CodexConnection.vue';
import WebEfforts from './WebEfforts.vue';
import './management.css';

type Protocol = ModelProfile['protocol'];
type NumberField = number | '';
interface Provider {
  id: string;
  name: string;
  protocol: Protocol;
  base_url: string;
  api_key_env?: string | null;
  api_key_configured: boolean;
  api_key_stored: boolean;
  revision: string;
  models: ModelProfile[];
}
interface ModelRow {
  key: string;
  saved: boolean;
  id: string;
  name: string;
  model: string;
  context_window: NumberField;
  reasoning_efforts: string[];
  reasoning_effort: string | null;
  streaming: boolean;
  timeout_seconds: NumberField;
  max_tokens: NumberField;
  thinking_mode: string;
  thinking_budget: NumberField;
}
interface ProviderDraft {
  name: string;
  protocol: Protocol;
  base_url: string;
  api_key_env: string;
  models: ModelRow[];
}

const props = defineProps<{ connection: Connection }>();
const emit = defineEmits<{ updated: [] }>();
const providersPath = '/model-providers';
const providers = ref<Provider[]>([]);
const defaultModel = computed(() => providers.value.flatMap(provider => provider.models).find(row => row.default)?.id ?? '');
const original = ref<Provider>();
const form = ref<ProviderDraft>();
const key = ref<HTMLInputElement>();
const keyEntered = ref(false);
const clearKey = ref(false);
const listHeading = ref<HTMLElement>();
const providerList = ref<HTMLUListElement>();
const addProvider = ref<HTMLButtonElement>();
const formHeading = ref<HTMLElement>();
const rowList = ref<HTMLElement>();
const discoverySearch = ref<HTMLInputElement>();
const discoverButton = ref<HTMLButtonElement>();
const loaded = ref(false);
const busy = ref('');
const saving = ref(false);
const error = ref('');
const notice = ref('');
const discovered = ref<string[]>([]);
const showDiscovery = ref(false);
const discoveryQuery = ref('');
const addedModels = computed(() => new Set(form.value?.models.map(row => row.model.trim())));
const discoveryResults = computed(() => {
  const query = discoveryQuery.value.trim().toLowerCase();
  return discovered.value.filter(model => model.toLowerCase().includes(query));
});
let life: AbortController | undefined;
let savedForm = '';

function modelRow(profile?: ModelProfile): ModelRow {
  const id = profile?.id ?? crypto.randomUUID();
  const defaultEffort = profile?.protocol === 'anthropic' && !profile.reasoning_efforts?.length
    ? null : profile?.reasoning_effort ?? null;
  return {
    key: id, saved: !!profile, id, name: profile?.name ?? '', model: profile?.model ?? '',
    context_window: profile?.context_window ?? '',
    reasoning_efforts: normalizeEfforts(profile?.reasoning_efforts, defaultEffort),
    reasoning_effort: defaultEffort,
    streaming: profile?.streaming ?? true, timeout_seconds: profile?.timeout_seconds ?? '',
    max_tokens: profile?.max_tokens ?? '', thinking_mode: profile?.thinking_mode ?? 'auto',
    thinking_budget: profile?.thinking_budget ?? '',
  };
}
function snapshot() { return JSON.stringify(form.value) ?? ''; }
function hasUnsavedChanges() { return snapshot() !== savedForm || clearKey.value || !!key.value?.value; }
function host(url: string) {
  try { return new URL(url).host; } catch { return url; }
}
function providerName(provider: Provider) { return provider.name || host(provider.base_url); }
function modelName(model: Pick<ModelProfile, 'name' | 'model'>) { return model.name?.trim() || model.model.trim(); }
function resetDiscovery() {
  discovered.value = [];
  discoveryQuery.value = '';
  showDiscovery.value = false;
}
function noteKey() {
  keyEntered.value = !!key.value?.value;
  if (keyEntered.value) clearKey.value = false;
  resetDiscovery();
}
function setForm(provider?: Provider, open = true) {
  original.value = provider;
  form.value = open ? {
    name: provider?.name ?? '', protocol: provider?.protocol ?? 'openai_compatible',
    base_url: provider?.base_url ?? '', api_key_env: provider?.api_key_env ?? '',
    models: provider?.models.length ? provider.models.map(modelRow) : [modelRow()],
  } : undefined;
  savedForm = snapshot();
  keyEntered.value = clearKey.value = false;
  if (key.value) key.value.value = '';
  resetDiscovery();
  error.value = notice.value = '';
}
function openForm(provider?: Provider) {
  if (busy.value || !confirmDiscard(hasUnsavedChanges())) return;
  setForm(provider);
  void nextTick(() => formHeading.value?.focus());
}
function back() {
  if (busy.value || !confirmDiscard(hasUnsavedChanges())) return;
  const last = original.value?.id;
  setForm(undefined, false);
  void nextTick(() => {
    const buttons = providerList.value?.querySelectorAll<HTMLButtonElement>('[data-edit-provider]');
    const edit = Array.from(buttons ?? []).find(button => button.dataset.editProvider === last);
    (edit ?? addProvider.value)?.focus();
  });
}

async function load(connection: Connection, signal: AbortSignal) {
  const result = await request<{ providers: Provider[] }>(providersPath, connection, undefined, { signal });
  signal.throwIfAborted();
  providers.value = result.providers;
  loaded.value = true;
}
async function run(label: string, action: (connection: Connection, signal: AbortSignal) => Promise<void>, writing = false) {
  const active = life;
  if (!active || busy.value) return;
  busy.value = label;
  saving.value = writing;
  error.value = notice.value = '';
  try { await action(props.connection, active.signal); }
  catch (cause) { if (!active.signal.aborted) error.value = messageFor(cause); }
  finally { if (life === active) { busy.value = ''; saving.value = false; } }
}
function reload() { void run('正在读取提供商…', load); }
watch(() => props.connection, (connection, previous, cleanup) => {
  const active = life = new AbortController();
  cleanup(() => active.abort());
  busy.value = '';
  saving.value = false;
  if (!sameWorkspace(connection, previous)) {
    providers.value = [];
    loaded.value = false;
    setForm(undefined, false);
  }
  reload();
}, { immediate: true });
watch(() => [form.value?.base_url, form.value?.protocol, form.value?.api_key_env], resetDiscovery);
onBeforeUnmount(() => life?.abort());

function focusModel(index: number) {
  void nextTick(() => rowList.value?.querySelectorAll<HTMLInputElement>('input[list="discovered-models"]')[index]?.focus());
}
function closeDiscovery() {
  showDiscovery.value = false;
  void nextTick(() => discoverButton.value?.focus({ preventScroll: true }));
}
function revealInvalid(event: Event) {
  let details = (event.target as HTMLElement).closest('details');
  while (details) {
    details.open = true;
    details = details.parentElement?.closest('details') ?? null;
  }
}
function addModel(model?: string) {
  const draft = form.value;
  if (!draft || busy.value) return;
  const empty = model ? draft.models.find(row => !row.saved && !row.model.trim() && !row.name.trim()) : undefined;
  if (empty && model) { empty.model = model; return; }
  const row = modelRow();
  if (model) row.model = model;
  draft.models.push(row);
  if (!model) focusModel(draft.models.length - 1);
}
function removeModel(index: number) {
  const rows = form.value?.models;
  if (!rows || rows.length <= 1 || busy.value) return;
  const row = rows[index];
  if (row.saved && !window.confirm(`保存后将移除模型“${modelName(row)}”。继续吗？`)) return;
  rows.splice(index, 1);
  focusModel(Math.min(index, rows.length - 1));
}

function shared(draft: ProviderDraft) {
  const base = draft.base_url.trim();
  if (!base) throw new Error('请填写接口地址。');
  const password = key.value?.value;
  if (password && clearKey.value) throw new Error('请选择保存新密钥或清除旧密钥。');
  return {
    protocol: draft.protocol, base_url: base, api_key_env: draft.api_key_env.trim() || null,
    ...(password ? { api_key: password } : {}), ...(clearKey.value ? { clear_api_key: true } : {}),
  };
}
function modelFields(row: ModelRow) {
  const options = normalizeEfforts(row.reasoning_efforts, row.reasoning_effort);
  return {
    name: row.name.trim(), model: row.model.trim(), context_window: row.context_window || null,
    reasoning_efforts: options,
    reasoning_effort: row.reasoning_effort && options.includes(row.reasoning_effort) ? row.reasoning_effort : null,
    streaming: row.streaming, ...(row.timeout_seconds === '' ? {} : { timeout_seconds: row.timeout_seconds }),
    max_tokens: row.max_tokens || null, thinking_mode: row.thinking_mode, thinking_budget: row.thinking_budget || null,
  };
}
function modelId(row: ModelRow) {
  if (row.saved) return row.key;
  const id = row.id.trim() || row.key;
  if (/[\/\\\u0000-\u001F\u007F]/.test(id)) throw new Error('模型配置编号不能包含斜杠或控制字符。');
  return id;
}
function save() {
  void run('正在保存提供商…', async (connection, signal) => {
    const draft = form.value;
    if (!draft) return;
    const models = draft.models.map(row => ({ id: modelId(row), ...modelFields(row) }));
    if (!models.length || models.some(row => !row.model)) throw new Error('请填写至少一个完整的请求模型。');
    if (new Set(models.map(row => row.id)).size !== models.length) throw new Error('模型配置编号不能重复。');
    const current = original.value;
    const saved = await request<Provider>(providersPath, connection, {
      ...(current ? { id: current.id, expected_revision: current.revision } : {}),
      name: draft.name.trim(), ...shared(draft), models,
    }, { signal });
    signal.throwIfAborted();
    const before = providers.value.findIndex(provider => provider.id === (current?.id ?? saved.id));
    if (before < 0) providers.value.push(saved);
    else providers.value.splice(before, 1, saved);
    setForm(saved);
    notice.value = '提供商已保存。';
    emit('updated');
    await load(connection, signal);
  }, true);
}
function setDefault(event: Event) {
  const select = event.target as HTMLSelectElement;
  const id = select.value;
  select.value = defaultModel.value;
  if (id === defaultModel.value || !id) return;
  void run('正在更新默认模型…', async (connection, signal) => {
    await request(settingsPath + '/default', connection, { id }, { signal });
    signal.throwIfAborted();
    emit('updated');
    await load(connection, signal);
    notice.value = '默认模型已更新。';
  }, true);
}
function deleteProvider(provider: Provider) {
  if (busy.value || !window.confirm(`删除提供商“${providerName(provider)}”及其 ${provider.models.length} 个模型配置？`)) return;
  void run('正在删除提供商…', async (connection, signal) => {
    await request(providersPath + '/delete', connection, { id: provider.id, expected_revision: provider.revision }, { signal });
    signal.throwIfAborted();
    providers.value = providers.value.filter(item => item.id !== provider.id);
    emit('updated');
    await load(connection, signal);
    notice.value = '提供商已删除。';
    void nextTick(() => listHeading.value?.focus());
  }, true);
}
function probe(purpose: 'discover' | 'test') {
  void run(purpose === 'discover' ? '正在获取模型列表…' : '正在测试连接…', async (connection, signal) => {
    const draft = form.value;
    if (!draft) return;
    const common = shared(draft);
    const row = draft.models.find(item => item.model.trim());
    const stored = original.value?.models ?? [];
    const source = stored.find(item => item.id === row?.id) ?? stored[0];
    const auth = source ? { id: source.id } : {};
    const options = { timeout: 120_000, signal };
    if (purpose === 'discover') {
      const result = await request<{ models: string[] }>(settingsPath + '/discover', connection, { ...common, ...auth }, options);
      signal.throwIfAborted();
      discovered.value = [...new Set(result.models)];
      discoveryQuery.value = '';
      showDiscovery.value = true;
      void nextTick(() => discoverySearch.value?.focus());
    } else {
      if (!row) throw new Error('请填写要用来测试连接的请求模型。');
      const result = await request<{ ok: boolean; model: string }>(settingsPath + '/test', connection,
        { ...modelFields(row), ...common, ...auth }, options);
      signal.throwIfAborted();
      if (!result.ok) throw new Error('模型连接测试未通过。');
      notice.value = `连接成功：${result.model}`;
    }
  });
}
defineExpose({ hasUnsavedChanges, isSaving: () => saving.value });
</script>

<template>
  <div class="management web-model-settings provider-settings">
    <template v-if="!form">
      <div class="provider-head">
        <h3 id="web-settings-page-title" ref="listHeading" tabindex="-1">模型提供商</h3>
        <button ref="addProvider" type="button" class="secondary" :disabled="!loaded || !!busy" @click="openForm()">
          <WebIcon name="add" />添加提供商
        </button>
      </div>
      <label v-if="providers.length" class="default-model">默认模型
        <select :value="defaultModel" :disabled="!!busy" @change="setDefault">
          <option v-if="!defaultModel" value="" disabled>请选择</option>
          <optgroup v-for="provider in providers" :key="provider.id" :label="providerName(provider)">
            <option v-for="model in provider.models" :key="model.id" :value="model.id">{{ modelName(model) }}</option>
          </optgroup>
        </select>
      </label>
      <ul v-if="providers.length" ref="providerList" class="management-list provider-list" aria-label="已配置提供商">
        <li v-for="provider in providers" :key="provider.id" class="provider-item">
          <div class="provider-head">
            <div class="provider-name">
              <strong>{{ providerName(provider) }}</strong>
              <small v-if="host(provider.base_url) !== providerName(provider)" :title="provider.base_url">{{ host(provider.base_url) }}</small>
            </div>
            <div class="provider-actions">
              <button type="button" class="text-button provider-icon" :data-edit-provider="provider.id" :disabled="!!busy"
                :aria-label="'编辑 ' + providerName(provider)" title="编辑提供商" @click="openForm(provider)"><WebIcon name="edit" /></button>
              <button type="button" class="text-button provider-icon provider-delete" :disabled="!!busy"
                :aria-label="'删除 ' + providerName(provider)" title="删除提供商" @click="deleteProvider(provider)"><WebIcon name="trash" /></button>
            </div>
          </div>
          <ul class="provider-models" aria-label="模型">
            <li v-for="model in provider.models" :key="model.id">
              <span :title="model.model" :class="{ 'model-default': model.default && provider.models.length > 1 }">{{ modelName(model) }}</span>
            </li>
          </ul>
        </li>
      </ul>
      <p v-else-if="loaded" class="management-muted">还没有提供商。</p>
      <button v-if="!loaded && error" type="button" class="secondary provider-retry" :disabled="!!busy" @click="reload">重新读取</button>
      <CodexConnection :connection="connection" @updated="emit('updated')" />
    </template>

    <form v-else class="provider-form" @submit.prevent="save" @invalid.capture="revealInvalid">
      <div class="provider-head">
        <div class="provider-name">
          <button type="button" class="text-button provider-icon" :disabled="!!busy" aria-label="返回提供商" title="返回提供商"
            @click="back"><WebIcon name="left" /></button>
          <h3 id="web-settings-page-title" ref="formHeading" tabindex="-1">{{ original ? '编辑提供商' : '添加提供商' }}</h3>
        </div>
      </div>
      <fieldset :disabled="!!busy" class="provider-fields">
        <label>名称<input v-model="form.name" placeholder="例如 DeepSeek"></label>
        <label>协议<select v-model="form.protocol"><option v-for="(label, protocol) in protocols" :key="protocol" :value="protocol">{{ label }}</option></select></label>
        <label class="provider-wide">API Key<input ref="key" type="password" autocomplete="new-password" @input="noteKey"
          :placeholder="original?.api_key_configured ? '已配置，留空保留' : '依接口要求填写'"></label>
        <label class="provider-wide">接口地址<input v-model="form.base_url" type="url" placeholder="https://api.example.com/v1" required spellcheck="false"></label>
      </fieldset>

      <section class="provider-section" aria-label="模型">
        <div class="provider-head">
          <h4>模型</h4>
          <div class="provider-actions">
            <button ref="discoverButton" type="button" class="text-button" :aria-expanded="showDiscovery"
              :disabled="!!busy || !form.base_url.trim()" @click="probe('discover')">获取模型列表</button>
            <button type="button" class="secondary" :disabled="!!busy" @click="addModel()"><WebIcon name="add" />手动添加</button>
          </div>
        </div>
        <div v-if="showDiscovery" class="provider-discovery">
          <div class="provider-head">
            <input v-if="discovered.length" ref="discoverySearch" v-model="discoveryQuery" type="search" aria-label="筛选发现的模型" placeholder="筛选模型">
            <span v-else class="management-muted">接口未返回模型，可以手动添加。</span>
            <button type="button" class="text-button" @click="closeDiscovery">收起</button>
          </div>
          <ul v-if="discoveryResults.length" class="discovered-models" aria-label="发现的模型">
            <li v-for="model in discoveryResults" :key="model">
              <button type="button" class="text-button" :disabled="!!busy || addedModels.has(model)" @click="addModel(model)">
                <span>{{ model }}</span><small>{{ addedModels.has(model) ? '已添加' : '添加' }}</small>
              </button>
            </li>
          </ul>
          <p v-else-if="discovered.length" class="management-muted" role="status">没有匹配的模型。</p>
        </div>
        <datalist id="discovered-models"><option v-for="model in discovered" :key="model" :value="model" /></datalist>
        <div ref="rowList" class="provider-model-rows">
          <fieldset v-for="(row, index) in form.models" :key="row.key" class="provider-model-row" :disabled="!!busy"
            :aria-label="modelName(row) || `模型 ${index + 1}`">
            <label class="model-display"><span>菜单显示名</span><input v-model="row.name" placeholder="同请求模型"></label>
            <label class="model-request"><span>请求模型</span><input v-model="row.model" list="discovered-models" required spellcheck="false"></label>
            <label class="model-capacity"><span>上下文窗口</span><input v-model.number="row.context_window" type="number" min="1" step="1" placeholder="默认"></label>
            <div class="model-effort">
              <span>推理强度</span>
              <WebEfforts v-model:options="row.reasoning_efforts" v-model:default-effort="row.reasoning_effort" :protocol="form.protocol" :disabled="!!busy" />
            </div>
            <button type="button" class="text-button provider-icon model-remove" :disabled="form.models.length === 1"
              :aria-label="`移除 ${modelName(row) || `模型 ${index + 1}`}`" title="移除模型" @click="removeModel(index)"><WebIcon name="trash" /></button>
          </fieldset>
        </div>
      </section>

      <details class="provider-advanced">
        <summary><WebIcon name="right" />高级设置</summary>
        <fieldset class="provider-fields" :disabled="!!busy">
          <label class="provider-wide">凭据环境变量<input v-model="form.api_key_env" spellcheck="false" placeholder="可选"></label>
          <label v-if="original?.api_key_stored" class="provider-wide provider-check">
            <input v-model="clearKey" type="checkbox" :disabled="keyEntered" @change="resetDiscovery">清除已保存的 API Key
          </label>
        </fieldset>
        <details v-for="(row, index) in form.models" :key="row.key" class="provider-advanced-model" :open="form.models.length === 1 || undefined">
          <summary><WebIcon name="right" />{{ modelName(row) || `模型 ${index + 1}` }}</summary>
          <fieldset class="provider-fields" :disabled="!!busy">
            <label>配置编号<input v-model="row.id" :readonly="row.saved" spellcheck="false"></label>
            <label>单次生成上限（含思考）<input v-model.number="row.max_tokens" type="number" min="1" step="1"
              :placeholder="form.protocol === 'anthropic' ? '4096 + 手动思考预算' : '服务端默认'"
              title="已设置全局上限时，留空沿用全局上限。两处设置同时生效时取较小值。"></label>
            <label>请求超时（秒）<input v-model.number="row.timeout_seconds" type="number" min="0.01" max="3600" step="any" placeholder="沿用默认"></label>
            <label>思考模式<select v-model="row.thinking_mode">
              <option value="auto">自动</option>
              <option :value="row.thinking_mode === 'disabled' ? 'disabled' : 'off'">关闭</option>
              <option :value="row.thinking_mode === 'enabled' ? 'enabled' : 'on'">开启</option>
              <option v-if="form.protocol === 'anthropic' || row.thinking_mode === 'adaptive'" value="adaptive">自适应</option>
            </select></label>
            <label v-if="form.protocol === 'anthropic' || row.thinking_budget !== ''">思考预算<input v-model.number="row.thinking_budget" type="number" min="1" step="1" placeholder="沿用默认"></label>
            <label class="provider-check"><input v-model="row.streaming" type="checkbox">流式响应</label>
          </fieldset>
        </details>
      </details>
      <div class="provider-actions provider-footer">
        <button type="button" class="secondary" title="使用当前列表中的第一个已填写模型测试连接"
          :disabled="!!busy || !form.base_url.trim() || !form.models.some(row => row.model.trim())" @click="probe('test')">测试连接</button>
        <button type="submit" class="send" :disabled="!!busy" aria-label="保存提供商">保存</button>
      </div>
    </form>
    <p v-if="busy || notice" class="management-muted" role="status">{{ busy || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </div>
</template>

<style scoped>
.provider-settings { container: provider / inline-size; min-width: 0; }
.provider-head, .provider-name, .provider-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: .28rem .5rem; min-width: 0;
}
.provider-head { justify-content: space-between; }
.provider-name strong { min-width: 0; overflow-wrap: anywhere; font-weight: 560; }
.provider-head #web-settings-page-title { font-size: 1.08rem; font-weight: 580; }
.provider-head #web-settings-page-title:focus { outline: none; }
.provider-head .provider-name small { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }
.provider-actions button, .provider-head > .secondary { display: inline-flex; align-items: center; gap: .26rem; }
.provider-actions .web-icon, .provider-head .web-icon { width: .97rem; height: .97rem; }
.provider-settings .provider-icon {
  display: inline-grid; place-items: center; width: 1.85rem; min-height: 1.9rem;
  padding: 0; border: none; color: var(--muted); background: transparent;
}
.provider-settings .provider-icon:hover:enabled { color: var(--ink); background: var(--wash); }
.provider-settings :is(.provider-delete, .model-remove):hover:enabled { color: var(--error); }
.provider-head > .provider-name .provider-icon { margin-inline-start: -.45rem; }
.default-model { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
.provider-settings .default-model select { max-width: min(68%, 17rem); }
.provider-item { min-width: 0; padding: .74rem 0 .92rem; border-block-start: 1px solid var(--line); }
.provider-item .provider-head { gap: .28rem; flex-wrap: nowrap; }
.provider-item .provider-actions { flex: none; gap: .18rem; }
.provider-settings .provider-models {
  display: flex; flex-wrap: wrap; gap: .1rem .55rem; margin: .16rem 0 0; padding: 0; list-style: none;
}
.provider-models li { max-width: 100%; min-width: 0; overflow-wrap: anywhere; color: var(--muted); font-size: .83rem; }
.provider-models li + li::before { content: '·'; margin-inline-end: .55rem; color: var(--quiet); }
.provider-models .model-default { color: var(--control); }
.provider-retry { justify-self: start; }
.provider-form { display: grid; gap: .95rem; min-width: 0; }
.provider-fields, .provider-model-row { display: grid; min-width: 0; gap: .45rem .6rem; }
.provider-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.provider-wide { grid-column: 1 / -1; }
.provider-fields label, .provider-model-row label { min-width: 0; }
.provider-fields > label, .provider-model-row > label, .model-effort { display: grid; gap: .22rem; }
.provider-fields > label, .model-effort, .provider-model-row > label { font-size: .84rem; color: var(--control); }
.provider-fields > .provider-check { display: inline-flex; align-items: center; gap: .38rem; }
.provider-check input { margin: 0; }
.provider-section { display: grid; gap: .42rem; padding-top: .85rem; border-block-start: 1px solid var(--line); min-width: 0; }
.provider-model-rows { display: grid; gap: .52rem; min-width: 0; }
.provider-model-row {
  grid-template-columns: minmax(0, 1.07fr) minmax(0, 1.24fr) minmax(0, .81fr) minmax(0, 1.14fr) 1.85rem;
  align-items: end; gap: .45rem;
}
.provider-model-row > label, .model-effort { min-width: 0; }
.provider-model-row > label > span, .model-effort > span { color: var(--muted); }
.provider-model-row .model-remove { min-height: 2.05rem; }
.provider-model-row .model-remove svg { width: 1rem; height: 1rem; }
.model-capacity input { appearance: textfield; }
.model-capacity input::-webkit-inner-spin-button { appearance: none; }
.provider-discovery { padding: .45rem .55rem; background: var(--subtle); border-radius: var(--control-radius); }
.provider-discovery .provider-head { flex-wrap: nowrap; }
.provider-discovery .provider-head input { flex: 1; }
.provider-discovery .provider-head button { flex: none; }
.provider-discovery .discovered-models { list-style: none; margin: .28rem 0 0; padding: 0; max-height: 11rem; overflow: auto; }
.discovered-models li + li { border-block-start: 1px solid var(--line); }
.discovered-models button { width: 100%; display: flex; align-items: baseline; justify-content: space-between; gap: .45rem; text-align: start; }
.discovered-models button small { flex: none; }
.discovered-models button span { overflow-wrap: anywhere; }
.provider-advanced { padding-block: .25rem 0; min-width: 0; }
.provider-advanced summary { display: flex; align-items: center; gap: .38rem; width: fit-content; cursor: pointer; color: var(--control); font-size: .85rem; list-style: none; }
.provider-advanced summary::-webkit-details-marker { display: none; }
.provider-advanced summary svg { width: .94rem; height: .94rem; color: var(--muted); }
.provider-advanced[open] > summary svg, .provider-advanced-model[open] > summary svg { transform: rotate(90deg); }
.provider-advanced[open] > summary, .provider-advanced-model[open] > summary { margin-bottom: .45rem; }
.provider-advanced-model { margin-top: .5rem; padding-top: .45rem; border-block-start: 1px solid var(--line); }
.provider-footer { justify-content: flex-end; padding-top: .65rem; border-block-start: 1px solid var(--line); }
.provider-footer button { justify-content: center; min-width: 4rem; }
@container provider (min-width: 32rem) {
  .provider-model-row + .provider-model-row > :is(label, .model-effort) > span {
    position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%);
  }
}
@container provider (max-width: 31.999rem) {
  .provider-model-row { grid-template-columns: minmax(0, 1fr) minmax(0, 1.1fr) 1.85rem; }
  .provider-model-row + .provider-model-row { padding-block-start: .62rem; border-block-start: 1px solid var(--line); }
  .model-remove { grid-column: 3; grid-row: 1; }
}
@container provider (max-width: 19rem) {
  .provider-fields { grid-template-columns: minmax(0, 1fr); }
  .provider-model-row { grid-template-columns: minmax(0, 1fr) 1.85rem; }
  .model-remove { grid-column: 2; }
  .model-request, .model-capacity, .model-effort { grid-column: 1 / -1; }
  .model-effort :deep(.effort-controls) { width: 100%; }
}
</style>
