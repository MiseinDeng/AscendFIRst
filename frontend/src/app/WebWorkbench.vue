<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { isWorkspaceId } from '../api/ids';
import { messageFor, request, type Connection, type SessionResponse, type WorkspaceModelSelection } from '../api/workspace';
import { activeTasks, taskLink, taskTarget, workState, type Activity, type TaskTarget } from '../features/chat/activity';
import type { Approval } from '../features/chat/approval';
import ChatEdits from '../features/chat/ChatEdits.vue';
import type { useChat } from '../features/chat/chat';
import type { SaveModelSelection } from '../features/chat/composerModels';
import { webFeed } from '../features/chat/webFeed';
import { webRecordedScope } from '../features/chat/webScope';
import { listProjects, type RegisteredProject } from '../features/intake/intake';
import type { Preferences } from '../features/settings/preferences';
import TicketHandoff from '../features/chat/TicketHandoff.vue';
import ProposalCard from '../features/chat/ProposalCard.vue';
import WebHistoryAction from '../features/chat/WebHistoryAction.vue';
import TurnProcess from '../features/chat/TurnProcess.vue';
import WebTrace from '../features/chat/WebTrace.vue';
import type { Comment } from '../features/chat/turnActivity';
import type { useMainTurn } from '../features/chat/useMainTurn';
import ReplyText from '../features/chat/ReplyText.vue';
import WebTemporaryChat from '../features/chat/WebTemporaryChat.vue';
import WebComposer from '../features/chat/WebComposer.vue';
import TicketSearch from '../features/tasks/TicketSearch.vue';
import type { SearchPoint } from '../features/tasks/projectNavigation';
import WorkPanel from '../features/tasks/WorkPanel.vue';
import ProjectNavigation from '../features/tasks/ProjectNavigation.vue';
import WebSettings from './WebSettings.vue';
import NavigationToggle from './NavigationToggle.vue';
import WebIcon from './WebIcon.vue';
import WebHint from './WebHint.vue';
import WorkbenchMark from './WorkbenchMark.vue';
import brand from '../brand/B-Horizontal.svg?inline';
import reverse from '../brand/B-Horizontal-reverse.svg?inline';
import symbol from '../brand/B-Symbol.svg?inline';
import whiteSymbol from '../brand/B-Symbol-reverse.svg?inline';

const props = defineProps<{
  connection?: Connection; chat: ReturnType<typeof useChat>; mainTurn: ReturnType<typeof useMainTurn>;
  activity: Activity; approvals: Approval[];
  activityRead: boolean; connecting: boolean; connectionError: string; chatError: string;
  activityAt?: number; activityError: string;
  taskRevision: number; settingsRevision: number; materialRevision: number; workspaceRevision: number;
  decisionsRevision: number;
  preferences: Preferences; preferenceError: string;
}>();
const emit = defineEmits<{
  approval: [item: Approval]; preference: [value: Partial<Preferences>];
  connect: []; sync: []; refresh: []; readWork: [];
}>();
const { rows, history, activeTurn, inFlight, approvalTurns } = props.chat;
const { processes, preview, previewTurn, thinking, thinkingTurn, finalizing, waitingTicket, status, stoppingTurn, stopTurn } = props.mainTurn;
const stream = ref<HTMLElement>();
const thread = ref<HTMLElement>();
const composer = ref<InstanceType<typeof WebComposer>>();
const panel = ref<InstanceType<typeof WorkPanel>>();
const settings = ref<InstanceType<typeof WebSettings>>();
const temporary = ref<{ projectId: string; projectName: string }>();
const temporaryModel = computed(() => composer.value?.temporaryModel());
const temporaryVisible = ref(false);
const shortcutName = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';
const navigation = ref<InstanceType<typeof ProjectNavigation>>();
const mainToggle = ref<InstanceType<typeof NavigationToggle>>();
const workToggle = ref<InstanceType<typeof NavigationToggle>>();
const projectId = ref('');
const pickedProject = ref(false);
const projects = ref<RegisteredProject[]>([]);
const projectError = ref('');
const projectsReady = ref(false);
const models = ref<SessionResponse['models']>();
const modelSelection = ref<WorkspaceModelSelection>();
const catalogError = ref('');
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
const prompts = computed(() => new Map(rows.value.flatMap(row =>
  row.role === 'user' && typeof row.content === 'string' ? [[row.turn_id, row.content] as const] : [])));
