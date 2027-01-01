<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import type { Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import type { Task, TaskTarget } from '../chat/activity';
import { workApprovalTicket, type Approval } from '../chat/approval';
import EvidenceView from '../evidence/EvidenceView.vue';

const props = defineProps<{
  connection?: Connection; tasks: Task[]; approvals: Approval[];
  target?: TaskTarget; revision: number; projectNames: Record<string, string>; fromSearch: boolean;
}>();
const emit = defineEmits<{
  close: []; back: []; navigate: [target: TaskTarget]; updated: []; approval: [item: Approval];
}>();
const backButton = ref<HTMLButtonElement>();
const closeButton = ref<HTMLButtonElement>();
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
  ? subpage(trail.value.at(-1)?.target) || '工单详情' : props.fromSearch ? '搜索结果' : '');
const detail = () => panel.value?.querySelector<HTMLElement>('.web-evidence');
const same = (a?: TaskTarget, b?: TaskTarget) => a?.id === b?.id
  && (a?.tab || 'overview') === (b?.tab || 'overview') && (a?.anchor || '') === (b?.anchor || '');
let internal: TaskTarget | undefined;
let returning: ReturnPoint | undefined;
function navigate(target: TaskTarget) {
  const before = props.target;
  if (!before || before.id !== target.id || same(before, target)) return;
  // Keep drill-down navigation local to this ticket. Search owns its own return point.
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
  if (!props.target || !(trail.value.length || subpage(props.target))) return false;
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
const taskApprovals = computed(() => props.approvals.filter(item =>
  props.target && workApprovalTicket(item) === props.target.id));
watch(() => props.target?.id, id => { if (id) focusHeader(); });
function focusHeader() {
  void nextTick(() => (backButton.value ?? closeButton.value)?.focus({ preventScroll: true }));
}
defineExpose({ focusHeader, backWithinTicket });
</script>

<template>
  <aside v-show="target" ref="panel" class="web-panel work-panel" aria-label="工单详情" id="web-work">
    <header class="web-bar">
      <slot />
      <button class="web-action" type="button" v-if="target && backLabel" ref="backButton" @click="back">
        <WebIcon name="back" />{{ backLabel }}
      </button>
      <h2 v-else>工单详情</h2>
      <slot name="continue" />
      <span v-if="target" ref="actions" class="task-actions" />
      <button class="web-action" ref="closeButton" type="button" aria-label="关闭工单详情" data-hint="关闭工单详情"
        :aria-keyshortcuts="backLabel ? undefined : 'Escape'" @click="emit('close')">
        <WebIcon name="close" />
      </button>
    </header>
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
}
.work-panel > .web-bar { padding-inline: var(--edge) calc(var(--edge) - .5rem); gap: .65rem; }
.work-panel > .web-bar > :is(h2, button:not([aria-label])) { margin-right: auto; }
.task-actions { display: flex; margin-inline-end: -.55rem; }
@media (max-width: 480px) {
  .work-panel { --web-bar-height: 3.25rem; }
}
</style>
