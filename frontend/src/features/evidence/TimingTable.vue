<script setup lang="ts">
import { cacheLabel, valueText, type TimingRow } from './evidence';

defineProps<{ rows: TimingRow[]; label: string }>();
</script>

<template>
  <div v-if="rows.length" class="timing-table" tabindex="0" role="region" :aria-label="label">
    <table>
      <thead><tr><th scope="col">观测</th><th scope="col">版本和运行</th><th scope="col">纯核</th>
        <th scope="col">端到端</th><th scope="col">计时差额（来源待判）</th><th scope="col">缓存驱逐</th></tr></thead>
      <tbody>
        <tr v-for="row in rows" :key="row.key">
          <td>{{ row.label }}</td><td>{{ row.version }} <code v-if="row.run">{{ row.run }}</code></td>
          <td>{{ valueText(row.kernel, ' μs') }}</td><td>{{ valueText(row.endToEnd, ' μs') }}</td>
          <td>{{ valueText(row.timingDelta, ' μs') }}</td><td>{{ cacheLabel(row.cache) }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.timing-table { overflow-x: auto; margin-block: 9px 3px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; text-align: start; }
th, td { min-width: 70px; padding: 7px 8px; border-bottom: 1px solid var(--line); text-align: start; vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
code { display: block; overflow-wrap: anywhere; font-size: 11px; color: var(--muted); }
</style>
