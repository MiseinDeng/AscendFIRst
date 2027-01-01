<script setup lang="ts">
import { ref } from 'vue';
import WebIcon from './WebIcon.vue';
import symbol from '../brand/B-Symbol.svg?inline';
import whiteSymbol from '../brand/B-Symbol-reverse.svg?inline';

defineProps<{ expanded: boolean; attention: string }>();
const button = ref<HTMLButtonElement>();
defineExpose({ focus: () => button.value?.focus({ preventScroll: true }) });
</script>

<template>
  <button ref="button" type="button" class="web-action web-nav-toggle" aria-label="展开侧栏"
    :aria-description="attention || undefined" :data-hint="attention ? '展开侧栏 · ' + attention : '展开侧栏'"
    aria-keyshortcuts="Control+B Meta+B" aria-controls="project-navigation" :aria-expanded="expanded">
    <img class="day-mark" :src="symbol" alt="" />
    <img class="night-mark" :src="whiteSymbol" alt="" />
    <WebIcon name="sidebar" />
    <span v-if="attention" class="attention" aria-hidden="true" />
  </button>
</template>

<style scoped>
.web-nav-toggle { position: relative; flex: none; width: 2.1rem; height: 2.1rem; padding: 0; font-size: 1rem; }
.web-nav-toggle img { width: 1.18rem; height: 1.18rem; pointer-events: none; }
.night-mark, [data-theme="dark"] .day-mark, .web-nav-toggle svg { display: none; }
[data-theme="dark"] .night-mark { display: block; }
.web-nav-toggle:is(:focus-visible, [aria-expanded=true]) img { display: none; }
.web-nav-toggle:is(:focus-visible, [aria-expanded=true]) svg { display: block; }
@media (hover: hover) {
  .web-nav-toggle:hover img { display: none; }
  .web-nav-toggle:hover svg { display: block; }
}
.attention {
  position: absolute; top: .1rem; right: .1rem; width: .46rem; height: .46rem; border-radius: 50%;
  background: var(--brand-red); box-shadow: 0 0 0 2px var(--paper);
}
</style>
