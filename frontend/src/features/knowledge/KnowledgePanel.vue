<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { copy } from '../../platform/context-menu';
import { desktop } from '../../platform/desktop';
import { isAbsolutePath } from '../intake/intake';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';
import { memoryPath, officialStatus, sourceLabels, stateLabels, type MemoryCard, type Mount,
  type OfficialSearchResult, type OfficialSource, type OfficialSourcePage, type SearchHit } from './knowledge';
import '../models/management.css';

const props = defineProps<{ connection: Connection; projectId?: string; web?: boolean; revision?: number }>();
const emit = defineEmits<{ openTask: [ticketId: string, evidenceId?: string, candidateId?: string] }>();
const tab = ref<'memory' | 'sources'>('memory');
const cards = ref<MemoryCard[]>([]);
const selected = ref<MemoryCard>();
const history = ref<MemoryCard[]>([]);
const old = ref<MemoryCard>();
const form = ref({ title: '', body: '', scope: 'workspace', anchors: '' });
let savedForm = JSON.stringify(form.value);
const editor = ref(false);
const query = ref('');
const status = ref('');
const saving = ref(false);
const error = ref('');
const notice = ref('');
const conflict = ref<number>();
const importer = ref<HTMLInputElement>();
const mounts = ref<Mount[]>([]);
const mount = ref({ type: 'local', name: '', source: '', reference: '' });
let savedMount = JSON.stringify(mount.value);
const sourceQuery = ref('');
const results = ref<SearchHit[]>([]);
const sourceRead = ref<{ path: string; content: string; start_line: number; end_line: number; total_lines: number }>();
const officialQuery = ref('');
const cannVersion = ref('');
const officialResults = ref<OfficialSource[]>([]);
const officialRead = ref<OfficialSourcePage>();
let active: AbortController | undefined;
let refreshNeeded = false;

async function run(label: string, operation: (signal: AbortSignal) => Promise<void>, writing = false) {
  active?.abort();
  const controller = active = new AbortController();
  status.value = label;
  saving.value = writing;
  error.value = notice.value = '';
  try { await operation(controller.signal); }
  catch (cause) {
    if (controller.signal.aborted) return;
    if (cause instanceof WorkspaceError && cause.status === 409 && typeof cause.details.current_version === 'number') {
      conflict.value = cause.details.current_version;
      error.value = `经验卡已有版本 ${conflict.value}。草稿已保留，可重新读取后核对。`;
    } else error.value = messageFor(cause);
  } finally {
    if (active === controller) {
      status.value = '';
      saving.value = false;
    }
  }
}

function memoryDraftChanged() {
  return editor.value && JSON.stringify(form.value) !== savedForm;
}

function hasUnsavedChanges() {
  return memoryDraftChanged() || JSON.stringify(mount.value) !== savedMount;
}

function mayReplaceMemoryDraft() {
  return !props.web || confirmDiscard(memoryDraftChanged());
}

async function loadCards(signal: AbortSignal) {
  const params = new URLSearchParams({ q: query.value });
  const result = await request<{ cards: MemoryCard[] }>('/memory?' + params, props.connection, undefined, { signal });
  signal.throwIfAborted();
  cards.value = result.cards;
}

async function loadSources(signal: AbortSignal) {
  const data = await request<{ mounts: Mount[] }>('/knowledge/mounts', props.connection, undefined, { signal });
  signal.throwIfAborted();
  mounts.value = data.mounts;
}

