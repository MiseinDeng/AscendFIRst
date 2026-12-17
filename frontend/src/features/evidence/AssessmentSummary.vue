<script setup lang="ts">
import { computed } from 'vue';
import { assessmentLabels, assessmentReason, criterionText, measurement, recordedUnit, type Assessment, type TicketRun } from './ticket';

const props = defineProps<{ assessment: Assessment; metricUnits?: Record<string, string>; web?: boolean; verifiedRun?: TicketRun }>();
const emit = defineEmits<{ run: [id: string] }>();

const cacheDescriptions = new Map([
  ['no', '未做缓存驱逐'],
  ['requested_unconfirmed', '已请求缓存驱逐，效果未证实'],
]);
const repairedBaseline = computed(() => props.web && props.assessment.performance_baseline?.basis === 'first_qualified_repair');
const baselineRun = computed(() => (props.web ? props.assessment.performance_baseline?.run_id : undefined)
  ?? props.assessment.baseline_run_id);
const initialRun = computed(() => props.web ? props.assessment.initial_run_id
  ?? props.assessment.performance_baseline?.initial_run_id : undefined);
const ungradedMetrics = computed(() => props.web && !props.assessment.criteria.length
  ? Object.entries(props.verifiedRun?.metrics ?? {}).filter(([, value]) => Number.isFinite(value)).slice(0, 3) : []);

function shortSummary(text: string) {
  const [line] = text.trim().split(/\r?\n/, 1);
  return line.length > 100 ? `${line.slice(0, 100)}…` : line;
}

const measuredProtocol = computed(() => {
  const protocol = props.assessment.measured_protocol;
  if (typeof protocol === 'string') {
    const summary = shortSummary(protocol);
    return summary ? { summary, text: protocol } : undefined;
  }
  if (!protocol || !Object.keys(protocol).length) return undefined;
  const separate = typeof protocol.warmup_scope === 'string' && /\bseparately\b|分别/i.test(protocol.warmup_scope);
  const cache = protocol.cache as { eviction?: unknown } | undefined;
  const cacheDescription = typeof cache?.eviction === 'string' ? cacheDescriptions.get(cache.eviction) ?? '记录了缓存处理' : '';
  const summary = [
    typeof protocol.warmups === 'number' ? `${separate ? '分别' : ''}预热 ${protocol.warmups} 次` : '',
    typeof protocol.samples === 'number' ? `${protocol.samples} 个样本` : '',
    cacheDescription,
  ].filter(Boolean).join(' · ');
  const id = typeof protocol.id === 'string' ? protocol.id.trim() : '';
  return { summary: shortSummary(summary || id || Object.keys(protocol).slice(0, 3).join('、')),
    text: JSON.stringify(protocol, null, 2) };
});

function pairedChanges(values: number[]) {
  return values.map(value => `${value > 0 ? '+' : ''}${measurement(value, '%')}`).join('、');
}
</script>

