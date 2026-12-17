<script setup lang="ts">
import { computed } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import MetricPlot from './MetricPlot.vue';
import { metricSeries, metricValue, qualified } from './metricSeries';
import { sourceLabel, startedAt } from './ticketRuns';
import { measurement, type TicketDetail } from './ticket';

const props = defineProps<{ task: TicketDetail; expanded?: boolean; highlight?: string }>();
const emit = defineEmits<{ run: [id: string]; details: [] }>();
const series = computed(() => metricSeries(props.task));
const last = computed(() => props.task.runs?.at(-1));
const winner = computed(() => props.task.runs?.find(item => item.id === props.task.champion_run_id && qualified(item)));
const mode = defineModel<'all' | 'best'>('mode');
const best = computed(() => !!series.value?.winners.length && (mode.value ?? (props.expanded ? 'all' : 'best')) === 'best');
const rows = computed(() => (best.value ? series.value?.winners : series.value?.all) ?? []);
const gaps = computed(() => rows.value.some((item, index) => index && item.break_before));
const sample = computed(() => series.value?.headline);
const origin = computed(() => series.value?.baseline);
const note = computed(() => series.value?.missing || (props.task.assessment?.needs_baseline_pair
  ? '还缺一次同条件的基线对照。' : props.task.assessment?.sampling_note));
const reductions = { sum: '合计', mean: '平均值', max: '最大值' };
</script>

<template>
  <section v-if="series || !expanded && last" class="ticket-metric" :class="{ expanded }" aria-label="评测概览">
    <div class="metric-top">
      <h3 v-if="series">
        <span>{{ expanded ? series.title : series.headlineLabel }}</span>
        <span>{{ expanded ? series.track.direction === 'min' ? '越低越好' : '越高越好' : series.title }}</span>
      </h3>
      <h3 v-else>{{ winner ? '验证结果' : '运行记录' }}</h3>
      <button v-if="!expanded" id="task-tab-evidence" type="button" class="metric-more" @click="emit('details')">
        评测详情<WebIcon name="right" />
      </button>
      <div v-else-if="series?.winners.length" class="series-mode" role="group" aria-label="曲线范围">
        <button type="button" :aria-pressed="!best" @click="mode = 'all'">各次实测</button>
        <button type="button" :aria-pressed="best" @click="mode = 'best'">历次入选</button>
      </div>
    </div>
    <template v-if="series && sample">
      <div class="reading" :class="{ 'has-plot': rows.length > 1 }">
        <div class="measurements">
          <template v-if="expanded && origin">
            <div class="origin">
              <span>{{ task.assessment?.performance_baseline?.basis === 'first_qualified_repair' ? '首个合格修复版' : '基线' }}</span>
              <strong :title="measurement(origin.value, series.track.unit)">{{ metricValue(origin.value) }}<small>{{ series.track.unit }}</small></strong>
            </div>
            <WebIcon name="right" class="compare" />
          </template>
          <div class="headline">
            <span v-if="expanded">{{ series.headlineLabel }}</span>
            <strong :title="measurement(sample.value, series.track.unit)">{{ metricValue(sample.value) }}<small>{{ series.track.unit }}</small></strong>
          </div>
          <p v-if="series.changeText">{{ series.changeText }}</p>
          <p v-else-if="!expanded && rows.length < 2">{{ sample.baseline ? '基线评测' : startedAt(sample.run) }}</p>
        </div>
        <MetricPlot v-if="rows.length > 1" :rows="rows" :unit="series.track.unit" :best="best" :expanded="expanded"
          :champion-label="series.headlineLabel"
          :delivery="task.last_delivery?.run_id" :highlight="highlight" @run="emit('run', $event)" />
      </div>
      <p v-if="gaps" class="annotation">缺测或条件不可比的部分未连线。</p>
      <p v-if="note" class="annotation">{{ note }}</p>
      <template v-if="expanded">
        <p v-if="series.track.metrics.length > 1 || series.track.view === 'speedup'" class="annotation">
          {{ series.track.metrics.join('、') }}<template v-if="series.track.reduce"> · {{ reductions[series.track.reduce] }}</template>
          <template v-if="series.track.view === 'speedup'"> · 相对基线的耗时加速比</template>
        </p>
        <p v-if="series.track.excluded" class="annotation">有 {{ series.track.excluded }} 条记录不满足作图条件。</p>
      </template>
    </template>
    <p v-else-if="winner" class="verified">已通过独立校验<small v-if="sourceLabel(winner)">源码 {{ sourceLabel(winner) }}</small></p>
    <p v-else-if="last" class="annotation">{{ last.probe ? '已有临时试验' : '已记录评测' }} · {{ startedAt(last) || sourceLabel(last) }}</p>
  </section>
