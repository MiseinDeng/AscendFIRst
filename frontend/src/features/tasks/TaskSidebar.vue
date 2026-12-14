<script setup lang="ts">
import { computed, ref } from 'vue';
import { taskGroups, taskSubtitle, taskTone, type Task } from '../chat/activity';
import './task-sidebar.css';

const props = defineProps<{
  tasks: Task[]; visible: boolean; overlay: boolean; loading: boolean; currentId?: string;
}>();
const emit = defineEmits<{ select: [id: string, trigger: HTMLButtonElement] }>();
const panel = ref<HTMLElement>();
const groupedTasks = computed(() => taskGroups(props.tasks));
const groups = computed(() => {
  const { pending, recent } = groupedTasks.value;
  return [
    { id: 'task-sidebar-pending', title: '进行中与待处理', tasks: pending },
    { id: 'task-sidebar-recent', title: '近期任务', tasks: recent },
  ].map(group => ({
    ...group,
    tasks: group.tasks.map(task => ({ task, tone: taskTone(task), subtitle: taskSubtitle(task) })),
  }));
});
const count = computed(() => groups.value.reduce((sum, group) => sum + group.tasks.length, 0));

function focusEntry() {
  const entry = panel.value?.querySelector<HTMLButtonElement>('button[aria-current="true"]')
    ?? panel.value?.querySelector<HTMLButtonElement>('button');
  (entry ?? panel.value)?.focus();
}

defineExpose({ focusEntry });
</script>

<template>
  <aside id="task-sidebar" ref="panel" class="task-sidebar" :class="{ 'task-sidebar-overlay': overlay }"
    :hidden="!visible" tabindex="-1" aria-labelledby="task-sidebar-title">
    <div class="task-sidebar-head">
      <h2 id="task-sidebar-title">算子任务</h2>
      <span v-if="count" class="task-sidebar-count" :aria-label="`${count} 项任务`">{{ count }}</span>
    </div>
    <div class="task-sidebar-content">
      <template v-for="group in groups" :key="group.id">
        <section v-if="group.tasks.length" :aria-labelledby="group.id">
          <h3 :id="group.id">{{ group.title }}</h3>
          <ul>
            <li v-for="{ task, tone, subtitle } in group.tasks" :key="task.id">
              <button type="button" class="task-sidebar-item" :data-context-task="task.id"
                :aria-current="currentId === task.id ? 'true' : undefined"
                :title="task.title && task.title !== task.id ? `${task.title} · ${task.id}` : task.id"
                @click="emit('select', task.id, $event.currentTarget as HTMLButtonElement)">
                <span class="task-sidebar-dot" :class="{ pulse: tone === 'live' }" :data-tone="tone" aria-hidden="true"></span>
                <span class="task-sidebar-name">{{ task.title || task.id }}</span>
                <span v-if="(task.attention_count ?? 0) > 0" class="task-sidebar-attention"
                  :aria-label="`${task.attention_count} 项待确认`">{{ task.attention_count }}</span>
                <span class="task-sidebar-summary" :title="subtitle">{{ subtitle }}</span>
              </button>
            </li>
          </ul>
        </section>
      </template>
      <p v-if="!count && loading" class="task-sidebar-empty" role="status">正在读取…</p>
      <p v-else-if="!count" class="task-sidebar-empty">
        暂无工单<br><small>登记工程后可创建工单</small>
      </p>
    </div>
  </aside>
</template>
