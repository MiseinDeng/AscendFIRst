<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, provide, ref, shallowRef, watch } from 'vue';
import { workActivityFeed, workUpdates } from '../features/evidence/workActivity';
import { isWorkspaceId } from '../api/ids';
import { connect, messageFor, readEventStream, request, type Bootstrap, type Connection,
  type DesktopDiagnostics, type WorkspaceEvent } from '../api/workspace';
import { desktop, type DesktopEvent } from '../platform/desktop';
import ContextMenu from '../platform/ContextMenu.vue';
import { DesktopNotifications } from '../platform/desktop-notifications';
import { activeTasks, emptyActivity, getActivity, taskLink, taskSubtitle, taskTarget,
  type Task, type TaskTarget } from '../features/chat/activity';
import { useChat } from '../features/chat/chat';
import { useMainTurn } from '../features/chat/useMainTurn';
import { webFeed } from '../features/chat/webFeed';
import TurnProcess from '../features/chat/TurnProcess.vue';
import ReplyText from '../features/chat/ReplyText.vue';
import ProposalCard from '../features/chat/ProposalCard.vue';
import TicketHandoff from '../features/chat/TicketHandoff.vue';
import { isWorkApproval, type Approval } from '../features/chat/approval';
import { useSideChats } from '../features/chat/side-chat';
import IntakeControl from '../features/intake/IntakeControl.vue';
import { listProjects, type IntakeTarget } from '../features/intake/intake';
import EvidenceView from '../features/evidence/EvidenceView.vue';
import TaskSidebar from '../features/tasks/TaskSidebar.vue';
import { cachedPreferences, savePreferences, type Preferences } from '../features/settings/preferences';
import SettingsPanel from '../features/settings/SettingsPanel.vue';
import ModelsPanel from '../features/models/ModelsPanel.vue';
import SkillsPanel from '../features/skills/SkillsPanel.vue';
import KnowledgePanel from '../features/knowledge/KnowledgePanel.vue';
import WorkspaceOverview from '../features/workspace-menu/WorkspaceOverview.vue';
import WebWorkbench from './WebWorkbench.vue';

const web = ref<InstanceType<typeof WebWorkbench>>();

const chat = useChat(true, !desktop.available, !desktop.available, !desktop.available);
const { handoffsByMessage, history, inFlight, activeTurn } = chat;
const connection = shallowRef<Connection>();
const sides = useSideChats(connection);
const { active: side, tabs: sideTabs, activeId: sideId, creating: sideCreating, error: sideError } = sides;
const activity = ref(emptyActivity());
const tasksById = computed(() => new Map(activity.value.tasks.map(task => [task.id, task])));
const notificationObserver = new DesktopNotifications();
const approvals = ref<Record<string, Approval>>({});
const announcedApprovals = new Set<string>();
const knownApprovals = computed(() => Object.values(approvals.value));
const workspaceRevision = ref(0);
watch(chat.epoch, () => {
  if (desktop.available) return;
  // A new chat does not change the work approvals owned by a ticket.
  approvals.value = Object.fromEntries(knownApprovals.value
    .filter(item => isWorkApproval(item) || ['pending', 'running'].includes(item.status)).map(item => [item.id, item]));
}, { flush: 'sync' });
const pending = computed(() => knownApprovals.value.filter(item => item.status === 'pending'));
const liveTasks = computed(() => activeTasks(activity.value.tasks));
const blockedTasks = computed(() => activity.value.tasks.filter(task => task.status === 'blocked'));
const capsule = computed(() => [liveTasks.value.length ? `${liveTasks.value.length} 研究中` : '',
  blockedTasks.value.length ? `${blockedTasks.value.length} 已阻塞` : '',
  pending.value.length ? `${pending.value.length} 待审批` : ''].filter(Boolean).join(' · '));

const connecting = ref(true);
const connectionError = ref('');
const chatError = ref('');
const mainTurn = useMainTurn(chat, connection, connecting, queueChat, message => { chatError.value = message; });
const { preview, previewTurn, processes, finalizing, status: turnStatus, stoppingTurn, stopTurn } = mainTurn;
// The native shell owns its approval cards and keeps handoffs attached to the
// question. It shares the ordered process and stream with the Web workbench.
const ordered = computed(() => webFeed(chat.rows.value.filter(row => row.role !== 'approval'),
  [], new Map(), turnId => processes.value.has(turnId), previewTurn.value));
const chatSyncError = ref('');
const activityError = ref('');
const streamError = ref('');
const updateError = computed(() => chatError.value || chatSyncError.value || activityError.value || streamError.value);
const chatNotice = ref('');
const activityRead = ref(false);
const activityAt = ref<number>();
const taskRevision = ref(0);
const assignmentFeed = workActivityFeed();
if (!desktop.available) provide(workUpdates, assignmentFeed.subscribe);
const materialRevision = ref(0);
const settingsRevision = ref(0);
const decisionsRevision = ref(0);
const submitting = ref(false);
const readingOlder = ref(false);
const drawerOpen = ref(false);
const dragging = ref(false);
const mainDraft = ref('');
const binding = ref<{ id: string; title?: string }>();
const draft = computed({ get: () => side.value?.draft ?? mainDraft.value, set: value => {
  if (side.value) side.value.draft = value;
  else mainDraft.value = value;
} });

