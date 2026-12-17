<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { copy } from '../../platform/context-menu';
import { desktop } from '../../platform/desktop';
import { isAbsolutePath, type RegisteredProject } from '../intake/intake';
import { confirmDiscard, sameWorkspace } from '../settings/unsaved';
import AgreementList from './AgreementList.vue';
import MemoryReferences from './MemoryReferences.vue';
import { agreementApplies, agreementScope, agreementSource, agreementStateLabels,
  memoryPath, officialAttemptLabel, officialQueryLabel, officialSourceLabel, officialSourceUrl, officialStatus,
  sourceLabels, stateLabels, type MemoryCard, type MemoryScopeOption, type Mount,
  type OfficialSearchResult, type OfficialSource, type OfficialSourcePage, type SearchHit } from './knowledge';
import '../models/management.css';

const props = defineProps<{ connection: Connection; projectId?: string; ticketId?: string; web?: boolean; revision?: number }>();
const emit = defineEmits<{ openTask: [ticketId: string, evidenceId?: string, candidateId?: string] }>();
const tab = ref<'memory' | 'sources'>('memory');
const cards = ref<MemoryCard[]>([]);
const agreements = ref<MemoryCard[]>([]);
const projects = ref<MemoryScopeOption[]>([]);
const targets = ref<MemoryScopeOption[]>([]);
const projectScope = ref('');
const scopeError = ref('');
const localMemoryRevision = ref(0);
const experienceCards = computed(() => props.web ? cards.value.filter(card => !card.preference) : cards.value);
const selected = ref<MemoryCard>();
const selectedAgreement = computed(() => props.web ? selected.value?.preference : undefined);
const history = ref<MemoryCard[]>([]);
const old = ref<MemoryCard>();
const form = ref({ title: '', body: '', scope: 'workspace', anchors: '' });
let savedForm = JSON.stringify(form.value);
const editor = ref(false);
const editorHeading = ref<HTMLElement>();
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
const officialView = ref<{ ticketId?: string; results: OfficialSource[]; search?: OfficialSearchResult }>();
const officialRead = ref<OfficialSourcePage>();
const officialUrl = computed(() => officialRead.value && officialSourceUrl(officialRead.value));
const sourceProjectId = computed(() => props.web ? projectScope.value : props.projectId);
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
      error.value = `${selectedAgreement.value ? '约定' : '经验卡'}已有版本 ${conflict.value}。草稿已保留，可重新读取后核对。`;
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

async function loadCards(signal: AbortSignal, preferences = true) {
  const term = query.value.trim();
  const params = new URLSearchParams({ q: term });
  const connection = props.connection;
  const [result, unfiltered] = await Promise.all([
    request<{ cards: MemoryCard[] }>('/memory?' + params, connection, undefined, { signal }),
    props.web && preferences && term ? request<{ cards: MemoryCard[] }>('/memory', connection, undefined, { signal }) : undefined,
  ]);
  signal.throwIfAborted();
  cards.value = result.cards;
  if (props.web && preferences) agreements.value = (unfiltered ?? result).cards.filter(card => card.preference);
}

async function loadMemory(signal: AbortSignal) {
  await Promise.all([loadCards(signal), ...(props.web ? [loadScopeOptions(signal)] : [])]);
}