const comments = computed(() => {
  const entries = new Map<number, Comment[]>();
  for (const row of rows.value) {
    if (row.role !== 'assistant' || row.phase !== 'commentary' || row.meta?.kind || row.ticket_id ||
        typeof row.content !== 'string') continue;
    const parts = entries.get(row.turn_id) ?? [];
    parts.push({ kind: 'comment', id: row.id, text: row.content });
    entries.set(row.turn_id, parts);
  }
  return entries;
});
const hasHandoff = computed(() => !!waitingTicket.value && rows.value.some(row => row.ticket_id === waitingTicket.value));
const activeCount = computed(() => activeTasks(props.activity.tasks).filter(task => workState(task) !== 'waiting').length);
const pending = computed(() => props.approvals.filter(a => a.status === 'pending'));
const notice = ref('');
const error = ref('');
const dragging = ref(false);
const reading = ref(false);
const below = ref(false);
const disabled = computed(() => props.connecting || !!props.connectionError);
const target = ref(taskTarget(location.hash));
const visible = computed(() => !!target.value);
const sideVisible = computed(() => visible.value || temporaryVisible.value);
const searching = ref(false);
const searchOrigin = ref<SearchPoint>();
const restoreSearch = ref<SearchPoint>();
const syncError = computed(() => props.connectionError || props.activityError || projectError.value);
const attention = computed(() => pending.value.length ? pending.value.length + ' 项待审批' :
  syncError.value ? '同步中断' : '');
const navKey = 'ascendfirst.web.navigation.' + (props.connection?.id ?? '');
const collapsed = ref(false);
try { collapsed.value = localStorage.getItem(navKey) === 'closed'; } catch { /* Layout storage is optional. */ }
const windowWidth = ref(window.innerWidth);
const resizeLayout = () => { windowWidth.value = window.innerWidth; };
const inlineNavigation = computed(() => windowWidth.value >= (sideVisible.value ? 1024 : 780));
const drawer = ref(false);
const pinned = computed(() => inlineNavigation.value && !collapsed.value);
const navShown = computed(() => pinned.value || drawer.value);
const workAlone = computed(() => visible.value && windowWidth.value < 820);
watch(inlineNavigation, () => { drawer.value = false; });
function focusNavigationToggle() {
  if (navShown.value) navigation.value?.focusToggle();
  else (visible.value ? workToggle : mainToggle).value?.focus();
}
function toggleNavigation() {
  if (inlineNavigation.value) {
    collapsed.value = !collapsed.value;
    try { localStorage.setItem(navKey, collapsed.value ? 'closed' : 'open'); }
    catch { /* Keep the preference for this visit. */ }
  } else drawer.value = !drawer.value;
  void nextTick(focusNavigationToggle);
}
// Checkpoints can change between pushed ticket events. Re-read the lightweight
// list only while it is in view, and defer the check whenever a push arrives.
watch(() => [navShown.value || searching.value, props.activityAt, props.connecting, props.connection] as const,
  ([open, synced, loading, connection], _, cleanup) => {
    if (!open || loading || !connection || !synced) return;
    const read = () => { if (!document.hidden) emit('readWork'); };
    if (Date.now() - synced >= 20_000) read();
    if (activeTasks(props.activity.tasks).length) {
      const timer = window.setInterval(read, 20_000);
      cleanup(() => window.clearInterval(timer));
    }
  });
let returnFocus: HTMLElement | undefined;
let projectRequest = 0, policyRequest = 0, modelRequest = 0, modelSelectionRevision = 0;
const received = computed(() => new Map(props.approvals.map(a => [a.id, a])));
const liveTrace = computed(() => activeTurn.value && !activeTurn.value.stopping && !activeTurn.value.steering &&
  !waitingTicket.value && !previewTurn.value ? activeTurn.value.id : undefined);
function hasTrace(turnId: number) {
  if (!props.chat.onDemand.value) return processes.value.has(turnId);
  const trace = props.chat.traces.value.get(turnId);
  return !!(trace?.groups.length || trace?.stopped || comments.value.has(turnId) || liveTrace.value === turnId);
}
const feed = computed(() => webFeed(rows.value, props.approvals, approvalTurns.value,
  hasTrace, previewTurn.value, thinkingTurn.value, props.chat.edits.value,
  props.chat.onDemand.value ? props.chat.traces.value : undefined));