const workspaceMenu = ref<HTMLDialogElement>();
const workspacePanel = ref<HTMLDialogElement>();
const settings = ref<HTMLDialogElement>();
const diagnostics = ref<HTMLDialogElement>();
const forwardPanel = ref<HTMLDialogElement>();
const deletePanel = ref<HTMLDialogElement>();
const quitPanel = ref<HTMLDialogElement>();
const stream = ref<HTMLElement>();
const input = ref<HTMLTextAreaElement>();
const sidebarToggle = ref<HTMLButtonElement>();
const taskSidebar = ref<InstanceType<typeof TaskSidebar>>();
const evidenceBack = ref<HTMLButtonElement>();
const intakePanel = ref<InstanceType<typeof IntakeControl>>();
const forwardDraft = ref('');
const forwardSource = ref('');
const forwarding = ref(false);
const forwardError = ref('');
const deleting = ref(false);
const deleteError = ref('');
const focusTarget = ref<TaskTarget>();
let returnFocus: HTMLElement | undefined;
const wideWindow = matchMedia('(min-width: 1120px)');
const extraWideWindow = matchMedia('(min-width: 1280px)');
const wide = ref(wideWindow.matches);
const extraWide = ref(extraWideWindow.matches);
const sidebarOverlay = computed(() => !wide.value || (!!focusTarget.value && !extraWide.value));
const sidebarPreference = ref(true);
const sidebarOverlayOpen = ref(false);
const sidebarOpen = computed(() => sidebarOverlay.value ? sidebarOverlayOpen.value : sidebarPreference.value);
const sidebarCovering = computed(() => sidebarOverlay.value && sidebarOpen.value);

const preferences = ref<Preferences>({ ...cachedPreferences(), preferred_shell: 'chat' });
const preferenceBusy = ref(false);
const preferenceError = ref('');
const systemTheme = matchMedia('(prefers-color-scheme: dark)');
const dark = ref(systemTheme.matches);
const maximized = ref(false);
const engine = ref<DesktopDiagnostics>();
const engineBusy = ref(false);
const engineError = ref('');
const forceRequired = ref(false);
const quitBusy = ref(false);
const quitError = ref('');
const stopTasks = ref<Task[]>([]);

const labels = { models: '配置模型', skills: '技能与资料', knowledge: '经验记忆', overview: '工程与执行目标' };
type Panel = keyof typeof labels;
const panel = ref<Panel>('overview');
let eventControl: AbortController | undefined;
let reconnect: ReturnType<typeof setTimeout> | undefined;
let heartbeat: ReturnType<typeof setInterval> | undefined;
let reconnectDelay = 750;
let generation = 0;
let hidden = false;
let chatPending = false;
let activityPending = false;
let readingChat = false;
let readingActivity = false;

function show(dialog?: HTMLDialogElement) { if (dialog && !dialog.open) dialog.showModal(); }
function focusComposer() { void nextTick(() => input.value?.focus({ preventScroll: true })); }
function nearBottom() {
  if (web.value) return web.value.nearBottom();
  const element = stream.value;
  return !element || element.scrollHeight - element.scrollTop - element.clientHeight < 90;
}
function scrollBottom() {
  if (web.value) { web.value.scrollBottom(); return; }
  void nextTick(() => { if (stream.value) stream.value.scrollTop = stream.value.scrollHeight; });
}
function chooseTab(id: string) {
  sides.activeId.value = id;
  drawerOpen.value = false;
  scrollBottom();
  focusComposer();
}

async function newSide() {
  await sides.create(binding.value?.id);
  if (side.value) chooseTab(side.value.id);
}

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

