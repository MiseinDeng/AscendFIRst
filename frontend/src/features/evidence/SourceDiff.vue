<script setup lang="ts">
import { computed } from 'vue';
import { diffRows } from './sourceDiff';

const props = defineProps<{ lines: string[]; path: string }>();
const rows = computed(() => diffRows(props.lines));
</script>

<template>
  <div class="source-diff" role="region" tabindex="0" :aria-label="'差异 ' + path">
    <div class="diff-lines">
      <div v-for="(row, index) in rows" :key="index" :class="row.type">
        <template v-if="row.prefix">
          <span aria-hidden="true">{{ row.left }}</span><span aria-hidden="true">{{ row.right }}</span>
          <b>{{ row.prefix }}</b>
        </template>
        <code>{{ row.text }}</code>
      </div>
    </div>
  </div>
</template>

<style scoped>
.source-diff { margin-top: .45rem; max-height: min(23rem, 43dvh); overflow: auto; scrollbar-width: thin;
  border-radius: .68rem; border: 1px solid var(--line); }
.diff-lines { width: max-content; min-width: 100%; font: .81rem/1.65 ui-monospace, SFMono-Regular, Consolas, monospace;
  font-variant-numeric: tabular-nums; color: var(--ink); }
.diff-lines > div { display: flex; min-height: 1.65em; align-items: baseline; padding-inline: .35rem .8rem; }
.diff-lines span { padding-right: .45rem; width: 4.3ch; user-select: none; text-align: right; color: var(--muted); }
.diff-lines b { user-select: none; width: 1.8ch; text-align: center; margin-right: .38rem; }
.diff-lines code { padding: 0; background: none; font: inherit; color: inherit; white-space: pre; tab-size: 4; }
.hunk, .note { background: var(--subtle, var(--wash)); color: var(--muted); }
.hunk code, .note code { padding: .1rem .4rem; font-size: .92em; }
.add { background: color-mix(in srgb, #12a068 10%, transparent); }
.remove { background: color-mix(in srgb, var(--accent) 7%, transparent); }
.add b { color: #12955b; }
.remove b { color: var(--accent); }
</style>
