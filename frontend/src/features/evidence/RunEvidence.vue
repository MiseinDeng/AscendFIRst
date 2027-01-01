<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, type Connection } from '../../api/workspace';
import RunDiagnostic from './RunDiagnostic.vue';
import RunFailureSummary from './RunFailureSummary.vue';
import RunChanges from './RunChanges.vue';
import type { TicketRun } from './ticket';

interface RunIdentity { run_id: string; source_hash: string }
interface RunIndex extends RunIdentity { diff: string | null; artifacts: string[] }
interface ArtifactPage extends RunIdentity {
  artifact: string; hash: string; content: string; offset: number; total_chars: number; next_offset: number | null;
}

const props = defineProps<{ connection: Connection; ticketId: string; run: TicketRun; mode?: 'changes' | 'artifacts' }>();
const panel = ref<HTMLDetailsElement>();
const artifactText = ref<HTMLElement>();
const index = shallowRef<RunIndex>();
const selected = ref('');
const requestedOffset = ref(0);
const seenOffsets = ref<number[]>([]);
const page = shallowRef<ArtifactPage>();
const error = ref('');
const loading = ref(false);
const diagnostic = computed(() => {
  const problem = props.run.diagnostic;
  return props.mode === 'artifacts' && problem?.run_id !== props.run.id ? undefined : problem;
});
const previousOffset = computed(() => page.value ? seenOffsets.value[seenOffsets.value.indexOf(page.value.offset) - 1] : undefined);
const shownRange = computed(() => {
  const item = page.value;
  if (!item?.total_chars) return '0 字符';
  return `第 ${item.offset + 1}–${item.offset + Array.from(item.content).length} 个字符，共 ${item.total_chars} 字符`;
});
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
  if (selected.value !== artifact) { seenOffsets.value = []; page.value = undefined; }
  selected.value = artifact;
  requestedOffset.value = offset;
  if (!artifact) {
    pending?.abort();
    loading.value = false;
    error.value = '';
    return;
  }
  const query = new URLSearchParams({ artifact, offset: String(offset) });
  const accepted = await read<ArtifactPage>(`?${query}`, result => {
    if (result.artifact !== artifact || result.offset !== offset) throw new Error('工件回执与请求的位置不符。');
    if (!seenOffsets.value.includes(offset)) seenOffsets.value.push(offset);
    page.value = result;
  });
  if (accepted) {
    await nextTick();
    if (page.value === accepted && artifactText.value) artifactText.value.scrollTop = artifactText.value.scrollLeft = 0;
  }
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
  seenOffsets.value = [];
  selected.value = error.value = '';
  loading.value = false;
  if (panel.value) panel.value.open = props.mode === 'changes';
  if (props.mode === 'changes') void readIndex();
});
onBeforeUnmount(() => pending?.abort());
onMounted(() => {
  if (props.mode === 'changes') void readIndex();
});
</script>

<template>
  <RunDiagnostic v-if="diagnostic && mode !== 'changes'" :diagnostic="diagnostic" @artifact="openArtifact">
    <template v-if="mode === 'artifacts' && !run.verified && run.status !== 'running'" #summary>
      <RunFailureSummary :connection="connection" :ticket-id="ticketId" :source-hash="run.source_hash" :diagnostic="diagnostic" />
    </template>
  </RunDiagnostic>
  <details ref="panel" class="run-evidence" :open="mode === 'changes' || undefined" @toggle="onToggle">
    <summary>{{ mode === 'changes' ? '相对授权快照的文件差异' : mode === 'artifacts' ? '本次运行的报告与工件' : '本次运行的源码差异与工件' }}</summary>
    <p v-if="loading" class="evidence-feedback" role="status">{{ selected ? '正在读取工件…' : '正在读取证据…' }}</p>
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
          <pre ref="artifactText" tabindex="0" :aria-label="page.artifact">{{ page.content || '工件为空。' }}</pre>
          <p class="evidence-feedback" aria-live="polite">{{ shownRange }}</p>
          <div v-if="page.offset || page.next_offset !== null" class="page-actions">
            <button class="secondary" type="button" :disabled="loading || previousOffset === undefined"
              @click="readArtifact(page.artifact, previousOffset)">上一段</button>
            <button class="secondary" type="button" :disabled="loading || page.next_offset === null"
              @click="readArtifact(page.artifact, page.next_offset ?? 0)">读取下一段</button>
          </div>
          <details class="artifact-hash"><summary>工件指纹</summary><p>SHA-256 <code>{{ page.hash }}</code></p></details>
        </template>
      </div>
    </template>
  </details>
</template>

<style scoped>
.run-evidence { min-width: 0; margin: .18rem 0 0; padding: .42rem 0 0; border-top: 1px solid var(--line); }
summary { cursor: pointer; }
.run-material { display: grid; gap: .45rem; margin-top: .5rem; min-width: 0; }
.run-material label { display: grid; gap: .26rem; color: var(--muted); font-size: .9em; }
.run-material select { width: 100%; min-width: 0; min-height: 2rem; padding-inline: .42rem; color: var(--ink);
  background: var(--surface); border: 1px solid var(--line); border-radius: .42rem; }
.run-evidence p { margin: .2rem 0; }
.run-evidence pre { max-height: 18rem; overflow: auto; margin: 0; padding: .6rem; white-space: pre-wrap;
  overflow-wrap: anywhere; background: var(--subtle, var(--wash)); border: 1px solid var(--line); border-radius: .48rem; }
.page-actions { display: flex; flex-wrap: wrap; gap: .38rem; }
.evidence-feedback, .artifact-hash { font-size: .84em; color: var(--muted); }
</style>
