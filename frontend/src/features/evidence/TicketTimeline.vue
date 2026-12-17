<script setup lang="ts">
import { computed } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { assessmentLabels, measurement, ticketLabel, type FrozenDelivery, type TicketDetail, type TicketRun } from './ticket';
import { primaryMetric, runMeasurement, sourceLabel } from './ticketRuns';

const props = defineProps<{ task: TicketDetail; deliveries: FrozenDelivery[]; units: Record<string, string>; onlyDeliveries: boolean; limit: number }>();
const emit = defineEmits<{ run: [id: string]; delivery: [id: string]; older: [] }>();
const date = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
const clock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
function instant(time?: string) {
  const stamp = Date.parse(time ?? '');
  return Number.isFinite(stamp) ? stamp : 0;
}
type Entry = { run: TicketRun; delivery?: undefined } | { run?: undefined; delivery: FrozenDelivery };
const entries = computed(() => {
  const items: Entry[] = props.deliveries.map(delivery => ({ delivery }));
  if (!props.onlyDeliveries) for (const run of props.task.runs ?? []) items.push({ run });
  return items.map(item => ({ ...item, time: instant((item.run ?? item.delivery).created_at) }))
    .sort((a, b) => b.time - a.time);
});
const shown = computed(() => {
  const track = props.task.metric_track;
  const readings = new Map(track?.points.map(point => [point.run_id, point.value]));
  const runs = new Map(props.task.runs?.map(run => [run.id, run]));
  let day = '';
  return entries.value.slice(0, props.limit).map(({ run, delivery, time }) => {
    const current = run ?? runs.get(delivery!.run_id);
    const reading = current && readings.get(current.id);
    const value = typeof reading === 'number' && Number.isFinite(reading) ? measurement(reading, track?.unit)
      : current && !track && current.verified && !current.probe ? runMeasurement(current, primaryMetric(props.task), props.units) : '';
    const active = !!run && run.id === props.task.champion_run_id;
    const role = !run ? '' : run.probe ? '临时试验' : active ? '当前入选' : run.id === props.task.baseline_run_id ? '基线'
      : run.promoted ? '曾入选' : '';
    const verdict = delivery?.manifest?.assessment?.status;
    const title = delivery ? '已交付' : value || ticketLabel(run!.status);
    const subtitle = delivery ? [value, verdict && verdict !== 'unspecified' && assessmentLabels[verdict]].filter(Boolean).join(' · ') : role;
    const dateLabel = time ? date.format(time) : '未记录时间';
    const heading = day !== dateLabel ? dateLabel : '';
    day = dateLabel;
    return { run, delivery, active, heading, title, subtitle, source: current && sourceLabel(current),
      time: time ? clock.format(time) : '—', key: delivery ? 'delivery-' + delivery.id : 'run-' + run!.id };
  });
});
</script>

<template>
  <section v-if="shown.length" class="timeline" aria-label="按时间查看记录">
    <template v-for="row in shown" :key="row.key">
      <h3 v-if="row.heading">{{ row.heading }}</h3>
      <button :id="'record-' + row.key" type="button" :class="{ active: row.active }"
        @click="row.delivery ? emit('delivery', row.delivery.id) : emit('run', row.run!.id)">
        <time :datetime="row.delivery?.created_at || row.run?.created_at">{{ row.time }}</time>
        <span class="mark"><WebIcon v-if="row.delivery" name="box" /><i v-else /></span>
        <span class="event"><strong>{{ row.title }}</strong><span v-if="row.subtitle">{{ row.subtitle }}</span></span>
        <code>{{ row.source }}</code>
        <WebIcon name="right" />
      </button>
    </template>
    <button v-if="limit < entries.length" class="older web-quiet" type="button" @click="emit('older')">查看更早记录<WebIcon name="down" /></button>
  </section>
  <p v-else-if="onlyDeliveries" class="empty">还没有冻结交付。</p>
</template>

<style scoped>
.timeline { font-variant-numeric: tabular-nums; padding-bottom: 1rem; border-bottom: 1px solid var(--line); min-width: 0; }
.timeline h3 { font-size: .8rem; font-weight: 475; color: var(--muted); margin: 1.15rem 0 .44rem; }
.timeline h3:first-child { margin-top: 0; }
.timeline button:not(.older) { width: calc(100% + 1rem); margin-inline: -.5rem; display: grid; align-items: center;
  grid-template-columns: 2.7rem 1.25rem minmax(0,1fr) auto .95rem; gap: .65rem; min-height: 2.82rem;
  text-align: left; background: transparent; border: 0; color: var(--muted); padding: .48rem .5rem; border-radius: .64rem; }
.timeline button:hover { background: var(--ticket-wash); color: var(--ink); }
.timeline .event { display: flex; align-items: baseline; gap: .1rem .65rem; flex-wrap: wrap; }
.timeline .event span, time, code { font-size: .79rem; }
.timeline strong { font-weight: 470; font-size: .9rem; color: var(--ink); }
.timeline .active strong { font-weight: 640; }
.timeline .mark { display: grid; place-items: center; }
.mark i { width: .35rem; height: .35rem; border-radius: 50%; background: var(--muted); opacity: .55; }
.active .mark i { background: var(--brand-red); box-shadow: 0 0 0 .23rem var(--brand-wash); opacity: 1; }
.timeline svg { width: .92rem; height: .92rem; }
.timeline button > svg { opacity: .7; }
.older { display: flex; margin: .6rem auto 0; }
.empty { color: var(--muted); }
@container (max-width: 25rem) {
  .timeline button:not(.older) { gap: .44rem; grid-template-columns: 2.45rem 1rem minmax(0,1fr) .95rem; }
  .timeline code { display: none; }
}
</style>
