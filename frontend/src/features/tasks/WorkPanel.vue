<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import type { Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import { orderedTasks, taskLink, taskStatus, webTaskListStatus, workState, type Task, type TaskTarget } from '../chat/activity';
import { approvalSubject, approvalTitle, isWorkApproval, webApprovalWorkspace, workApprovalTicket, workCommandEnvironment, type Approval } from '../chat/approval';
import ProposalCard from '../chat/ProposalCard.vue';
import { assessmentLabels, ticketStopReason } from '../evidence/ticket';
import EvidenceView from '../evidence/EvidenceView.vue';

const props = defineProps<{
  connection?: Connection; tasks: Task[]; pending: Approval[]; approvals?: Approval[]; loading: boolean; visible: boolean;
  syncedAt?: number; syncError?: string;
  target?: TaskTarget; revision: number; projectNames: Record<string, string>; fromList: boolean;
}>();
const emit = defineEmits<{
  close: []; back: []; open: [target: TaskTarget]; navigate: [target: TaskTarget]; updated: [];
  locate: [id: string]; approval: [item: Approval];
}>();
const query = ref('');
const search = ref<HTMLInputElement>();
const searchBar = ref<HTMLElement>();
const backButton = ref<HTMLButtonElement>();
const closeButton = ref<HTMLButtonElement>();
const list = ref<HTMLElement>();
const actions = ref<HTMLElement>();
const panel = ref<HTMLElement>();
type ReturnPoint = { target: TaskTarget; offset: number; focus?: string };
const trail = ref<ReturnPoint[]>([]);
const sections: Record<string, string> = {
  evidence: '评测详情', changes: '文件改动', lineage: '文件改动', history: '研发记录', audit: '研发记录',
};
function subpage(target?: TaskTarget) {
  if (target?.tab === 'history' && target.anchor === 'deliveries') return '交付记录';
  return target && sections[target.tab ?? ''] ? (target.anchor?.startsWith('run-') ? '评测记录' : sections[target.tab!]) : '';
}
const backLabel = computed(() => trail.value.length || subpage(props.target)
  ? subpage(trail.value.at(-1)?.target) || '工单详情' : props.fromList ? '后台工作' : '');
const detail = () => panel.value?.querySelector<HTMLElement>('.web-evidence');
const same = (a?: TaskTarget, b?: TaskTarget) => a?.id === b?.id
  && (a?.tab || 'overview') === (b?.tab || 'overview') && (a?.anchor || '') === (b?.anchor || '');
let internal: TaskTarget | undefined;
let returning: ReturnPoint | undefined;
function navigate(target: TaskTarget) {
  const before = props.target;
  if (!before || before.id !== target.id || same(before, target)) return;
  // Keep drill-down navigation local to this ticket. The outer list and
  // its search position have a separate lifetime.
  const focus = document.activeElement;
  if (subpage(target) || subpage(before)) {
    const earlier = trail.value.findIndex(frame => same(frame.target, target));
    if (earlier >= 0) trail.value.splice(earlier);
    else trail.value.push({ target: before, offset: detail()?.scrollTop ?? 0,
      focus: focus instanceof HTMLElement ? focus.id : undefined });
  }
  internal = target;
  emit('navigate', target);
}
function back() {
  const prior = trail.value.pop();
  if (!prior && (!props.target || !subpage(props.target))) return emit('back');
  const target = prior?.target ?? { id: props.target!.id };
  returning = prior;
  internal = target;
  emit('navigate', target);
}
function backWithinTicket() {
  if (!props.visible || !props.target || !(trail.value.length || subpage(props.target))) return false;
  back();
  return true;
}
watch(() => props.target, (current, old) => {
  if (!current || !same(internal, current)) trail.value = [];
  const restore = current && same(returning?.target, current) ? returning : undefined;
  returning = undefined;
  internal = undefined;
  if (current && old && !same(current, old)) {
    const viewport = detail();
    if (viewport) viewport.scrollTop = 0;
    if (restore) void nextTick(() => {
      if (!same(props.target, current)) return;
      const page = detail();
      if (!page) return;
      page.scrollTop = restore.offset;
      const origin = restore.focus && document.getElementById(restore.focus);
      if (origin && page.contains(origin)) origin.focus({ preventScroll: true });
      else focusHeader();
    });
    else if (subpage(current) || subpage(old)) focusHeader();
  }
});
const selected = computed(() => props.tasks.find(task => task.id === props.target?.id));
const taskApprovals = computed(() => (props.approvals ?? props.pending).filter(item =>
  props.target && workApprovalTicket(item) === props.target.id));
const project = (task: Task) => task.project_id ? props.projectNames[task.project_id] || '未命名工程' : '未关联工程';
const pendingName = (item: Approval) =>
  [approvalTitle(item), workCommandEnvironment(item)?.location || webApprovalWorkspace(item) ||
    (item.kind === 'workspace' ? approvalSubject(item) : item.subject)]
    .filter(Boolean).join(' · ');
const syncLabel = computed(() => {
  if (props.syncError) return '同步中断';
  if (props.loading) return '同步中…';
  if (!props.syncedAt) return '';
  return new Date(props.syncedAt).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }) + ' 已同步';
});
const searchable = computed(() => !!(props.tasks.length || props.pending.length || query.value));
const stateIcons = {
  running: 'activity', queued: 'clock', waiting: 'clock', paused: 'hold', blocked: 'alert',
  delivered: 'box', completed: 'done', failed: 'alert', stopped: 'hold',
} as const;
function usage(label: string, count?: number, limit?: number) {
  if (count == null || (count === 0 && !limit)) return;
  return { label, count, max: limit && limit > 0 ? limit : undefined };
}

