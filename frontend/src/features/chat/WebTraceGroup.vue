<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useTemplateRef, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { action, elapsedLabel } from './turnActivity';
import { mergeTrace, traceCaption, traceIcon } from './trace';
import type { ActiveTool, FileEdit, TraceGroup, TraceItem, TracePage } from './chat';
import type { TraceReceipt } from './webFeed';
import { approvalTitle } from './approval';
import WebHistoryAction from './WebHistoryAction.vue';
import { revealInFeed } from './revealInFeed';
import { createStreamDeltaBatcher } from '../../vendor/streamDeltaBatcher';

const props = defineProps<{
  connection?: Connection; epoch: number; turnId: number; group: TraceGroup; edits?: FileEdit[];
  current?: ActiveTool | null; live: boolean; thinkingLive?: boolean; thinking?: string; receipts?: TraceReceipt[];
}>();
const root = useTemplateRef<HTMLDetailsElement>('root');
const open = ref(false);
const showThoughts = ref(false);
const items = shallowRef<TraceItem[]>([]);
const busy = ref(false);
const error = ref('');
let retryOlder = false;
const more = ref(false);
const current = computed(() => props.live && props.current?.turn_id === props.turnId ? props.current : undefined);
const liveThought = computed(() => props.live && props.thinkingLive);
const caption = computed(() => {
  const verbs = [];
  for (const receipt of props.receipts ?? []) {
    const item = receipt.detail ?? receipt.record;
    if (item.status !== 'succeeded') continue;
    const title = approvalTitle(item);
    if (title !== '工作区操作' && title !== item.kind) verbs.push(title);
  }
  return traceCaption(props.group, current.value, liveThought.value, verbs);
});
const hasThoughts = computed(() => !!props.group.thoughts || liveThought.value);
const mixed = computed(() => hasThoughts.value && (!!props.group.steps.length || !!current.value));
const icon = computed(() => traceIcon(current.value?.name ?? props.group.steps.at(-1)?.name));
const editsById = computed(() => new Map(props.edits?.map(edit => [edit.id, edit])));
const lines = computed(() => {
  const result: { item: TraceItem | TraceReceipt; edit?: FileEdit }[] = [];
  // Wait for the first page before placing its receipts. Otherwise they
  // briefly occupy the top of the list, then jump under the earlier tools.
  if (busy.value && !items.value.length) return result;
  for (const item of items.value) {
    if (item.kind === 'thought' && mixed.value && !showThoughts.value) continue;
    result.push({ item, edit: item.kind === 'tool' && item.edit_id ? editsById.value.get(item.edit_id) : undefined });
  }
  if (props.receipts?.length) {
    // Page cursors belong to /chat/trace. A receipt must not advance them
    // or appear ahead of the “earlier actions” boundary.
    const first = more.value ? items.value[0]?.id ?? 0 : 0;
    for (const item of props.receipts) if (item.id >= first) result.push({ item });
    result.sort((a, b) => a.item.id - b.item.id);
  }
  return result;
});
let control: AbortController | undefined;
let fetched = 0;
// The live heading follows each SSE event immediately. Batch only additions
// to an already expanded transcript, and request just the unseen rows.
const updates = createStreamDeltaBatcher({ delayMs: 105 });
function scheduleRead() {
  if (!root.value?.open || !props.group.last_id || fetched === props.group.last_id) return;
  if (!items.value.length) void load();
  else updates.enqueue('trace', '.', () => { if (fetched !== props.group.last_id) void load(); });
}
function reset() {
  updates.clearAll();
  control?.abort();
  control = undefined;
  busy.value = more.value = false;
  fetched = 0;
  items.value = [];
  error.value = '';
}
onBeforeUnmount(reset);

async function load(older = false) {
  const c = props.connection;
  if (!open.value || !c || busy.value || !props.group.last_id) return;
  const cursor = older ? items.value[0]?.id : undefined;
  const since = !older && items.value.at(-1)?.id;
  const last = props.group.last_id;
  const params = new URLSearchParams({ epoch: String(props.epoch), turn_id: String(props.turnId), after: String(props.group.after) });
  if (props.group.through) params.set('through', String(props.group.through));
  if (cursor) params.set('before', String(cursor));
  if (since) params.set('since', String(since));
  const requestControl = control = new AbortController();
  const first = !items.value.length;
  busy.value = true;
  error.value = '';
  try {
    const page = await request<TracePage>('/chat/trace?' + params, c, undefined, { signal: requestControl.signal });
    if (control !== requestControl || !root.value?.open) return;
    if (page.turn_id !== props.turnId || page.epoch !== props.epoch) throw new Error('会话已更换，请重新打开记录。');
    const feed = root.value?.closest<HTMLElement>('.web-feed');
    const follow = feed && props.live && !older && feed.scrollHeight - feed.scrollTop - feed.clientHeight < 64;
    const previousHeight = root.value?.offsetHeight ?? 0;
    if (since && page.more) {
      // A reconnect skipped a whole page. Never show two disjoint ranges as one.
      items.value = page.items;
      more.value = true;
    } else {
      items.value = older ? mergeTrace(page.items, items.value) : mergeTrace(items.value, page.items);
      if (first || older) more.value = page.more;
    }
    if (!older) fetched = last;
    await nextTick();
    if (control !== requestControl || !root.value?.open) return;
    if (older && feed) feed.scrollTop += root.value.offsetHeight - previousHeight;
    else if (follow) feed.scrollTop = feed.scrollHeight;
    else if (first) revealInFeed(root.value);
  } catch (e) {
    if (control === requestControl) {
      retryOlder = older;
      error.value = messageFor(e);
    }
  } finally {
    if (control === requestControl) {
      busy.value = false;
      if (!error.value) scheduleRead();
    }
  }
}

