<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, type Connection } from '../../api/workspace';
import RunDiagnostic from './RunDiagnostic.vue';
import RunChanges from './RunChanges.vue';
import type { TicketRun } from './ticket';

interface RunIdentity { run_id: string; source_hash: string }
interface RunIndex extends RunIdentity { diff: string | null; artifacts: string[] }
interface ArtifactPage extends RunIdentity {
  artifact: string; hash: string; content: string; offset: number; total_chars: number; next_offset: number | null;
}

const props = defineProps<{ connection: Connection; ticketId: string; run: TicketRun; mode?: 'changes' | 'artifacts' }>();
const panel = ref<HTMLDetailsElement>();
const index = shallowRef<RunIndex>();
const selected = ref('');
const requestedOffset = ref(0);
const page = ref<ArtifactPage>();
const error = ref('');
const loading = ref(false);
let pending: AbortController | undefined;

async function read<T extends RunIdentity>(query: string, accept: (result: T) => void) {
  pending?.abort();
  const current = pending = new AbortController();
  const { ticketId, run, connection } = props;
  error.value = '';
  loading.value = true;
  try {
    if (!isWorkspaceId(ticketId) || !isWorkspaceId(run.id)) throw new Error('工单或运行编号无效。');
    const result = await request<T>(`/tickets/${ticketId}/runs/${run.id}/evidence${query}`, connection, undefined,
      { signal: current.signal });
    if (pending !== current || current.signal.aborted) return;
    if (result.run_id !== run.id || result.source_hash !== run.source_hash) throw new Error('证据与本次运行的源码不符。');
    accept(result);
    return result;
  } catch (cause) {
    if (pending === current && !current.signal.aborted) error.value = messageFor(cause);
  } finally {
    if (pending === current) loading.value = false;
  }
}

function readIndex() {
  return read<RunIndex>('', result => { index.value = result; });
}

function onToggle() {
  if (panel.value?.open && !index.value && !loading.value) void readIndex();
}

async function readArtifact(artifact: string, offset = 0) {
  selected.value = artifact;
  requestedOffset.value = offset;
  page.value = undefined;
  if (!artifact) {
    pending?.abort();
    loading.value = false;
    error.value = '';
    return;
  }
  const query = new URLSearchParams({ artifact, offset: String(offset) });
  await read<ArtifactPage>(`?${query}`, result => {
    if (result.artifact !== artifact || result.offset !== offset) throw new Error('工件回执与请求的位置不符。');
    page.value = result;
  });
}

async function openArtifact(artifact: string) {
  if (panel.value) panel.value.open = true;
  const result = index.value ?? await readIndex();
  if (!result || index.value !== result) return;
  if (result.artifacts.includes(artifact)) await readArtifact(artifact);
  else error.value = '本次运行没有这一工件。';
}

watch(() => [props.connection.id, props.connection.origin, props.connection.token, props.ticketId,
  props.run.id, props.run.source_hash], () => {
  pending?.abort();
  pending = undefined;
  index.value = page.value = undefined;
  selected.value = error.value = '';
  loading.value = false;
  if (panel.value) panel.value.open = false;
});
onBeforeUnmount(() => pending?.abort());
onMounted(() => {
  if (props.mode === 'changes') void readIndex();
});
</script>

<template>
  <RunDiagnostic v-if="run.diagnostic && mode !== 'changes'" :diagnostic="run.diagnostic" @artifact="openArtifact" />
  <details ref="panel" class="run-evidence" :open="mode === 'changes' || undefined" @toggle="onToggle">
    <summary>{{ mode === 'changes' ? '文件差异' : mode === 'artifacts' ? '本次运行的报告与工件' : '本次运行的源码差异与工件' }}</summary>
    <p v-if="loading" role="status">正在读取证据…</p>
    <p v-if="error" role="alert">{{ error }}
      <button v-if="!index" class="secondary" type="button" @click="readIndex">重新读取</button>
      <button v-else-if="selected" class="secondary" type="button" @click="readArtifact(selected, requestedOffset)">重新读取工件</button>
    </p>
    <template v-if="index">
      <RunChanges v-if="mode === 'changes'" :diff="index.diff" />
      <div v-if="!mode" class="run-material">
        <strong>相对最初快照的源码差异</strong>
        <pre v-if="index.diff">{{ index.diff }}</pre>
        <p v-else>{{ index.diff === null ? '本次运行没有可用的差异记录。' : '本次运行没有文本差异。' }}</p>
      </div>
      <div v-if="mode !== 'changes'" class="run-material">
        <label v-if="index.artifacts.length">工件（样本 / 阶段 / 文件）
          <select :value="selected" @change="readArtifact(($event.target as HTMLSelectElement).value)">
            <option value="">选择工件</option>
            <option v-for="artifact in index.artifacts" :key="artifact" :value="artifact">{{ artifact }}</option>
          </select>
        </label>
        <p v-else>本次运行未记录阶段工件。</p>
        <template v-if="page">
          <p><code>{{ page.artifact }}</code> · 从偏移 {{ page.offset }} 读取，共 {{ page.total_chars }} 字符</p>
          <p>SHA-256 <code>{{ page.hash }}</code></p>
          <pre>{{ page.content || '工件为空。' }}</pre>
          <div v-if="page.offset || page.next_offset !== null" class="page-actions">
            <button v-if="page.offset" class="secondary" type="button" @click="readArtifact(page.artifact)">回到开头</button>
            <button v-if="page.next_offset !== null" class="secondary" type="button"
              @click="readArtifact(page.artifact, page.next_offset)">读取下一段</button>
          </div>
        </template>
      </div>
    </template>
  </details>
</template>

<style scoped>
.run-evidence { min-width: 0; margin: 8px 0; padding-top: 6px; border-top: 1px solid var(--line); }
summary { cursor: pointer; }
.run-material { display: grid; gap: 4px; margin-top: 8px; min-width: 0; }
.run-material label { display: grid; gap: 4px; }
.run-material select { width: 100%; min-width: 0; }
.run-evidence p { margin: 4px 0; }
.run-evidence pre { max-height: 18rem; overflow: auto; margin: 0; padding: 6px; white-space: pre-wrap;
  overflow-wrap: anywhere; background: var(--wash); border-radius: 6px; }
.page-actions { display: flex; flex-wrap: wrap; gap: 6px; }
</style>
