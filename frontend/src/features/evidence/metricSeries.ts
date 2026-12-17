import { isWorkspaceId } from '../../api/ids';
import { measurement, type MetricPoint, type TicketDetail, type TicketRun } from './ticket';
import { primaryMetric } from './ticketRuns';

export interface Reading extends MetricPoint {
  run: TicketRun;
  champion: boolean;
  baseline: boolean;
}

export function qualified(run?: TicketRun): run is TicketRun {
  return !!run && isWorkspaceId(run.id) && !run.probe && run.verified === true
    && run.status === 'independent_reference_verified' && !run.measurement_issues?.length;
}

// The server owns the measurements, comparability and choice of champion.
// A later trial can lose, or be fast without satisfying the other criteria.
export function metricSeries(ticket: TicketDetail) {
  const track = ticket.metric_track;
  if (!track?.points?.length || !track.metrics?.length) return;
  const runs = new Map(ticket.runs?.map(run => [run.id, run]));
  const assessment = ticket.assessment;
  const baselineId = track.baseline_run_id ?? assessment?.performance_baseline?.run_id ?? ticket.baseline_run_id;
  const all: Reading[] = [];
  const winners: Reading[] = [];
  let interrupted = false, skipped = false;
  for (const point of track.points) {
    const run = runs.get(point.run_id);
    if (!qualified(run) || !Number.isFinite(point.value) || !Number.isSafeInteger(point.ordinal) || point.ordinal < 1) {
      skipped = true;
      continue;
    }
    const previous = all.at(-1);
    const gap = !!previous && (skipped || !!point.break_before || previous.ordinal + 1 !== point.ordinal);
    skipped = false;
    interrupted ||= gap;
    const reading: Reading = { ...point, run, break_before: gap, champion: ticket.champion_run_id === run.id,
      baseline: baselineId === run.id };
    all.push(reading);
    if (run.promoted || reading.champion) {
      winners.push({ ...reading, break_before: interrupted });
      interrupted = false;
    }
  }
  if (!all.length) return;
  const champion = all.find(item => item.champion);
  const headline = champion ?? all[all.length - 1];
  const start = all.findIndex(item => item.baseline);
  const end = all.indexOf(headline);
  // A joined pair of large numbers implies a direct comparison. Do not put a
  // baseline there if we had to break the line between the observations.
  const baseline = start >= 0 && start < end && !assessment?.needs_baseline_pair
    && !all.slice(start + 1, end + 1).some(item => item.break_before) ? all[start] : undefined;
  const name = track.view === 'value' && track.metrics.length === 1 ? track.metrics[0] : undefined;
  const contract = ticket.spec?.contract;
  const declared = contract?.metrics?.find(metric => metric.name === name);
  const title = (track.label === name && declared?.label) || track.label || track.metrics.join('、');
  const best = !!champion && !!name && name === primaryMetric(ticket);
  const comparable = !!champion && !!name && assessment?.evidence_run_id === champion.run_id
    && !assessment.needs_baseline_pair;
  const criterion = comparable ? assessment.criteria.find(row => row.metric === name && row.op === 'improve_percent'
    && row.state !== 'insufficient' && Number.isFinite(row.actual)
    && (!row.baseline_run_id || row.baseline_run_id === baselineId)) : undefined;
  const paired = !!criterion?.paired_improvements?.length;
  const change = criterion?.actual;
  let changeText = '';
  if (change !== undefined) {
    if (paired) changeText = '配对改善中位数 ' + (change > 0 ? '+' : '') + metricValue(change) + '%';
    else if (change === 0) changeText = '与基线持平';
    else changeText = (change > 0 ? '较基线改善 ' : '较基线退步 ') + metricValue(Math.abs(change)) + '%';
  }
  const speedup = track.view === 'speedup';
  const missing = !champion && ticket.champion_run_id
    ? speedup ? '当前入选版本还没有可用的基线加速比。' : '当前入选版本缺少此指标的有效读数。'
    : '';
  return { track, all, champion, headline, baseline, title, changeText, missing,
    headlineLabel: best ? '当前最佳' : champion ? '当前入选版本' : speedup ? '最近可比结果' : '最近有效实测',
    winners: best && winners.length > 1 && winners.at(-1)?.champion ? winners : [] };
}

const displayNumber = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 6 });
export const metricValue = (value: number) => {
  if (Math.abs(value) >= 1e8 || (value !== 0 && Math.abs(value) < 1e-4)) return value.toExponential(3);
  return displayNumber.format(value);
};

export function pointCaption(item: Reading, unit: string) {
  const role = [item.baseline && '基线', item.champion && '当前入选', !item.champion && item.run.promoted && '曾入选']
    .filter(Boolean).join(' · ');
  return ['第 ' + item.ordinal + ' 次', measurement(item.value, unit), role, item.pairs && item.pairs + ' 组配对']
    .filter(Boolean).join(' · ');
}

// Each uninterrupted segment is its own path and fill, including isolated
// observations. Even very long histories keep all points for keyboard lookup.
export function plotSeries(rows: Reading[], width: number, height: number, step: boolean) {
  const edge = 8;
  let low = Infinity, high = -Infinity;
  for (const { value } of rows) {
    low = Math.min(low, value);
    high = Math.max(high, value);
  }
  const x = (index: number) => rows.length < 2 ? width / 2 : edge + (width - 2 * edge) * index / (rows.length - 1);
  const scale = Math.max(Math.abs(low), Math.abs(high)) || 1;
  const range = high / scale - low / scale;
  const y = (value: number) => range === 0 ? height / 2
    : edge + (height - 2 * edge) * ((high / scale - value / scale) / range);
  const points = rows.map((row, i) => ({ ...row, x: x(i), y: y(row.value) }));
  const paths: { line: string; fill: string }[] = [];
  const marks: typeof points = [];
  let first = 0, line = '';
  for (const [index, p] of points.entries()) {
    const end = index === points.length - 1 || points[index + 1].break_before;
    if (first === index) line = 'M' + p.x + ' ' + p.y;
    else line += step ? ' H' + p.x + ' V' + p.y : ' L' + p.x + ' ' + p.y;
    if (points.length <= width / 9 || p.champion || p.baseline || first === index || end) marks.push(p);
    if (end) {
      if (first !== index) paths.push({ line, fill: line + ' L' + p.x + ' ' + height + ' H' + points[first].x + ' Z' });
      first = index + 1;
    }
  }
  return { points, paths, marks, edge };
}
