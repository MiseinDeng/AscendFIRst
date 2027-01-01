<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, provide, ref, shallowRef, watch } from 'vue';
import { workActivityFeed, workUpdates } from '../features/evidence/workActivity';
import { isWorkspaceId } from '../api/ids';
import { connect, messageFor, readEventStream, request, type Connection, type WorkspaceEvent } from '../api/workspace';
import { emptyActivity, getActivity } from '../features/chat/activity';
import { useChat } from '../features/chat/chat';
import { useMainTurn } from '../features/chat/useMainTurn';
import { isWorkApproval, type Approval } from '../features/chat/approval';
import { cachedPreferences, savePreferences, type Preferences } from '../features/settings/preferences';
import WebWorkbench from './WebWorkbench.vue';

const web = ref<InstanceType<typeof WebWorkbench>>();
const chat = useChat();
const connection = shallowRef<Connection>();
const activity = ref(emptyActivity());
const approvals = ref<Record<string, Approval>>({});
const announcedApprovals = new Set<string>();
const knownApprovals = computed(() => Object.values(approvals.value));
const workspaceRevision = ref(0);
watch(chat.epoch, () => {
  // A new chat does not change the work approvals owned by a ticket.
  approvals.value = Object.fromEntries(knownApprovals.value
    .filter(item => isWorkApproval(item) || ['pending', 'running'].includes(item.status)).map(item => [item.id, item]));
}, { flush: 'sync' });

const connecting = ref(true);
const connectionError = ref('');
const chatError = ref('');
const mainTurn = useMainTurn(chat, connection, connecting, queueChat, message => { chatError.value = message; });
const chatSyncError = ref('');
const activityError = ref('');
const streamError = ref('');
const updateError = computed(() => chatError.value || chatSyncError.value || activityError.value || streamError.value);
const activityRead = ref(false);
const activityAt = ref<number>();
const taskRevision = ref(0);
const assignmentFeed = workActivityFeed();
provide(workUpdates, assignmentFeed.subscribe);
const materialRevision = ref(0);
const settingsRevision = ref(0);
const decisionsRevision = ref(0);

const preferences = ref<Preferences>(cachedPreferences());
const systemTheme = matchMedia('(prefers-color-scheme: dark)');
const dark = ref(systemTheme.matches);

let eventControl: AbortController | undefined;
let reconnect: ReturnType<typeof setTimeout> | undefined;
let reconnectDelay = 750;
let generation = 0;
let hidden = false;
let chatPending = false;
let activityPending = false;
let readingChat = false;
let readingActivity = false;

function applyApproval(item: Approval) {
  if (!isWorkspaceId(item.id)) return;
  announcedApprovals.delete(item.id);
  const old = approvals.value[item.id];
  if (old && old.digest === item.digest && old.status !== 'pending' &&
    (item.status === 'pending' || (item.status === 'running' && old.status !== 'running'))) return;
  approvals.value[item.id] = item;
  if (item.status === 'succeeded' && old?.status !== 'succeeded' &&
      ['workspace', 'save_contract', 'create_ticket'].includes(item.kind)) {
    workspaceRevision.value++;
    decisionsRevision.value++;
  }
}

async function refreshApproval(current: Connection, id: string) {
  try {
    const approval = await request<Approval>(`/approvals/${id}`, current);
    if (connection.value === current && !hidden && approval.id === id) applyApproval(approval);
  } catch { /* The next activity snapshot or approval event will reconcile the card. */ }
}

async function refreshActivity(current: Connection) {
  const snapshot = await getActivity(current);
  if (current !== connection.value || hidden) return;
  activity.value = snapshot;
  activityAt.value = Date.now();
  activityRead.value = true;
  const ids = new Set(snapshot.approvals.map(item => item.id));
  for (const item of snapshot.approvals) applyApproval(item);
  const unresolved = new Set(announcedApprovals);
  for (const item of knownApprovals.value) {
    if (['pending', 'running'].includes(item.status) && !ids.has(item.id)) unresolved.add(item.id);
  }
  await Promise.all([...unresolved].map(id => refreshApproval(current, id)));
}

