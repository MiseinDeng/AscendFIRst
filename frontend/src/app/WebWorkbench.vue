<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { isWorkspaceId } from '../api/ids';
import { messageFor, request, type Connection, type SessionResponse } from '../api/workspace';
import { taskLink, taskTarget, type Activity, type TaskTarget } from '../features/chat/activity';
import type { Approval } from '../features/chat/approval';
import type { useChat } from '../features/chat/chat';
import { webFeed } from '../features/chat/webFeed';
import { webRecordedScope } from '../features/chat/webScope';
import { listProjects, type RegisteredProject } from '../features/intake/intake';
import type { Preferences } from '../features/settings/preferences';
import TicketHandoff from '../features/chat/TicketHandoff.vue';
import ProposalCard from '../features/chat/ProposalCard.vue';
import WebHistoryAction from '../features/chat/WebHistoryAction.vue';
import WebActivity from '../features/chat/WebActivity.vue';
import ReplyText from '../features/chat/ReplyText.vue';
import WebComposer from '../features/chat/WebComposer.vue';
import WorkPanel from '../features/tasks/WorkPanel.vue';
import WebSettings from './WebSettings.vue';
import WebIcon from './WebIcon.vue';
import brand from '../brand/B-Horizontal.svg?inline';
import reverse from '../brand/B-Horizontal-reverse.svg?inline';
import symbol from '../brand/B-Symbol.svg?inline';
import whiteSymbol from '../brand/B-Symbol-reverse.svg?inline';

const props = defineProps<{
  connection?: Connection; chat: ReturnType<typeof useChat>; activity: Activity; approvals: Approval[];
  activityRead: boolean; connecting: boolean; connectionError: string; chatError: string;
  taskRevision: number; settingsRevision: number; materialRevision: number; workspaceRevision: number;
  preferences: Preferences; preferenceError: string;
}>();
const emit = defineEmits<{
  approval: [item: Approval]; preference: [value: Partial<Preferences>];
  connect: []; sync: []; refresh: [];
}>();
const { rows, history, latest, activeTurn, inFlight, activeTool, toolRuns, approvalTurns } = props.chat;
const stream = ref<HTMLElement>();
const composer = ref<InstanceType<typeof WebComposer>>();
const panel = ref<InstanceType<typeof WorkPanel>>();
const settings = ref<InstanceType<typeof WebSettings>>();
const workButton = ref<HTMLButtonElement>();
const group = ref<HTMLElement>();
const projectId = ref('');
const projects = ref<RegisteredProject[]>([]);
const projectError = ref('');
const models = ref<SessionResponse['models']>();
const mode = ref<string>();
const accessNames: Record<string, string> = { confirm: '逐项确认', project_turbo: '工程内自动', unrestricted_turbo: '全范围自动' };
const policyLabel = computed(() => accessNames[mode.value ?? ''] || '权限待确认');
const noModel = computed(() => !!models.value && !models.value.some(item => item.default));
const projectNames = computed(() => Object.fromEntries(projects.value.map(p => [p.id, p.name])));
// Mark changes in scope using the selection saved with the user's message.
// The live picker can already point at another project.
const projectChanges = computed(() => {
  const changes = new Map<number, string>();
  let previous = 'unbound';
  for (const row of rows.value) {
    if (row.role !== 'user' || row.meta?.origin === 'forwarded') continue;
    const scope = webRecordedScope(row, id => projectNames.value[id]);
    if (!scope || scope.key === previous) continue;
    previous = scope.key;
    changes.set(row.id, scope.label);
  }
  return changes;
});
const tasks = computed(() => new Map(props.activity.tasks.map(t => [t.id, t])));
const pending = computed(() => props.approvals.filter(a => a.status === 'pending'));
const notice = ref('');
const error = ref('');
const stopRequest = shallowRef<{ connection: Connection; turnId: number }>();
const stoppingTurn = computed(() => !!stopRequest.value && stopRequest.value.connection === props.connection &&
  stopRequest.value.turnId === activeTurn.value?.id);
