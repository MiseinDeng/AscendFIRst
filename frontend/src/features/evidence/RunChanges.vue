<script setup lang="ts">
import { computed, reactive, watch } from 'vue';
import SourceDiff from './SourceDiff.vue';
import { splitRunDiff } from './sourceDiff';

const props = defineProps<{ diff: string | null }>();
const parsed = computed(() => splitRunDiff(props.diff));
const visibleLines = reactive(new Map<number, string[]>());

watch(() => props.diff, () => visibleLines.clear());

function toggleFile(index: number, event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open) {
    const file = parsed.value.files[index];
    if (file) visibleLines.set(index, parsed.value.lines.slice(file.start, file.end));
  } else {
    visibleLines.delete(index);
  }
}
</script>

<template>
  <p v-if="!parsed.files.length">{{ diff === null ? '本次运行没有可用的差异记录。' : '本次运行未记录文本差异。' }}</p>
  <details v-for="(file, index) in parsed.files" v-else :key="file.path + ':' + index" class="changed-file"
    :open="visibleLines.has(index)" @toggle="toggleFile(index, $event)">
    <summary><code>{{ file.path }}</code><span v-if="file.kind">{{ file.kind }}</span>
      <span v-if="file.added" :aria-label="`新增 ${file.added} 行`">+{{ file.added }}</span>
      <span v-if="file.removed" :aria-label="`删除 ${file.removed} 行`">−{{ file.removed }}</span>
    </summary>
    <SourceDiff v-if="file.start !== file.end && visibleLines.has(index)"
      :lines="visibleLines.get(index) ?? []" :path="file.path" />
    <p v-else-if="file.start === file.end">二进制文件没有文本差异。</p>
  </details>
</template>

<style scoped>
.changed-file { border-top: 1px solid var(--line); margin: .35rem 0; padding: .52rem 0 .16rem; }
.changed-file summary { cursor: pointer; overflow-wrap: anywhere; }
.changed-file summary span { margin-inline-start: .6rem; color: var(--muted); font-size: .82em; font-variant-numeric: tabular-nums; }
</style>
