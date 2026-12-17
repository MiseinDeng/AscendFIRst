import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

const base = new URL('../src/features/evidence/', import.meta.url);
function load(name, dependencies = {}) {
  const source = readFileSync(new URL(name + '.ts', base), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(key => dependencies[key], exports);
  return exports;
}
const ticket = load('./ticket');
const ticketRuns = load('./ticketRuns', { './ticket': ticket });
const { metricSeries, plotSeries, pointCaption } = load('./metricSeries', {
  './ticket': ticket, './ticketRuns': ticketRuns, '../../api/ids': load('../../api/ids'),
});

const id = i => String(i).padStart(32, '0');
function example() {
  const values = [100, 90, 79, 80, 82];
  const runs = values.map((time, i) => ({
    id: id(i), status: 'independent_reference_verified', verified: true, promoted: [0, 1, 3].includes(i),
    metrics: { time }, metric_units: { time: 'ms' },
  }));
  return {
    runs, baseline_run_id: id(0), champion_run_id: id(3), last_delivery: { run_id: id(1) },
    spec: { contract: { metrics: [{ name: 'time', unit: 'ms', label: '耗时' }, { name: 'cost' }] } },
    metric_track: { view: 'value', label: 'time', unit: 'ms', metrics: ['time'], direction: 'min',
      points: runs.map((run, i) => ({ run_id: run.id, value: values[i], ordinal: i + 1 })) },
    assessment: { evidence_run_id: id(3), criteria: [{ op: 'improve_percent', metric: 'time',
      state: 'met', baseline_run_id: id(0), actual: 20 }] },
  };
}

test('the winner, fastest trial, most recent measurement and downloadable version may all differ', () => {
  const data = example();
  const series = metricSeries(data);
  assert.equal(series.title, '耗时');
  assert.equal(series.headlineLabel, '当前最佳');
  assert.equal(series.headline.value, 80);
  assert.equal(series.baseline.value, 100);
  assert.equal(series.all.at(-1).value, 82);
  assert.deepEqual(series.winners.map(p => p.value), [100, 90, 80]);
  assert.equal(series.changeText, '较基线改善 20%');
  assert.equal(series.all.find(p => p.run_id === data.last_delivery.run_id).value, 90);
  assert.match(pointCaption(series.winners[1], 'ms'), /第 2 次 · 90 ms · 曾入选/);
  assert.equal(plotSeries(series.winners, 360, 100, true).paths.length, 1);
});

test('unqualified runs and changes of conditions break both lines and remove the baseline comparison', () => {
  for (const issue of [{ verified: false }, { probe: {} }, { status: 'running' }, { measurement_issues: ['unit'] }]) {
    const data = example();
    Object.assign(data.runs[2], issue);
    const series = metricSeries(data);
    assert.equal(series.all.length, 4);
    assert.equal(series.baseline, undefined);
    assert.equal(series.winners.at(-1).break_before, true);
    assert.equal(plotSeries(series.all, 320, 100, false).paths.length, 2);
  }
  const data = example();
  data.metric_track.points[2].break_before = true;
  const series = metricSeries(data);
  assert.equal(series.winners.at(-1).break_before, true);
  assert.equal(series.baseline, undefined);
  assert.equal(plotSeries(series.winners, 320, 100, true).paths.length, 1);
});

test('speedup never attributes a prior comparison to the current winner', () => {
  const data = example();
  Object.assign(data.metric_track, { view: 'speedup', unit: '×', label: '耗时加速比',
    points: [{ run_id: id(0), value: 1, ordinal: 1 }, { run_id: id(1), value: 1.11, ordinal: 2, pairs: 3 }] });
  const series = metricSeries(data);
  assert.equal(series.headlineLabel, '最近可比结果');
  assert.match(series.missing, /当前入选版本/);
  assert.equal(series.headline.run_id, id(1));
  assert.equal(series.changeText, '');
  assert.equal(series.winners.length, 0);
  assert.match(pointCaption(series.headline, '×'), /3 组配对/);
});

test('a secondary metric is attached to the selected version, with no implied record', () => {
  const data = example();
  data.spec.contract.acceptance = { primary_metric: 'cost' };
  const series = metricSeries(data);
  assert.equal(series.headlineLabel, '当前入选版本');
  assert.deepEqual(series.winners, []);
  data.assessment.evidence_run_id = id(1);
  assert.equal(metricSeries(data).changeText, '');
  data.assessment.evidence_run_id = id(3);
  data.assessment.criteria[0].baseline_run_id = id(1);
  assert.equal(metricSeries(data).changeText, '');
  data.assessment.criteria[0].baseline_run_id = id(0);
  data.assessment.criteria[0].paired_improvements = [19, 20, 21];
  assert.equal(metricSeries(data).changeText, '配对改善中位数 +20%');
});

test('raw readings honor historical units, including explicit dimensionless and unknown entries', () => {
  const run = example().runs[1];
  const reading = () => ticketRuns.runMeasurement(run, 'time', { time: 's' });
  assert.equal(reading(), '90 ms');
  run.metric_units.time = '';
  assert.equal(reading(), '90');
  run.metric_units.time = null;
  assert.match(reading(), /单位未记录/);
  delete run.metric_units;
  assert.equal(reading(), '90 s');
});

test('absent data produces no graph, zeroes, isolated readings and extreme finite values remain drawable', () => {
  const data = example();
  assert.equal(metricSeries({ ...data, metric_track: null }), undefined);
  assert.equal(metricSeries({ ...data, runs: [] }), undefined);
  const rows = metricSeries(data).all;
  for (const values of [[0], [0, 0], [-1e308, 1e308], [1e308, 0, -1e308]]) {
    const plot = plotSeries(values.map((value, i) => ({ ...rows[i], value })), 240, 90, false);
    assert(plot.points.every(p => Number.isFinite(p.y) && p.y >= 0 && p.y <= 90));
    assert(plot.paths.every(p => !/NaN|Infinity/.test(p.line + p.fill)));
  }
  const singletons = plotSeries(rows.map(p => ({ ...p, break_before: true })), 240, 90, false);
  assert.equal(singletons.paths.length, 0);
  assert.equal(singletons.marks.length, rows.length);
});