function workRow(task: Task) {
  const brief = task.ticket_briefing;
  const state = workState(task);
  const live = state === 'running' || state === 'queued';
  const title = task.title?.trim() || task.goal?.trim() || task.id;
  const status = webTaskListStatus(task);
  const verdict = brief?.assessment_status;
  const facts = [];
  if (verdict && verdict !== 'unspecified') facts.push(assessmentLabels[verdict]);
  if (task.attempt_no) facts.push(`第 ${task.attempt_no} 轮`);
  const counts = brief?.work_counts;
  if (live && counts?.queued) facts.push(`${counts.queued} 项委托排队`);
  const { evals, physical_runs } = brief?.consumed ?? {};
  const meters = live ? [
    usage('评测用量', evals, brief?.budget?.max_evals),
    usage('设备运行', physical_runs, brief?.budget?.max_physical_runs),
  ].filter(item => item !== undefined) : [];
  if (!live && evals) facts.push(`${evals} 次评测`);
  // A resumed ticket can retain text from its previous attempt. Prefer the
  // current phase while live, and only surface a conclusion after it stops.
  const note = task.status === 'running' || task.status === 'queued' ? '' :
    ticketStopReason(brief?.stop_reason || task.summary).trim();
  return {
    task, title, projectName: project(task), status, state,
    icon: stateIcons[state as keyof typeof stateIcons] ?? 'doc',
    facts: facts.join(' · '), meters, note: note !== title && note !== status ? note : '',
  };
}
type WorkRow = ReturnType<typeof workRow>;
const groups = computed(() => {
  const q = query.value.trim().toLowerCase();
  const approvals = props.pending.map(item => {
    const owner = workApprovalTicket(item);
    const title = props.tasks.find(task => task.id === owner)?.title;
    return { item, owner, title };
  }).filter(({ item, title }) => [pendingName(item), title, '待审批', item.id].join(' ').toLowerCase().includes(q));
  const active: WorkRow[] = [], waiting: WorkRow[] = [], recent: WorkRow[] = [];
  for (const task of orderedTasks(props.tasks)) {
    const row = workRow(task);
    const { state, title, projectName, status, facts, note } = row;
    if (q && ![title, task.goal, task.id, projectName, task.project_id, status, taskStatus(task), facts, note]
      .join(' ').toLowerCase().includes(q)) continue;
    if (['blocked', 'paused', 'waiting'].includes(state) || (task.attention_count ?? 0) > 0) waiting.push(row);
    else if (['queued', 'running'].includes(state)) active.push(row);
    else recent.push(row);
  }
  return { approvals, sections: [
    { label: '进行中', tasks: active, active: true }, { label: '等待与暂停', tasks: waiting }, { label: '历史记录', tasks: recent },
  ], empty: !approvals.length && !active.length && !waiting.length && !recent.length };
});
let listReturn: { href: string; ticketId: string; offset: number; scrollTop: number } | undefined;
function follow(e: MouseEvent, target: TaskTarget) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  const link = e.currentTarget as HTMLAnchorElement;
  if (list.value) {
    listReturn = {
      href: link.href, ticketId: target.id, scrollTop: list.value.scrollTop,
      offset: link.getBoundingClientRect().top - list.value.getBoundingClientRect().top,
    };
  }
  emit('open', target);
}
function focusSearch() {
  listReturn = undefined;
  void nextTick(() => (search.value ?? closeButton.value)?.focus({ preventScroll: true }));
}
function clearSearch() {
  query.value = '';
  focusSearch();
}
watch(query, () => { if (list.value) list.value.scrollTop = 0; });
watch([() => props.visible, () => props.target?.id], ([visible, id], [, previousId]) => {
  if (!visible) { listReturn = undefined; return; }
  if (id) {
    (backButton.value ?? closeButton.value)?.focus({ preventScroll: true });
    return;
  }
  const origin = listReturn;
  const viewport = list.value;
  listReturn = undefined;
  if (previousId && origin && viewport) {
    // A sync can move the ticket between groups or remove a resolved approval.
    const links = Array.from(viewport.querySelectorAll<HTMLAnchorElement>('a.web-work-item'));
    const ticketHref = taskLink(origin.ticketId);
    const row = links.find(link => link.href === origin.href) ??
      links.find(link => link.getAttribute('href') === ticketHref);
    if (row) {
      const bounds = row.getBoundingClientRect();
      const top = searchBar.value?.offsetHeight ?? 0;
      const bottom = Math.max(top, viewport.clientHeight - bounds.height);
      const offset = Math.min(Math.max(origin.offset, top), bottom);
      viewport.scrollTop += bounds.top - viewport.getBoundingClientRect().top - offset;
      row.focus({ preventScroll: true });
      return;
    }
    viewport.scrollTop = origin.scrollTop;
    if (search.value) { search.value.focus({ preventScroll: true }); return; }
  }
  closeButton.value?.focus({ preventScroll: true });
}, { flush: 'post' });
function focusHeader() {
  void nextTick(() => (backButton.value ?? closeButton.value)?.focus({ preventScroll: true }));
}
defineExpose({ focusSearch, focusHeader, backWithinTicket });
</script>

