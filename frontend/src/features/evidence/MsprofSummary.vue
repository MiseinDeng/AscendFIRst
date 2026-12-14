<script setup lang="ts">
import { computed } from 'vue';
import { asFields, number, statusLabel, valueText, type EvidenceRecord } from './evidence';

const props = defineProps<{ records: EvidenceRecord[] }>();
const metrics = [
  ['task_duration_us', '任务耗时', ' μs'], ['aicore_time_us', 'AI Core 耗时', ' μs'], ['aiv_time_us', 'AIV 耗时', ' μs'],
  ['block_dim', 'Block Dim', ''], ['aiv_total_cycles', 'AIV 周期', ''], ['aic_total_cycles', 'AIC 周期', ''],
  ['aiv_vec_ratio', 'AIV Vector 占比', '%'], ['aiv_mte2_ratio', 'AIV MTE2 占比', '%'],
  ['aiv_mte3_ratio', 'AIV MTE3 占比', '%'], ['aic_cube_ratio', 'AIC Cube 占比', '%'], ['memory_bound', '访存瓶颈指标', ''],
];
const profiles = computed(() => props.records.filter(record => record.evidence_type === 'PROFILING'
  && (record.summary?.hardware_bottleneck_profile || record.summary?.collector === 'cann-msprof-task-time')).reverse().map(record => {
    const profile = asFields(record.summary?.hardware_bottleneck_profile);
    const tasks = Array.isArray(profile.top_tasks) ? profile.top_tasks.map(asFields) : [];
    const fields = metrics.filter(([key]) => tasks.some(task => number(task[key])));
    return { record, profile, tasks, fields, attribution: asFields(profile.business_task_attribution).status };
  }));
const cell = (value: unknown, unit: string) => valueText(unit === '%' && number(value) ? value * 100 : value, unit);
</script>

<template>
  <section id="task-profiling" class="card" tabindex="-1">
    <h3>msprof 性能采集证据</h3>
    <p v-if="!profiles.length" class="muted">暂无 msprof 采集记录。</p>
    <details v-for="({ record, profile, tasks, fields, attribution }, index) in profiles" :id="`profiling-${record.id}`"
      :key="record.id" :open="index === 0" tabindex="-1">
      <summary><code>{{ record.id }}</code> · {{ statusLabel(record.summary?.status) }}</summary>
      <dl class="fields">
        <dt>候选 / 运行</dt><dd><code>{{ record.candidate_id }} / {{ record.run_id || '未记录' }}</code></dd>
        <dt>采集用例</dt><dd>{{ record.summary?.case || '未记录' }}</dd>
        <dt>沙箱</dt><dd>{{ record.summary?.sandbox_mode || '未记录' }} <span v-if="record.summary?.sandbox_policy"> · {{ record.summary.sandbox_policy }}</span></dd>
        <dt>导出任务数</dt><dd>{{ valueText(profile.exported_tasks) }}</dd>
        <dt>业务任务归因</dt><dd>{{ attribution || '未记录' }}</dd>
        <dt>用途</dt><dd>{{ profile.evidence_use === 'diagnostic' ? '性能诊断' : profile.evidence_use || '未记录' }}</dd>
      </dl>
      <div v-if="tasks.length" class="table-scroll" tabindex="0">
        <table :aria-label="`msprof 任务耗时 ${record.id}`">
          <thead><tr><th scope="col">任务</th><th scope="col">类型</th><th v-for="[key, label] in fields" :key="key" scope="col">{{ label }}</th></tr></thead>
          <tbody><tr v-for="(task, row) in tasks" :key="row">
            <th scope="row">{{ task.operation || '未命名任务' }}</th><td>{{ task.task_type }}</td>
            <td v-for="[key, , unit] in fields" :key="key">{{ cell(task[key], unit) }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-if="record.summary?.reason">{{ record.summary.reason }}</p>
    </details>
  </section>
</template>
