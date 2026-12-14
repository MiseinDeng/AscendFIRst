<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import type { Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import { taskLink, taskStatus, webTaskListStatus, type Task, type TaskTarget } from '../chat/activity';
import { approvalSubject, approvalTitle, webApprovalWorkspace, type Approval } from '../chat/approval';
import EvidenceView from '../evidence/EvidenceView.vue';

const props = defineProps<{
  connection?: Connection; tasks: Task[]; pending: Approval[]; loading: boolean; visible: boolean;
  target?: TaskTarget; revision: number; projectNames: Record<string, string>; fromList: boolean;
}>();
const emit = defineEmits<{
  close: []; back: []; open: [target: TaskTarget]; navigate: [target: TaskTarget]; updated: []; locate: [id: string];
}>();
const query = ref('');
const search = ref<HTMLInputElement>();
const closeButton = ref<HTMLButtonElement>();
const selected = computed(() => props.tasks.find(task => task.id === props.target?.id));
const project = (task: Task) => task.project_id && (props.projectNames[task.project_id] || task.project_id);
const pendingName = (item: Approval) =>
  [approvalTitle(item), webApprovalWorkspace(item) || (item.kind === 'workspace' ? approvalSubject(item) : item.subject)]
    .filter(Boolean).join(' · ');
type WorkRow = { task: Task; projectName?: string; status: string };
const groups = computed(() => {
  const q = query.value.trim().toLowerCase();
  const approvals = props.pending.filter(item => (pendingName(item) + ' 待审批 ' + item.id).toLowerCase().includes(q));
  const active: WorkRow[] = [], others: WorkRow[] = [];
  for (const task of props.tasks) {
    const projectName = project(task);
    const status = webTaskListStatus(task);
    if (![task.title, task.goal, task.id, projectName, status, taskStatus(task)].join(' ').toLowerCase().includes(q)) continue;
    (['queued', 'running'].includes(task.status) ? active : others).push({ task, projectName, status });
  }
  return { approvals, sections: [{ label: '进行中', tasks: active }, { label: '其他记录', tasks: others }],
    empty: !approvals.length && !active.length && !others.length };
});
let listTrigger: HTMLElement | undefined;
function follow(e: MouseEvent, task: Task) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  listTrigger = e.currentTarget as HTMLElement;
  emit('open', { id: task.id });
}
function focusSearch() { void nextTick(() => search.value?.focus({ preventScroll: true })); }
watch(() => [props.visible, props.target?.id] as const, async ([visible, id], [, old]) => {
  if (!visible) return;
  await nextTick();
  if (id) closeButton.value?.focus({ preventScroll: true });
  else if (old && listTrigger?.isConnected) listTrigger.focus({ preventScroll: true });
  else search.value?.focus({ preventScroll: true });
});
defineExpose({ focusSearch });
</script>

<template>
  <aside v-show="visible" class="web-panel" aria-label="后台工作" id="web-work">
    <header class="web-bar">
      <button class="web-action" type="button" v-if="target && fromList" @click="emit('back')">
        <WebIcon name="back" />后台工作
      </button>
      <h2 v-else>{{ target ? '工单详情' : '后台工作' }}</h2>
      <button class="web-action" ref="closeButton" type="button" aria-label="关闭后台工作" @click="emit('close')">
        <WebIcon name="close" />
      </button>
    </header>
    <div class="web-work-list" v-show="!target">
      <label class="web-search"><WebIcon name="find" /><input v-model="query" type="search" ref="search"
        aria-label="搜索后台工作" placeholder="搜索工程、目标、状态或编号" /></label>
      <section v-if="groups.approvals.length">
        <h3>需要你处理</h3>
        <button type="button" v-for="a of groups.approvals" :key="a.id" class="web-work-item"
          @click="emit('locate', a.id)"><span>{{ pendingName(a) }}</span><small>待审批</small></button>
      </section>
      <template v-for="section of groups.sections" :key="section.label">
        <section v-if="section.tasks.length">
          <h3>{{ section.label }}</h3>
          <a v-for="{ task, projectName, status } in section.tasks" :key="task.id" class="web-work-item" :href="taskLink(task.id)"
            :title="task.title" @click="follow($event, task)">
            <span>{{ task.title || task.id }}</span>
            <small class="work-row-meta">
              <span class="work-row-project">{{ projectName || '工程未提供' }}</span>
              <span class="work-row-status">{{ status }}</span>
            </small>
          </a>
        </section>
      </template>
      <p v-if="groups.empty" class="web-note">{{ loading ? '正在读取…' : query.trim() ? '没有找到匹配的工作。' : '还没有后台工作。' }}</p>
    </div>
    <EvidenceView v-if="target && connection" variant="web" :key="target.id" :task-id="target.id" :connection="connection"
      :revision="revision" :tab="target.tab" :anchor="target.anchor" :project-names="projectNames"
      :attention-count="selected?.attention_count" @updated="emit('updated')" @navigate="emit('navigate', $event)" />
    <p class="web-note" v-else-if="target">正在连接工作台…</p>
  </aside>
</template>

<style scoped>
.web-work-item .work-row-meta { flex-wrap: wrap; row-gap: .12rem; }
.work-row-project { min-width: 0; flex: 1 1 6rem; }
.web-work-item .work-row-status { min-width: 0; flex: 0 1 auto; margin-inline-start: auto; text-align: end; white-space: normal; }
</style>