function locateApproval(id: string) {
  drawerOpen.value = false;
  document.getElementById(`approval-${id}`)?.scrollIntoView({ block: 'nearest' });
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
  notificationObserver.observe(current.id, snapshot);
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
      const follow = !web.value && !side.value && nearBottom();
      const wasStopping = chat.activeTurn.value?.stopping;
      await chat.changes(current);
      if (current !== connection.value || hidden) return;
      chatSyncError.value = '';
      if (!wasStopping && chat.activeTurn.value?.stopping) decisionsRevision.value++;
      if (follow) scrollBottom();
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
    if (event.type === 'work.activity' && !desktop.available) assignmentFeed.accept(event);
    if (event.type === 'chat.updated') void queueChat(current);
    if (event.type === 'chat.updated' && (event.payload.reason === 'question' || event.payload.status === 'interrupted')) {
      decisionsRevision.value++;
    }
    if (event.type.startsWith('approval.')) {
      const id = event.payload.id ?? event.payload.approval_id;
      if (isWorkspaceId(id)) {
        if (!desktop.available && (event.type === 'approval.requested' || event.payload.status === 'pending')) {
          announcedApprovals.add(id);
          void queueChat(current);
        }
        // Automatic actions also emit approval.updated. Only surface actions that called for a decision.
        if (desktop.available || approvals.value[id] || announcedApprovals.has(id)) void refreshApproval(current, id);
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

const sidebarKey = (id: string) => `ascendfirst.sidebar.${id}`;

async function connectWorkspace(boot?: Bootstrap) {
  stopUpdates();
  const revision = ++generation;
  const initial = !connection.value;
  const follow = nearBottom();
  connecting.value = true;
  try {
    const current = await connect(boot);
    if (hidden || revision !== generation) return;
    const previous = connection.value;
    const sameWorkspace = previous?.id === current.id;
    if (previous && (!sameWorkspace || current.eventEpoch !== previous.eventEpoch)) sides.clear();
    if (previous && !sameWorkspace) {
      approvals.value = {};
      announcedApprovals.clear();
      chat.clear();
      binding.value = undefined;
      focusTarget.value = undefined;
      activity.value = emptyActivity();
      activityAt.value = undefined;
      activityRead.value = false;
      chatError.value = '';
    }
    connection.value = current;
    try { sidebarPreference.value = localStorage.getItem(sidebarKey(current.id)) !== 'closed'; }
    catch { /* Local layout storage is optional. */ }
    const [, , registered] = await Promise.all([sameWorkspace ? chat.resume(current) : chat.load(current),
      refreshActivity(current),
      desktop.available ? listProjects(current) : undefined]);
    if (revision !== generation || hidden) return;
    if (registered && binding.value && !registered.projects.some(project => project.id === binding.value?.id && !project.archived)) {
      binding.value = undefined;
    }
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
    if (initial && desktop.available) {
      const target = taskTarget(location.hash);
      if (target) openTask(target);
      void desktop.listenIntents(handleIntent).catch(() => {});
    }
    if (!side.value && follow && (!web.value || initial)) scrollBottom();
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

async function send() {
  if (!draft.value.trim() || !connection.value || connecting.value || connectionError.value) return;
  if (side.value) { await sides.send(); scrollBottom(); return; }
  if (submitting.value) return;
  const current = connection.value;
  const message = mainDraft.value;
  submitting.value = true;
  chatError.value = '';
  chatNotice.value = '';
  try {
    await chat.send(current, { message, project_id: binding.value?.id ?? null });
    if (current === connection.value && mainDraft.value === message) mainDraft.value = '';
    await queueChat(current);
    if (!side.value) scrollBottom();
  } catch (error) { chatError.value = messageFor(error); }
  finally { submitting.value = false; }
}

function onEnter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229 || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return;
  event.preventDefault();
  void send();
}

async function loadOlder() {
  const current = connection.value;
  if (!current || readingOlder.value || !stream.value) return;
  const before = stream.value.scrollHeight;
  const offset = stream.value.scrollTop;
  readingOlder.value = true;
  try {
    await chat.older(current);
    await nextTick();
    if (stream.value) stream.value.scrollTop = offset + stream.value.scrollHeight - before;
  } catch (error) { chatError.value = messageFor(error); }
  finally { readingOlder.value = false; }
}

function editForward(message: string) {
  if (!side.value) return;
  forwardSource.value = side.value.id;
  forwardDraft.value = message;
  forwardError.value = '';
  show(forwardPanel.value);
}

async function forward() {
  if (forwarding.value || !forwardDraft.value.trim()) return;
  forwarding.value = true;
  forwardError.value = '';
  try {
    await sides.forward(forwardSource.value, forwardDraft.value);
    forwardPanel.value?.close();
    chooseTab('');
    chatNotice.value = '转交已排队，将写入主对话原文。需要回复时，请在主对话发送消息。';
    if (connection.value) await queueChat(connection.value);
  } catch (error) { forwardError.value = messageFor(error); }
  finally { forwarding.value = false; }
}

async function resetChat() {
  workspaceMenu.value?.close();
  if (!connection.value) return;
  try {
    await request('/chat/reset', connection.value, {});
    await chat.load(connection.value);
    chooseTab('');
    chatNotice.value = '已开始新的主对话上下文，原始历史仍然保留。';
  } catch (error) { chatError.value = messageFor(error); }
}

async function deleteHistory() {
  if (!connection.value || deleting.value) return;
  deleting.value = true;
  deleteError.value = '';
  try {
    await request('/chat/history', connection.value, { confirm: true }, { method: 'DELETE' });
    await chat.load(connection.value);
    deletePanel.value?.close();
    chooseTab('');
  } catch (error) { deleteError.value = messageFor(error); }
  finally { deleting.value = false; }
}

function bindRegistered(project: { id: string; title?: string }) {
  if (!isWorkspaceId(project.id)) return;
  binding.value = project;
  workspacePanel.value?.close();
  chooseTab('');
}

function bindTarget(target: IntakeTarget) { bindRegistered({ id: target.project_id, title: target.project_name }); }
function appendReference(text: string) { mainDraft.value += `${mainDraft.value ? '\n\n' : ''}${text}`; chooseTab(''); }

function toggleSidebar() {
  if (sidebarOverlay.value) {
    sidebarOverlayOpen.value = !sidebarOverlayOpen.value;
    if (sidebarOverlayOpen.value) void nextTick(() => taskSidebar.value?.focusEntry());
    else sidebarToggle.value?.focus({ preventScroll: true });
    return;
  }
  sidebarPreference.value = !sidebarPreference.value;
  if (connection.value) {
    try { localStorage.setItem(sidebarKey(connection.value.id), sidebarPreference.value ? 'open' : 'closed'); }
    catch { /* Use the in-memory layout. */ }
  }
}

function openTask(target: TaskTarget, trigger?: HTMLElement) {
  if (!isWorkspaceId(target.id)) return;
  const hash = taskLink(target.id, target.anchor, target.tab).split('#')[1] ?? '';
  const checked = taskTarget(hash);
  if (!checked) return;
  if (!focusTarget.value) returnFocus = trigger ?? (document.activeElement as HTMLElement | undefined);
  sidebarOverlayOpen.value = false;
  focusTarget.value = checked;
  historyReplace(hash);
  void nextTick(() => evidenceBack.value?.focus({ preventScroll: true }));
}

function historyReplace(hash = '') {
  if (location.hash.replace(/^#/, '') !== hash) {
    window.history.replaceState(window.history.state, '', `${location.pathname}${location.search}${hash ? `#${hash}` : ''}`);
  }
}

function closeTask() {
  focusTarget.value = undefined;
  historyReplace();
  if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
  else focusComposer();
  returnFocus = undefined;
}

function followTask(event: MouseEvent, id: string) {
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  openTask({ id }, event.currentTarget as HTMLElement);
}

function referenceTask() {
  const target = focusTarget.value;
  if (!target) return;
  const task = activity.value.tasks.find(item => item.id === target.id);
  if (isWorkspaceId(task?.project_id)) binding.value = { id: task.project_id };
  closeTask();
  appendReference(`工单 ${target.id}`);
}

function reviseTask() {
  const id = focusTarget.value?.id;
  if (!id) return;
  referenceTask();
  mainDraft.value += '\n请修订这张工单的验收条款。\n';
  focusComposer();
}

function showPanel(next: Panel) {
  workspaceMenu.value?.close();
  settings.value?.close();
  panel.value = next;
  show(workspacePanel.value);
}

async function changePreferences(patch: Partial<Preferences>) {
  preferenceBusy.value = true;
  preferenceError.value = '';
  try { preferences.value = await savePreferences(preferences.value, { ...patch, preferred_shell: 'chat' }); }
  catch (error) { preferenceError.value = messageFor(error); }
  finally { preferenceBusy.value = false; }
}

async function syncAppearance() {
  const selected = preferences.value;
  const isDark = selected.theme === 'system' ? dark.value : selected.theme === 'dark';
  const root = document.documentElement;
  root.dataset.theme = isDark ? 'dark' : 'light';
  root.dataset.reading = selected.reading;
  if (desktop.available) {
    const material = await desktop.invoke<string>('desktop_set_backdrop',
      { material: selected.backdrop, dark: isDark }).catch(() => 'solid');
    if (selected === preferences.value && root.dataset.theme === (isDark ? 'dark' : 'light')) {
      root.dataset.backdrop = ['mica', 'acrylic'].includes(material) ? material : 'solid';
    }
  }
}

async function openDiagnostics() {
  workspaceMenu.value?.close();
  settings.value?.close();
  show(diagnostics.value);
  if (!desktop.available || engineBusy.value) return;
  engineBusy.value = true;
  engineError.value = '';
  try { engine.value = await desktop.invoke('desktop_engine_diagnostics'); }
  catch (error) { engineError.value = messageFor(error); }
  finally { engineBusy.value = false; }
}

async function restart(force: boolean) {
  if (engineBusy.value) return;
  engineBusy.value = true;
  forceRequired.value = false;
  engineError.value = '';
  try {
    const boot = await desktop.invoke<Bootstrap>('desktop_restart_engine', { force });
    if (!boot.ready) throw new Error(boot.error ?? '引擎未能重启。');
    await connectWorkspace(boot);
    engine.value = await desktop.invoke('desktop_engine_diagnostics');
  } catch (error) {
    engineError.value = messageFor(error);
    forceRequired.value = !force && /^仍有\s+\d+\s+项活跃研究任务/.test(engineError.value);
  } finally { engineBusy.value = false; }
}

async function quit(mode: 'detach_if_active' | 'stop_all') {
  if (quitBusy.value) return;
  quitBusy.value = true;
  quitError.value = '';
  try { await desktop.invoke('desktop_quit_app', { mode }); quitPanel.value?.close(); }
  catch (error) {
    if (quitPanel.value?.open) quitError.value = messageFor(error);
    else engineError.value = messageFor(error);
  } finally { quitBusy.value = false; }
}

function openPath(path: string) { void desktop.invoke('desktop_open_path', { path }).catch(error => { engineError.value = messageFor(error); }); }
function refreshMaximized() { void desktop.controls?.isMaximized().then(value => { maximized.value = value; }).catch(() => {}); }
function windowAction(action: 'minimize' | 'hide' | 'toggleMaximize') {
  void desktop.controls?.[action]().then(refreshMaximized).catch(error => { chatError.value = messageFor(error); });
}

function handleIntent({ event, payload }: DesktopEvent): boolean {
  if (hidden) return false;
  if (event === 'desktop://open-new-task') intakePanel.value?.open();
  else if (event === 'desktop://open-engine-diagnostics') void openDiagnostics();
  else if (event === 'desktop://focus-task') {
    if (!connection.value) return false;
    const target = payload as { task_id?: unknown; id?: unknown; tab?: string; anchor?: string } | null;
    const id = typeof payload === 'string' ? payload : target?.task_id ?? target?.id;
    if (isWorkspaceId(id)) {
      for (const dialog of document.querySelectorAll<HTMLDialogElement>('dialog[open]')) dialog.close();
      openTask({ id, tab: target?.tab, anchor: target?.anchor });
    }
  } else if (event === 'desktop://confirm-stop-all-quit') {
    const items = (payload as { active_tasks?: Task[] })?.active_tasks;
    stopTasks.value = Array.isArray(items) ? items : [];
    quitError.value = '';
    show(quitPanel.value);
  }
  return true;
}

function listenDesktop() {
  void desktop.listenIntents(handleIntent).catch(() => {});
  desktop.listenEphemeral('desktop://error', payload => { chatError.value = messageFor(payload); });
  desktop.listenEphemeral('desktop://drag-hover', payload => { dragging.value = Boolean((payload as { active?: boolean })?.active); });
  desktop.listenEphemeral('desktop://drag-drop', payload => {
    dragging.value = false;
    if (!hidden && !side.value) intakePanel.value?.handleDesktopDrop(payload);
  });
}

function browserDrag(event: DragEvent) {
  if (side.value || !event.dataTransfer?.types.includes('Files')) return;
  event.preventDefault();
  dragging.value = true;
}

function browserDrop(event: DragEvent) {
  if (!event.dataTransfer?.types.includes('Files')) return;
  event.preventDefault();
  dragging.value = false;
  if (!side.value) intakePanel.value?.handleBrowserDrop(event);
}

function onShortcut(event: KeyboardEvent) {
  if (!desktop.available) return;
  if (event.isComposing || event.keyCode === 229 || event.altKey) return;
  if (document.querySelector('dialog[open]')) return;
  if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === 'b') {
    event.preventDefault();
    if (!event.repeat) toggleSidebar();
  } else if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    show(workspaceMenu.value);
  } else if (event.key === 'Escape') {
    if (sidebarCovering.value) toggleSidebar();
    else if (focusTarget.value) closeTask();
    else if (drawerOpen.value) drawerOpen.value = false;
    else if (side.value) chooseTab('');
  }
}

function onSystemTheme(event: MediaQueryListEvent) { dark.value = event.matches; }
function onWidth() { wide.value = wideWindow.matches; extraWide.value = extraWideWindow.matches; }
function onHash() {
  if (!desktop.available) return;
  const target = taskTarget(location.hash);
  if (target) openTask(target);
  else if (focusTarget.value) closeTask();
}
function onPageHide() {
  hidden = true;
  generation += 1;
  stopUpdates();
  sides.clear(connection.value);
  void desktop.stopListening();
}
function onPageShow(event: PageTransitionEvent) {
  if (!event.persisted) return;
  hidden = false;
  listenDesktop();
  void connectWorkspace();
}

watch([preferences, dark], () => void syncAppearance(), { immediate: true });
watch(sidebarOverlay, () => { sidebarOverlayOpen.value = false; });
watch(preview, () => {
  if (desktop.available && !side.value && nearBottom()) scrollBottom();
});
watch(() => [side.value?.messages.length, side.value?.busy], () => { if (side.value) scrollBottom(); });

onMounted(() => {
  systemTheme.addEventListener('change', onSystemTheme);
  wideWindow.addEventListener('change', onWidth);
  extraWideWindow.addEventListener('change', onWidth);
  window.addEventListener('resize', refreshMaximized);
  window.addEventListener('hashchange', onHash);
  window.addEventListener('pagehide', onPageHide);
  window.addEventListener('pageshow', onPageShow);
  document.addEventListener('keydown', onShortcut);
  if (desktop.available) {
    heartbeat = setInterval(() => { if (!hidden) void sides.heartbeat(); }, 30_000);
    listenDesktop();
    refreshMaximized();
  }
  void connectWorkspace();
});

onBeforeUnmount(() => {
  onPageHide();
  if (heartbeat !== undefined) clearInterval(heartbeat);
  systemTheme.removeEventListener('change', onSystemTheme);
  wideWindow.removeEventListener('change', onWidth);
  extraWideWindow.removeEventListener('change', onWidth);
  window.removeEventListener('resize', refreshMaximized);
  window.removeEventListener('hashchange', onHash);
  window.removeEventListener('pagehide', onPageHide);
  window.removeEventListener('pageshow', onPageShow);
  document.removeEventListener('keydown', onShortcut);
});
</script>

<template>
  <WebWorkbench v-if="!desktop.available" ref="web" :key="connection?.id" :connection="connection" :main-turn="mainTurn"
    :connecting="connecting" :connection-error="connectionError" :chat="chat" :chat-error="updateError"
    :approvals="knownApprovals" :activity="activity" :activity-read="activityRead" :workspace-revision="workspaceRevision"
    :activity-at="activityAt" :activity-error="activityError || streamError" @read-work="connection && queueActivity(connection)"
    :settings-revision="settingsRevision" :task-revision="taskRevision" :material-revision="materialRevision"
    :decisions-revision="decisionsRevision"
    :preferences="preferences" :preference-error="preferenceError" @preference="changePreferences"
    @connect="connectWorkspace()" @approval="applyApproval" @refresh="() => {
      if (connection) { taskRevision++; void queueActivity(connection); }
    }" @sync="() => { chatError = ''; if (connection) void queueChat(connection); }" />
  <template v-else>
  <header class="titlebar">
    <button ref="sidebarToggle" type="button" class="task-sidebar-toggle" :aria-expanded="sidebarOpen"
      aria-controls="task-sidebar" aria-keyshortcuts="Control+B Meta+B"
      :aria-label="sidebarOpen ? '收起算子任务栏' : '展开算子任务栏'" @click="toggleSidebar">
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor"
        stroke-width="1.2" aria-hidden="true" focusable="false">
        <rect x="1.8" y="2.6" width="12.4" height="10.8" rx="1.6" />
        <path d="M6 2.8v10.4" />
      </svg>
    </button>
    <button class="workspace-button" data-context-appearance aria-haspopup="dialog" @click="show(workspaceMenu)">
      <strong>AscendFIRst</strong><span aria-hidden="true">·</span><span class="workspace-name">{{ connection?.name ?? '工作区' }}</span><span aria-hidden="true">⌄</span>
    </button>
    <div class="drag-region" :data-tauri-drag-region="desktop.available ? '' : undefined"></div>
    <div v-if="desktop.available" class="window-controls">
      <button aria-label="最小化" title="最小化" @click="windowAction('minimize')">−</button>
      <button :aria-label="maximized ? '还原窗口' : '最大化'" :title="maximized ? '还原窗口' : '最大化'"
        @click="windowAction('toggleMaximize')">{{ maximized ? '❐' : '□' }}</button>
      <button aria-label="隐藏到托盘" title="隐藏到托盘" @click="windowAction('hide')">×</button>
    </div>
  </header>

  <div class="workbench" :class="{ 'has-evidence': focusTarget, 'has-docked-sidebar': sidebarOpen && !sidebarOverlay }">
    <div v-if="sidebarCovering" class="task-sidebar-scrim" aria-hidden="true" @click="toggleSidebar"></div>
    <TaskSidebar ref="taskSidebar" :tasks="activity.tasks" :visible="sidebarOpen" :overlay="sidebarOverlay"
      :loading="connecting || (!!connection && !activityRead)" :current-id="focusTarget?.id" @select="(id, trigger) => openTask({ id }, trigger)" />

    <main class="chat-main" data-context-appearance :inert="(!!focusTarget && !wide) || sidebarCovering || undefined"
      @dragover="browserDrag" @drop="browserDrop" @dragleave="dragging = false">
      <header class="chat-top">
        <nav class="chat-tabs" aria-label="对话页签">
          <button class="text-button" type="button" :aria-pressed="!sideId" @click="chooseTab('')">主对话</button>
          <div v-for="item in sideTabs" :key="item.id" class="side-tab">
            <button class="text-button" type="button" :aria-pressed="item.id === sideId" @click="chooseTab(item.id)">{{ item.title }}</button>
            <button class="text-button tab-close" type="button" :aria-label="`关闭${item.title}`" @click="sides.close(item.id)">×</button>
          </div>
          <button class="text-button" type="button" :disabled="!connection || connecting || sideCreating" @click="newSide">新建临时对话</button>
        </nav>
        <p v-if="side" class="side-notice">临时对话仅供只读探索，关闭页签后清除。文件写入、工单操作和记忆管理可在主对话进行。</p>
        <div v-if="connectionError" class="offline" role="status">
          <strong>工作台暂时无法连接</strong><span>{{ connectionError }}</span>
          <div class="panel-actions"><button class="secondary" :disabled="connecting" @click="connectWorkspace()">重试连接</button>
          <button v-if="desktop.available" class="secondary" @click="openDiagnostics">引擎诊断</button></div>
        </div>
      </header>

      <section ref="stream" class="stream" :aria-label="side?.title ?? '主对话'">
        <template v-if="side">
          <div v-if="!side.messages.length" class="empty"><p>这段临时对话仅在当前页签中保留。</p></div>
          <div v-else class="messages">
            <article v-for="(message, index) in side.messages" :key="index" class="message" :class="message.role" data-context-selection>
              <p>{{ message.content }}</p>
              <button type="button" class="text-button" @click="editForward(message.content)">转交主对话</button>
            </article>
            <p v-if="side.busy" class="stage" role="status"><span class="pulse" aria-hidden="true"></span> 正在生成答复</p>
            <p v-if="side.notice" role="status">{{ side.notice }}</p>
          </div>
        </template>
        <template v-else>
          <div v-if="connecting && !ordered.length" class="empty connecting" role="status">正在连接工作台…</div>
          <div v-else-if="!ordered.length && !knownApprovals.length && !connectionError" class="empty">
            <h1>今天想研究什么？</h1>
          </div>
          <div v-if="ordered.length || knownApprovals.length || inFlight" class="messages">
            <button v-if="history" class="text-button history" :disabled="readingOlder" @click="loadOlder">更早的消息</button>
            <template v-for="message in ordered" :key="message.id">
              <TurnProcess v-if="message.role === 'activity'" :activity="processes.get(message.turn_id)!"
                :finalizing="finalizing === message.turn_id" />
              <article v-else-if="message.role === 'preview'" class="message assistant web-streaming" aria-label="正在生成的回复" aria-busy="true">
                <ReplyText :text="preview" streaming />
              </article>
              <template v-else-if="message.role === 'assistant' || message.role === 'user'">
                <article v-if="!message.ticket_id" class="message" :class="message.role" tabindex="-1"
                  data-context-selection :data-message-id="message.id">
                  <small v-if="message.meta?.origin === 'forwarded'">来自临时对话</small>
                  <ReplyText v-if="message.role === 'assistant' && !message.meta?.kind && typeof message.content === 'string'"
                    :text="message.content" hide-copy />
                  <p v-else>{{ message.content }}</p>
                </article>
                <TicketHandoff v-for="handoff in handoffsByMessage.get(message.id)" :key="handoff.id"
                  :ticket-id="handoff.ticketId" :message-id="handoff.id" :turn-id="handoff.turn_id" :text="handoff.text"
                  :task="tasksById.get(handoff.ticketId)" :connection="connection" @open="followTask($event, handoff.ticketId)" />
              </template>
            </template>
            <div v-for="approval in knownApprovals" :key="approval.id" :id="`approval-${approval.id}`">
              <ProposalCard :approval="approval" :connection="connection" :disabled="connecting || !!connectionError" @update="applyApproval" />
            </div>
          </div>
        </template>
      </section>

      <div class="dock">
        <div v-if="!side && (activeTurn || turnStatus)" class="web-turn">
          <p v-if="turnStatus" class="web-note" role="status"><span v-if="inFlight" class="pulse" aria-hidden="true"></span>{{ turnStatus }}</p>
          <button v-if="activeTurn && !activeTurn.stopping" class="web-quiet web-stop" type="button"
            title="停止当前回复，后台工单继续运行" :disabled="connecting || !!connectionError || stoppingTurn" @click="stopTurn">停止本轮</button>
        </div>
        <aside v-if="drawerOpen && !side" id="activity-drawer" class="drawer" aria-labelledby="activity-title">
          <div class="panel-head"><h2 id="activity-title">任务与待审批事项</h2>
            <button class="icon-button" aria-label="关闭任务概览" @click="drawerOpen = false">×</button></div>
          <a v-for="task in [...liveTasks, ...blockedTasks]" :key="task.id" class="drawer-item" :href="taskLink(task.id)"
            :data-context-task="task.id" @click="followTask($event, task.id)">{{ task.title || task.id }}<small>{{ taskSubtitle(task) }}</small></a>
          <button v-for="item in pending" :key="item.id" type="button" class="text-button drawer-item"
            @click="locateApproval(item.id)">核对审批</button>
        </aside>
        <button v-if="capsule && !side" class="activity" :aria-expanded="drawerOpen" aria-controls="activity-drawer"
          @click="drawerOpen = !drawerOpen"><span class="pulse" aria-hidden="true"></span>{{ capsule }}</button>
        <p v-if="(side ? side.error : updateError) || sideError" class="error composer-error" role="alert">
          {{ (side ? side.error : updateError) || sideError }}</p>
        <p v-if="chatNotice && !side" class="side-notice" role="status">{{ chatNotice }}</p>
        <form class="composer" :data-dragging="dragging ? 'true' : undefined" @submit.prevent="send">
          <div v-if="binding && !side" class="target-chip"><span>工程 · {{ binding.title || binding.id }}</span>
            <button type="button" aria-label="移除工程绑定" @click="binding = undefined">×</button></div>
          <textarea ref="input" v-model="draft" aria-label="消息" data-context-edit placeholder="输入消息…" rows="2" @keydown.enter="onEnter"></textarea>
          <div class="composer-actions">
            <button v-if="!side" type="button" class="text-button" aria-haspopup="dialog" @click="intakePanel?.open()">＋ 添加材料</button>
            <button v-if="draft.trim()" type="submit" class="send"
              :disabled="(side ? side.busy : submitting) || connecting || !!connectionError || !connection">发送</button>
          </div>
        </form>
      </div>
    </main>

    <section v-if="focusTarget" class="evidence-pane" aria-label="证据与交付视窗" :inert="sidebarCovering || undefined">
      <div class="evidence-toolbar">
        <button ref="evidenceBack" class="text-button" type="button" @click="closeTask">← 返回对话</button>
        <button class="text-button" type="button" @click="referenceTask">引用到主对话</button>
      </div>
      <EvidenceView v-if="connection" :connection="connection" :task-id="focusTarget.id" :tab="focusTarget.tab"
        :revision="taskRevision" :anchor="focusTarget.anchor" @navigate="openTask" @revise="reviseTask" @updated="() => {
          taskRevision += 1; if (connection) void queueActivity(connection);
        }" />
      <p v-else class="evidence-loading" role="status">{{ connectionError || '正在连接工作台…' }}</p>
    </section>
  </div>

  <dialog ref="workspaceMenu" class="workspace-menu" aria-labelledby="workspace-menu-title">
    <form class="panel-head" method="dialog"><h2 id="workspace-menu-title">工作区</h2>
      <button class="icon-button" aria-label="关闭工作区菜单">×</button></form>
    <div class="workspace-commands">
      <button v-for="(label, key) in labels" :key="key" class="text-button" type="button" @click="showPanel(key)">{{ label }}</button>
      <button class="text-button" type="button" @click="workspaceMenu?.close(); show(settings)">工作区设置</button>
      <button v-if="desktop.available" class="text-button" type="button" @click="openDiagnostics">引擎诊断</button>
      <button class="text-button" type="button" :disabled="!connection" title="开始新的主对话上下文，保留原始历史" @click="resetChat">开始新的主对话</button>
      <button class="text-button" type="button" :disabled="!connection || inFlight" @click="workspaceMenu?.close(); deleteError = ''; show(deletePanel)">删除主对话历史</button>
    </div>
  </dialog>

  <dialog ref="workspacePanel" class="workspace-panel" aria-labelledby="workspace-panel-title">
    <form class="panel-head" method="dialog"><h2 id="workspace-panel-title">{{ labels[panel] }}</h2>
      <button class="icon-button" aria-label="关闭管理面板">×</button></form>
    <template v-if="connection">
      <ModelsPanel v-if="panel === 'models'" :connection="connection" />
      <SkillsPanel v-else-if="panel === 'skills'" :connection="connection" />
      <KnowledgePanel v-else-if="panel === 'knowledge'" :key="materialRevision" :connection="connection"
         :project-id="binding?.id" @open-task="(id, evidence) => { workspacePanel?.close(); openTask({ id, anchor: evidence }); }" />
      <WorkspaceOverview v-else :connection="connection" :environment-revision="settingsRevision" @bind="bindRegistered" />
    </template>
    <p v-else role="status">工作台尚未连接。</p>
  </dialog>

  <dialog ref="settings" aria-labelledby="settings-title">
    <SettingsPanel :connection="connection" :error="preferenceError"
      @models="showPanel('models')" @project="showPanel('overview')"
      @skills="showPanel('skills')" @knowledge="showPanel('knowledge')" />
  </dialog>
  <IntakeControl ref="intakePanel" :connection="connection" :draft="mainDraft" @bind="bindTarget" @excerpt="appendReference"
    @ticket="() => { if (connection) void queueActivity(connection); }" />
  <ContextMenu :theme="preferences.theme" :backdrop="preferences.backdrop" @reference="appendReference" @task="openTask($event)"
    @appearance="show(settings)" @theme="theme => changePreferences({ theme })"
    @backdrop="backdrop => changePreferences({ backdrop })" @error="chatError = $event" />

  <dialog ref="forwardPanel" aria-labelledby="forward-title">
    <form @submit.prevent="forward">
      <div class="panel-head"><h2 id="forward-title">转交主对话</h2>
        <button type="button" class="icon-button" aria-label="取消转交" @click="forwardPanel?.close()">×</button></div>
      <textarea v-model="forwardDraft" class="forward-text" aria-label="转交内容" rows="8" :disabled="forwarding"></textarea>
      <p v-if="forwardError" class="error" role="alert">{{ forwardError }}</p>
      <div class="panel-actions"><button class="send" type="submit" :disabled="forwarding || !forwardDraft.trim()">确认转交</button></div>
    </form>
  </dialog>
  <dialog ref="deletePanel" aria-labelledby="delete-title">
    <form @submit.prevent="deleteHistory">
      <div class="panel-head"><h2 id="delete-title">删除主对话历史</h2>
        <button type="button" class="icon-button" aria-label="取消删除" @click="deletePanel?.close()">×</button></div>
      <p>将永久删除主对话消息及其历史记录。该操作无法撤销。</p>
      <p v-if="deleteError" class="error" role="alert">{{ deleteError }}</p>
      <div class="panel-actions"><button class="secondary" type="submit" :disabled="deleting">确认删除</button></div>
    </form>
  </dialog>

  <dialog ref="diagnostics" aria-labelledby="diagnostics-title">
    <form method="dialog" class="panel-head"><h2 id="diagnostics-title">引擎诊断</h2>
      <button class="icon-button" aria-label="关闭诊断">×</button></form>
    <p v-if="engineBusy" role="status">正在联系本地引擎…</p>
    <dl v-if="engine" class="diagnostic-fields">
      <dt>状态</dt><dd>{{ engine.connected ? '已连接' : '离线' }}</dd>
      <template v-if="engine.pid"><dt>进程</dt><dd>{{ engine.pid }}</dd></template>
      <template v-if="engine.active_count != null"><dt>活跃任务</dt><dd>{{ engine.active_count }}</dd></template>
    </dl>
    <p v-if="engine?.last_error">{{ engine.last_error }}</p>
    <details v-if="engine?.log_tail"><summary>最近的日志</summary><pre>{{ engine.log_tail }}</pre></details>
    <p v-if="engineError" class="error" role="alert">{{ engineError }}</p>
    <div v-if="desktop.available" class="panel-actions">
      <button class="secondary" :disabled="engineBusy" @click="openDiagnostics">刷新</button>
      <button class="secondary" :disabled="engineBusy || connecting" @click="restart(forceRequired)">
        {{ forceRequired ? '确认停止任务并重启' : '重启引擎' }}</button>
      <button v-if="engine?.log_path" class="text-button" :data-context-path="engine.log_path" @click="openPath(engine.log_path)">打开日志</button>
      <button v-if="engine?.state_dir" class="text-button" :data-context-path="engine.state_dir" @click="openPath(engine.state_dir)">打开数据目录</button>
      <button class="text-button" :disabled="quitBusy || engineBusy" @click="quit('detach_if_active')">退出工作台</button>
    </div>
  </dialog>
  <dialog v-if="desktop.available" ref="quitPanel" aria-labelledby="quit-title">
    <form method="dialog" class="panel-head"><h2 id="quit-title">停止任务并退出</h2>
      <button class="icon-button" aria-label="取消退出">×</button></form>
    <ul v-if="stopTasks.length"><li v-for="task in stopTasks" :key="task.id">{{ task.title || task.id }}</li></ul>
    <p v-if="quitError" class="error" role="alert">{{ quitError }}</p>
    <div class="panel-actions"><button class="secondary" :disabled="quitBusy" @click="quit('stop_all')">确认退出</button></div>
  </dialog>
  </template>
</template>

<style scoped>
.chat-tabs { display: flex; align-items: center; gap: 4px; overflow-x: auto; padding-block: 5px; border-bottom: 1px solid var(--line); }
.chat-tabs button { white-space: nowrap; }
.chat-tabs button[aria-pressed="true"] { background: var(--wash); color: var(--accent); }
.side-tab { display: flex; align-items: center; }
.tab-close { min-width: 28px; padding-inline: 5px; }
.side-notice { margin: 6px 2px; color: var(--muted); font-size: .82rem; }
.workspace-commands { display: grid; padding-top: 8px; }
.workspace-commands button { text-align: start; }
.workspace-panel { width: min(780px, calc(100% - 28px)); }
.forward-text { display: block; margin: 12px 0; width: 100%; resize: vertical; }
</style>