const dragging = ref(false);
const reading = ref(false);
const below = ref(false);
const disabled = computed(() => props.connecting || !!props.connectionError);
const initial = taskTarget(location.hash);
const visible = ref(!!initial);
const fromList = ref(false);
const target = ref(initial);
let returnFocus: HTMLElement | undefined;
let projectRequest = 0, policyRequest = 0;
const status = computed(() => {
  const active = activeTurn.value;
  if (active) {
    const queued = latest.value && latest.value.id > active.id && ['pending', 'queued'].includes(latest.value.status);
    const state = active.stopping || stoppingTurn.value ? '正在停止本轮' :
      active.waiting_ticket_id ? '正在等待工单结果' : '正在处理';
    return queued ? state + ' · 新消息已排队' : state;
  }
  if (!inFlight.value) return ['failed', 'interrupted'].includes(latest.value?.status ?? '') ? '本轮处理已中断' : '';
  if (latest.value?.waiting_ticket_id) return '正在等待工单结果';
  return latest.value?.status === 'running' ? '正在处理' : '消息已排队';
});
const received = computed(() => new Map(props.approvals.map(a => [a.id, a])));
const feed = computed(() => webFeed(rows.value, props.approvals, approvalTurns.value, turnId =>
  !!toolRuns.value.get(turnId)?.length || activeTool.value?.turn_id === turnId));
const inlineTurn = computed(() => !below.value && activeTurn.value &&
  feed.value.some(row => row.role === 'activity' && row.turn_id === activeTurn.value?.id)
  ? activeTurn.value.id : undefined);
async function refreshProjects() {
  const c = props.connection, serial = ++projectRequest;
  if (!c) return;
  try {
    const result = await listProjects(c);
    if (serial !== projectRequest || c !== props.connection) return;
    projects.value = result.projects;
    projectError.value = '';
  } catch (e) {
    if (serial === projectRequest && c === props.connection) projectError.value = messageFor(e);
  }
}
async function refreshPolicy() {
  const c = props.connection, serial = ++policyRequest;
  if (!c) return;
  const [catalog, policy] = await Promise.allSettled([
    request<Pick<SessionResponse, 'models'>>('/models', c), request<{ mode: string }>('/settings/approval', c),
  ]);
  if (c !== props.connection || serial !== policyRequest) return;
  models.value = catalog.status === 'fulfilled' ? catalog.value.models : undefined;
  mode.value = policy.status === 'fulfilled' ? policy.value.mode : undefined;
  error.value = catalog.status === 'rejected' ? messageFor(catalog.reason) : '';
}
watch(() => props.connection, c => {
  models.value = c?.session?.models;
  mode.value = c?.session?.approval_policy?.mode;
  void refreshProjects();
}, { immediate: true });
watch(() => props.settingsRevision, refreshPolicy);
watch(() => props.workspaceRevision, refreshProjects);

function nearBottom(): boolean {
  const el = stream.value;
  return !el?.clientHeight ? !below.value : el.scrollHeight - el.clientHeight - el.scrollTop < 64;
}
function scrollBottom() {
  void nextTick(() => {
    below.value = false;
    if (stream.value) stream.value.scrollTop = stream.value.scrollHeight;
  });
}
defineExpose({ nearBottom, scrollBottom });
// Decide whether to follow just before Vue updates the feed. A reader can
// scroll into history while the request for new messages is still in flight.
watch([() => rows.value.at(-1)?.id, status, () => feed.value.length], () => {
  if (!reading.value && nearBottom()) scrollBottom();
});

