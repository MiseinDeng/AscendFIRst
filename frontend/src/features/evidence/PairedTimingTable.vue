<script setup lang="ts">
import { cacheLabel, number, valueText, type PairedTiming } from './evidence';

defineProps<{ rows: PairedTiming[] }>();
const verification = (value?: boolean) => value === true ? '通过' : value === false ? '未通过' : '未记录';
const share = (value?: number) => number(value) ? valueText(value * 100, '%') : '未记录';
</script>

<template>
  <div v-for="row in rows" :key="row.key" class="pair-timing">
    <p v-if="row.cacheUnknown" class="cache-note">观察值 · 缓存未知</p>
    <table>
      <caption>{{ row.label }}</caption>
      <thead><tr><th scope="col">测量项</th><th scope="col">基线</th><th scope="col">候选</th></tr></thead>
      <tbody>
        <tr v-if="row.baseline.run || row.candidate.run"><th scope="row">运行编号</th><td><code>{{ row.baseline.run || '未记录' }}</code></td><td><code>{{ row.candidate.run || '未记录' }}</code></td></tr>
        <tr><th scope="row">正确性</th><td>{{ verification(row.baseline.correctness) }}</td><td>{{ verification(row.candidate.correctness) }}</td></tr>
        <tr><th scope="row">纯核</th><td>{{ valueText(row.baseline.kernel, ' μs') }}</td><td>{{ valueText(row.candidate.kernel, ' μs') }}</td></tr>
        <tr><th scope="row">端到端</th><td>{{ valueText(row.baseline.endToEnd, ' μs') }}</td><td>{{ valueText(row.candidate.endToEnd, ' μs') }}</td></tr>
        <tr v-if="number(row.baseline.timingDelta) || number(row.candidate.timingDelta)"><th scope="row">计时差额（来源待判）</th><td>{{ valueText(row.baseline.timingDelta, ' μs') }}</td><td>{{ valueText(row.candidate.timingDelta, ' μs') }}</td></tr>
        <tr v-if="number(row.baseline.timingDeltaShare) || number(row.candidate.timingDeltaShare)"><th scope="row">差额 / 端到端耗时</th><td>{{ share(row.baseline.timingDeltaShare) }}</td><td>{{ share(row.candidate.timingDeltaShare) }}</td></tr>
        <tr><th scope="row">缓存驱逐</th><td>{{ cacheLabel(row.baseline.cache) }}</td><td>{{ cacheLabel(row.candidate.cache) }}</td></tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.pair-timing { margin-block: 10px; }
.cache-note { color: var(--muted); font-size: 12px; margin: 0 0 4px; }
table { border-collapse: collapse; table-layout: fixed; width: 100%; text-align: start; font-size: 13px; }
caption { text-align: start; font-weight: 650; padding-bottom: 3px; }
th, td { padding: 5px 7px; border-bottom: 1px solid var(--line); vertical-align: top; text-align: start; overflow-wrap: anywhere; }
th { font-weight: 600; color: var(--muted); }
code { font-size: 11px; }
</style>