async function queueChat(current: Connection) {
  if (current !== connection.value || hidden) return;
  chatPending = true;
  if (readingChat || connecting.value) return;
  readingChat = true;
  try {
    while (chatPending && current === connection.value && !hidden) {
      chatPending = false;
      const wasStopping = chat.activeTurn.value?.stopping;
      await chat.changes(current);
      if (current !== connection.value || hidden) return;
      chatSyncError.value = '';
      if (!wasStopping && chat.activeTurn.value?.stopping) decisionsRevision.value++;
    }
  } catch (error) {
    if (current === connection.value && !hidden) {
      chatSyncError.value = messageFor(error);
      retryConnection();
    }
  } finally {
    readingChat = false;
    if (chatPending && connection.value && connection.value !== current && !hidden) void queueChat(connection.value);
  }
}

async function queueActivity(current: Connection) {
  if (current !== connection.value || hidden) return;
  activityPending = true;
  if (readingActivity || connecting.value) return;
  readingActivity = true;
  try {
    while (activityPending && current === connection.value && !hidden) {
      activityPending = false;
      await refreshActivity(current);
      if (current === connection.value && !hidden) activityError.value = '';
    }
  } catch (error) {
    if (current === connection.value && !hidden) {
      activityError.value = messageFor(error);
      retryConnection();
    }
  } finally {
    readingActivity = false;
    if (activityPending && connection.value && connection.value !== current && !hidden) void queueActivity(connection.value);
  }
}

function stopUpdates() {
  eventControl?.abort();
  eventControl = undefined;
  if (reconnect !== undefined) clearTimeout(reconnect);
  reconnect = undefined;
}

function retryConnection() {
  if (!hidden && reconnect === undefined) {
    reconnect = setTimeout(() => { reconnect = undefined; void connectWorkspace(); }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 8000);
  }
}

function startUpdates(current: Connection) {
  const control = new AbortController();
  let autoRefresh: number | undefined;
  control.signal.addEventListener('abort', () => window.clearTimeout(autoRefresh), { once: true });
  eventControl = control;
  let cursor = current.eventCursor ?? 0;
  const epoch = current.eventEpoch ?? '';
  const accept = (event: WorkspaceEvent) => {
    if (control.signal.aborted || current !== connection.value) return;
    if (event.type === 'resync.required') { void connectWorkspace(); return; }
    if (event.id <= cursor) return;
    cursor = event.id;
    if (event.type === 'work.activity') assignmentFeed.accept(event);
    if (event.type === 'chat.updated') void queueChat(current);
    if (event.type === 'chat.updated' && (event.payload.reason === 'question' || event.payload.status === 'interrupted')) {
      decisionsRevision.value++;
    }
    if (event.type.startsWith('approval.')) {
      const id = event.payload.id ?? event.payload.approval_id;
      if (isWorkspaceId(id)) {
        if (event.type === 'approval.requested' || event.payload.status === 'pending') {
          announcedApprovals.add(id);
          void queueChat(current);
        }
        // Automatic actions also emit approval.updated. Only surface actions that called for a decision.
        if (approvals.value[id] || announcedApprovals.has(id)) void refreshApproval(current, id);
        else if (event.payload.status === 'succeeded' && autoRefresh === undefined) {
          // The public event omits the kind. Coalesce changes without reading
          // automatic actions' arguments or guessing which turn they belong to.
          autoRefresh = window.setTimeout(() => {
            autoRefresh = undefined;
            if (connection.value === current) {
              workspaceRevision.value++;
              decisionsRevision.value++;
            }
          }, 800);
        }
      }
      void queueActivity(current);
    }
    if (['ticket.updated', 'run.recorded', 'delivery.created'].includes(event.type)) {
      taskRevision.value += 1;
      void queueActivity(current);
    }
    if (event.type === 'memory.updated') materialRevision.value += 1;
    if (event.type === 'settings.updated') settingsRevision.value += 1;
  };
  void readEventStream(current, cursor, epoch, control.signal, accept, () => {
    if (control.signal.aborted || current !== connection.value) return;
    streamError.value = '';
    reconnectDelay = 750;
  }).catch(() => {}).finally(() => {
    if (!control.signal.aborted && current === connection.value) {
      streamError.value = '实时更新已断开，正在重连。';
      retryConnection();
    }
  });
}

