<script setup lang="ts">
import { computed } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import type { Turn } from './chat';

const props = defineProps<{
  text: string; active?: Turn | null; busy?: boolean; sending?: boolean; stopping?: boolean; canSend: boolean;
}>();
const emit = defineEmits<{ send: []; stop: [] }>();
const stop = computed(() => !!props.active && !props.text.trim());
const waiting = computed(() => props.sending || (stop.value && (props.active?.stopping || props.stopping)));
const title = computed(() => {
  if (stop.value) return '停止本轮，后台工作继续运行';
  const action = props.active ? '排队发送' : '发送';
  return /[\r\n]/.test(props.text) ? action + '，Enter 换行' : 'Enter ' + action + '，Ctrl + Enter 换行';
});
function activate(event: MouseEvent) {
  // A rapid double click on Send must not stop the reply it just started.
  if (event.detail > 1) return;
  if (stop.value) emit('stop');
  else emit('send');
}
</script>

<template>
  <button type="button" class="web-send" :class="{ 'web-stop': stop }" :aria-label="stop ? '停止本轮' : '发送'"
    :disabled="busy || waiting || (!stop && !canSend)" :title="title" @click="activate">
    <span v-if="waiting" class="pulse" aria-hidden="true"></span>
    <span v-else-if="stop" class="stop-mark" aria-hidden="true"></span>
    <WebIcon v-else name="up" />
  </button>
</template>

<style scoped>
.web-send { flex: none; display: inline-flex; align-items: center; justify-content: center; padding: 0;
  width: 2rem; height: 2rem; font-size: 1.04rem; border: 0; border-radius: 50%;
  color: var(--paper); background: var(--ink); }
.web-send .web-icon { stroke-width: 2; }
.stop-mark { width: .6rem; height: .6rem; background: currentColor; border-radius: 1.5px; }
.web-send .pulse { background: currentColor; }
.web-send:disabled:not(.web-stop) { color: var(--quiet); background: var(--wash); opacity: .78; }
.web-send:enabled:hover { background: var(--accent); color: var(--accent-ink); }
@media (prefers-reduced-motion: no-preference) {
  .web-send { transition: background-color .14s, color .14s, transform .1s; }
  .web-send:active:enabled { transform: scale(.94); }
  .stop-mark { animation: show-stop .15s ease-out; }
  @keyframes show-stop { from { opacity: .25; transform: scale(.78); } }
}
@media (forced-colors: active) { .stop-mark { background: ButtonText; } }
</style>
