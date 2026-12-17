<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, useId, watch } from 'vue';
import { metricValue, plotSeries, pointCaption, type Reading } from './metricSeries';

const props = defineProps<{ rows: Reading[]; unit: string; best: boolean; championLabel: string;
  expanded?: boolean; delivery?: string; highlight?: string }>();
const emit = defineEmits<{ run: [id: string] }>();
const gradient = 'metric-fill-' + useId();
const plot = ref<HTMLElement>();
const width = ref(320);
const height = computed(() => props.expanded ? 155 : 90);
const chart = computed(() => plotSeries(props.rows, Math.max(60, width.value), height.value, props.best));
const cursor = ref<number>();
const highlighted = computed(() => cursor.value !== undefined ? chart.value.points[cursor.value]
  : props.highlight ? chart.value.points.find(row => row.run_id === props.highlight) : undefined);
const last = computed(() => props.rows.length - 1);
const current = computed(() => cursor.value ?? last.value);
const selected = computed(() => props.rows[current.value]);
const label = computed(() => props.best ? '历次入选' : '各次实测');
const caption = computed(() => selected.value && pointCaption(selected.value, props.unit)
  + (selected.value.run_id === props.delivery ? ' · 交付版' : ''));
const hint = computed(() => {
  const point = highlighted.value;
  if (!point) return;
  const delivered = point.run_id === props.delivery || point.run_id === props.highlight;
  const label = pointCaption(point, props.unit) + (delivered ? ' · 交付版' : '');
  const size = Math.min(width.value, 240);
  return { label, size, x: Math.max(0, Math.min(width.value - size, point.x - size / 2)),
    y: point.y < 37 ? point.y + 10 : point.y - 36 };
});
let resize: ResizeObserver | undefined;
onMounted(() => {
  if (!plot.value) return;
  width.value = plot.value.clientWidth;
  resize = new ResizeObserver(([entry]) => { width.value = entry.contentRect.width; });
  resize.observe(plot.value);
});
onBeforeUnmount(() => resize?.disconnect());
watch(() => props.rows, (rows, previous) => {
  if (cursor.value === undefined) return;
  // Keep the selected observation stable when a background evaluation finishes.
  const index = rows.findIndex(row => row.run_id === previous[cursor.value!]?.run_id);
  cursor.value = index >= 0 ? index : undefined;
});
function pointAt(event: MouseEvent) {
  const box = plot.value!.getBoundingClientRect();
  const edge = chart.value.edge;
  const fraction = (event.clientX - box.left - edge) / Math.max(1, box.width - 2 * edge);
  return Math.round(Math.min(1, Math.max(0, fraction)) * last.value);
}
function open(event?: MouseEvent) {
  const row = props.rows[event?.detail ? pointAt(event) : current.value];
  if (row) emit('run', row.run_id);
}
function keys(event: KeyboardEvent) {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  switch (event.key) {
    case 'ArrowLeft': case 'ArrowDown': cursor.value = Math.max(0, current.value - 1); break;
    case 'ArrowRight': case 'ArrowUp': cursor.value = Math.min(last.value, current.value + 1); break;
    case 'Home': cursor.value = 0; break;
    case 'End': cursor.value = last.value; break;
    case ' ': case 'Enter': open(); break;
    case 'Escape':
      if (cursor.value === undefined) return;
      cursor.value = undefined; break;
    default: return;
  }
  event.preventDefault();
}
function endLabel(row: Reading) {
  const role = row.baseline ? '基线' : row.champion ? props.championLabel : '第 ' + row.ordinal + ' 次';
  return role + ' ' + metricValue(row.value);
}
</script>

<template>
  <figure class="observations" :class="{ expanded }">
    <div ref="plot" id="ticket-metric-plot" class="plot" role="slider" tabindex="0" :aria-label="label + '，方向键选择，回车查看评测'"
      :aria-valuemin="1" :aria-valuemax="rows.length" :aria-valuenow="current + 1" :aria-valuetext="caption"
      @pointermove="cursor = pointAt($event)" @pointerleave="!plot?.matches(':focus-visible') && (cursor = undefined)" @blur="cursor = undefined"
      @focus="plot?.matches(':focus-visible') && (cursor = current)" @click="open" @keydown="keys">
      <svg aria-hidden="true" width="100%" :height="height" :viewBox="'0 0 ' + width + ' ' + height" preserveAspectRatio="none">
        <defs>
          <linearGradient :id="gradient" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stop-color="currentColor" stop-opacity=".115" />
            <stop offset="1" stop-color="currentColor" stop-opacity=".015" />
          </linearGradient>
        </defs>
        <line v-for="n in 3" :key="n" x1="8" :x2="width - 8" :y1="8 + (n - 1) * (height / 2 - 8)"
          :y2="8 + (n - 1) * (height / 2 - 8)" class="ruling" />
        <g v-for="(part, index) in chart.paths" :key="index">
          <path :d="part.fill" :fill="'url(#' + gradient + ')'" />
          <path :d="part.line" stroke="currentColor" stroke-width="1.65" stroke-linejoin="round" fill="none" />
        </g>
        <g v-for="point in chart.marks" :key="point.run_id">
          <circle v-if="point.champion && !highlighted" :cx="point.x" :cy="point.y" r="8" fill="currentColor" opacity=".13" />
          <circle :cx="point.x" :cy="point.y" :r="point.champion ? 4.5 : expanded ? 3.3 : 2.65"
            fill="currentColor" class="sample" />
        </g>
        <g v-if="highlighted && hint">
          <line :x1="highlighted.x" y1="1" :x2="highlighted.x" :y2="height" stroke="var(--muted)" stroke-dasharray="2 3" />
          <circle :cx="highlighted.x" :cy="highlighted.y" r="8" fill="currentColor" opacity=".14" />
          <circle :cx="highlighted.x" :cy="highlighted.y" r="5" class="sample" fill="currentColor" />
          <foreignObject :x="hint.x" :y="hint.y" :width="hint.size" height="28" pointer-events="none">
            <div class="point-hint"><span>{{ hint.label }}</span></div>
          </foreignObject>
        </g>
      </svg>
    </div>
    <figcaption><span>{{ endLabel(rows[0]) }}</span><span>{{ endLabel(rows[last]) }}</span></figcaption>
  </figure>
</template>

<style scoped>
.observations { margin: 0; min-width: 0; color: var(--ticket-accent); font-variant-numeric: tabular-nums; }
.plot { cursor: crosshair; padding: 0; border-radius: .3rem; }
.plot svg { display: block; }
.ruling { stroke: var(--line); stroke-dasharray: 3 4; }
.sample { stroke: var(--surface); stroke-width: 1.4; }
figcaption { margin-top: .23rem; display: flex; justify-content: space-between; gap: .4rem; color: var(--muted);
  font-size: .76rem; line-height: 1.6; min-height: 1.25rem; white-space: nowrap; }
figcaption span, .point-hint span { overflow: hidden; text-overflow: ellipsis; }
.point-hint { display: flex; justify-content: center; font-size: 12px; line-height: 26px; white-space: nowrap; }
.point-hint span { padding-inline: 9px; background: var(--ink); color: var(--surface); border-radius: 9px; }
.expanded figcaption { font-size: .815rem; min-height: 1.31rem; }
@media (prefers-reduced-motion: no-preference) {
  .plot { animation: draw-curve .32s cubic-bezier(.2,.7,.3,1); }
  @keyframes draw-curve { from { clip-path: inset(0 100% 0 0); } to { clip-path: inset(0); } }
}
</style>