function readingPosition() {
  const el = stream.value;
  if (!el?.clientHeight) return;
  const top = el.getBoundingClientRect().top;
  for (const row of el.querySelectorAll<HTMLElement>('.web-thread > :is(article, .web-operation)')) {
    if (row.getBoundingClientRect().bottom <= top) continue;
    const block = Array.from(row.querySelectorAll<HTMLElement>('.web-prose > *'))
      .find(item => item.getBoundingClientRect().bottom > top) ?? row;
    return { block, offset: block.getBoundingClientRect().top - top };
  }
}
function restorePosition(position: ReturnType<typeof readingPosition>) {
  const el = stream.value;
  if (!el?.clientHeight || !position?.block.isConnected) return;
  el.scrollTop += position.block.getBoundingClientRect().top - el.getBoundingClientRect().top - position.offset;
  below.value = !nearBottom();
}
let suspended: ReturnType<typeof readingPosition>;
watch(visible, () => {
  if (stream.value?.clientHeight) suspended = nearBottom() ? undefined : readingPosition();
  void nextTick(() => {
    if (!stream.value?.clientHeight) return;
    if (suspended) restorePosition(suspended);
    else if (!below.value) scrollBottom();
    suspended = undefined;
  });
});

async function older() {
  const c = props.connection, el = stream.value;
  if (!c || !el || reading.value) return;
  reading.value = true;
  try {
    // Capture immediately before the prepend, not when the request starts.
    let position: ReturnType<typeof readingPosition>;
    const stop = watch(() => rows.value[0]?.id, () => { position = readingPosition(); }, { once: true });
    try {
      await props.chat.older(c);
      await nextTick();
    } finally { stop(); }
    if (c === props.connection) restorePosition(position);
  } catch (e) { error.value = messageFor(e); }
  finally { reading.value = false; }
}
async function reset(c: Connection) {
  composer.value?.clearDrafts();
  projectId.value = '';
  notice.value = '已开始新的主聊，后台工作保持原状。';
  try { await props.chat.load(c); }
  catch (e) { error.value = messageFor(e); }
  emit('refresh');
  composer.value?.focus();
}
async function stopTurn() {
  const c = props.connection, turn = activeTurn.value;
  if (!c || !turn || turn.stopping || stoppingTurn.value) return;
  const pending = { connection: c, turnId: turn.id };
  stopRequest.value = pending;
  try {
    const result = await request<{ turn_id: number; stopping: boolean }>('/chat/stop', c, { turn_id: turn.id });
    if (c !== props.connection) return;
    if (result.stopping && result.turn_id === turn.id && activeTurn.value?.id === turn.id) {
      activeTurn.value = { ...activeTurn.value, stopping: true };
    }
    emit('sync');
  } catch (e) {
    if (c === props.connection) error.value = messageFor(e);
  } finally {
    if (stopRequest.value === pending) stopRequest.value = undefined;
  }
}
function writeTarget(next?: TaskTarget) {
  const hash = next ? taskLink(next.id, next.anchor, next.tab).split('#')[1] : '';
  if (location.hash.slice(1) !== hash) window.history.replaceState(window.history.state, '',
    location.pathname + location.search + (hash ? '#' + hash : ''));
}
function open(next: TaskTarget, from: boolean = false) {
  if (!isWorkspaceId(next.id)) return;
  if (!visible.value) returnFocus = document.activeElement as HTMLElement;
  fromList.value = from;
  target.value = next;
  visible.value = true;
  writeTarget(next);
}
function showList() {
  if (!visible.value) returnFocus = document.activeElement as HTMLElement;
  target.value = undefined;
  visible.value = true;
  fromList.value = false;
  writeTarget();
}
function closePanel() {
  visible.value = false;
  target.value = undefined;
  fromList.value = false;
  writeTarget();
  void nextTick(() => {
    if (returnFocus?.isConnected && !returnFocus.closest('dialog')) returnFocus.focus({ preventScroll: true });
    else workButton.value?.focus({ preventScroll: true });
  });
}
function hashChange() {
  const next = taskTarget(location.hash);
  if (next) open(next);
  else if (visible.value) closePanel();
}
function follow(event: MouseEvent, id: string) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  open({ id });
}
async function locate(id: string) {
  closePanel();
  await nextTick();
  const row = document.getElementById('approval-' + id);
  const details = row?.querySelector<HTMLDetailsElement>('details[data-approval-disclosure]');
  if (details) details.open = true;
  row?.scrollIntoView({ block: 'center' });
  details?.querySelector('summary')?.focus({ preventScroll: true });
}
function shortcut(e: KeyboardEvent) {
  if (e.isComposing || e.keyCode === 229 || document.querySelector('dialog[open]')) return;
  if (e.key === 'Escape') {
    if (composer.value?.escape()) return;
    if (visible.value) {
      if (target.value && fromList.value) showList();
      else closePanel();
    }
  } else if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    showList();
    panel.value?.focusSearch();
  }
}
const icon = document.createElement('link');
const observer = new MutationObserver(refreshIcon);
const feedSize = new ResizeObserver(() => {
  const el = stream.value;
  if (!el?.clientHeight || reading.value) return;
  if (!below.value) el.scrollTop = el.scrollHeight;
  else if (nearBottom()) below.value = false;
});
function refreshIcon() { icon.href = document.documentElement.dataset.theme === 'dark' ? whiteSymbol : symbol; }
onMounted(() => {
  icon.rel = 'icon';
  refreshIcon();
  document.head.append(icon);
  if (stream.value) feedSize.observe(stream.value);
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  document.addEventListener('keydown', shortcut);
  window.addEventListener('hashchange', hashChange);
});
onBeforeUnmount(() => {
  feedSize.disconnect();
  observer.disconnect();
  icon.remove();
  document.removeEventListener('keydown', shortcut);
  window.removeEventListener('hashchange', hashChange);
});
</script>
<template>
  <div class="web-shell" :class="{ 'with-work': visible }">
    <main class="web-main" @dragover.prevent="dragging = !!$event.dataTransfer?.types.includes('Files')"
      @dragleave="dragging = false" @drop.prevent="dragging = false; composer?.drop($event)">
      <header class="web-bar web-lane">
        <div class="web-brand">
          <img class="day-mark" :src="brand" alt="AscendFIRst" />
          <img class="night-mark" :src="reverse" alt="AscendFIRst" />
        </div>
        <div class="web-actions">
          <button type="button" ref="workButton" class="web-action" aria-controls="web-work"
            aria-keyshortcuts="Control+K Meta+K" :aria-expanded="visible" title="后台工作 · Ctrl / ⌘ K"
            @click="visible && !target ? closePanel() : showList()">
            <WebIcon name="list" />后台工作<span class="web-badge" v-if="pending.length">{{ pending.length }}</span>
          </button>
          <button type="button" class="web-action" aria-label="工作区设置" title="工作区设置"
            @click="settings?.open()"><WebIcon name="gear" /></button>
        </div>
      </header>
      <div ref="group" class="web-body" :class="{ 'web-dragging': dragging }">
        <div class="web-feed" ref="stream" aria-label="主聊对话" @scroll.passive="below = !nearBottom()">
          <div class="web-thread web-lane">
            <button class="text-button" type="button" v-if="history" :disabled="reading" @click="older">更早的消息</button>
            <template v-if="!feed.length && !history && !inFlight">
              <p v-if="connecting" class="web-note" role="status">正在连接工作台…</p>
              <h1 v-else-if="!connectionError">想从哪里开始？</h1>
            </template>
            <template v-for="row in feed" :key="row.id">
              <div v-if="row.role === 'activity'" class="web-operation web-tool-line">
                <WebActivity :turn-id="row.turn_id" :tools="toolRuns.get(row.turn_id) ?? []"
                  :current="activeTool?.turn_id === row.turn_id ? activeTool.name : undefined"
                  :progress="activeTurn?.id === row.turn_id ? status : undefined" />
                <button v-if="inlineTurn === row.turn_id && !activeTurn?.stopping" class="web-quiet" type="button"
                  title="停止当前回复，后台工单继续运行" :disabled="disabled || stoppingTurn" @click="stopTurn">停止本轮</button>
              </div>
              <div v-else-if="row.role === 'operation'" :id="'approval-' + row.id" class="web-operation">
                <ProposalCard v-if="received.has(row.id)" web :approval="received.get(row.id)!" :connection="connection"
                  :disabled="disabled" @update="emit('approval', $event)" />
                <WebHistoryAction v-else :record="row.content" :connection="connection" />
              </div>
              <p v-else-if="row.role === 'workspace-operations'" class="web-note" role="heading" aria-level="2">工作区操作</p>
              <TicketHandoff v-else-if="row.role === 'assistant' && isWorkspaceId(row.ticket_id) && typeof row.content === 'string'"
                web :ticket-id="row.ticket_id" :message-id="row.id" :turn-id="row.turn_id" :text="row.content"
                :task="tasks.get(row.ticket_id)" :connection="connection" @open="follow($event, row.ticket_id!)" />
              <article v-else-if="row.role === 'user' && typeof row.content === 'string'" class="web-me"
                :data-message-id="row.id">
                <button type="button" class="web-quiet" aria-label="复用文字" title="复用文字" @click="composer?.reuse(row)">
                  <WebIcon name="redo" />
                </button>
                <div>
                  <small v-if="row.meta?.origin === 'forwarded'">来自侧聊</small>
                  <small v-else-if="projectChanges.has(row.id)" class="web-scope" :title="projectChanges.get(row.id)">
                    <WebIcon name="folder" />{{ projectChanges.get(row.id) }}
                  </small>
                  <p>{{ row.content }}</p>
                </div>
              </article>
              <article v-else-if="row.role === 'assistant' && typeof row.content === 'string'" :data-message-id="row.id">
                <ReplyText :text="row.content" />
              </article>
            </template>
          </div>
        </div>
        <div v-if="below" class="web-latest">
          <button class="web-quiet" type="button" aria-label="回到最新" @click="scrollBottom">回到最新<WebIcon name="down" /></button>
        </div>
        <div v-if="connectionError || error || chatError" role="alert" class="web-lane web-feedback">
          {{ connectionError || error || chatError }}
          <button type="button" class="text-button" :disabled="connecting" @click="error = ''; emit('connect')">重新连接</button>
        </div>
        <div v-else-if="notice" class="web-lane web-feedback" role="status">{{ notice }}
          <button type="button" class="web-quiet" aria-label="关闭提示" @click="notice = ''"><WebIcon name="close" /></button>
        </div>
        <div v-if="status && !inlineTurn" class="web-turn web-lane">
          <p class="web-note" role="status"><span v-if="inFlight" class="pulse"></span>{{ status }}</p>
          <button v-if="activeTurn && !activeTurn.stopping" class="web-quiet" type="button"
            title="停止当前回复，后台工单继续运行" :disabled="disabled || stoppingTurn" @click="stopTurn">停止本轮</button>
        </div>
        <WebComposer ref="composer" :chat="chat" :connection="connection" :disabled="disabled || !models"
          :project-id="projectId" :projects="projects" :project-error="projectError" :mode="policyLabel" :no-model="noModel"
          @project="projectId = $event" @models="settings?.open('models')" @manage="settings?.open('projects')"
          @refresh="refreshProjects" @sync="emit('sync')" @sent="notice = ''; scrollBottom()" />
      </div>
    </main>
    <WorkPanel ref="panel" :visible="visible" :target="target" :from-list="fromList" :revision="taskRevision"
      :connection="connection" :tasks="activity.tasks" :pending="pending" :loading="connecting || !activityRead"
      :project-names="projectNames" @open="open($event, true)" @navigate="open($event, fromList)"
      @close="closePanel" @back="showList" @updated="emit('refresh')" @locate="locate" />
    <WebSettings ref="settings" :connection="connection" :preferences="preferences" :in-flight="inFlight"
      :workspace-revision="workspaceRevision"
      :project-id="projectId || undefined" :preference-error="preferenceError" :settings-revision="settingsRevision"
      :material-revision="materialRevision" @preference="emit('preference', $event)" @projects="refreshProjects"
      @settings="refreshPolicy" @reset="reset" @refresh="emit('refresh')" @open="open($event)" />
  </div>
</template>
