<script setup lang="ts">
import { nextTick, ref } from 'vue';
import type { Connection } from '../../api/workspace';
import KnowledgePanel from '../knowledge/KnowledgePanel.vue';
import ModelsPanel from '../models/ModelsPanel.vue';
import OperatorDraftPanel from '../operator-drafts/OperatorDraftPanel.vue';
import SkillsPanel from '../skills/SkillsPanel.vue';
import WorkspaceOverview from './WorkspaceOverview.vue';
import { commands, type Command } from './commands';

defineProps<{ connection?: Connection; environmentRevision: number }>();
const emit = defineEmits<{
  bind: [project: { id: string; title?: string }];
  openTask: [id: string, evidence?: string, candidate?: string];
  configureEnvironment: [];
}>();
const panel = ref<HTMLDialogElement>();
const command = ref<Command>();

async function open(next: Command) {
  command.value = next;
  await nextTick();
  if (!panel.value?.open) panel.value?.showModal();
}

function close() {
  if (panel.value?.open) panel.value.close();
  command.value = undefined;
}

function clearClosedPanel() {
  if (!panel.value?.open) command.value = undefined;
}
defineExpose({ open, close });
</script>

<template>
  <dialog ref="panel" class="workspace-panel" aria-labelledby="workspace-panel-title" @cancel.prevent="close" @close="clearClosedPanel">
    <div class="panel-head">
      <h2 id="workspace-panel-title">{{ commands.find(item => item.id === command)?.label }}</h2>
      <button class="icon-button" type="button" aria-label="关闭管理面板" @click="close">×</button>
    </div>
    <slot v-if="command === 'episodes'" name="episodes" />
    <OperatorDraftPanel v-else-if="command === 'operator'" :key="connection?.id" :connection="connection" @bind="emit('bind', $event)" />
    <template v-else-if="command && connection">
      <ModelsPanel v-if="command === 'models'" :key="`models:${connection.id}`" :connection="connection" />
      <SkillsPanel v-else-if="command === 'skills'" :key="`skills:${connection.id}`" :connection="connection" />
      <KnowledgePanel v-else-if="command === 'knowledge'" :key="`knowledge:${connection.id}`" :connection="connection"
        @open-task="(id, evidence, candidate) => emit('openTask', id, evidence, candidate)" />
      <WorkspaceOverview v-else-if="command === 'overview'" :key="`overview:${connection.id}`" :connection="connection"
        :environment-revision="environmentRevision" @bind="emit('bind', $event)" @configure-environment="emit('configureEnvironment')" />
    </template>
    <p v-else-if="command" role="status">工作台尚未连接。</p>
  </dialog>
</template>

<style scoped>
.workspace-panel { width: min(780px, calc(100% - 28px)); }
</style>
