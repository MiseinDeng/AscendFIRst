<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { messageFor, WorkspaceError, type Connection } from '../../api/workspace';
import type { TicketDetail, TicketRun } from './ticket';
import { runChoice } from './ticketRuns';
import { compareOptions, readVersion, soleParent, versionLabel, type SavedVersion, type VersionList } from './versions';
import RunEvidence from './RunEvidence.vue';
import VersionFiles from './VersionFiles.vue';

const props = defineProps<{ ticket: TicketDetail; connection: Connection; anchor?: string;
  metricUnits: Record<string, string>; busy: string }>();
const emit = defineEmits<{ run: [id: string]; download: [run: TicketRun] }>();

const index = ref<VersionList>({ versions: [], next_offset: null });
const loaded = ref(false);
const pending = ref(false);
const failed = ref('');
const legacy = ref(false);
const picked = ref('');
const previous = ref<string>();
const runs = computed(() => [...(props.ticket.runs ?? [])].reverse());
const linked = computed(() => runs.value.find(run => props.anchor === 'lineage-' + run.id));
// A new experiment can finish after promotion. Its files do not replace the
// selected source until the workbench actually promotes it.
const preferred = computed(() => linked.value ?? runs.value.find(run => run.id === props.ticket.champion_run_id));
const available = computed(() => index.value.versions);
// Probes and older receipts can have a run diff but no saved source version.
const snapshots = computed(() => runs.value.filter(run => legacy.value || !run.version_id));
const source = computed(() => picked.value || (!legacy.value && preferred.value?.version_id)
  || preferred.value?.id || available.value[0]?.version_id || snapshots.value[0]?.id);
const current = computed(() => available.value.find(item => item.version_id === source.value));
const snapshot = computed(() => snapshots.value.find(run => run.id === source.value));
const references = computed(() => current.value ? compareOptions(current.value, index.value) : []);
const compareTo = computed(() => {
  if (previous.value !== undefined) return previous.value;
  const { champion, baseline } = index.value;
  if (!linked.value && source.value === champion && baseline && baseline !== champion) return baseline;
  return soleParent(current.value);
});
const related = computed(() => {
  if (snapshot.value) return [snapshot.value];
  if (!current.value) return [];
  if (linked.value?.version_id === current.value.version_id) return [linked.value];
  return runs.value.filter(run => run.version_id === current.value?.version_id);
});