function toggle(event: Event) {
  open.value = (event.currentTarget as HTMLDetailsElement).open;
  if (!open.value) { reset(); showThoughts.value = false; return; }
  if (liveThought.value && !mixed.value) showThoughts.value = true;
  void load();
}
watch(() => props.live, (live, previous) => {
  if (!live && previous && root.value?.open) root.value.open = false;
});
watch([() => props.connection, () => props.epoch, () => props.turnId, () => props.group.after], () => {
  reset();
  if (root.value?.open) root.value.open = false;
});
watch(() => props.group.last_id, scheduleRead);
</script>

<template>
  <details ref="root" class="web-activity trace-group" :data-turn-id="turnId" :data-after="group.after" :data-thinking="hasThoughts || undefined"
    :data-finished="!live || undefined" @toggle.self="toggle">
    <summary :title="caption" :aria-label="caption" :data-live="!!current || liveThought || undefined">
      <span class="activity-mark"><WebIcon :name="icon" :class="{ 'activity-live-icon': current || liveThought }" /></span>
      <span class="activity-caption" :role="live ? 'status' : undefined">{{ caption }}</span>
      <WebIcon class="activity-caret" name="right" />
    </summary>
    <div v-if="open" class="web-activity-body" aria-label="操作记录">
      <div v-if="more || mixed" class="trace-options">
        <button v-if="more" type="button" class="text-button" :disabled="busy" @click="load(true)">更早的操作</button>
        <button v-if="mixed" type="button" class="text-button" :aria-expanded="showThoughts"
          @click="showThoughts = !showThoughts">{{ showThoughts ? '收起思考过程' : '查看思考过程' }}</button>
      </div>
      <p v-if="error" class="trace-error" role="alert">{{ error }} <button class="text-button" @click="load(retryOlder)">重试</button></p>
      <p v-else-if="busy && !items.length && !current" role="status">正在读取…</p>
      <template v-for="{ item, edit } in lines" :key="item.id">
        <div v-if="item.kind === 'receipt'" :id="'approval-' + item.record.id" :data-operation="item.id">
          <WebHistoryAction :record="item.record" :known="item.detail" :connection="connection" />
        </div>
        <p v-else-if="item.kind === 'thought'" class="process-thought">{{ item.text }}</p>
        <div v-else class="trace-line" :data-operation="item.id">
          <WebIcon :name="traceIcon(item.name)" />
          <template v-if="edit">
            <span class="trace-text" :title="edit.path">{{ edit.kind === 'created' ? '已新建' : '已编辑' }} {{ edit.path }}</span>
            <small v-if="edit.added" class="added">+{{ edit.added }}</small>
            <small v-if="edit.removed" class="removed">−{{ edit.removed }}</small>
          </template>
          <template v-else>
            <span class="trace-text" :title="action(item.name, item.target)">{{ item.status === 'succeeded' ? '已' : '' }}{{ action(item.name, item.target) }}</span>
            <small v-if="item.status === 'failed'" class="missed">未成功</small>
            <small v-else-if="item.status === 'cancelled'" class="missed">已中止</small>
            <small v-else-if="item.status === 'not_started'" class="missed">未执行</small>
            <small v-if="item.elapsed_ms && item.elapsed_ms >= 1000">{{ elapsedLabel(Math.round(item.elapsed_ms / 1000)) }}</small>
          </template>
        </div>
      </template>
      <p v-if="liveThought && thinking && (!mixed || showThoughts)" class="process-thought">{{ thinking }}</p>
      <div v-if="current" class="trace-line"><WebIcon :name="icon" /><span class="trace-text">{{ caption }}</span></div>
      <p v-else-if="liveThought && !thinking && !group.last_id">正在思考</p>
    </div>
  </details>
</template>

<style scoped>
.trace-group { min-width: 0; }
summary { display: flex; align-items: center; width: fit-content; max-width: 100%; cursor: pointer;
  list-style: none; min-height: 1.9rem; border-radius: .38rem; }
summary::-webkit-details-marker { display: none; }
.activity-mark, .activity-caret, .trace-line svg { flex: none; display: grid; place-items: center; }
.activity-mark svg, .trace-line svg { width: 1.1em; height: 1.1em; }
.activity-caption, .trace-text { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.activity-caret { width: .9em; height: .9em; }
.trace-group[open] .activity-caret { transform: rotate(90deg); }
.web-activity-body { display: grid; min-width: 0; margin: .45rem 0 .42rem .55rem;
  grid-template-columns: minmax(0, 1fr); gap: .19rem; border-left: 1px solid var(--line); }
.trace-line, .trace-options { display: flex; align-items: center; gap: .55rem; min-height: 1.86rem; }
.trace-line small { white-space: nowrap; font-variant-numeric: tabular-nums; font-size: .86em; }
.web-activity-body p { margin: .18rem 0; }
.trace-options button, .trace-error button { font-size: .84rem; color: var(--muted); }
.trace-options button:hover { color: var(--ink); }
.process-thought { color: var(--muted); white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.68; }
.missed { color: var(--control); }
.added { color: light-dark(#13784e, #71d7a5); }
.removed { color: var(--accent); }
</style>