</template>

<style scoped>
.ticket-metric { min-width: 0; font-variant-numeric: tabular-nums; }
.metric-top, .metric-top h3, .metric-more, .series-mode, .measurements { display: flex; align-items: center; }
.metric-top { justify-content: space-between; gap: .5rem 1rem; flex-wrap: wrap; }
.metric-top h3 { gap: .38rem; flex-wrap: wrap; margin: 0; font-weight: 465; font-size: .84rem; color: var(--muted); }
.metric-top h3 span + span::before { content: '·'; margin-right: .38rem; }
.metric-top button { background: transparent; border: 0; font-size: .81rem; padding: .29rem .42rem;
  color: var(--control); border-radius: .52rem; line-height: 1.45; }
.metric-top button:hover { color: var(--ink); background: var(--ticket-wash); }
.metric-more { margin-block: -.24rem; gap: .2rem; }
.metric-top .metric-more { padding-inline-end: 0; }
.metric-more svg { width: .87rem; height: .87rem; }
.reading { margin-top: 1rem; }
.reading.has-plot { display: grid; gap: .9rem 1.3rem; align-items: center; }
.measurements { flex-wrap: wrap; gap: .6rem 1rem; }
.measurements > div { min-width: 0; }
.measurements strong { display: block; font-size: clamp(1.84rem, 6.5cqw, 2.58rem); line-height: 1.15; font-weight: 540; letter-spacing: -.045em; }
.measurements small { font-size: .92rem; letter-spacing: normal; margin-inline-start: .35rem; font-weight: 450; }
.measurements p, .annotation, .measurements span, .verified small { color: var(--muted); font-size: .815rem; line-height: 1.62; }
.measurements p { margin: 0; }
.measurements span { display: block; margin-bottom: .34rem; }
.origin, .compare { color: var(--muted); }
.compare { align-self: end; height: 2.1rem; width: 1.12rem; }
.verified { display: flex; align-items: baseline; flex-wrap: wrap; gap: .3rem 1rem; margin: .65rem 0 0;
  font-size: 1.18rem; font-weight: 560; }
.verified small { font-weight: 430; }
.annotation { margin: .68rem 0 0; }
.expanded .measurements strong { font-size: clamp(1.55rem, 5.4cqw, 2.1rem); }
.expanded .measurements p { margin-inline-start: auto; align-self: end; }
.expanded .reading { gap: 1.6rem; margin-top: 1.3rem; }
.series-mode { gap: .18rem; }
.series-mode button { color: var(--muted); padding-inline: .56rem; }
.series-mode button[aria-pressed=true] { background: var(--wash); color: var(--ink); font-weight: 570; }
@container (min-width: 29rem) {
  .ticket-metric:not(.expanded) .reading.has-plot { grid-template-columns: minmax(10rem, 1fr) minmax(0, 1.75fr); }
  .ticket-metric:not(.expanded) .measurements { flex-direction: column; align-items: start; }
}
@container (max-width: 24rem) {
  .measurements { column-gap: .6rem; }
  .expanded .measurements p { flex-basis: 100%; }
  .compare { width: .9rem; height: 1.75rem; }
}
</style>
