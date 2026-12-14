<script setup lang="ts">
import { computed } from 'vue';

const props = defineProps<{ diff: string | null }>();

interface ChangedFile { path: string; kind: string; lines: string[] }

const files = computed(() => {
  const result: ChangedFile[] = [];
  if (!props.diff) return result;
  const lines = props.diff.replace(/\n$/, '').split('\n');
  let file: ChangedFile | undefined;
  let beforeRemaining = 0;
  let afterRemaining = 0;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (beforeRemaining || afterRemaining) {
      file?.lines.push(line);
      if (line[0] === '-' || line[0] === ' ') beforeRemaining--;
      if (line[0] === '+' || line[0] === ' ') afterRemaining--;
      continue;
    }
    const binaryPath = /^Binary file changed: (.+)$/.exec(line)?.[1];
    if (binaryPath) {
      result.push({ path: binaryPath, kind: '二进制变动', lines: [] });
      file = undefined;
      continue;
    }
    const before = /^--- (a\/.+|\/dev\/null)$/.exec(line)?.[1];
    const after = /^\+\+\+ (b\/.+|\/dev\/null)$/.exec(lines[index + 1] ?? '')?.[1];
    if (before && after) {
      const added = before === '/dev/null';
      const removed = after === '/dev/null';
      file = { path: (removed ? before : after).slice(2), kind: added ? '新增' : removed ? '删除' : '修改',
        lines: [line, lines[++index]] };
      result.push(file);
      continue;
    }
    if (!file) {
      file = { path: '原始差异', kind: '', lines: [] };
      result.push(file);
    }
    file.lines.push(line);
    const hunk = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(line);
    if (hunk) {
      beforeRemaining = Number(hunk[1] ?? 1);
      afterRemaining = Number(hunk[2] ?? 1);
    }
  }
  return result;
});
</script>

<template>
  <p v-if="!files.length">{{ diff === null ? '本次运行没有可用的差异记录。' : '本次运行没有文本差异。' }}</p>
  <details v-for="(file, index) in files" v-else :key="file.path + ':' + index" class="changed-file">
    <summary><code>{{ file.path }}</code><span v-if="file.kind">{{ file.kind }}</span></summary>
    <pre v-if="file.lines.length" tabindex="0" :aria-label="'差异 ' + file.path"><code>{{ file.lines.join('\n') }}</code></pre>
    <p v-else>二进制文件没有文本差异。</p>
  </details>
</template>

<style scoped>
.changed-file { border-top: 1px solid var(--line); margin: 5px 0; padding: 7px 0 3px; }
.changed-file summary { cursor: pointer; overflow-wrap: anywhere; }
.changed-file summary span { margin-inline-start: .6rem; color: var(--muted); font-size: .82em; }
.changed-file pre { overflow: auto; max-height: 23rem; margin: 6px 0 0; padding: 8px; border-radius: 6px;
  background: var(--wash); white-space: pre; }
</style>