async function loadScopeOptions(signal: AbortSignal) {
  const connection = props.connection;
  const [registered, saved] = await Promise.allSettled([
    request<{ projects: RegisteredProject[] }>('/projects', connection, undefined, { signal }),
    request<{ targets: { target_id: string; name: string }[] }>('/environments', connection, undefined, { signal }),
  ]);
  signal.throwIfAborted();
  if (registered.status === 'fulfilled') {
    projects.value = registered.value.projects.filter(project => isWorkspaceId(project.id) && !project.archived);
    if (!projects.value.some(project => project.id === projectScope.value)) projectScope.value = '';
  }
  scopeError.value = registered.status === 'rejected' ? '暂时无法读取工程列表。' : '';
  if (saved.status === 'fulfilled') {
    targets.value = saved.value.targets.map(target => ({ id: target.target_id, name: target.name }));
  }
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
    await Promise.all([loadMemory(signal), loadSources(signal)]);
    const card = selected.value;
    if (!card || memoryDraftChanged()) return;
    const list = props.web && card.preference ? agreements.value : cards.value;
    const listed = list.find(item => item.id === card.id);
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
  void run(target === 'memory' ? '正在读取记忆…' : '正在读取资料来源…', target === 'memory' ? loadMemory : loadSources);
}
function syncScope() {
  projectScope.value = isWorkspaceId(props.projectId) ? props.projectId : '';
}
watch(() => props.projectId, syncScope);
watch(sourceProjectId, () => {
  results.value = [];
  sourceRead.value = undefined;
  officialView.value = undefined;
  officialRead.value = undefined;
});
watch(() => props.ticketId, () => {
  officialView.value = undefined;
  officialRead.value = undefined;
});
watch(() => props.connection, (connection, previous) => {
  if (props.web && sameWorkspace(connection, previous)) {
    refreshNeeded = true;
    refreshWhenIdle();
    return;
  }
  refreshNeeded = false;
  cards.value = [];
  agreements.value = [];
  projects.value = targets.value = [];
  scopeError.value = '';
  syncScope();
  mounts.value = [];
  officialView.value = undefined;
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
  void run('正在读取记忆原文…', async signal => {
    const card = await request<MemoryCard>(memoryPath(id), props.connection, undefined, { signal });
    signal.throwIfAborted();
    fill(card);
    if (props.web) {
      await nextTick();
      if (!signal.aborted) editorHeading.value?.focus();
    }
  });
}

function reviewConflict(card: MemoryCard) {
  const draft = { ...form.value };
  const changed = JSON.parse(savedForm) as typeof form.value;
  void run('正在核对最新版本…', async signal => {
    const latest = await request<MemoryCard>(memoryPath(card.id), props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (latest.state === 'deleted') {
      error.value = '这张卡片已被删除。当前草稿仍可复制，历史版本仍可查看。';
      return;
    }
    fill(latest);
    for (const key of ['title', 'body', 'anchors'] as const) {
      if (draft[key] !== changed[key]) form.value[key] = draft[key];
    }
    notice.value = `已读取版本 ${latest.version} 并保留修改。请核对后再保存。`;
  });
}

function changeScope(event: Event) {
  const input = event.target as HTMLSelectElement;
  const next = input.value;
  const previous = projectScope.value;
  const card = selected.value;
  const outside = card?.preference && card.scope !== 'workspace' && card.scope.replace(/^project:/, '') !== next;
  if (outside && !mayReplaceMemoryDraft()) {
    input.value = previous;
    return;
  }
  if (outside) {
    selected.value = undefined;
    editor.value = false;
  }
  projectScope.value = next;
}

function save() {
  const card = selected.value;
  const data = { title: form.value.title, body: form.value.body, ...(selectedAgreement.value ? {} : {
    anchors: form.value.anchors.split('\n').map(item => item.trim()).filter(Boolean),
  }) };
  void run(selectedAgreement.value ? '正在保存约定…' : '正在保存经验…', async signal => {
    const saved = card
      ? await request<MemoryCard>(memoryPath(card.id), props.connection,
        { ...data, expected_version: card.version }, { method: 'PUT', signal })
      : await request<MemoryCard>('/memory', props.connection, { ...data, scope: form.value.scope }, { signal });
    signal.throwIfAborted();
    fill(saved);
    localMemoryRevision.value++;
    await loadCards(signal);
    notice.value = `已保存版本 ${saved.version}。`;
  }, true);
}

function update(fields: Partial<MemoryCard>) {
  const card = selected.value;
  if (!card || !mayReplaceMemoryDraft()) return;
  void run(selectedAgreement.value ? '正在更新约定状态…' : '正在更新经验状态…', async signal => {
    const result = await request<MemoryCard>(memoryPath(card.id), props.connection, {
      ...fields, expected_version: card.version,
    }, { method: 'PUT', signal });
    signal.throwIfAborted();
    fill(result);
    localMemoryRevision.value++;
    await loadCards(signal);
    if (selectedAgreement.value) notice.value = fields.state === 'disabled' ? '已撤销此约定。' : '已重新启用此约定。';
  }, true);
}

function deleteCard() {
  const card = selected.value;
  if (!card || !mayReplaceMemoryDraft()) return;
  if (props.web && !window.confirm(`删除经验卡“${card.title}”？仍可从历史版本恢复。`)) return;
  void run('正在创建删除版本…', async signal => {
    await request(memoryPath(card.id), props.connection, { expected_version: card.version }, { method: 'DELETE', signal });
    fill(await request<MemoryCard>(memoryPath(card.id), props.connection, undefined, { signal }));
    localMemoryRevision.value++;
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
    localMemoryRevision.value++;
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
    localMemoryRevision.value++;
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
    if (editing) {
      mount.value = { type: item.type, name: '', source: '', reference: '' };
      savedMount = JSON.stringify(mount.value);
    }
    await loadSources(signal);
    notice.value = item.type === 'git' ? '已同步资料。' : '资料已挂载。';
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
  if (props.web && !window.confirm(`移除“${item.name}”的资料挂载？`)) return;
  void run('正在移除资料挂载…', async signal => {
    await request('/knowledge/mounts/' + encodeURIComponent(item.id), props.connection, undefined, { method: 'DELETE', signal });
    await loadSources(signal);
    notice.value = '资料挂载已移除。';
  }, true);
}
function searchSources() {
  if (!sourceQuery.value.trim()) { results.value = []; return; }
  sourceRead.value = undefined;
  void run('正在查找资料…', async signal => {
    const scope = sourceProjectId.value;
    const query = new URLSearchParams({ q: sourceQuery.value.trim() });
    if (props.web && scope) query.set('project_id', scope);
    const found = await request<{ results: SearchHit[] }>('/knowledge/search?' + query, props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (scope !== sourceProjectId.value) return;
    results.value = found.results;
    if (!results.value.length) notice.value = '没有找到匹配的资料。';
  });
}
function readSource(hit: SearchHit) {
  const query = new URLSearchParams({ path: hit.path, start_line: String(Math.max(1, hit.line - 8)), end_line: String(hit.line + 8) });
  const scope = sourceProjectId.value;
  if (props.web && scope) query.set('project_id', scope);
  void run('正在读取资料原文…', async signal => {
    const page = await request<NonNullable<typeof sourceRead.value>>('/knowledge/read?' + query, props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (scope === sourceProjectId.value) sourceRead.value = page;
  });
}
function searchOfficial() {
  const query = officialQuery.value.trim();
  if (!query) return;
  officialRead.value = undefined;
  officialView.value = undefined;
  const scope = sourceProjectId.value;
  const ticketId = props.ticketId;
  void run('正在检索昇腾资料…', async signal => {
    const found = await request<OfficialSearchResult>('/knowledge/official/search', props.connection,
      { query, project_id: scope || undefined, ticket_id: ticketId, cann_version: cannVersion.value.trim() || undefined },
      { signal, timeout: 55_000 });
    signal.throwIfAborted();
    if (scope === sourceProjectId.value && ticketId === props.ticketId)
      officialView.value = { ticketId, results: found.results, search: found };
  });
}
function savedOfficial() {
  officialView.value = undefined;
  officialRead.value = undefined;
  const ticketId = props.ticketId;
  const scope = sourceProjectId.value;
  void run('正在读取已保存的原文…', async signal => {
    const query = new URLSearchParams({ q: officialQuery.value.trim() });
    if (ticketId) query.set('ticket_id', ticketId);
    const saved = await request<{ results: OfficialSource[] }>('/knowledge/official/history?' + query,
      props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (scope === sourceProjectId.value && ticketId === props.ticketId)
      officialView.value = { ticketId, results: saved.results };
  });
}
function openOfficial(reference: string, start = 1) {
  const view = officialView.value;
  if (!view) return;
  const query = new URLSearchParams({ reference, start_line: String(start) });
  if (view.ticketId) query.set('ticket_id', view.ticketId);
  void run('正在读取原文…', async signal => {
    const page = await request<OfficialSourcePage>('/knowledge/official/read?' + query, props.connection, undefined, { signal });
    signal.throwIfAborted();
    if (officialView.value !== view) return;
    const current = officialRead.value;
    if (start > 1 && current?.reference === reference) page.content = current.content + '\n' + page.content;
    officialRead.value = page;
  });
}
function copyOfficialUrl(event: MouseEvent) {
  const url = officialUrl.value;
  if (!url || !(event.currentTarget instanceof Element)) return;
  void copy(url, event.currentTarget).then(() => { notice.value = '已复制原文地址。'; })
    .catch(cause => { error.value = messageFor(cause); });
}
defineExpose({ hasUnsavedChanges, isSaving: () => saving.value });
</script>

<template>
  <div class="management">
    <div class="management-actions" :class="{ 'web-settings-segment': web }" role="group" aria-label="知识管理">
      <button class="secondary" type="button" :disabled="saving" :aria-pressed="tab === 'memory'" @click="openTab('memory')">长期记忆</button>
      <button class="secondary" type="button" :disabled="saving" :aria-pressed="tab === 'sources'" @click="openTab('sources')">外部资料来源</button>
    </div>
    <p v-if="status || notice" role="status">{{ status || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <template v-if="tab === 'memory'">
      <template v-if="web">
        <AgreementList :cards="agreements" :projects="projects" :targets="targets" :project-id="projectScope"
          :selected-id="selectedAgreement ? selected?.id : undefined" :busy="!!status" :context-error="scopeError"
          @select="select" @scope="changeScope" />
        <MemoryReferences :connection="connection" :project-id="projectScope" :projects="projects"
          :revision="(revision ?? 0) + localMemoryRevision" :busy="!!status" @select="select" />
      </template>
      <section class="management-card">
        <h3 v-if="web">技术经验</h3>
        <form class="management-stack" @submit.prevent="run('正在查找经验…', signal => loadCards(signal, false))">
          <label>搜索经验<input v-model="query" type="search"></label>
          <div class="management-actions"><button class="secondary" :disabled="!!status">搜索</button>
            <button class="text-button" type="button" :disabled="!!status" @click="mayReplaceMemoryDraft() && fill()">新建</button>
            <button class="text-button" type="button" :disabled="!!status" @click="importer?.click()">导入</button>
            <button class="text-button" type="button" :disabled="!!status" @click="exportMemory('json')">导出 JSON</button>
            <button class="text-button" type="button" :disabled="!!status" @click="exportMemory('markdown')">导出 Markdown</button>
            <input ref="importer" hidden type="file" accept=".json,.md" @change="importMemory">
          </div>
        </form>
        <p v-if="!experienceCards.length && !status" class="management-muted">没有符合条件的经验卡。</p>
        <ul v-else class="management-list"><li v-for="card in experienceCards" :key="card.id">
          <button class="text-button" type="button" :disabled="!!status" @click="select(card.id)">{{ card.title }}</button>
          <span class="management-muted"> · {{ stateLabels[card.state] }} · v{{ card.version }}{{ card.pinned ? ' · 置顶' : '' }}</span>
        </li></ul>
      </section>
      <section v-if="editor" class="management-card">
        <h3 ref="editorHeading" :tabindex="web ? -1 : undefined">{{ selected ? selected.title : '新建经验卡' }}</h3>
        <p v-if="selected" class="management-meta">
          v{{ selected.version }} · {{ (selectedAgreement ? agreementStateLabels : stateLabels)[selected.state] }} ·
          {{ selectedAgreement ? agreementSource(selected) : sourceLabels[selected.source] || selected.source }}
          <span v-if="selected.evidence_status === 'unverifiable'"> · 出处不可复核</span>
        </p>
        <p v-if="selected && selectedAgreement" class="management-muted">
          {{ agreementScope(selected.scope, projects) }} · {{ agreementApplies(selectedAgreement, targets) }}
        </p>
        <form class="management-stack" @submit.prevent="save">
          <fieldset class="management-stack" :disabled="!!status || selected?.state === 'deleted'">
            <label>标题<input v-model="form.title" required></label>
            <label>{{ selectedAgreement ? '约定内容' : '正文' }}<textarea v-model="form.body" rows="6" required></textarea></label>
            <label v-if="!selectedAgreement">锚点，每行一个<textarea v-model="form.anchors" rows="2"></textarea></label>
            <label v-if="!selected && web">保存范围<select v-model="form.scope" required>
              <option value="workspace">工作区通用</option>
              <option v-for="project in projects" :key="project.id" :value="'project:' + project.id">工程 {{ project.name }}</option>
            </select></label>
            <label v-else-if="!selected">作用域<input v-model="form.scope" required></label>
          </fieldset>
          <div class="management-actions">
            <button v-if="selected?.state !== 'deleted'" class="secondary" :disabled="!!status || conflict !== undefined">保存版本</button>
            <button v-if="selected && conflict !== undefined" class="secondary" type="button" :disabled="!!status"
              @click="web ? reviewConflict(selected) : select(selected.id)">重新读取当前版本</button>
            <template v-if="selected && selected.state !== 'deleted'">
              <button type="button" class="text-button" :disabled="!!status" @click="update({ state: selected.state === 'active' ? 'disabled' : 'active' })">
                {{ selectedAgreement ? (selected.state === 'active' ? '撤销约定' : '重新启用约定') : (selected.state === 'active' ? '停用' : '启用') }}</button>
              <template v-if="!selectedAgreement">
                <button v-if="!selected.confirmed" type="button" class="text-button" :disabled="!!status" @click="update({ confirmed: true })">确认内容</button>
                <button v-else type="button" class="text-button" :disabled="!!status" @click="update({ pinned: !selected.pinned })">{{ selected.pinned ? '取消置顶' : '置顶' }}</button>
                <button type="button" class="text-button management-danger" :disabled="!!status" @click="deleteCard">删除</button>
              </template>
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
            <button class="text-button" type="button" @click="old = revision">
              v{{ revision.version }} · {{ (selectedAgreement ? agreementStateLabels : stateLabels)[revision.state] }}</button>
          </li></ul>
          <template v-if="old">
            <p v-if="selectedAgreement" class="management-muted">{{ agreementSource(old) }}</p>
            <pre>{{ old.body }}</pre>
            <button v-if="old.state !== 'deleted' && old.version !== selected?.version" class="secondary" type="button" :disabled="!!status" @click="restore(old)">从此版本恢复</button>
          </template>
        </section>
      </section>
    </template>
    <template v-else>
      <label v-if="web && projects.length" class="management-stack">资料查询范围
        <select :value="projectScope" :disabled="!!status" @change="changeScope">
          <option value="">工作区通用</option>
          <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option>
        </select>
      </label>
      <form class="management-card" @submit.prevent="searchOfficial">
        <h3>检索昇腾资料</h3>
        <div class="management-fields">
          <label>Ascend C API 或主题<input v-model="officialQuery" type="search" maxlength="96" required></label>
          <label>CANN 查询版本<input v-model="cannVersion" placeholder="留空时使用工程版本"></label>
        </div>
        <div class="management-actions">
          <button class="secondary" :disabled="!!status">检索</button>
          <button class="text-button" type="button" :disabled="!!status" @click="savedOfficial">查看已保存的原文</button>
        </div>
      </form>
      <template v-if="officialView">
        <h3>{{ officialView.search ? '本次查询' : officialView.ticketId ? '本工单已保存的原文' : '工作区已保存的原文' }}</h3>
        <template v-if="officialView.search">
          <p v-if="officialQueryLabel(officialView.search)">{{ officialQueryLabel(officialView.search) }}</p>
          <p v-if="officialStatus[officialView.search.status]" role="status">{{ officialStatus[officialView.search.status] }}</p>
          <details v-if="officialView.search.attempts?.length" class="management-details">
            <summary>来源查询记录</summary>
            <ul><li v-for="(attempt, index) in officialView.search.attempts" :key="index">{{ officialAttemptLabel(attempt) }}</li></ul>
          </details>
        </template>
        <p v-else-if="!officialView.results.length" role="status">暂无匹配的已保存原文。</p>
        <ul v-if="officialView.results.length" class="management-list">
          <li v-for="hit in officialView.results" :key="hit.reference" class="management-card">
            <button class="text-button" type="button" :disabled="!!status" @click="openOfficial(hit.reference)">{{ hit.title }}</button>
            <small>{{ officialSourceLabel(hit, !officialView.search) }}</small>
          </li>
        </ul>
      </template>
      <section v-if="officialRead" class="management-card">
        <h3>{{ officialRead.title }}</h3>
        <p>{{ officialSourceLabel(officialRead, !officialView?.search) }}</p>
        <a v-if="officialUrl && !desktop.available" :href="officialUrl" target="_blank" rel="noreferrer noopener">打开来源</a>
        <button v-else-if="officialUrl" class="text-button" type="button" @click="copyOfficialUrl">复制原文地址</button>
        <small v-if="officialRead.source_revision">修订 <code>{{ officialRead.source_revision }}</code></small>
        <small v-if="officialRead.source_path">来源路径 <code>{{ officialRead.source_path }}</code></small>
        <small>{{ officialRead.source_kind === 'ascend_doc' || officialRead.source_kind === 'ascend_repo' ? '保存文本' : '原文' }} SHA-256 <code>{{ officialRead.source_sha256 }}</code></small>
        <details v-if="officialRead.product_scope?.length">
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
          <button type="button" class="text-button management-danger" :disabled="!!status" @click="unmount(item)">移除挂载</button>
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