const empty = computed(() => !feed.value.length && !history.value && !inFlight.value);
// A resolved decision may move inside a closed group. Keep keyboard users
// at its new heading, without stealing focus from an ongoing conversation.
watch(feed, entries => {
  const focused = document.activeElement?.closest<HTMLElement>('.web-thread > [id^="approval-"]');
  if (!focused) return;
  for (const row of entries) {
    if (row.role !== 'activity' || !row.receipts) continue;
    for (const [after, receipts] of row.receipts) {
      if (!receipts.some(item => 'approval-' + item.record.id === focused.id)) continue;
      void nextTick(() => {
        if (focused.isConnected || document.activeElement !== document.body) return;
        const selector = `.trace-group[data-turn-id="${row.turn_id}"][data-after="${after}"] > summary`;
        thread.value?.querySelector<HTMLElement>(selector)?.focus({ preventScroll: true });
      });
      return;
    }
  }
});
async function refreshProjects() {
  const c = props.connection, serial = ++projectRequest;
  projectsReady.value = false;
  if (!c) return;
  try {
    const result = await listProjects(c);
    if (serial !== projectRequest || c !== props.connection) return;
    projects.value = result.projects;
    projectsReady.value = true;
    projectError.value = '';
  } catch (e) {
    if (serial === projectRequest && c === props.connection) projectError.value = messageFor(e);
  }
}
const canUseProject = computed(() => !temporaryVisible.value && !!composer.value?.canUseRegisteredProject());
function useRegisteredProject(project: RegisteredProject) {
  if (!canUseProject.value || project.archived || !isWorkspaceId(project.id)) return;
  projects.value = [...projects.value.filter(item => item.id !== project.id), project];
  projectError.value = '';
  composer.value?.useRegisteredProject(project.id);
}
async function refreshModels() {
  const c = props.connection, serial = ++modelRequest, selectionRevision = modelSelectionRevision;
  if (!c) return;
  try {
    const result = await request<Pick<SessionResponse, 'models' | 'model_selection'>>('/models', c);
    if (c !== props.connection || serial !== modelRequest) return;
    if (!Array.isArray(result.models)) throw new Error('模型列表格式无效。');
    models.value = result.models;
    if (selectionRevision === modelSelectionRevision && result.model_selection !== undefined)
      modelSelection.value = result.model_selection;
    catalogError.value = '';
  } catch (e) {
    if (c !== props.connection || serial !== modelRequest) return;
    catalogError.value = messageFor(e);
    throw e;
  }
}
const saveModelSelection: SaveModelSelection = async (role, id, effort) => {
  const c = props.connection;
  if (!c) throw new Error('工作区尚未连接。');
  const result = await request<{ model_selection: WorkspaceModelSelection }>('/models/selection', c,
    { role, model_id: id, ...(effort ? { reasoning_effort: effort } : {}) });
  if (c !== props.connection) throw new Error('工作区连接已更新，请重试。');
  if (!result?.model_selection || typeof result.model_selection !== 'object' || Array.isArray(result.model_selection))
    throw new Error('工作台没有返回已保存的模型选择。');
  ++modelSelectionRevision;
  modelSelection.value = result.model_selection;
};
async function refreshPolicy() {
  const c = props.connection, serial = ++policyRequest;
  if (!c) return;
  try {
    const policy = await request<{ mode: string }>('/settings/approval', c);
    if (c === props.connection && serial === policyRequest) mode.value = policy.mode;
  } catch {
    if (c === props.connection && serial === policyRequest) mode.value = undefined;
  }
}
function refreshSettings() {
  void refreshModels().catch(() => { /* The composer offers a targeted retry. */ });
  void refreshPolicy();
}
// Model and project changes made in another window need not produce an event.
function resumeLists() {
  if (!props.connection || props.connecting) return;
  if (searching.value) return void refreshProjects();
  if (document.querySelector('dialog[open]')) return;
  refreshSettings();
  void refreshProjects();
}
watch(() => props.connection, (c, previous) => {
  models.value = c?.session?.models;
  if (c?.id !== previous?.id || c?.session?.model_selection !== undefined) {
    ++modelSelectionRevision;
    modelSelection.value = c?.session?.model_selection;
  }
  catalogError.value = '';
  mode.value = c?.session?.approval_policy?.mode;
  if (c && !models.value) refreshSettings();
  void refreshProjects();
}, { immediate: true });
watch(() => props.settingsRevision, refreshSettings);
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
// When a live transcript folds, let the answer fill the space it freed.
// If the prompt has scrolled off screen, keep at most one viewport from it.
function holdReadingLine() {
  const el = stream.value, content = thread.value;
  if (!el?.clientHeight || !content || el.scrollTop <= 0) return;
  const prompts = content.querySelectorAll<HTMLElement>(':scope > .web-me');
  const prompt = prompts[prompts.length - 1];
  if (!prompt) return;
  const box = prompt.getBoundingClientRect();
  const offset = Math.max(box.top, box.bottom - 80) - el.getBoundingClientRect().top - 12;
  const top = Math.max(0, el.scrollTop + Math.min(0, offset));
  content.style.minHeight = top ? Math.round(top + el.clientHeight) + 'px' : '';
}
function releaseReadingLine() {
  if (thread.value) thread.value.style.minHeight = '';
}
watch([props.chat.epoch, () => props.connection?.session?.workspace_id, empty], releaseReadingLine);
// Decide whether to follow just before Vue updates the feed. A reader can
// scroll into history while the request for new messages is still in flight.
watch([() => activeTurn.value?.id, finalizing, () => rows.value.at(-1)?.id, status,
  () => feed.value.length, preview, () => activeTurn.value && (props.chat.onDemand.value
    ? props.chat.traces.value.get(activeTurn.value.id)?.groups.at(-1)?.last_id
    : processes.value.get(activeTurn.value.id)?.total)],
  ([turn, final], [lastTurn, lastFinal]) => {
    if (reading.value || !nearBottom()) return;
    if (lastTurn && !lastFinal && (final || turn !== lastTurn)) holdReadingLine();
    scrollBottom();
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
watch([visible, temporaryVisible, pinned, workAlone], () => {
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
function leaveDrag(event: DragEvent) {
  if (event.currentTarget instanceof HTMLElement && event.relatedTarget instanceof Node &&
      event.currentTarget.contains(event.relatedTarget)) return;
  dragging.value = false;
}
async function reset(c: Connection, kind: 'reset' | 'delete' = 'reset') {
  composer.value?.clearDrafts();
  projectId.value = '';
  pickedProject.value = false;
  notice.value = kind === 'delete' ? '已删除主对话历史，已有工单不受影响。' : '已开始新的主对话，已有工单不受影响。';
  try { await props.chat.load(c); }
  catch (e) { error.value = messageFor(e); }
  emit('refresh');
  composer.value?.focus();
}
function writeTarget(next?: TaskTarget) {
  const hash = next ? taskLink(next.id, next.anchor, next.tab).split('#')[1] : '';
  if (location.hash.slice(1) !== hash) window.history.replaceState(window.history.state, '',
    location.pathname + location.search + (hash ? '#' + hash : ''));
}
function toggleTemporary() {
  if (temporaryVisible.value) return hideTemporary();
  if (!temporary.value) {
    if (!composer.value?.canOpenTemporary() || !props.connection || disabled.value) return;
    temporary.value = { projectId: projectId.value,
      projectName: projectNames.value[projectId.value] || '默认工作区' };
  }
  temporaryVisible.value = true;
}
function hideTemporary() {
  temporaryVisible.value = false;
  if (workAlone.value) panel.value?.focusHeader();
  else composer.value?.focus();
}
function closeTemporary() {
  temporary.value = undefined;
  if (temporaryVisible.value) hideTemporary();
}
function receiveDraft(text: string) {
  if (visible.value || window.matchMedia('(max-width: 919px)').matches) temporaryVisible.value = false;
  if (workAlone.value) hideWork();
  composer.value?.append(text);
}
function ticketProject(id: string) {
  const project = tasks.value.get(id)?.project_id;
  if (!isWorkspaceId(project) || projectError.value) return;
  return projects.value.find(p => p.id === project && !p.archived);
}
const currentProject = computed(() => target.value && ticketProject(target.value.id));
const canContinue = computed(() => canUseProject.value && projectsReady.value && !syncError.value && !!currentProject.value &&
  (!inFlight.value || currentProject.value.id === projectId.value));
function selectProject(id: string) {
  // Choosing the default workspace is an explicit choice too.
  pickedProject.value = true;
  projectId.value = id;
}
function browse(next: TaskTarget, origin?: SearchPoint) {
  if (!isWorkspaceId(next.id)) return;
  // Evaluate before hiding temporary chat. Never bind later on an async refresh,
  // or from a hash link, an approval, or navigation inside an existing ticket.
  if (!next.anchor && !next.tab && empty.value && !props.chatError && !syncError.value && projectsReady.value &&
      !projectId.value && !pickedProject.value && !temporaryVisible.value && composer.value?.canAutoSelectProject()) {
    const project = ticketProject(next.id);
    if (project) projectId.value = project.id;
  }
  const sameTicket = target.value?.id === next.id;
  searching.value = false;
  open(next, origin);
  if (sameTicket) panel.value?.focusHeader();
}
function open(next: TaskTarget, origin?: SearchPoint) {
  if (!isWorkspaceId(next.id)) return;
  if (!visible.value) returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
  drawer.value = false;
  temporaryVisible.value = false;
  searchOrigin.value = origin;
  target.value = next;
  writeTarget(next);
}
let searchTrigger: HTMLElement | undefined;
function showSearch(restore?: SearchPoint) {
  if (!restore) searchTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
  restoreSearch.value = restore;
  searching.value = true;
}
function restoreFocus(trigger?: HTMLElement) {
  if (trigger && trigger !== document.body && trigger.isConnected && trigger.getClientRects().length &&
      !trigger.closest('dialog, [inert]')) trigger.focus({ preventScroll: true });
  else focusNavigationToggle();
}
function dismissSearch() {
  searching.value = false;
  void nextTick(() => restoreFocus(searchTrigger));
}
function backToSearch() {
  const origin = searchOrigin.value;
  hideWork();
  if (origin) showSearch(origin);
}
function hideWork() {
  target.value = undefined;
  searchOrigin.value = undefined;
  writeTarget();
}
function showChat() {
  drawer.value = false;
  temporaryVisible.value = false;
  if (visible.value) hideWork();
  composer.value?.focus();
}
function chatInProject(id: string) {
  if (!canUseProject.value || !projectsReady.value || !projects.value.some(project => project.id === id && !project.archived)) return;
  selectProject(id);
  showChat();
}
function continueInChat() {
  if (canContinue.value && currentProject.value) chatInProject(currentProject.value.id);
}
function closePanel() {
  hideWork();
  void nextTick(() => restoreFocus(returnFocus));
}
function hashChange() {
  searching.value = false;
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
  searching.value = false;
  drawer.value = false;
  temporaryVisible.value = false;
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
  if (e.key === 'Escape' && (e.repeat || e.defaultPrevented)) return;
  if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'b') {
    e.preventDefault();
    if (!e.repeat) toggleNavigation();
    return;
  }
  if (drawer.value && e.key === 'Escape') { toggleNavigation(); return; }
  const inTemporary = e.target instanceof Element && e.target.closest('.temporary-chat');
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === 'm' &&
      !inTemporary && composer.value?.canPickEffort()) {
    e.preventDefault();
    if (!e.repeat) composer.value.pickEffort();
    return;
  }
  if (e.key === 'Escape') {
    if (composer.value?.escape()) return;
    if (temporaryVisible.value) hideTemporary();
    else if (visible.value) {
      if (panel.value?.backWithinTicket()) return;
      if (searchOrigin.value) {
        // The browser would otherwise dismiss the newly restored modal on this same Escape.
        e.preventDefault();
        backToSearch();
      } else closePanel();
    }
  } else if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    if (!e.repeat) showSearch();
  }
}
const icon = document.createElement('link');
const observer = new MutationObserver(refreshIcon);
let feedWidth = 0;
const feedSize = new ResizeObserver(() => {
  const el = stream.value;
  if (!el?.clientHeight || reading.value) return;
  if (feedWidth !== el.clientWidth) releaseReadingLine();
  feedWidth = el.clientWidth;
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
  window.addEventListener('resize', resizeLayout);
  window.addEventListener('focus', resumeLists);
  window.addEventListener('hashchange', hashChange);
});
onBeforeUnmount(() => {
  feedSize.disconnect();
  observer.disconnect();
  icon.remove();
  document.removeEventListener('keydown', shortcut);
  window.removeEventListener('resize', resizeLayout);
  window.removeEventListener('focus', resumeLists);
  window.removeEventListener('hashchange', hashChange);
});
</script>
<template>
  <div class="web-shell" :class="{ 'with-work': sideVisible, 'work-open': visible, 'ticket-open': !!target,
    'with-navigation': pinned, 'with-temporary': temporaryVisible, 'drawer-open': drawer }">
    <WebHint />
    <div v-if="drawer" class="rail-scrim" aria-hidden="true" @click="toggleNavigation"></div>
    <ProjectNavigation ref="navigation" v-show="navShown" :visible="navShown" :projects="projects"
      :tasks="activity.tasks" :pending="pending" :target="target" :project-id="projectId"
      :loading="connecting || !activityRead" :error="syncError"
      :shortcut="shortcutName" :active-count="activeCount" :can-use-project="canUseProject && projectsReady"
      @chat="showChat" @open="browse" @search="showSearch()" @collapse="toggleNavigation"
      @manage="settings?.open('projects', true)" @use="chatInProject">
      <div class="web-brand">
        <img class="day-mark" :src="brand" alt="AscendFIRst" />
        <img class="night-mark" :src="reverse" alt="AscendFIRst" />
      </div>
    </ProjectNavigation>
    <TicketSearch v-if="searching" :tasks="activity.tasks" :pending="pending" :connection="connection"
      :project-names="projectNames" :synced-at="activityAt" :sync-error="syncError" :loading="connecting || !activityRead"
      :restore="restoreSearch" @open="browse" @close="dismissSearch" @locate="locate"
      @approval="item => { emit('approval', item); emit('refresh'); }" />
    <WorkPanel ref="panel" :target="target" :from-search="!!searchOrigin" :revision="taskRevision"
      :inert="drawer || (temporaryVisible && workAlone)" :connection="connection" :tasks="activity.tasks"
      :approvals="approvals" :project-names="projectNames" @navigate="open($event, searchOrigin)"
      @close="closePanel" @back="backToSearch" @updated="emit('refresh')"
      @approval="item => { emit('approval', item); emit('refresh'); }">
      <NavigationToggle v-if="!pinned && visible" ref="workToggle" :expanded="navShown" :attention="attention" @click="toggleNavigation" />
      <template #continue>
        <button v-if="currentProject" type="button" class="web-action ticket-continue" :disabled="!canContinue"
          aria-label="在主对话中继续" :data-hint="'在主对话中使用工程「' + currentProject.name + '」'"
          @click="continueInChat">
          <span>在主对话中继续</span><WebIcon name="arrow" /><WebIcon name="conversation" />
        </button>
      </template>
    </WorkPanel>
    <main class="web-main" :inert="drawer" @dragover.prevent="dragging = !!$event.dataTransfer?.types.includes('Files')"
      @dragleave="leaveDrag" @drop.prevent="dragging = false; composer?.drop($event)">
      <header class="web-bar web-top">
        <div class="web-chat-heading">
          <NavigationToggle v-if="!pinned && !visible" ref="mainToggle" :expanded="navShown"
            :attention="attention" @click="toggleNavigation" />
          <button v-if="visible" type="button" class="web-quiet web-expand-chat" aria-label="展开主对话"
            data-hint="展开主对话" @click="showChat"><WebIcon name="expand" />主对话</button>
        </div>
        <div class="web-actions">
          <button v-if="connection && (!noModel || temporary)" type="button" class="web-action web-temporary" aria-label="临时对话"
            :data-hint="temporaryVisible ? '收起临时对话' : temporary ? '继续临时对话' : '发起临时对话'"
            :aria-expanded="temporaryVisible" :aria-controls="temporary ? 'web-temporary' : undefined"
            :disabled="!temporary && (disabled || !composer?.canOpenTemporary())" @click="toggleTemporary">
            <WebIcon name="temporary" /><span>临时对话</span>
          </button>
          <button type="button" class="web-action" aria-label="工作区设置" data-hint="工作区设置"
            @click="settings?.open()"><WebIcon name="gear" /></button>
        </div>
      </header>
      <div class="web-body" :class="{ 'web-dragging': dragging, 'web-empty': empty }">
        <div class="web-feed" ref="stream" aria-label="主对话" @scroll.passive="below = !nearBottom()">
          <div ref="thread" class="web-thread web-lane">
            <button class="text-button" type="button" v-if="history" :disabled="reading" @click="older">
              <WebIcon name="up" /> {{ reading ? '正在读取…' : '更早的消息' }}
            </button>
            <template v-if="empty">
              <div class="web-welcome">
                <WorkbenchMark />
                <h1 v-if="connectionError">工作台连接中断</h1>
                <h1 v-else-if="connecting" role="status">正在连接工作台…</h1>
                <h1 v-else>想从哪里开始？</h1>
              </div>
            </template>
            <template v-for="row in feed" :key="row.id">
              <div v-if="row.role === 'activity'" class="web-operation web-tool-line">
                <WebTrace v-if="chat.onDemand.value" :connection="connection" :epoch="chat.epoch.value" :turn-id="row.turn_id"
                  :trace="chat.traces.value.get(row.turn_id)" :comments="comments.get(row.turn_id)" :receipts="row.receipts"
                  :edits="chat.edits.value.get(row.turn_id)" :live="liveTrace === row.turn_id"
                  :current="chat.activeTool.value?.turn_id === row.turn_id ? chat.activeTool.value : undefined"
                  :thinking="thinkingTurn === row.turn_id ? thinking : undefined"
                  :thinking-live="thinkingTurn === row.turn_id && previewTurn !== row.turn_id" />
                <TurnProcess v-else :activity="processes.get(row.turn_id)!" :finalizing="finalizing === row.turn_id"
                  :thinking="thinkingTurn === row.turn_id ? thinking : undefined"
                  :thinking-live="thinkingTurn === row.turn_id && previewTurn !== row.turn_id" />
              </div>
              <article v-else-if="row.role === 'preview'" class="web-streaming" aria-label="正在生成的回复" aria-busy="true">
                <ReplyText :text="preview" streaming />
              </article>
              <ChatEdits v-else-if="row.role === 'edits'" :edits="row.changes" :connection="connection" class="web-operation" />
              <div v-else-if="row.role === 'operation'" :id="'approval-' + row.id" class="web-operation">
                <ProposalCard v-if="received.has(row.id)" web :approval="received.get(row.id)!" :connection="connection"
                  :disabled="disabled" @update="emit('approval', $event)" />
                <WebHistoryAction v-else :record="row.content" :connection="connection" />
              </div>
              <p v-else-if="row.role === 'workspace-operations'" class="web-note" role="heading" aria-level="2">工作区操作</p>
              <TicketHandoff v-else-if="row.role === 'assistant' && isWorkspaceId(row.ticket_id) && typeof row.content === 'string'"
                web :ticket-id="row.ticket_id" :message-id="row.id" :turn-id="row.turn_id" :text="row.content"
                :prompt="prompts.get(row.turn_id)" :project-name="projectNames[tasks.get(row.ticket_id)?.project_id ?? '']"
                :task="tasks.get(row.ticket_id)" :connection="connection" @open="follow($event, row.ticket_id!)" />
              <article v-else-if="row.role === 'user' && typeof row.content === 'string'" class="web-me"
                :data-message-id="row.id">
                <button type="button" class="web-quiet" aria-label="复用文字" title="复用文字" @click="composer?.reuse(row)">
                  <WebIcon name="redo" />
                </button>
                <div>
                  <small v-if="row.meta?.workspace?.answer_to" class="web-scope" :title="row.meta.workspace.answer_to.question">
                    回复 · {{ row.meta.workspace.answer_to.question }}
                  </small>
                  <small v-else-if="row.meta?.origin === 'forwarded'">来自临时对话</small>
                  <small v-else-if="projectChanges.has(row.id)" class="web-scope" :title="projectChanges.get(row.id)">
                    <WebIcon name="folder" />{{ projectChanges.get(row.id) }}
                  </small>
                  <p>{{ row.content }}</p>
                </div>
              </article>
              <article v-else-if="row.role === 'assistant' && row.meta?.kind === 'error'" class="web-failure" :data-message-id="row.id">
                <strong>本轮未完成</strong>
                <p>{{ row.content === 'No model provider is selected' ? '请先配置可用的模型。' : row.content }}</p>
              </article>
              <article v-else-if="row.role === 'assistant' && row.meta?.kind === 'notice'" class="web-update" :data-message-id="row.id">
                <a v-if="isWorkspaceId(row.meta.notice_ticket_id)" class="web-quiet"
                  :href="taskLink(row.meta.notice_ticket_id)" @click="follow($event, row.meta.notice_ticket_id!)">
                  {{ tasks.get(row.meta.notice_ticket_id)?.title || '查看工单' }}<WebIcon name="right" />
                </a>
                <div class="web-notice">{{ row.content }}</div>
              </article>
              <article v-else-if="row.role === 'assistant' && typeof row.content === 'string'" :data-message-id="row.id">
                <ReplyText :text="row.content" :message-id="row.phase === 'final' && !row.meta?.kind ? row.id : undefined"
                  :connection="connection" />
              </article>
            </template>
          </div>
        </div>
        <div v-if="connectionError || error || chatError" role="alert" class="web-lane web-feedback">
          {{ connectionError || error || chatError }}
          <button type="button" class="text-button" :disabled="connecting" @click="error = ''; emit('connect')">重新连接</button>
        </div>
        <div v-else-if="notice" class="web-lane web-feedback" role="status">{{ notice }}
          <button type="button" class="web-quiet" aria-label="关闭提示" @click="notice = ''"><WebIcon name="close" /></button>
        </div>
        <div v-if="!empty" class="web-tail web-lane">
          <div v-if="below" class="web-latest">
            <button class="web-quiet" type="button" aria-label="回到最新" @click="scrollBottom">回到最新<WebIcon name="down" /></button>
          </div>
          <div v-else-if="status && !(hasHandoff && status === '正在等待工单结果')" class="web-turn">
            <p class="web-note" role="status"><span v-if="inFlight" class="pulse"></span>{{ status }}
              <a v-if="waitingTicket && !hasHandoff" class="web-quiet web-wait-link" :href="taskLink(waitingTicket)"
                :title="tasks.get(waitingTicket)?.title" @click="follow($event, waitingTicket)">查看工单<WebIcon name="right" /></a>
            </p>
          </div>
        </div>
        <WebComposer ref="composer" :chat="chat" :connection="connection" :catalog="models" :disabled="disabled"
          :refresh-models="refreshModels" :catalog-error="catalogError" :empty="empty"
          :model-selection="modelSelection" :save-model-selection="saveModelSelection"
          @retry-settings="refreshSettings" :stopping="stoppingTurn" @stop="stopTurn"
          :decisions-revision="decisionsRevision" :task-revision="taskRevision" :tasks="tasks"
          :project-id="projectId" :projects="projects" :project-error="projectError" :mode="policyLabel" :no-model="noModel"
          @project="selectProject" @models="settings?.open('models')" @manage="settings?.open('projects', true)"
          @refresh="refreshProjects" @sync="emit('sync')" @sent="notice = ''; scrollBottom()" />
      </div>
    </main>
    <WebTemporaryChat v-if="temporary && connection" v-bind="temporary" :connection="connection" :visible="temporaryVisible" :inert="drawer"
      :model-id="temporaryModel?.modelId" :model-name="temporaryModel?.modelName"
      :reasoning-effort="temporaryModel?.reasoningEffort" :effective-effort="temporaryModel?.effectiveEffort"
      :workspace-model="modelSelection !== undefined" :disabled="disabled || temporaryModel?.blocked === true"
      @draft="receiveDraft" @collapse="hideTemporary" @close="closeTemporary" />
    <WebSettings ref="settings" :connection="connection" :preferences="preferences" :in-flight="inFlight" :can-use-project="canUseProject"
      :workspace-revision="workspaceRevision"
      :project-id="projectId || undefined" :preference-error="preferenceError" :settings-revision="settingsRevision"
      :material-revision="materialRevision" @preference="emit('preference', $event)" @projects="refreshProjects" @use-project="useRegisteredProject"
      @settings="refreshSettings" @reset="reset" @refresh="emit('refresh')" @open="open($event)" />
  </div>
</template>