<template>
  <div class="assessment" :class="{ 'assessment-web': web }">
    <p v-if="web" class="assessment-verdict">
      <strong>{{ verifiedRun && assessment.status === 'unspecified' ? '已通过独立校验' : assessmentLabels[assessment.status] }}</strong>
      <small v-if="verifiedRun && assessment.status === 'unspecified'">未设验收条款</small>
      <small v-if="assessment.revision > 0">验收修订 {{ assessment.revision }}</small>
      <small v-if="assessment.continue_research">达标后继续研究</small>
    </p>
    <p v-else><strong>{{ assessmentLabels[assessment.status] }}</strong> · 验收修订 {{ assessment.revision }}
      <small v-if="assessment.continue_research"> · 达标后继续研究</small></p>
    <dl v-if="ungradedMetrics.length" class="assessment-observations" aria-label="实测指标">
      <div v-for="[name, value] in ungradedMetrics" :key="name">
        <dt>{{ name }}</dt><dd>{{ measurement(value, recordedUnit(verifiedRun, name, metricUnits)) }}</dd>
      </div>
    </dl>
    <ul v-if="assessment.criteria.length" class="criteria">
      <li v-for="criterion in assessment.criteria" :key="criterion.id">
        <p v-if="web" class="criterion-heading">
          <strong>{{ criterionText(criterion) }}</strong>
          <span v-if="assessment.criteria.length > 1 || criterion.state !== assessment.status">{{ assessmentLabels[criterion.state] }}</span>
        </p>
        <p v-else><strong>{{ assessmentLabels[criterion.state] }}</strong> · {{ criterionText(criterion) }}</p>
        <p v-if="typeof criterion.actual === 'number' || typeof criterion.baseline === 'number'" class="measurements">
          <span v-if="typeof criterion.actual === 'number'">
            {{ criterion.op === 'improve_percent' ? (criterion.paired_improvements?.length ? '配对改善中位数' : '实际相对改善') : '实测' }}
            {{ measurement(criterion.actual, criterion.op === 'improve_percent' ? '%' : criterion.unit) }}
          </span>
          <span v-if="typeof criterion.baseline === 'number'">
            {{ !web ? '起始基线' : criterion.paired_improvements?.length ? '配对对照中位数'
              : (criterion.baseline_basis ?? assessment.performance_baseline?.basis) === 'first_qualified_repair'
                ? '首个合格修复' : '验收基线' }} {{ measurement(criterion.baseline, criterion.op === 'improve_percent'
              ? criterion.metric_unit ?? metricUnits?.[criterion.metric ?? ''] : criterion.unit) }}
          </span>
        </p>
        <template v-if="criterion.op === 'improve_percent' && criterion.paired_improvements?.length">
          <p>配对改善（按测量顺序） {{ pairedChanges(criterion.paired_improvements) }}</p>
          <p v-if="criterion.mixed_directions && !assessment.sampling_note"><strong>配对结果方向相反，稳定收益待确认。</strong></p>
        </template>
        <small v-if="criterion.reason">{{ assessmentReason(criterion.reason) }}</small>
      </li>
    </ul>
    <p v-if="repairedBaseline">原始版本未通过独立校验，相对性能以首个通过独立校验且测量完整的修复版为基线。</p>
    <p v-if="assessment.sampling_note"><strong>{{ assessment.sampling_note }}。</strong></p>
    <details v-if="measuredProtocol" class="measurement-protocol">
      <summary><strong>实测计时口径</strong> <small>{{ measuredProtocol.summary }}</small></summary>
      <pre>{{ measuredProtocol.text }}</pre>
    </details>
    <div v-if="assessment.evidence_run_id || baselineRun || initialRun || assessment.champion_run_id" class="assessment-actions">
      <button v-if="assessment.evidence_run_id" class="plain" type="button"
        @click="emit('run', assessment.evidence_run_id)">查看验收证据</button>
      <button v-if="baselineRun && baselineRun !== assessment.evidence_run_id" class="plain" type="button"
        @click="emit('run', baselineRun)">{{ repairedBaseline ? '查看首个合格修复' : web ? (assessment.performance_baseline ? '查看验收基线' : '查看工单基线') : '查看起始基线' }}</button>
      <button v-if="initialRun && initialRun !== baselineRun && initialRun !== assessment.evidence_run_id" class="plain" type="button"
        @click="emit('run', initialRun)">查看原始版本校验</button>
      <button v-if="assessment.champion_run_id && assessment.champion_run_id !== assessment.evidence_run_id && assessment.champion_run_id !== baselineRun"
        class="plain" type="button" @click="emit('run', assessment.champion_run_id)">查看冠军运行</button>
    </div>
  </div>
</template>

<style scoped>
.assessment { display: grid; gap: 8px; }
.assessment p { margin: 0; }
.criteria { display: grid; gap: 8px; margin: 0; padding-inline-start: 20px; }
.measurements, .assessment-actions { display: flex; gap: 6px 14px; flex-wrap: wrap; }
.criteria li small { overflow-wrap: anywhere; }
.measurement-protocol summary { cursor: pointer; overflow-wrap: anywhere; }
.measurement-protocol summary small { color: var(--muted); margin-inline-start: 4px; }
.measurement-protocol pre { max-height: 22rem; margin: 6px 0 0; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
.assessment-actions button { padding-inline: 0; border: 0; background: none; color: var(--accent); cursor: pointer; }
.assessment-web { gap: .62rem; }
.assessment-verdict, .assessment-web .criterion-heading { display: flex; align-items: baseline; gap: .16rem .7rem; flex-wrap: wrap; }
.assessment-verdict strong { font-size: 1.08rem; font-weight: 650; }
.assessment-observations { display: flex; flex-wrap: wrap; gap: .35rem .85rem; margin: 0; }
.assessment-observations > div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 .4rem; }
.assessment-observations dt { color: var(--muted); }
.assessment-observations dd { margin: 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.assessment-verdict small, .assessment-web small, .assessment-web .measurements, .criterion-heading span { color: var(--muted); }
.assessment-web .criteria { padding-inline-start: 0; list-style: none; gap: 0; }
.assessment-web .criteria > li {
  display: grid; gap: .18rem; padding-block: .54rem; border-block-start: 1px solid var(--line);
}
.assessment-web .criterion-heading { justify-content: space-between; }
.assessment-web .assessment-actions { gap: .25rem .82rem; }
.assessment-web .assessment-actions button { min-height: 1.75rem; color: var(--ink); text-decoration-color: var(--muted); }
.assessment-web .assessment-actions button:hover { text-decoration-color: currentColor; }
</style>
