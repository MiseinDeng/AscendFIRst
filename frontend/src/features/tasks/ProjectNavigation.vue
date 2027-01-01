<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { taskLink, type Task, type TaskTarget } from '../chat/activity';
import type { Approval } from '../chat/approval';
import type { RegisteredProject } from '../intake/intake';
import { groupPreview, groupProjects } from './projectNavigation';

const props = defineProps<{
  tasks: Task[]; pending: Approval[]; projects: RegisteredProject[];
  target?: TaskTarget; loading: boolean; error: string; visible: boolean;
  canUseProject: boolean; projectId: string; shortcut: string; activeCount: number;
}>();
const emit = defineEmits<{
  chat: []; collapse: []; manage: []; open: [target: TaskTarget]; search: []; use: [id: string];
}>();
const collapsed = ref(new Map<string, boolean>());
const fullGroups = ref(new Set<string>());
const nav = ref<HTMLElement>();
const collapseButton = ref<HTMLButtonElement>();
const groups = computed(() => groupProjects(props.projects, props.tasks, props.pending));
const selectedGroup = computed(() => groups.value.find(g => g.rows.some(row => row.id === props.target?.id))?.id);
const entries = computed(() => groups.value.map((group, index) => {
  const important = group.rows.some(row => row.keep);
  const open = !(collapsed.value.get(group.id) ?? (selectedGroup.value !== group.id && !important &&
    (index >= 3 || group.rows.length === 0 || !!group.project?.archived)));
  const shortened = groupPreview(group.rows, props.target?.id);
  const expanded = fullGroups.value.has(group.id);
  return {
    ...group, open, expanded, tickets: open ? (expanded ? group.rows : shortened) : [],
    more: group.rows.length - shortened.length,
    attention: group.rows.some(r => r.needsAction),
    running: group.rows.some(r => r.live),
  };
}));

