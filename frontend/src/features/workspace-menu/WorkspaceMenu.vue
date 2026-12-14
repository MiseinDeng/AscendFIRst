<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { commands, type Command } from './commands';

defineProps<{ busy: boolean; error: string }>();
const emit = defineEmits<{ select: [command: Command] }>();
const panel = ref<HTMLDialogElement>();
const filter = ref<HTMLInputElement>();
const query = ref('');
const active = ref(0);
const composing = ref(false);
const visible = computed(() => commands.filter(command =>
  `${command.label} ${command.id}`.toLowerCase().includes(query.value.trim().toLowerCase())));
watch(query, () => { active.value = 0; });

function open() {
  if (!panel.value?.open) panel.value?.showModal();
  query.value = '';
  active.value = 0;
  void nextTick(() => filter.value?.focus());
}

function close() { panel.value?.close(); }

function keydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229 || composing.value) {
    if (event.key === 'Escape') event.preventDefault();
    return;
  }
  const count = visible.value.length;
  if (!count) return;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    active.value = (active.value + (event.key === 'ArrowDown' ? 1 : count - 1)) % count;
    panel.value?.querySelector(`#workspace-command-${visible.value[active.value].id}`)?.scrollIntoView({ block: 'nearest' });
  } else if (event.key === 'Enter' && event.target === filter.value) {
    event.preventDefault();
    emit('select', visible.value[active.value].id);
  }
}

defineExpose({ open, close });
</script>

<template>
  <dialog ref="panel" class="workspace-menu" aria-labelledby="workspace-menu-title" @keydown="keydown"
    @compositionstart="composing = true" @compositionend="composing = false">
    <form class="panel-head" method="dialog"><h2 id="workspace-menu-title">工作区命令</h2>
      <button class="icon-button" aria-label="关闭命令面板">×</button>
    </form>
    <input ref="filter" v-model="query" aria-label="搜索工作区命令" aria-controls="workspace-commands"
      :aria-activedescendant="visible[active] ? `workspace-command-${visible[active].id}` : undefined"
      placeholder="搜索命令…" autocomplete="off">
    <ul id="workspace-commands">
      <li v-for="(command, index) in visible" :key="command.id">
        <button :id="`workspace-command-${command.id}`" type="button" class="text-button" :class="{ highlighted: index === active }"
          :disabled="command.id === 'eve' && busy" @click="emit('select', command.id)">{{ command.label }}</button>
      </li>
    </ul>
    <p v-if="!visible.length" role="status">没有匹配的命令。</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </dialog>
</template>

<style scoped>
.workspace-menu { width: min(430px, calc(100% - 28px)); }
.workspace-menu input { width: 100%; padding: 8px 10px; font: inherit; color: var(--ink); background: var(--surface); border: 1px solid var(--line); border-radius: 8px; }
.workspace-menu ul { margin: 8px 0 0; padding: 0; list-style: none; }
.workspace-menu li button { display: block; width: 100%; text-align: start; color: var(--ink); }
.workspace-menu .highlighted { background: var(--wash); }
</style>