async function connectWorkspace() {
  stopUpdates();
  const revision = ++generation;
  const initial = !connection.value;
  const follow = initial && (web.value?.nearBottom() ?? true);
  connecting.value = true;
  try {
    const current = await connect();
    if (hidden || revision !== generation) return;
    const previous = connection.value;
    const sameWorkspace = previous?.id === current.id;
    if (previous && !sameWorkspace) {
      approvals.value = {};
      announcedApprovals.clear();
      chat.clear();
      activity.value = emptyActivity();
      activityAt.value = undefined;
      activityRead.value = false;
      chatError.value = '';
    }
    connection.value = current;
    await Promise.all([sameWorkspace ? chat.resume(current) : chat.load(current), refreshActivity(current)]);
    if (revision !== generation || hidden) return;
    connectionError.value = '';
    chatSyncError.value = '';
    activityError.value = '';
    if (previous) {
      // Snapshot consumers must re-read when resuming past missed invalidations.
      taskRevision.value++;
      materialRevision.value++;
      settingsRevision.value++;
      decisionsRevision.value++;
    }
    startUpdates(current);
    if (follow) web.value?.scrollBottom();
  } catch (error) {
    if (revision !== generation || hidden) return;
    connectionError.value = messageFor(error);
    retryConnection();
  } finally {
    if (revision === generation) {
      connecting.value = false;
      const current = connection.value;
      if (current && !connectionError.value && !hidden) {
        if (chatPending) void queueChat(current);
        if (activityPending) void queueActivity(current);
      }
    }
  }
}

function changePreferences(patch: Partial<Preferences>) {
  preferences.value = savePreferences(preferences.value, patch);
}

function syncAppearance() {
  const selected = preferences.value;
  const isDark = selected.theme === 'system' ? dark.value : selected.theme === 'dark';
  const root = document.documentElement;
  root.dataset.theme = isDark ? 'dark' : 'light';
  root.dataset.reading = selected.reading;
}

function onSystemTheme(event: MediaQueryListEvent) { dark.value = event.matches; }
function onPageHide() {
  hidden = true;
  generation += 1;
  stopUpdates();
}
function onPageShow(event: PageTransitionEvent) {
  if (!event.persisted) return;
  hidden = false;
  void connectWorkspace();
}

watch([preferences, dark], syncAppearance, { immediate: true });

onMounted(() => {
  systemTheme.addEventListener('change', onSystemTheme);
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);
  void connectWorkspace();
});

onBeforeUnmount(() => {
  onPageHide();
  systemTheme.removeEventListener('change', onSystemTheme);
  window.removeEventListener('pagehide', onPageHide);
  window.removeEventListener('pageshow', onPageShow);
});
</script>

<template>
  <WebWorkbench ref="web" :key="connection?.id" :connection="connection" :main-turn="mainTurn"
    :connecting="connecting" :connection-error="connectionError" :chat="chat" :chat-error="updateError"
    :approvals="knownApprovals" :activity="activity" :activity-read="activityRead" :workspace-revision="workspaceRevision"
    :activity-at="activityAt" :activity-error="activityError || streamError" @read-work="connection && queueActivity(connection)"
    :settings-revision="settingsRevision" :task-revision="taskRevision" :material-revision="materialRevision"
    :decisions-revision="decisionsRevision"
    :preferences="preferences" @preference="changePreferences"
    @connect="connectWorkspace()" @approval="applyApproval" @refresh="() => {
      if (connection) { taskRevision++; void queueActivity(connection); }
    }" @sync="() => { chatError = ''; if (connection) void queueChat(connection); }" />
</template>