<template>
  <aside v-show="visible" ref="panel" class="web-panel work-panel" aria-label="后台工作" id="web-work">
    <header class="web-bar">
      <slot />
      <button class="web-action" type="button" v-if="target && backLabel" ref="backButton" @click="back">
        <WebIcon name="back" />{{ backLabel }}
      </button>
      <h2 v-else>{{ target ? '工单详情' : '后台工作' }}</h2>
      <span v-if="!target && syncLabel" class="work-sync" :class="{ interrupted: syncError }" role="status"
        :title="syncError || '上次同步时间，后台有变化时自动更新'">{{ syncLabel }}</span>
      <span v-if="target" ref="actions" class="task-actions" />
      <button class="web-action" ref="closeButton" type="button" aria-label="关闭后台工作" data-hint="关闭后台工作"
        :aria-keyshortcuts="backLabel ? undefined : 'Escape'" @click="emit('close')">
        <WebIcon name="close" />
      </button>
    </header>
    <div class="web-work-list" ref="list" v-show="!target" :aria-busy="loading">
      <div v-if="searchable" class="work-search-bar" ref="searchBar">
        <label class="web-search"><WebIcon name="find" /><input v-model="query" type="search" ref="search"
          aria-label="搜索后台工作" placeholder="搜索工程、目标或编号" /></label>
        <button v-if="query" type="button" class="work-search-clear" aria-label="清除搜索" title="清除搜索"
          @click="clearSearch"><WebIcon name="close" /></button>
      </div>
      <section v-if="groups.approvals.length" class="work-section work-section-approvals">
        <h3>需要你处理 <span>{{ groups.approvals.length }}</span></h3>
        <template v-for="{ item, owner, title } of groups.approvals" :key="item.id">
          <a v-if="owner" class="web-work-item work-approval" :href="taskLink(owner, 'approval-' + item.id)"
            @click="follow($event, { id: owner, anchor: 'approval-' + item.id })">
            <span class="work-item-title"><WebIcon name="shield" />{{ pendingName(item) }}</span>
            <small>{{ title || '工单审批' }}</small>
          </a>
          <ProposalCard v-else-if="isWorkApproval(item)" web :approval="item" :connection="connection"
            @update="emit('approval', $event)" />
          <button v-else type="button" class="web-work-item work-approval" @click="emit('locate', item.id)">
            <span class="work-item-title"><WebIcon name="shield" />{{ pendingName(item) }}</span><small>待审批</small>
          </button>
        </template>
      </section>
      <template v-for="section of groups.sections" :key="section.label">
        <section v-if="section.tasks.length" class="work-section" :class="{ 'work-active': section.active }">
          <h3 v-if="!section.active || section.tasks.length > 1">{{ section.label }} <span>{{ section.tasks.length }}</span></h3>
          <a v-for="row in section.tasks" :key="row.task.id" class="web-work-item work-ticket"
            :data-state="row.state" :href="taskLink(row.task.id)"
            :title="row.title" @click="follow($event, { id: row.task.id })">
            <WebIcon :name="row.icon" class="work-state-mark" />
            <div class="work-row-meta">
              <span class="work-row-status">{{ row.status }}</span>
              <span class="work-facts" v-if="row.facts && row.state !== 'running'">· {{ row.facts }}</span>
              <span class="work-project" :title="row.task.project_id">{{ row.projectName }}</span>
            </div>
            <span class="work-item-title">{{ row.title }}</span>
            <span v-if="row.note" class="work-note">{{ row.note }}</span>
            <span v-if="row.facts && row.state === 'running'" class="work-facts">{{ row.facts }}</span>
            <div v-if="row.meters.length" class="work-usage">
              <div v-for="meter in row.meters" :key="meter.label">
                <div class="work-reading">
                  <span>{{ meter.label }}</span>
                  <span><b>{{ meter.count }}</b>{{ meter.max ? ' / ' + meter.max : ' 次' }}</span>
                </div>
                <meter v-if="meter.max" :aria-label="meter.label" min="0" :max="meter.max" :value="meter.count" />
              </div>
            </div>
          </a>
        </section>
      </template>
      <div v-if="groups.empty" class="work-empty" role="status">
        <WebIcon v-if="query.trim() || syncError" :name="syncError ? 'alert' : 'find'" />
        <svg v-else width="60" height="52" viewBox="0 0 60 52" fill="none" stroke="currentColor"
          stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">
          <rect x="14" y="5" width="32" height="34" rx="5" fill="var(--surface)" />
          <path d="M21 14h18m-18 7h11" />
          <path d="M14 24h-2l-6 9v9q0 4 4 4h40q4 0 4-4v-9l-6-9h-2" />
          <path d="M6 33h15l3 5h12l3-5h15v9q0 4-4 4H10q-4 0-4-4Z" fill="var(--wash)" />
        </svg>
        <p>{{ syncError ? '暂时无法同步后台工作' : loading ? '正在同步后台工作…' : query.trim() ? '没有匹配的工作' : '还没有后台工作' }}</p>
        <span v-if="!syncError && !loading && !query.trim()">任务开始后，进展和结果会自动显示在这里。</span>
      </div>
    </div>
    <EvidenceView v-if="target && connection" variant="web" :key="target.id" :task-id="target.id" :connection="connection"
      :revision="revision" :tab="target.tab" :anchor="target.anchor" :project-names="projectNames"
      :attention-count="selected?.attention_count" :approvals="taskApprovals" @approval="emit('approval', $event)"
      :actions-host="actions" :task-title="selected?.title" @updated="emit('updated')" @navigate="navigate" />
    <p class="web-note" v-else-if="target">正在连接工作台…</p>
  </aside>
