<script setup lang="ts">
import { computed, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import AssessmentSummary from './AssessmentSummary.vue';
import { assessmentLabels, measurement, type TicketDetail, type FrozenDelivery } from './ticket';
import { primaryMetric, runMeasurement, sourceLabel } from './ticketRuns';

const props = defineProps<{ task: TicketDetail; primary?: FrozenDelivery; others: FrozenDelivery[]; previousMet?: FrozenDelivery;
  metricUnits: Record<string, string>; anchor?: string; canFreeze: boolean; disabled: boolean; busy: string }>();
const emit = defineEmits<{ freeze: []; download: [delivery: FrozenDelivery]; run: [id: string]; changes: [id: string];
  delivery: [id: string]; history: []; highlight: [id?: string] }>();
const date = new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const latest = computed(() => props.task.deliveries?.[0] ?? props.task.last_delivery);
const requested = computed(() => props.others.find(item => props.anchor === 'delivery-' + item.id));
const selected = computed(() => requested.value ?? props.primary);
watch(() => selected.value?.id, () => emit('highlight'));
const linked = computed(() => props.task.runs?.find(run => run.id === selected.value?.run_id));
const when = computed(() => {
  const stamp = Date.parse(selected.value?.created_at ?? '');
  return Number.isFinite(stamp) ? date.format(stamp) : '';
});
const reading = computed(() => {
  const track = props.task.metric_track;
  if (track) {
    const point = track.points.find(row => row.run_id === selected.value?.run_id);
    return point && Number.isFinite(point.value) ? measurement(point.value, track.unit) : '';
  }
  const run = linked.value;
  return run?.verified && !run.probe ? runMeasurement(run, primaryMetric(props.task), props.metricUnits) : '';
});
const label = computed(() => selected.value?.id === latest.value?.id ? '最近交付' : requested.value ? '历史交付' : '最近达标版');
</script>

<template>
  <section class="delivery" id="task-delivery" aria-labelledby="delivery-title" tabindex="-1">
    <h3 id="delivery-title">可下载版本</h3>
    <slot />
    <p v-if="task.assessment?.status === 'unmet' && previousMet" class="note">
      当前验收未达标，此前的达标版仍可下载。
      <button v-if="previousMet.id !== selected?.id" class="text-button" @click="emit('delivery', previousMet.id)">查看该版本</button>
    </p>
    <div v-if="selected" :key="selected.id" :id="'delivery-' + selected.id" class="delivery-current">
      <details :open="anchor === 'delivery-' + selected.id || undefined">
        <summary @pointerenter="emit('highlight', selected.run_id)" @pointerleave="emit('highlight')"
          @focus="emit('highlight', selected.run_id)" @blur="emit('highlight')">
          <WebIcon name="box" />
          <span class="title"><strong>{{ label }}</strong><span v-if="reading" :title="task.metric_track?.label">{{ reading }}</span>
            <WebIcon name="right" /></span>
          <span class="stamp">
            <time v-if="when" :datetime="selected.created_at">{{ when }}</time>
            <span v-if="selected.manifest?.assessment && selected.manifest.assessment.status !== 'unspecified'">
              冻结时{{ assessmentLabels[selected.manifest.assessment.status] }}
            </span>
          </span>
        </summary>
        <div class="proof">
          <div v-if="linked" class="compare">
            <button type="button" class="web-action" @click="emit('run', linked.id)">交付评测<WebIcon name="right" /></button>
            <button type="button" class="web-action" @click="emit('changes', linked.id)">源码 {{ sourceLabel(linked) }}<WebIcon name="right" /></button>
          </div>
          <AssessmentSummary v-if="selected.manifest?.assessment" :assessment="selected.manifest.assessment"
            web :metric-units="metricUnits" @run="emit('run', $event)" />
          <details class="digest"><summary><WebIcon name="right" />交付指纹</summary>
            <p>运行 <code>{{ selected.run_id }}</code></p>
            <p>SHA-256 <code>{{ selected.digest }}</code></p>
          </details>
          <button v-if="others.length" type="button" class="web-quiet other" @click="emit('history')">
            全部 {{ others.length + 1 }} 份交付<WebIcon name="right" />
          </button>
        </div>
      </details>
      <button type="button" class="web-action download" title="下载冻结的源码、评测产物与验收报告" :disabled="!!busy" @click="emit('download', selected)">
        <WebIcon name="download" />{{ busy === selected.id ? '正在验证交付…' : '下载并校验 ZIP' }}
      </button>
    </div>
    <p v-else-if="!canFreeze && !$slots.default" class="note">暂无冻结交付。</p>
    <button v-if="canFreeze" type="button" class="secondary freeze" :disabled="disabled" @click="emit('freeze')">
      {{ busy === 'freeze' ? '正在冻结…' : '冻结已验证版本' }}
    </button>
    <button v-if="latest && latest.id !== selected?.id" type="button" class="web-quiet other"
      @click="emit('delivery', latest.id)">查看最新交付<WebIcon name="right" /></button>
  </section>
</template>

<style scoped>
.delivery { display: grid; gap: .68rem; min-width: 0; padding-block: 1.18rem; border-bottom: 1px solid var(--line); }
h3 { position: absolute; margin: 0; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
.delivery-current { position: relative; min-width: 0; }
summary { cursor: pointer; color: var(--control); }
.delivery-current > details > summary { display: grid; grid-template-columns: auto minmax(0,1fr);
  padding: .25rem .45rem; margin: -.13rem -.45rem; align-items: center; gap: .16rem .72rem; list-style: none;
  width: fit-content; max-width: calc(100% - 9.3rem); border-radius: .63rem; }
.delivery-current > details > summary:hover { background: var(--ticket-wash); }
summary::-webkit-details-marker { display: none; }
.title, .stamp, .download, .other, .compare { display: flex; align-items: center; flex-wrap: wrap; gap: .1rem .48rem; }
.title { font-size: .88rem; color: var(--ink); }
.title strong { font-weight: 600; }
.title span { font-variant-numeric: tabular-nums; font-size: .82rem; color: var(--control); }
.title svg, .other svg, .compare svg { width: .84rem; height: .84rem; color: var(--muted); }
.title svg { margin-inline-start: -.2rem; }
details[open] > summary .title svg { transform: rotate(90deg); }
.stamp { grid-column: 2; color: var(--muted); font-size: .78rem; }
.note { font-size: .815rem; color: var(--muted); }
.download { position: absolute; right: 0; top: .25rem; font-size: .84rem; font-weight: 480; }
.download svg { width: 1rem; }
.freeze { justify-self: start; }
.proof { padding-top: .8rem; display: grid; gap: .8rem; }
.digest { font-size: .8rem; color: var(--muted); min-width: 0; }
.digest summary { display: flex; gap: .42rem; align-items: center; list-style: none; }
.digest summary svg { width: .86rem; height: .86rem; }
.digest[open] summary svg { transform: rotate(90deg); }
.digest p { margin-top: .32rem; user-select: text; }
.other { justify-self: end; }
.other, .compare button { font-size: .81rem; padding: .15rem .25rem; }
@container (max-width: 19rem) {
  .delivery-current > details > summary { max-width: 100%; }
  .download { position: static; margin: .65rem 0 0 1.75rem; }
  .other { justify-self: start; padding-inline-start: 1.5rem; }
}
</style>
