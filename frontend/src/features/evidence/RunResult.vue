<script setup lang="ts">
import { computed } from 'vue';
import { measurement, recordedUnit, type TicketRun } from './ticket';

const props = defineProps<{ run: TicketRun; metricUnits: Record<string, string>; referenceAvailable: boolean }>();
const emit = defineEmits<{ reference: [id: string] }>();
const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const metrics = computed(() => Object.entries(props.run.metrics ?? {}).filter(([, value]) => finite(value)));
const paired = computed(() => props.run.paired);
const pairValues = computed(() => (paired.value?.paired_improvements ?? []).filter(finite));
const interval = computed(() => {
  const values = paired.value?.confidence_interval_95;
  return values?.length === 2 && finite(values[0]) && finite(values[1])
    ? `${measurement(values[0], '%')} 至 ${measurement(values[1], '%')}` : '';
});
const signedPercent = (value: number) => `${value > 0 ? '+' : ''}${measurement(value, '%')}`;
</script>

<template>
  <dl v-if="metrics.length" class="run-metrics" aria-label="实测指标">
    <div v-for="[metric, value] in metrics" :key="metric">
      <dt>{{ metric }}</dt><dd>{{ measurement(value, recordedUnit(run, metric, metricUnits)) }}</dd>
    </div>
  </dl>
  <section v-if="paired" class="comparison" aria-label="配对复测">
    <div class="comparison-head">
      <h4>配对复测</h4>
      <small v-if="finite(paired.valid_pairs)">{{ paired.valid_pairs }} 组有效配对</small>
    </div>
    <p v-if="finite(paired.median_improvement_percent)">
      改善中位数 <strong>{{ signedPercent(paired.median_improvement_percent) }}</strong>
    </p>
    <p v-else>暂无可比的改善结果。</p>
    <p v-if="paired.mixed_directions || paired.comparison_context_issues?.length" class="comparison-note">
      {{ paired.comparison_context_issues?.length ? '两侧测量条件未通过一致性检查。' : '样本改善方向不同，稳定收益待确认。' }}
    </p>
    <button v-if="referenceAvailable && run.ref_run_id" class="reference" type="button" @click="emit('reference', run.ref_run_id)">
      查看{{ paired.reference === 'champion' ? '评测时的冠军' : paired.reference === 'baseline' ? '评测时的基线' : '本次配对对照' }}
    </button>
    <details v-if="pairValues.length || interval || finite(paired.sign_p_value)">
      <summary>配对统计明细</summary>
      <dl class="comparison-fields">
        <template v-if="pairValues.length"><dt>各组改善</dt><dd>{{ pairValues.map(signedPercent).join('、') }}</dd></template>
        <template v-if="interval"><dt>95% 置信区间</dt><dd>{{ interval }}</dd></template>
        <template v-if="finite(paired.sign_p_value)"><dt>符号检验 p 值</dt><dd>{{ measurement(paired.sign_p_value) }}</dd></template>
      </dl>
    </details>
  </section>
  <p v-if="run.measurement_issues?.length || run.promotion_issues?.length" class="comparison-note">
    <span v-if="run.measurement_issues?.length">测量检查发现 {{ run.measurement_issues.length }} 项问题。</span>
    <span v-if="run.promotion_issues?.length">选优检查发现 {{ run.promotion_issues.length }} 项问题。</span>
  </p>
</template>

<style scoped>
.run-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(7rem, 100%), 1fr)); gap: .45rem; margin: 0; }
.run-metrics > div { min-width: 0; padding: .4rem .65rem; border: 1px solid var(--line); border-radius: .45rem; }
.run-metrics dt, .comparison-fields dt, .comparison-head small, .comparison-note { color: var(--muted); font-size: .83em; }
.run-metrics dd, .comparison-fields dd { margin: 0; font-variant-numeric: tabular-nums; }
.run-metrics dd { font-weight: 650; }
.comparison { min-width: 0; display: grid; gap: .28rem; padding: .55rem 0; border-block: 1px solid var(--line); }
.comparison-head { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: .25rem .6rem; }
.comparison h4, .comparison p, .comparison-note { margin: 0; }
.comparison summary { cursor: pointer; }
.comparison-fields { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: .24rem .58rem; margin: .35rem 0 0; }
.reference { padding: 0; border: 0; background: none; color: var(--accent); text-align: start; width: fit-content; }
.reference:hover { text-decoration: underline; }
</style>