</template>

<style scoped>
.work-panel {
  --edge: clamp(1rem, 1.75vw, 1.8rem);
  --meter: color-mix(in srgb, var(--ink) 72%, var(--muted));
  --fine: color-mix(in srgb, var(--line) 74%, transparent);
}
.work-panel > .web-bar { padding-inline: var(--edge) calc(var(--edge) - .5rem); gap: .65rem; }
.work-panel > .web-bar > :is(h2, button:not([aria-label])) { margin-right: auto; }
.task-actions { display: flex; margin-inline-end: -.55rem; }
.work-sync { font-size: .76rem; font-variant-numeric: tabular-nums; color: var(--muted); }
.work-sync.interrupted, .work-section.work-section-approvals h3 { color: var(--error); }
.web-work-list {
  min-width: 0; overflow: auto; overscroll-behavior: contain; padding: 0 var(--edge) 2rem;
  scroll-padding-block: 3.2rem 1rem; font-size: .875rem;
}
.work-search-bar { position: sticky; z-index: 1; top: 0; padding-block: .18rem .44rem; background: var(--surface); }
.work-search-bar .web-search { margin: 0; }
.work-search-bar .web-search input {
  font-size: .84rem; line-height: 1.6; padding-block: .45rem; border: 1px solid transparent; background: var(--subtle);
  border-radius: var(--control-radius);
}
.work-search-bar input::placeholder { color: var(--muted); }
.work-search-bar input::-webkit-search-cancel-button { appearance: none; }
.work-search-bar:has(.work-search-clear) input { padding-inline-end: 2.45rem; }
.work-search-clear {
  position: absolute; inset-block: .18rem .44rem; inset-inline-end: .22rem; margin-block: auto;
  display: grid; place-items: center; width: 1.7rem; height: 1.7rem; padding: 0;
  border: 0; border-radius: var(--control-radius); background: transparent; color: var(--muted); font-size: .86rem;
}
.work-search-clear:is(:hover, :focus-visible) { background: var(--wash); color: var(--ink); }
.work-search-clear:focus-visible { outline-offset: -1px; }
.work-section { margin-top: 1.1rem; }
.work-search-bar + .work-section { margin-top: .66rem; }
.work-section h3 {
  display: flex; align-items: baseline; gap: .45rem; margin-bottom: .16rem; font-size: .82rem; font-weight: 550; color: var(--muted);
}
.work-section h3::after { content: ''; flex: 1; align-self: center; height: 1px; background: var(--fine); margin-left: .3rem;
}
.work-section h3 span, .work-facts, .work-project, .work-usage, .work-approval small {
  font-size: .78rem; color: var(--muted); font-weight: 400; font-variant-numeric: tabular-nums;
}
.web-work-item {
  display: grid; grid-template-columns: minmax(0, 1fr); gap: .25rem; position: relative;
  width: calc(100% + 1.25rem); margin-inline: -.625rem; padding: .82rem .625rem;
  color: var(--ink); background: transparent; font-size: inherit; text-align: left; line-height: 1.55;
  border: none; border-radius: var(--control-radius); text-decoration: none;
}
.web-work-item:is(:hover, :focus) { background: var(--subtle); }
.web-work-item:focus-visible { outline-offset: -1px; }
.work-ticket { grid-template-columns: 1.125rem minmax(0, 1fr); column-gap: .57rem; }
.work-ticket > :not(.work-state-mark) { grid-column: 2; }
.work-state-mark { grid-area: 1 / 1; align-self: start; margin-top: .18rem; color: var(--quiet); }
.work-ticket:not([data-state=running]) .work-item-title { grid-row: 1; }
.work-row-meta { display: flex; align-items: baseline; gap: .32rem; color: var(--muted); font-size: .8rem; }
.work-row-meta .work-facts { min-width: 0; }
.work-row-status { flex: none; max-width: 76%; font-weight: 500; }
.work-project { margin-inline-start: auto; min-width: 0; max-width: 43%; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.work-item-title, .work-note { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.work-item-title { font-size: .94rem; font-weight: 500; }
.work-note { color: color-mix(in srgb, var(--ink) 36%, var(--muted)); font-size: .84rem; line-height: 1.68; }
.work-approval .work-item-title svg { margin-inline-end: .42rem; color: var(--error); }
.work-ticket[data-state=running] .work-row-status { color: var(--ink); }
.work-ticket[data-state=running] .work-state-mark, .work-ticket[data-state=failed] .work-state-mark {
  color: var(--error); stroke-width: 2;
}
.work-ticket[data-state=running] .work-state-mark {
  margin-top: .04rem; color: var(--brand-red);
}
.work-ticket[data-state=blocked] .work-state-mark { color: var(--error); }
.work-ticket:not([data-state=running]) .work-row-meta { grid-row: 2; }
.work-ticket:not([data-state=running]) .work-facts { color: var(--muted); }
.work-ticket:not([data-state=running]) .work-note { margin-top: .1rem; }
.work-active h3 { margin-bottom: .52rem; }
.work-active .work-ticket {
  padding-block: .54rem .82rem; gap: .38rem .52rem;
}
.work-active .work-ticket + .work-ticket { padding-top: .94rem; border-top: 1px solid var(--fine); }
.work-active .work-ticket[data-state=running] :is(.work-item-title, .work-facts, .work-usage) { grid-column: 1 / -1; }
.work-active .work-item-title { font-size: 1rem; font-weight: 550; margin-top: .1rem; }
.work-usage { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 7rem), 1fr)); gap: .65rem 1.1rem; margin-top: .38rem; }
.work-reading { display: flex; justify-content: space-between; gap: .25rem; flex-wrap: wrap; }
.work-reading b { color: var(--ink); font-weight: 600; }
.work-usage meter {
  --track: var(--line);
  display: block; width: 100%; height: 3px; margin-top: .36rem; background: var(--track);
  border: 0; border-radius: 4px; appearance: none;
}
.work-usage meter::-webkit-meter-bar { border: none; background: transparent; }
.work-usage meter::-webkit-meter-optimum-value { background: var(--meter); border-radius: 4px; }
.work-usage meter::-moz-meter-bar { background: var(--meter); border-radius: 4px; }
.work-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: .44rem;
  min-height: 72%; text-align: center; color: var(--muted); font-size: .84rem;
}
.work-empty svg { color: color-mix(in srgb, var(--muted) 68%, var(--surface)); margin-bottom: .75rem; }
.work-empty .web-icon { width: 1.65rem; height: 1.65rem; }
.work-empty p { color: var(--ink); font-size: 1rem; font-weight: 600; }
@media (max-width: 480px) {
  .work-panel { --web-bar-height: 3.25rem; --edge: 1rem; }
  .work-section { margin-top: .75rem; }
}
@media (prefers-reduced-motion: no-preference) {
  .work-usage meter::-webkit-meter-optimum-value { transition: width .32s ease-out; }
  .work-usage meter::-moz-meter-bar { transition: width .32s ease-out; }
}
</style>
