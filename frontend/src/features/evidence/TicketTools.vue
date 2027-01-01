<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';

type Action = { key: string; label: string };
const props = defineProps<{ primary?: Action; secondary: Action[]; canAddBudget: boolean; disabled: boolean }>();
const emit = defineEmits<{ copy: [event: MouseEvent]; command: [operation: string] }>();
const open = ref(false);
const menu = ref<HTMLElement>();
const trigger = ref<HTMLButtonElement>();

function close(restore = false) {
  open.value = false;
  if (restore) trigger.value?.focus({ preventScroll: true });
}
function choose(key: string) {
  close(true);
  if (!props.disabled) emit('command', key);
}
function outside(event: Event) {
  if (!menu.value?.contains(event.target as Node)) close();
}
function escape(event: KeyboardEvent) {
  if (event.key === 'Escape' && !event.defaultPrevented && !event.isComposing) {
    event.preventDefault();
    close(true);
  }
}
function cleanup() {
  document.removeEventListener('pointerdown', outside, true);
  document.removeEventListener('focusin', outside);
  document.removeEventListener('keydown', escape, true);
}
watch(open, visible => {
  if (!visible) return cleanup();
  document.addEventListener('pointerdown', outside, true);
  document.addEventListener('focusin', outside);
  document.addEventListener('keydown', escape, true);
});
onBeforeUnmount(cleanup);
async function move(event: KeyboardEvent) {
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
  event.preventDefault();
  open.value = true;
  await nextTick();
  if (!open.value || !menu.value) return;
  const items = Array.from(menu.value.querySelectorAll<HTMLButtonElement>('.choices button:not(:disabled)'));
  const index = items.indexOf(document.activeElement as HTMLButtonElement);
  const last = items.length - 1;
  if (event.key === 'Home') items[0]?.focus();
  else if (event.key === 'End') items[last]?.focus();
  else if (event.key === 'ArrowUp') items[index <= 0 ? last : index - 1]?.focus();
  else items[index === last ? 0 : index + 1]?.focus();
}
</script>

<template>
  <div class="ticket-tools">
    <button v-if="primary" type="button" class="web-action" :disabled="disabled" :aria-label="primary.label"
      :data-hint="primary.label" @click="choose(primary.key)">
      <WebIcon :name="primary.key === 'pause' ? 'hold' : 'play'" />
      <span v-if="primary.label === '启动'" class="first-start">启动</span>
    </button>
    <div ref="menu" class="disclosure" @keydown="move">
      <button type="button" ref="trigger" class="web-action" aria-label="更多操作" data-hint="更多操作"
        :aria-expanded="open" :aria-controls="open ? 'ticket-actions-list' : undefined" @click="open = !open">
        <svg aria-hidden="true" width="19" height="19" viewBox="0 0 20 20" fill="currentColor">
          <circle v-for="x in [4, 10, 16]" :key="x" :cx="x" cy="10" r="1.45" />
        </svg>
      </button>
      <div v-if="open" class="choices" id="ticket-actions-list" role="group" aria-label="工单操作">
        <button type="button" @click="emit('copy', $event); close(true)"><WebIcon name="copy" />复制编号</button>
        <button type="button" :disabled="disabled" @click="choose('replan')"><WebIcon name="list" />重新规划</button>
        <button v-if="canAddBudget" type="button" :disabled="disabled" @click="choose('budget')"><WebIcon name="clock" />追加预算</button>
        <button v-for="item in secondary" :key="item.key" :disabled="disabled" type="button"
          :class="{ stop: item.key === 'stop' }" @click="choose(item.key)">
          <svg v-if="item.key === 'stop'" width="16" height="16" viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <rect x="3.5" y="3.5" width="13" height="13" rx="2.6" stroke="currentColor" stroke-width="1.5" />
          </svg>
          <WebIcon v-else name="redo" />{{ item.label }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ticket-tools { display: flex; align-items: center; gap: .16rem; color: var(--control); }
.disclosure { position: relative; }
@container ticket-space (max-width: 29rem) { .first-start { display: none; } }
.choices { position: absolute; z-index: 5; min-width: 11.6rem; right: 0; top: calc(100% + .4rem);
  display: grid; gap: .12rem; padding: .36rem; background: var(--surface); border-radius: .96rem; border: 1px solid var(--line);
  box-shadow: var(--shadow); max-height: calc(100dvh - 6rem); overflow: auto; }
.choices button { display: flex; align-items: center; text-align: start; gap: .7rem; color: var(--ink); min-height: 2.45rem;
  padding: .4rem .62rem; border: 0; border-radius: .62rem; font-size: .875rem; background: transparent; }
.choices button:hover:not(:disabled) { background: var(--wash); }
.choices button.stop { color: var(--error); }
.choices svg { width: 1rem; height: 1rem; }
@media (prefers-reduced-motion: no-preference) { .choices { animation: web-fade .13s ease-out; } }
</style>
