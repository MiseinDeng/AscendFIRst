<script setup lang="ts">
import { computed } from 'vue';
import { cacheLabel, statusLabel, valueText, type TaskDetail } from './evidence';

const props = defineProps<{ owners: TaskDetail[] }>();
const emit = defineEmits<{ focus: [anchor: string]; navigate: [id: string, anchor?: string] }>();
const groups = computed(() => props.owners.filter((owner, index, rows) => (owner.candidates?.length || owner.evidences?.length)
  && rows.findIndex(row => row.id === owner.id) === index));
const names: Record<string, string> = { BUILD: '构建', CORRECTNESS: '正确性', BENCHMARK: '基准计时', PROFILING: '性能采集',
  DIAGNOSTIC: '诊断', PAIRED_COMPARISON: '配对复验' };
function promotions(owner: TaskDetail, id: string, hash?: string) {
  return (owner.events ?? []).filter(event => event.type === 'CHAMPION_CANDIDATE_BOUND' && event.payload?.candidate_id === id
    && hash && hash === event.payload.source_hash);
}
function proofIds(value: unknown) { return Array.isArray(value) ? value.filter((id): id is string => typeof id === 'string') : []; }
</script>

<template>
  <section id="task-lineage" class="card" tabindex="-1">
    <h3>候选谱系与证据</h3>
    <p v-if="!groups.length" class="muted">暂无候选记录。</p>
    <div v-for="owner in groups" :key="owner.id" class="lineage-owner">
      <h4 v-if="groups.length > 1"><button class="plain" type="button" @click="emit('navigate', owner.id)">{{ owner.title || owner.id }}</button></h4>
      <details v-for="candidate in owner.candidates ?? []" :id="`lineage-${candidate.id}`" :key="candidate.id" tabindex="-1">
        <summary>候选 <code>{{ candidate.id }}</code><span v-if="candidate.id === owner.current_champion_candidate_id"> · 当前冠军</span></summary>
        <dl class="fields">
          <dt>父候选</dt><dd v-if="owner.candidates?.some(row => row.id === candidate.parent_candidate_id)">
            <button class="plain" type="button" @click="emit('focus', `lineage-${candidate.parent_candidate_id}`)">{{ candidate.parent_candidate_id }}</button>
          </dd><dd v-else>{{ candidate.parent_candidate_id || '无' }}</dd>
          <dt v-if="owner.candidates?.some(row => row.parent_candidate_id === candidate.id)">子候选</dt>
          <dd v-if="owner.candidates?.some(row => row.parent_candidate_id === candidate.id)">
            <button v-for="child in owner.candidates?.filter(row => row.parent_candidate_id === candidate.id)" :key="child.id" type="button" class="plain"
              @click="emit('focus', `lineage-${child.id}`)">{{ child.id }}</button>
          </dd>
          <dt>源码 SHA-256</dt><dd><code>{{ candidate.source_hash || '未记录' }}</code></dd>
          <template v-if="candidate.hypothesis_id"><dt>假设编号</dt><dd><code>{{ candidate.hypothesis_id }}</code></dd></template>
          <template v-if="candidate.assignment_id"><dt>关联步骤</dt><dd><code>{{ candidate.assignment_id }}</code></dd></template>
          <template v-if="candidate.declared_input_domain"><dt>声明输入域</dt><dd>{{ candidate.declared_input_domain }}</dd></template>
        </dl>
        <div v-for="event in promotions(owner, candidate.id, candidate.source_hash)" :key="event.id" class="proof">
          <strong>冠军晋升</strong><p>此前冠军 {{ event.payload?.previous_champion_id ?? '未记录' }} · 运行 {{ event.run_id || '未记录' }}</p>
          <button v-for="id in proofIds(event.payload?.triggering_evidence_ids)" :key="id" class="plain" type="button"
            @click="emit('focus', `lineage-evidence-${id}`)">{{ id }}</button>
        </div>
        <ul class="records">
          <li v-for="record in owner.evidences?.filter(row => row.candidate_id === candidate.id) ?? []" :id="`lineage-evidence-${record.id}`"
            :key="record.id" tabindex="-1">
            <span>{{ names[record.evidence_type] || record.evidence_type }} · {{ statusLabel(record.summary?.status) }}</span>
            <code>{{ record.id }}</code><code v-if="record.run_id">{{ record.run_id }}</code>
            <span v-if="record.summary?.stage">阶段 {{ record.summary.stage }}</span>
            <span v-if="record.summary?.sandbox_mode">沙箱 {{ record.summary.sandbox_mode }}</span>
            <span v-if="record.summary?.accepted != null">{{ record.summary.accepted ? '达到配对条件' : '未达到配对条件' }}</span>
            <span v-if="record.summary?.device_kernel_us != null">纯核 {{ valueText(record.summary.device_kernel_us, ' μs') }}</span>
            <span v-if="record.evidence_type === 'BENCHMARK'" class="muted">缓存驱逐 {{ cacheLabel(record.summary?.cache_state) }}</span>
          </li>
        </ul>
      </details>
      <ul class="records">
        <li v-for="record in owner.evidences?.filter(row => !owner.candidates?.some(candidate => row.candidate_id === candidate.id)) ?? []"
          :key="record.id" :id="`lineage-evidence-${record.id}`" tabindex="-1">
          <span>{{ names[record.evidence_type] || record.evidence_type }} · {{ statusLabel(record.summary?.status) }}</span><code>{{ record.id }}</code>
          <span v-if="record.candidate_id">候选 {{ record.candidate_id }}</span><span v-if="record.summary?.stage">阶段 {{ record.summary.stage }}</span>
        </li>
      </ul>
    </div>
  </section>
</template>
