import { measurement, recordedUnit, ticketLabel, type TicketDetail, type TicketRun } from './ticket';

const runTime = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
const calendar = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric' });

export function startedAt(run: Pick<TicketRun, 'created_at'>, today = new Date()) {
  const time = Date.parse(run.created_at ?? '');
  if (!Number.isFinite(time)) return '';
  const start = new Date(time);
  const date = start.toDateString() === today.toDateString() ? '' : calendar.format(start) + ' ';
  return date + runTime.format(start);
}

export function primaryMetric(ticket?: TicketDetail) {
  const contract = ticket?.spec?.contract;
  return contract?.acceptance?.primary_metric || contract?.metrics?.[0]?.name;
}

// The selected run can change between two UI refreshes. Rebuild from the persisted
// promotion history, including earlier attempts, rather than inferring wins from a chart.
export function championVersions(ticket?: TicketDetail) {
  const currentId = ticket?.champion_run_id;
  const runs = ticket?.runs ?? [];
  const selected = runs.filter(run => run.was_champion === true);
  const current = selected.find(run => run.id === currentId);
  const history = selected.filter(run => run.id !== currentId).reverse();
  const blocked = !currentId && runs.find(run => run.id === ticket?.baseline_run_id
    && run.verified && !run.probe && run.measurement_issues?.length);
  return { current, history, blocked: blocked || undefined, visible: !!(current || history.length || blocked) };
}

export function runMeasurement(run: TicketRun, name: string | undefined, units: Record<string, string>) {
  const value = name ? run.metrics?.[name] : undefined;
  if (!name || typeof value !== 'number' || !Number.isFinite(value) || run.measurement_issues?.length || run.status === 'running') return '';
  return measurement(value, recordedUnit(run, name, units));
}

export function runRole(ticket: TicketDetail | undefined, run: TicketRun) {
  if (run.probe) return '临时试验';
  const champion = run.id === ticket?.champion_run_id;
  const baseline = run.id === ticket?.baseline_run_id;
  if (champion && baseline) return '当前冠军 · 基线';
  if (champion) return '当前冠军';
  if (baseline) return '当前基线';
  if (run.id === ticket?.assessment?.initial_run_id) return '初始校验';
  if (run.id === ticket?.assessment?.performance_baseline?.run_id) return '验收基线';
  if (run.id === ticket?.assessment?.evidence_run_id) return '验收依据';
  return '评测';
}

// A snapshot may be measured again. Keep its short source ID stable and
// distinguish observations by their real start time and full run ID.
export function sourceLabel(run: TicketRun) {
  return run.source_hash?.slice(0, 7) ?? '';
}

export function runChoice(ticket: TicketDetail | undefined, run: TicketRun, units: Record<string, string>) {
  const value = runMeasurement(run, primaryMetric(ticket), units);
  const status = value && run.verified && !run.probe ? '' : ticketLabel(run.status);
  return [runRole(ticket, run) + ' ' + sourceLabel(run), value, status, startedAt(run) || run.id.slice(0, 7)]
    .filter(Boolean).join(' · ');
}

export function evidenceGroups(runs: TicketRun[]) {
  const trials: TicketRun[] = [], evaluations: TicketRun[] = [];
  for (const run of runs) (run.probe ? trials : evaluations).push(run);
  return [
    { label: '内置评测', runs: evaluations, trials: false },
    { label: '临时试验', runs: trials, trials: true },
  ].filter(group => group.runs.length);
}