function refreshWhenIdle() {
  if (!refreshNeeded || status.value) return;
  refreshNeeded = false;
  void run('正在更新资料与记忆…', async signal => {
    await Promise.all([loadCards(signal), loadSources(signal)]);
    const card = selected.value;
    if (!card || memoryDraftChanged()) return;
    const listed = cards.value.find(item => item.id === card.id);
    if (listed?.version === card.version) return;
    const latest = await request<MemoryCard>(memoryPath(card.id), props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (selected.value?.id === card.id && latest.version !== card.version && !memoryDraftChanged()) fill(latest);
  });
}
watch(() => props.revision, () => { refreshNeeded = true; refreshWhenIdle(); });
watch(status, refreshWhenIdle);

function openTab(target: 'memory' | 'sources') {
  if (props.web && saving.value) return;
  tab.value = target;
  void run(target === 'memory' ? '正在读取经验卡…' : '正在读取资料来源…', target === 'memory' ? loadCards : loadSources);
}
watch(() => props.connection, (connection, previous) => {
  if (props.web && sameWorkspace(connection, previous)) {
    refreshNeeded = true;
    refreshWhenIdle();
    return;
  }
  refreshNeeded = false;
  cards.value = [];
  mounts.value = [];
  officialResults.value = [];
  officialRead.value = undefined;
  selected.value = old.value = undefined;
  history.value = [];
  editor.value = false;
  conflict.value = undefined;
  openTab('memory');
}, { immediate: true });
onBeforeUnmount(() => active?.abort());

function fill(card?: MemoryCard) {
  selected.value = card;
  history.value = [];
  old.value = undefined;
  conflict.value = undefined;
  form.value = card ? { title: card.title, body: card.body, scope: card.scope, anchors: card.anchors.join('\n') }
    : { title: '', body: '', scope: 'workspace', anchors: '' };
  savedForm = JSON.stringify(form.value);
  editor.value = true;
}

function select(id: string) {
  if (!mayReplaceMemoryDraft()) return;
  void run('正在读取经验原文…', async signal => {
    fill(await request<MemoryCard>(memoryPath(id), props.connection, undefined, { signal }));
  });
}

function save() {
  const card = selected.value;
  const data = { title: form.value.title, body: form.value.body,
    anchors: form.value.anchors.split('\n').map(item => item.trim()).filter(Boolean) };
  void run('正在保存经验…', async signal => {
    const saved = card
      ? await request<MemoryCard>(memoryPath(card.id), props.connection,
        { ...data, expected_version: card.version }, { method: 'PUT', signal })
      : await request<MemoryCard>('/memory', props.connection, { ...data, scope: form.value.scope }, { signal });
    fill(saved);
    await loadCards(signal);
    notice.value = `已保存版本 ${saved.version}。`;
  }, true);
}

function update(fields: Partial<MemoryCard>) {
  const card = selected.value;
  if (!card || !mayReplaceMemoryDraft()) return;
  void run('正在更新经验状态…', async signal => {
    fill(await request<MemoryCard>(memoryPath(card.id), props.connection, {
      ...fields, expected_version: card.version,
    }, { method: 'PUT', signal }));
    await loadCards(signal);
  }, true);
}

function deleteCard() {
  const card = selected.value;
  if (!card || !mayReplaceMemoryDraft()) return;
  void run('正在创建删除版本…', async signal => {
    await request(memoryPath(card.id), props.connection, { expected_version: card.version }, { method: 'DELETE', signal });
    fill(await request<MemoryCard>(memoryPath(card.id), props.connection, undefined, { signal }));
    await loadCards(signal);
    notice.value = '经验卡已删除，历史版本仍可恢复。';
  }, true);
}

function versions() {
  const card = selected.value;
  if (!card) return;
  void run('正在读取历史版本…', async signal => {
    history.value = (await request<{ versions: MemoryCard[] }>(memoryPath(card.id) + '/versions',
      props.connection, undefined, { signal })).versions;
  });
}

function restore(revision: MemoryCard) {
  const card = selected.value;
  if (!card || card.id !== revision.id || !mayReplaceMemoryDraft()) return;
  void run('正在恢复历史内容…', async signal => {
    const next = await request<MemoryCard>(memoryPath(card.id) + '/restore', props.connection,
      { target_version: revision.version, expected_version: card.version }, { signal });
    fill(next);
    await loadCards(signal);
    notice.value = `已从版本 ${revision.version} 恢复，新版本为 ${next.version}。`;
  }, true);
}

function exportMemory(format: 'json' | 'markdown') {
  void run('正在导出经验…', async signal => {
    const connection = props.connection;
    const response = await fetch(connection.origin + '/api/memory/export?format=' + format, {
      headers: { 'X-Workspace-Token': connection.token }, cache: 'no-store', redirect: 'error', signal,
    });
    if (!response.ok) throw new Error(`导出失败（HTTP ${response.status}）。`);
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download = format === 'json' ? 'AscendFIRst-经验.json' : 'AscendFIRst-经验.md';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notice.value = '经验已导出。';
  });
}

function importMemory(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  if (!file) return;
  void run('正在导入资料…', async signal => {
    const text = await file.text();
    signal.throwIfAborted();
    await request('/memory/import', props.connection, { format: /\.md$/i.test(file.name) ? 'markdown' : 'json', text }, { signal });
    await loadCards(signal);
    notice.value = '已导入为外部资料。';
  }, true);
}

function mountSource() {
  const item = { ...mount.value };
  if (item.type === 'local' && !isAbsolutePath(item.source)) {
    error.value = '请输入工作台所在设备上的资料目录绝对路径。';
    return;
  }
  saveMount(item, true);
}

function saveMount(item: typeof mount.value, editing = false) {
  void run(item.type === 'git' ? '正在同步 Git 资料…' : '正在挂载资料…', async signal => {
    if (item.type === 'git') await request('/knowledge/sync', props.connection,
      { name: item.name.trim(), url: item.source.trim(), ref: item.reference.trim() || null }, { signal, timeout: 120000 });
    else await request('/knowledge/mounts', props.connection,
      { path: item.source.trim(), name: item.name.trim() || null }, { signal, timeout: 120000 });
    if (editing) savedMount = JSON.stringify(item);
    await loadSources(signal);
  }, true);
}

function refreshSource(item: Mount) {
  const input = { type: 'git', name: item.name, source: item.source_location, reference: item.requested_ref ?? '' };
  if (props.web) saveMount(input);
  else {
    mount.value = input;
    mountSource();
  }
}
function unmount(item: Mount) {
  void run('正在移除资料挂载…', async signal => {
    await request('/knowledge/mounts/' + encodeURIComponent(item.id), props.connection, undefined, { method: 'DELETE', signal });
    await loadSources(signal);
  }, true);
}
function searchSources() {
  if (!sourceQuery.value.trim()) { results.value = []; return; }
  void run('正在查找资料…', async signal => {
    const query = new URLSearchParams({ q: sourceQuery.value });
    results.value = (await request<{ results: SearchHit[] }>('/knowledge/search?' + query,
      props.connection, undefined, { signal })).results;
  });
}
function readSource(hit: SearchHit) {
  const query = new URLSearchParams({ path: hit.path, start_line: String(Math.max(1, hit.line - 8)), end_line: String(hit.line + 8) });
  void run('正在读取资料原文…', async signal => {
    sourceRead.value = await request<NonNullable<typeof sourceRead.value>>('/knowledge/read?' + query, props.connection, undefined, { signal });
  });
}
function searchOfficial() {
  const query = officialQuery.value.trim();
  if (!query) return;
  officialRead.value = undefined;
  officialResults.value = [];
  void run('正在核对官方文档目录…', async signal => {
    const found = await request<OfficialSearchResult>('/knowledge/official/search', props.connection,
      { query, project_id: props.projectId, cann_version: cannVersion.value.trim() || undefined }, { signal, timeout: 55_000 });
    officialResults.value = found.results;
    const warning = officialStatus[found.status];
    const conflicts = Object.values(found.target_evidence.version_conflicts);
    notice.value = [warning, conflicts.length
      ? `使用工程目标 ${found.target_evidence.cann_version}，另有版本 ${[...new Set(conflicts)].join('、')}。` : ''].filter(Boolean).join(' ');
  });
}
function savedOfficial() {
  officialRead.value = undefined;
  void run('正在读取已保存的官方资料…', async signal => {
    const query = new URLSearchParams({ q: officialQuery.value.trim() });
    const saved = await request<{ results: OfficialSource[] }>('/knowledge/official/history?' + query,
      props.connection, undefined, { signal });
    officialResults.value = saved.results;
    if (!saved.results.length) notice.value = '暂无匹配的已保存原文。';
  });
}
function openOfficial(reference: string, start = 1) {
  const query = new URLSearchParams({ reference, start_line: String(start) });
  void run('正在读取已保存的官方原文…', async signal => {
    const page = await request<OfficialSourcePage>('/knowledge/official/read?' + query, props.connection, undefined, { signal });
    const current = officialRead.value;
    if (start > 1 && current?.reference === reference) page.content = current.content + '\n' + page.content;
    officialRead.value = page;
  });
}
function copyOfficialUrl(event: MouseEvent) {
  const page = officialRead.value;
  if (!page || !(event.currentTarget instanceof Element)) return;
  void copy(page.source_url, event.currentTarget).then(() => { notice.value = '已复制官方原文地址。'; })
    .catch(cause => { error.value = messageFor(cause); });
}
defineExpose({ hasUnsavedChanges, isSaving: () => saving.value });
</script>

<template>
  <div class="management">
    <div class="management-actions" aria-label="知识管理">
      <button class="secondary" type="button" :aria-pressed="tab === 'memory'" @click="openTab('memory')">长期记忆</button>
      <button class="secondary" type="button" :aria-pressed="tab === 'sources'" @click="openTab('sources')">外部资料来源</button>
    </div>
    <p v-if="status || notice" role="status">{{ status || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <template v-if="tab === 'memory'">
      <section class="management-card">
        <form class="management-stack" @submit.prevent="run('正在查找经验…', loadCards)">
          <label>搜索经验<input v-model="query" type="search"></label>
          <div class="management-actions"><button class="secondary" :disabled="!!status">搜索</button>
            <button class="text-button" type="button" :disabled="!!status" @click="mayReplaceMemoryDraft() && fill()">新建</button>
            <button class="text-button" type="button" :disabled="!!status" @click="importer?.click()">导入</button>
            <button class="text-button" type="button" :disabled="!!status" @click="exportMemory('json')">导出 JSON</button>
            <button class="text-button" type="button" :disabled="!!status" @click="exportMemory('markdown')">导出 Markdown</button>
            <input ref="importer" hidden type="file" accept=".json,.md" @change="importMemory">
          </div>
        </form>
        <p v-if="!cards.length && !status" class="management-muted">没有符合条件的经验卡。</p>
        <ul v-else class="management-list"><li v-for="card in cards" :key="card.id">
          <button class="text-button" type="button" :disabled="!!status" @click="select(card.id)">{{ card.title }}</button>
          <span class="management-muted"> · {{ stateLabels[card.state] }} · v{{ card.version }}{{ card.pinned ? ' · 置顶' : '' }}</span>
        </li></ul>
      </section>
      <section v-if="editor" class="management-card">
        <h3>{{ selected ? selected.title : '新建经验卡' }}</h3>
        <p v-if="selected" class="management-meta">
          v{{ selected.version }} · {{ stateLabels[selected.state] }} · {{ sourceLabels[selected.source] || selected.source }}
          <span v-if="selected.evidence_status === 'unverifiable'"> · 出处不可复核</span>
        </p>
        <form class="management-stack" @submit.prevent="save">
          <fieldset class="management-stack" :disabled="!!status || selected?.state === 'deleted'">
            <label>标题<input v-model="form.title" required></label>
            <label>正文<textarea v-model="form.body" rows="6" required></textarea></label>
            <label>锚点，每行一个<textarea v-model="form.anchors" rows="2"></textarea></label>
            <label v-if="!selected">作用域<input v-model="form.scope" required></label>
          </fieldset>
          <div class="management-actions">
            <button v-if="selected?.state !== 'deleted'" class="secondary" :disabled="!!status || conflict !== undefined">保存版本</button>
            <button v-if="selected && conflict !== undefined" class="secondary" type="button" @click="select(selected.id)">重新读取当前版本</button>
            <template v-if="selected && selected.state !== 'deleted'">
              <button type="button" class="text-button" :disabled="!!status" @click="update({ state: selected.state === 'active' ? 'disabled' : 'active' })">
                {{ selected.state === 'active' ? '停用' : '启用' }}</button>
              <button v-if="!selected.confirmed" type="button" class="text-button" :disabled="!!status" @click="update({ confirmed: true })">确认内容</button>
              <button v-else type="button" class="text-button" :disabled="!!status" @click="update({ pinned: !selected.pinned })">{{ selected.pinned ? '取消置顶' : '置顶' }}</button>
              <button type="button" class="text-button" :disabled="!!status" @click="deleteCard">删除</button>
            </template>
            <button v-if="selected" type="button" class="text-button" :disabled="!!status" @click="versions">查看历史版本</button>
          </div>
        </form>
        <details v-if="selected?.evidence_refs?.length" class="management-details">
          <summary>证据出处</summary>
          <ul><li v-for="cite in selected.evidence_refs" :key="cite.ref + '/' + cite.relation">
            {{ cite.relation }} · <code>{{ cite.ref }}</code><br><code>SHA-256 {{ cite.hash }}</code>
            <button v-if="isWorkspaceId(selected.ticket_id)" type="button" class="text-button"
              @click="emit('openTask', selected.ticket_id!, isWorkspaceId(cite.ref) ? 'run-' + cite.ref : undefined)">打开来源工单</button>
          </li></ul>
        </details>
        <section v-if="history.length" class="management-card"><h4>历史版本</h4>
          <ul class="management-list"><li v-for="revision in history" :key="revision.version">
            <button class="text-button" type="button" @click="old = revision">v{{ revision.version }} · {{ stateLabels[revision.state] }}</button>
          </li></ul>
          <template v-if="old"><pre>{{ old.body }}</pre>
            <button v-if="old.state !== 'deleted' && old.version !== selected?.version" class="secondary" type="button" :disabled="!!status" @click="restore(old)">从此版本恢复</button>
          </template>
        </section>
      </section>
    </template>
    <template v-else>
      <form class="management-card" @submit.prevent="searchOfficial">
        <h3>查官方文档</h3>
        <div class="management-fields">
          <label>Ascend C API 或主题<input v-model="officialQuery" type="search" maxlength="96" required></label>
          <label>CANN 版本<input v-model="cannVersion" :required="!projectId" placeholder="例如 9.0.0"></label>
        </div>
        <div class="management-actions">
          <button class="secondary" :disabled="!!status">查官网</button>
          <button class="text-button" type="button" :disabled="!!status" @click="savedOfficial">查看已保存的原文</button>
        </div>
      </form>
      <ul v-if="officialResults.length" class="management-list">
        <li v-for="hit in officialResults" :key="hit.reference" class="management-card">
          <button class="text-button" type="button" :disabled="!!status" @click="openOfficial(hit.reference)">{{ hit.title }}</button>
          <small>{{ hit.document_version ?? `版本通道 ${hit.version_channel}，页面未注明准确版本` }}</small>
          <small v-if="hit.version_relation === 'different'">与工单版本不同</small>
        </li>
      </ul>
      <section v-if="officialRead" class="management-card">
        <h3>{{ officialRead.title }}</h3>
        <p>{{ officialRead.document_version ?? `版本通道 ${officialRead.version_channel}，页面未注明准确版本` }}</p>
        <a v-if="!desktop.available" :href="officialRead.source_url" target="_blank" rel="noreferrer noopener">官方来源</a>
        <button v-else class="text-button" type="button" @click="copyOfficialUrl">复制官方原文地址</button>
        <small>原文 SHA-256 <code>{{ officialRead.source_sha256 }}</code></small>
        <details v-if="officialRead.product_scope.length">
          <summary>原文所列产品范围</summary>
          <ul><li v-for="range in officialRead.product_scope" :key="range">{{ range }}</li></ul>
        </details>
        <pre>{{ officialRead.content }}</pre>
        <button v-if="officialRead.next_line !== null" class="text-button" type="button" :disabled="!!status"
          @click="openOfficial(officialRead.reference, officialRead.next_line ?? 1)">继续阅读原文</button>
      </section>
      <form class="management-card" @submit.prevent="mountSource">
        <h3>挂载外部资料</h3>
        <fieldset class="management-fields" :disabled="web && saving">
          <label>来源类型<select v-model="mount.type"><option value="local">本地目录</option><option value="git">Git 仓库</option></select></label>
          <label>名称<input v-model="mount.name" :required="mount.type === 'git'"></label>
          <label>{{ mount.type === 'git' ? 'Git 仓库地址' : '目录绝对路径' }}<input v-model="mount.source" required></label>
          <label v-if="mount.type === 'git'">分支、标签或修订<input v-model="mount.reference"></label>
        </fieldset>
        <div class="management-actions">
          <button class="secondary" :disabled="!!status">{{ mount.type === 'git' ? '同步并挂载' : '挂载本地目录' }}</button>
        </div>
      </form>
      <ul class="management-list"><li v-for="item in mounts" :key="item.id" class="management-card">
        <strong>{{ item.name }}</strong><code>{{ item.source_location }}</code>
        <small v-if="item.resolved_revision">固定修订 {{ item.resolved_revision }}</small>
        <div class="management-actions">
          <button v-if="item.source_type === 'git'" type="button" class="secondary" :disabled="!!status" @click="refreshSource(item)">同步修订</button>
          <button type="button" class="text-button" :disabled="!!status" @click="unmount(item)">移除挂载</button>
        </div>
      </li></ul>
      <form class="management-card" @submit.prevent="searchSources">
        <label class="management-stack">搜索资料原文<input v-model="sourceQuery" type="search" required></label>
        <button class="secondary" :disabled="!!status">搜索</button>
      </form>
      <ul v-if="results.length" class="management-list"><li v-for="hit in results" :key="hit.path + ':' + hit.line" class="management-card">
        <button class="text-button" type="button" :disabled="!!status" @click="readSource(hit)">{{ hit.path }} · 第 {{ hit.line }} 行</button>
        <p>{{ hit.text }}</p>
      </li></ul>
      <section v-if="sourceRead" class="management-card"><h3>{{ sourceRead.path }}</h3><pre>{{ sourceRead.content }}</pre></section>
    </template>
  </div>
</template>