function toggleMore(id: string) {
  if (fullGroups.value.has(id)) fullGroups.value.delete(id);
  else fullGroups.value.add(id);
}
function follow(e: MouseEvent, id: string, approval?: string) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  emit('open', { id, anchor: approval && 'approval-' + approval });
}
// A direct link from chat may point to an older ticket in a folded project.
// Reveal it once, without undoing a deliberate fold on the next progress update.
watch([selectedGroup, () => props.target?.id, () => props.visible], ([group, id, visible]) => {
  if (!visible || group === undefined || !id) return;
  collapsed.value.delete(group);
  void nextTick(() => {
    const link = nav.value?.querySelector<HTMLElement>('a[aria-current="page"]');
    link?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
}, { immediate: true });
defineExpose({
  focusToggle: () => collapseButton.value?.focus({ preventScroll: true }),
});
</script>

<template>
  <nav ref="nav" id="project-navigation" class="project-navigation" aria-label="工程与工单">
    <header class="rail-head">
      <slot />
      <button ref="collapseButton" type="button" class="rail-control" aria-label="收起侧栏" data-hint="收起侧栏"
        aria-keyshortcuts="Control+B Meta+B" @click="emit('collapse')"><WebIcon name="sidebar" /></button>
    </header>
    <button type="button" class="rail-row rail-chat" :aria-current="!target ? 'page' : undefined"
      @click="emit('chat')"><WebIcon name="conversation" />主对话</button>
    <button v-if="pending.length" class="rail-row rail-pending" type="button" aria-haspopup="dialog"
      @click="emit('search')"><WebIcon name="shield" />待审批<span>{{ pending.length }}</span></button>
    <p v-if="error" class="rail-error" role="status" :title="error"><WebIcon name="alert" />同步中断</p>
    <section class="rail-projects" aria-labelledby="rail-projects-heading">
      <div class="rail-label">
        <h2 id="rail-projects-heading">工程</h2>
        <small v-if="activeCount">{{ activeCount }} 项进行中</small>
        <button type="button" class="rail-control rail-search" aria-label="搜索工单" aria-haspopup="dialog"
          aria-keyshortcuts="Control+K Meta+K" :data-hint="'搜索工单 · ' + shortcut"
          @click="emit('search')"><WebIcon name="find" /></button>
        <button type="button" class="rail-control" aria-label="添加或管理工程" data-hint="添加或管理工程"
          @click="emit('manage')"><WebIcon name="add" /></button>
      </div>
      <div v-if="!entries.length" class="rail-empty">
        <span v-if="loading">正在读取工程…</span>
        <span v-else-if="error">暂时无法读取工程</span>
        <button v-else class="rail-row" type="button" @click="emit('manage')"><WebIcon name="folder" />添加工程</button>
      </div>
      <div v-for="group in entries" :key="group.id" class="rail-group">
        <div class="rail-folder">
          <button type="button" class="rail-row" :aria-expanded="group.open" :title="group.name"
            @click="collapsed.set(group.id, group.open)">
            <span class="rail-folder-mark"><WebIcon name="folder" /><WebIcon :name="group.open ? 'down' : 'right'" /></span>
            <span class="rail-name">{{ group.name }}</span>
            <small v-if="group.project?.archived">已归档</small>
            <span v-if="!group.open && (group.running || group.attention)" class="rail-point"
              :class="{ 'needs-attention': group.attention }" :aria-label="group.attention ? '待审批' : '运行中'"></span>
            <small v-else-if="!group.open && group.rows.length">{{ group.rows.length }}</small>
          </button>
          <button v-if="group.project && !group.project.archived" type="button" class="rail-control rail-use"
            :disabled="!canUseProject" :aria-label="'在主对话中使用' + group.name"
            :data-hint="projectId === group.id ? '回到主对话' : '在主对话中使用此工程'"
            @click="emit('use', group.id)"><WebIcon name="arrow" /></button>
        </div>
        <div class="rail-tickets" v-if="group.open">
          <a class="rail-row rail-ticket" v-for="row in group.tickets" :key="row.id"
            :href="taskLink(row.id, row.approval ? 'approval-' + row.approval : '')"
            :aria-current="target?.id === row.id ? 'page' : undefined"
            :aria-label="row.title + '，' + row.subtitle" :title="row.title + ' · ' + row.subtitle"
            :data-state="row.state" :data-attention="row.needsAction || undefined"
            @click="follow($event, row.id, row.approval)">
            <span class="rail-ticket-name">
              <span class="rail-name">{{ row.title }}</span>
              <small v-if="row.keep">{{ row.subtitle }}</small>
            </span>
            <span v-if="row.live && !row.approval" class="rail-signal" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
            <WebIcon v-else :name="row.icon" />
          </a>
          <button v-if="group.more" type="button" :aria-expanded="group.expanded" class="rail-row rail-more"
            @click="toggleMore(group.id)">{{ group.expanded ? '收起' : '另有 ' + group.more + ' 张工单' }}
            <WebIcon :name="group.expanded ? 'up' : 'down'" />
          </button>
          <button type="button" class="rail-row rail-more" :disabled="!canUseProject" v-if="!group.rows.length"
            @click="emit('use', group.id)">在主对话中使用<WebIcon name="arrow" /></button>
        </div>
      </div>
    </section>
  </nav>
</template>

<style scoped>
.project-navigation {
  --rail-bg: color-mix(in srgb, var(--ink) 2.6%, var(--paper));
  --rail-hover: color-mix(in srgb, var(--ink) 4.8%, var(--rail-bg));
  --rail-on: color-mix(in srgb, var(--ink) 7.6%, var(--rail-bg));
  --rail-gutter: .72rem;
  flex: none; width: var(--project-width); display: flex; flex-direction: column;
  min-height: 0; padding: 0 var(--rail-gutter) .84rem; z-index: 2;
  background: var(--rail-bg); color: var(--control); font-size: .875rem;
  border-right: 1px solid color-mix(in srgb, var(--ink) 6%, transparent);
}
[data-theme="dark"] .project-navigation {
  --rail-bg: color-mix(in srgb, var(--ascendfirst-black) 42%, var(--paper));
  --rail-on: color-mix(in srgb, var(--ink) 10%, var(--rail-bg));
}
.rail-head, .rail-label, .rail-folder { display: flex; align-items: center; }
.rail-head, .rail-label { justify-content: space-between; padding-inline: .54rem .16rem; }
.rail-head { min-height: var(--web-bar-height); margin-bottom: .26rem; }
.rail-control, .rail-row {
  display: flex; align-items: center; background: transparent; color: inherit; border: 0;
  border-radius: .62rem; font-size: inherit; line-height: 1.5; text-align: left; text-decoration: none;
}
.rail-control { flex: none; width: 1.92rem; height: 1.92rem; justify-content: center; padding: 0; color: var(--muted); font-size: .96rem; }
.rail-row { min-width: 0; width: 100%; gap: .6rem; padding: .45rem .58rem; }
.rail-control:hover:enabled, .rail-row:is(:hover, :focus-visible):not(:disabled) { background: var(--rail-hover); color: var(--ink); }
.rail-row[aria-current], .rail-row[aria-current]:hover:not(:disabled) { background: var(--rail-on); color: var(--ink); }
.rail-chat { flex: none; padding-block: .55rem; color: var(--ink); font-weight: 500; }
.rail-chat > svg { width: 1.08rem; height: 1.08rem; }
.rail-projects {
  min-height: 0; flex: 1; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin;
  padding: 0 var(--rail-gutter) 1rem; margin: 1.02rem calc(-1 * var(--rail-gutter)) .45rem;
  scroll-padding-block: 2.35rem .5rem;
}
.rail-label { position: sticky; top: 0; z-index: 1; color: var(--muted); background: var(--rail-bg); margin-bottom: .19rem; }
.rail-label h2 { font-size: .78rem; font-weight: 500; }
.rail-label button { font-size: .86rem; }
.rail-folder { position: relative; }
.rail-folder .rail-row { color: var(--ink); font-weight: 500; padding-right: .7rem; }
.rail-folder small { color: var(--muted); line-height: 1.4; font-family: inherit; margin-left: auto; white-space: nowrap; }
.rail-folder small { font-size: .73rem; font-weight: 400; }
.rail-folder-mark { flex: none; display: grid; color: var(--muted); }
.rail-folder-mark svg { width: 1.08rem; height: 1.08rem; grid-area: 1/1; }
.rail-folder-mark svg:last-child { visibility: hidden; }
.rail-folder .rail-row:is(:hover,:focus-visible) .rail-folder-mark > svg:first-child { visibility: hidden; }
.rail-folder .rail-row:is(:hover,:focus-visible) .rail-folder-mark > svg:last-child { visibility: visible; }
.rail-point { flex: none; width: .38rem; height: .38rem; margin-inline-start: auto; background: var(--control); border-radius: 50%; }
.rail-point.needs-attention { background: var(--brand-red); }
.rail-use { width: 1.7rem; height: 1.7rem; font-size: .84rem; }
.rail-use:hover:enabled { background: var(--rail-on); }
.rail-name { min-width: 0; display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.rail-tickets { position: relative; padding-left: 1.53rem; margin-top: .03rem; }
.rail-tickets::before {
  content: ''; position: absolute; top: .14rem; bottom: .23rem; left: 1.095rem;
  width: 1px; background: color-mix(in srgb, var(--ink) 10%, transparent);
}
.rail-group:has(.rail-tickets) { margin-bottom: .66rem; }
.rail-ticket { justify-content: space-between; gap: .35rem; font-size: .84rem; padding: .42rem .55rem .42rem .73rem; }
.rail-ticket-name { flex: 1; min-width: 0; }
.rail-ticket-name small { display: block; margin-top: .13rem; font-size: .735rem; line-height: 1.5; color: var(--muted); }
.rail-ticket > svg { width: .94rem; height: .94rem; color: var(--muted); }
.rail-ticket[data-state=completed] > svg { width: .85rem; }
.rail-ticket:is([data-attention], [data-state=failed], [data-state=blocked]) > svg,
.rail-ticket[data-attention] small { color: var(--error); }
.rail-ticket[aria-current] .rail-name { font-weight: 550; }
.rail-more { font-size: .77rem; color: var(--muted); padding-inline-start: .73rem; gap: .22rem; }
.rail-empty { color: var(--muted); font-size: .82rem; }
.rail-empty > span { display: block; padding: .52rem; }
.rail-label small { margin-left: .55rem; color: var(--muted); font-size: .73rem; white-space: nowrap; }
.rail-search { margin-left: auto; }
.rail-pending, .rail-error { flex: none; font-size: .82rem; }
.rail-pending span {
  margin-left: auto; padding-inline: .44rem; border-radius: 1rem; background: var(--brand-red);
  color: var(--accent-ink); font-weight: 600; font-size: .74rem;
}
.rail-error { display: flex; gap: .6rem; align-items: center; padding: .45rem .58rem; color: var(--error); }
.rail-signal { flex: none; display: flex; align-items: center; gap: 2px; height: 1.12rem; color: var(--brand-red); }
.rail-signal i { width: 2px; height: .45rem; background: currentColor; border-radius: 1rem; }
.rail-signal i:nth-child(2) { height: .86rem; animation-delay: -.66s; }
.rail-signal i:nth-child(3) { height: .59rem; animation-delay: -.35s; }
.rail-signal i:nth-child(4) { height: .31rem; animation-delay: -.85s; }
@media (hover:hover) {
  .rail-use { position: absolute; right: .21rem; opacity: 0; pointer-events: none; }
  .rail-folder:has(.rail-use) .rail-row { padding-right: 2.06rem; }
  .rail-folder:has(.rail-use) :is(small,.rail-point) { position: absolute; right: .75rem; }
  .rail-folder:has(.rail-use):is(:hover,:focus-within) :is(small,.rail-point) { visibility: hidden; }
  .rail-folder:is(:hover,:focus-within) .rail-use { pointer-events: auto; opacity: 1; }
}
@media (prefers-reduced-motion:no-preference) {
  .rail-signal i { animation: rail-live 1.25s ease-in-out infinite alternate; }
  .rail-row, .rail-control { transition: background-color .13s, color .13s, opacity .13s; }
  .rail-tickets { animation: web-fade .16s ease-out; }
}
@keyframes rail-live { 0%, 10% { transform: scaleY(.45); } 60%, 100% { transform: scaleY(1); } }
</style>
