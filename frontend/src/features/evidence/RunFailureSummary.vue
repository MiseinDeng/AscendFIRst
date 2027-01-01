<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { request, type Connection } from '../../api/workspace';
import { diagnosticFailureSummary, failureOutputKeys, genericFailureSummary, outputFailureSummary } from './runFailure';
import { ticketLabel, type RunDiagnostic } from './ticket';

interface OutputPage {
  run_id: string;
  source_hash: string;
  artifact: string;
  offset: number;
  content: string;
  next_offset: number | null;
}

const props = defineProps<{ connection: Connection; ticketId: string; sourceHash: string; diagnostic: RunDiagnostic }>();
const summary = ref<HTMLElement>();
const output = ref('');
const localSummary = computed(() => diagnosticFailureSummary(props.diagnostic));
const keys = computed(() => localSummary.value ? [] : failureOutputKeys(props.diagnostic));
const context = computed(() => [
  props.diagnostic.failed_side === 'reference' ? '参考版本' : props.diagnostic.failed_side === 'candidate' ? '候选版本' : '',
  props.diagnostic.stage && `阶段 ${props.diagnostic.stage}`,
].filter(Boolean).join(' · '));
const detail = computed(() => localSummary.value || output.value || genericFailureSummary(props.diagnostic));
let record: HTMLDetailsElement | null = null;
let pending: AbortController | undefined;
let attempted = false;

async function readOutput(key: string, scope: { connection: Connection; ticketId: string; runId: string; sourceHash: string },
    signal: AbortSignal) {
  const query = new URLSearchParams({ artifact: key, offset: '0' });
  const { connection, ticketId, runId, sourceHash } = scope;
  const page = await request<OutputPage>(`/tickets/${ticketId}/runs/${runId}/evidence?${query}`, connection, undefined, { signal });
  if (!page || page.run_id !== runId || page.source_hash !== sourceHash || page.artifact !== key || page.offset !== 0
      || typeof page.content !== 'string') return '';
  // The last line in a partial page may end in the middle of an observed value.
  return page.next_offset === null ? page.content : page.content.slice(0, Math.max(0, page.content.lastIndexOf('\n')));
}

async function loadIfOpen() {
  if (!record?.open || attempted || !keys.value.length) return;
  const { connection, ticketId, sourceHash } = props;
  const runId = props.diagnostic.run_id;
  if (!isWorkspaceId(ticketId) || !isWorkspaceId(runId) || !sourceHash) return;
  attempted = true;
  const current = pending = new AbortController();
  const scope = { connection, ticketId, runId, sourceHash };
  const results = await Promise.allSettled(keys.value.map(key => readOutput(key, scope, current.signal)));
  if (pending !== current || current.signal.aborted) return;
  pending = undefined;
  output.value = outputFailureSummary(results.flatMap(result => result.status === 'fulfilled' ? [result.value] : []));
}

watch([() => props.connection.id, () => props.connection.origin, () => props.connection.token, () => props.ticketId,
  () => props.diagnostic.run_id, () => props.sourceHash, () => keys.value.join('\n')], () => {
  pending?.abort();
  pending = undefined;
  attempted = false;
  output.value = '';
  void loadIfOpen();
});
onMounted(() => {
  record = summary.value?.closest('details') ?? null;
  record?.addEventListener('toggle', loadIfOpen);
  void loadIfOpen();
});
onBeforeUnmount(() => {
  record?.removeEventListener('toggle', loadIfOpen);
  pending?.abort();
});
</script>

<template>
  <section ref="summary" class="run-failure-summary" aria-label="评测失败摘要">
    <p><strong>{{ ticketLabel(diagnostic.code) }}</strong><span v-if="context"> · {{ context }}</span></p>
    <div aria-live="polite"><p v-if="detail">{{ detail }}</p></div>
  </section>
</template>

<style scoped>
.run-failure-summary { min-width: 0; overflow-wrap: anywhere; }
.run-failure-summary p { margin: 0; }
.run-failure-summary div p { margin-top: .25rem; }
</style>