let controller: AbortController | undefined;
async function refresh(older = false) {
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  pending.value = true;
  failed.value = '';
  try {
    const page = await readVersion<VersionList>(props.connection, props.ticket.id,
      { offset: older ? index.value.next_offset ?? 0 : 0 }, signal);
    const before = index.value.versions;
    const versions = new Map<string, SavedVersion>();
    for (const item of (older ? [...before, ...page.versions] : [...page.versions, ...before])) {
      versions.set(item.version_id, item);
    }
    // The current champion or an explicit deep link may predate the first page.
    const target = picked.value || preferred.value?.version_id;
    if (target && !versions.has(target) && !snapshots.value.some(run => run.id === target)) {
      const selected = await readVersion<SavedVersion>(props.connection, props.ticket.id, { version_id: target }, signal);
      versions.set(selected.version_id, selected);
    }
    if (signal.aborted) return;
    const sameHead = page.versions[0]?.version_id === before[0]?.version_id;
    index.value = { ...page, versions: [...versions.values()],
      next_offset: !older && sameHead ? index.value.next_offset : page.next_offset };
    loaded.value = true;
  } catch (e) {
    if (signal.aborted) return;
    if (e instanceof WorkspaceError && e.status === 404 && !loaded.value) {
      legacy.value = true;
      loaded.value = true;
    } else {
      if (e instanceof WorkspaceError && [401, 403, 404].includes(e.status)) {
        index.value = { versions: [], next_offset: null };
        loaded.value = false;
      }
      failed.value = messageFor(e);
    }
  } finally {
    if (!signal.aborted) pending.value = false;
  }
}
function pin() {
  if (source.value) picked.value = source.value;
  previous.value ??= compareTo.value ?? '';
}
function chooseSource(event: Event) {
  picked.value = (event.target as HTMLSelectElement).value;
  previous.value = undefined;
}
function compare(event: Event) {
  pin();
  previous.value = (event.target as HTMLSelectElement).value;
}
watch(() => props.ticket, () => { if (!legacy.value) void refresh(); }, { immediate: true });
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <div :id="linked ? 'lineage-' + linked.id : undefined" class="sources">
    <div class="title">
      <h3>{{ current ? '源码版本' : snapshot ? '运行快照' : '源码改动' }}</h3>
      <button v-if="index.next_offset != null" class="text-button" type="button" :disabled="pending"
        @click="refresh(true)">载入更早版本</button>
    </div>
    <p v-if="failed" role="alert">无法读取版本。{{ failed }}
      <button class="text-button" type="button" @click="refresh()">重试</button>
    </p>
    <p v-if="!loaded && !failed" class="quiet" role="status">正在读取版本…</p>
    <template v-if="loaded && (available.length || snapshots.length)">
      <div class="source-pickers">
        <label class="run-selector"><span>查看</span>
          <select :value="source" @change="chooseSource">
            <optgroup v-if="available.length" label="已保存的版本">
              <option v-for="item in available" :key="item.version_id" :value="item.version_id">
                {{ versionLabel(item.version_id, index, item) }}
              </option>
            </optgroup>
            <optgroup v-if="snapshots.length" label="运行快照">
              <option v-for="run in snapshots" :key="run.id" :value="run.id">{{ runChoice(ticket, run, metricUnits) }}</option>
            </optgroup>
          </select>
        </label>
        <label v-if="current && references.length" class="run-selector"><span>对比</span>
          <select :value="compareTo ?? ''" @change="compare">
            <option value="">仅查看文件</option>
            <option v-for="item in references" :key="item.id" :value="item.id">{{ item.label }}</option>
          </select>
        </label>
      </div>
      <template v-if="current">
        <p v-if="current.note" class="version-note">{{ current.note }}</p>
        <div @focusin="pin" @click="pin">
          <VersionFiles :key="current.version_id + ':' + (compareTo || '')" :ticket-id="ticket.id"
            :connection="connection" :version-id="current.version_id" :compare-to="compareTo || undefined" />
        </div>
        <details class="identities">
          <summary>版本信息</summary>
          <dl>
            <dt>版本编号</dt><dd><code>{{ current.version_id }}</code></dd>
            <template v-for="id in current.parents" :key="id"><dt>父版本</dt><dd><code>{{ id }}</code></dd></template>
            <dt>源码 SHA-256</dt><dd><code>{{ current.source_hash }}</code></dd>
          </dl>
        </details>
      </template>
      <template v-else-if="snapshot">
        <p v-if="snapshot.status === 'running'" class="quiet">运行中</p>
        <RunEvidence v-else :key="snapshot.id" :connection="connection" :ticket-id="ticket.id" :run="snapshot" mode="changes" />
      </template>
      <div v-for="run in related" :key="run.id" class="snapshot-links">
        <button class="text-button" type="button" @click="emit('run', run.id)">
          <WebIcon name="list" />查看运行证据 <code>{{ run.id.slice(0, 8) }}</code>
        </button>
        <button v-if="run.source_available" class="text-button" type="button" :disabled="!!busy" @click="emit('download', run)">
          <WebIcon name="download" />{{ busy === 'source-' + run.id ? '正在下载…' : '下载运行源码' }}
        </button>
      </div>
    </template>
    <p v-else-if="loaded && !failed" class="quiet">还没有已保存的源码版本或运行快照。</p>
  </div>
</template>

<style scoped>
.sources { display: grid; min-width: 0; gap: .92rem; grid-template-columns: minmax(0, 1fr); }
.title, .snapshot-links { display: flex; align-items: center; flex-wrap: wrap; gap: .3rem .55rem; }
.title { justify-content: space-between; }
h3, dl, dd, p { margin: 0; }
h3 { font-size: .94rem; font-weight: 610; }
.source-pickers { display: grid; gap: .6rem 1.1rem; grid-template-columns: repeat(auto-fit, minmax(min(16.5rem, 100%), 1fr)); }
.run-selector { display: grid; align-items: center; gap: .6rem; grid-template-columns: auto minmax(0, 1fr); }
.run-selector span, .quiet, .version-note, .identities, .title button { color: var(--muted); font-size: .82rem; }
.run-selector select { color: var(--ink); min-width: 0; width: 100%; font: inherit; font-size: .84rem; padding: .42rem .52rem;
  border: 1px solid var(--line); border-radius: var(--control-radius); background: var(--surface); text-overflow: ellipsis; }
.run-selector select:hover { border-color: color-mix(in srgb, var(--ink) 22%, transparent); }
.identities { border-block-start: 1px solid var(--line); padding-top: .7rem; margin-top: -.6rem; }
summary { cursor: pointer; }
dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: .35rem 1rem; margin-top: .55rem; }
code { font-size: .77rem; overflow-wrap: anywhere; }
.snapshot-links { margin-inline-start: -.43rem; }
.snapshot-links button { display: inline-flex; align-items: center; gap: .35rem; color: var(--control); font-size: .82rem;
  min-height: 1.96rem; padding: .28rem .45rem; }
.snapshot-links button:hover { background: var(--ticket-wash); color: var(--ink); }
.snapshot-links svg { width: .95rem; height: .95rem; }
</style>
