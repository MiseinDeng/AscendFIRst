<script setup lang="ts">
import { computed, ref } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { measurement, type TicketDetail, type TicketRun } from './ticket';
import { type championVersions, primaryMetric, runMeasurement, sourceLabel, startedAt } from './ticketRuns';

const props = defineProps<{ task: TicketDetail; versions: ReturnType<typeof championVersions>;
  metricUnits: Record<string, string>; busy: string }>();
const emit = defineEmits<{ run: [id: string]; changes: [id: string]; download: [run: TicketRun]; highlight: [id?: string] }>();
const expanded = ref(false);
const limit = ref(20);
const trackPoints = computed(() => new Map(props.task.metric_track?.points.map(point => [point.run_id, point.value])));
const frozen = computed(() => new Set((props.task.deliveries ?? (props.task.last_delivery ? [props.task.last_delivery] : []))
  .map(item => item.run_id)));
const currentReading = computed(() => props.versions.current && reading(props.versions.current));
function reading(run: TicketRun) {
  const track = props.task.metric_track;
  const value = trackPoints.value.get(run.id);
  if (track && typeof value === 'number' && Number.isFinite(value)) return measurement(value, track.unit);
  return runMeasurement(run, primaryMetric(props.task), props.metricUnits);
}
function toggleHistory() {
  expanded.value = !expanded.value;
  if (!expanded.value) { limit.value = 20; emit('highlight'); }
}
</script>

<template>
  <div class="champions">
    <div v-if="versions.current" class="winner" :key="versions.current.id"
      @mouseenter="emit('highlight', versions.current.id)" @mouseleave="emit('highlight')">
      <div class="headline">
        <strong>当前冠军</strong>
        <span v-if="versions.current.id === task.baseline_run_id" class="baseline">基线</span>
        <b v-if="currentReading">{{ currentReading }}</b>
      </div>
      <div class="links">
        <button type="button" @click="emit('changes', versions.current.id)">源码 {{ sourceLabel(versions.current) }}</button>
        <span>·</span>
        <button type="button" @click="emit('run', versions.current.id)">评测 {{ startedAt(versions.current) }}</button>
      </div>
      <button v-if="versions.current.source_available || frozen.has(versions.current.id)" type="button"
        class="download" title="下载该次晋升的源码、差异和评测依据" :disabled="!!busy" @click="emit('download', versions.current)">
        <WebIcon name="download" />{{ busy === 'champion-' + versions.current.id ? '正在校验…' : '下载冠军包' }}
      </button>
      <span v-else class="missing">缺少源码快照</span>
    </div>
    <div v-else-if="versions.blocked" class="blocked">
      <strong>基线已通过校验，暂时无法选优</strong>
      <button type="button" @click="emit('run', versions.blocked.id)">查看评测问题<WebIcon name="right" /></button>
    </div>
    <template v-if="versions.history.length">
      <button class="toggle" type="button" :aria-expanded="expanded" @click="toggleHistory">
        <WebIcon name="right" />历史冠军 <span>{{ versions.history.length }}</span>
      </button>
      <ol v-if="expanded" class="history" aria-label="历史冠军">
        <li v-for="run in versions.history.slice(0, limit)" :key="run.id"
          @mouseenter="emit('highlight', run.id)" @mouseleave="emit('highlight')">
          <div class="description">
            <button type="button" @click="emit('run', run.id)">
              <strong>{{ reading(run) || '已验证' }}</strong>
              <span v-if="run.id === task.baseline_run_id">基线</span>
              <time :datetime="run.created_at">{{ startedAt(run) }}</time>
            </button>
            <button type="button" @click="emit('changes', run.id)">源码 {{ sourceLabel(run) }}</button>
          </div>
          <button v-if="run.source_available || frozen.has(run.id)" class="save" type="button" :disabled="!!busy"
            :aria-label="'下载历史冠军 ' + sourceLabel(run) + ' ' + startedAt(run)" @click="emit('download', run)">
            <WebIcon name="download" />{{ busy === 'champion-' + run.id ? '正在校验…' : '下载' }}
          </button>
          <span v-else class="missing">缺少源码快照</span>
        </li>
        <li v-if="versions.history.length > limit"><button type="button" @click="limit += 20">查看更多</button></li>
      </ol>
    </template>
  </div>
</template>

<style scoped>
.champions { min-width: 0; display: grid; gap: .62rem; font-variant-numeric: tabular-nums; container-type: inline-size; }
.champions button { background: none; color: inherit; border: 0; display: inline-flex; align-items: center; gap: .34rem;
  padding: .12rem 0; min-height: 0; font: inherit; text-align: left; cursor: pointer; }
.champions button:hover { color: var(--ink); }
.champions button:disabled { opacity: .56; cursor: wait; }
.champions svg { width: .94rem; height: .94rem; flex: none; }
.winner { display: grid; align-items: center; gap: .26rem .8rem; grid-template-columns: minmax(0,1fr) auto;
  padding: .9rem 1rem; border-radius: .8rem; background: color-mix(in srgb, var(--accent) 5%, var(--surface)); }
.headline, .links, .description, .blocked { display: flex; gap: .15rem .54rem; align-items: center; flex-wrap: wrap; min-width: 0; }
.headline { font-size: .9rem; color: var(--ink); }
.headline strong { font-weight: 600; }
.headline b { font-size: 1.07rem; font-weight: 620; letter-spacing: -.015em; overflow-wrap: anywhere; }
.baseline, .links, .missing, .history time, .description span { color: var(--muted); font-size: .78rem; }
.links { grid-column: 1; color: var(--control, var(--muted)); }
.links button:hover, .description button:hover, .blocked button:hover { text-decoration: underline; text-underline-offset: .15rem; }
.winner .download, .winner .missing { grid-area: 1 / 2 / 3 / 3; }
.winner .download { padding: .53rem .78rem; font-size: .83rem; border-radius: .57rem; color: var(--surface);
  background: var(--ink); font-weight: 540; white-space: nowrap; }
.winner .download:hover { color: var(--surface); opacity: .86; }
.champions .toggle { width: fit-content; font-size: .82rem; gap: .4rem; color: var(--control, var(--muted)); }
.toggle span { color: var(--muted); }
.toggle[aria-expanded="true"] svg { transform: rotate(90deg); }
.history { list-style: none; padding: 0; margin: 0; min-width: 0; }
.history li { display: flex; align-items: center; justify-content: space-between; padding: .52rem .16rem;
  border-top: 1px solid var(--line); gap: .4rem .88rem; color: var(--control, var(--muted)); font-size: .8rem; }
.description { column-gap: .9rem; }
.description button { gap: .5rem; flex-wrap: wrap; }
.description strong, .blocked strong { color: var(--ink); font-weight: 560; }
.save { flex: none; }
.blocked { font-size: .83rem; justify-content: space-between; color: var(--control, var(--muted)); }
@container (max-width: 22rem) {
  .winner { grid-template-columns: minmax(0,1fr); padding: .8rem; }
  .winner .download, .winner .missing { grid-area: auto; justify-self: start; margin-top: .22rem; }
}
</style>
