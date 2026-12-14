import type { AttentionItem } from './attention';
import { isWorkspaceId } from '../../api/ids';
import { isDeliveryReference, type DeliveryReference } from './download';

type Fields = Record<string, unknown>;

export interface Candidate {
  id: string;
  source_hash?: string;
  parent_candidate_id?: string | null;
  hypothesis_id?: string;
  assignment_id?: string;
  declared_input_domain?: unknown;
}

interface Measurement {
  device_kernel_us?: number;
  e2e_us?: number;
  sum_case_medians_us?: number;
  timing_delta_us?: number;
  timing_delta_ratio?: number;
  correctness_passed?: boolean;
  cache_state?: string;
  run_id?: string;
}

interface PairResult {
  pair?: number;
  order?: string[];
  native_measurement?: { baseline?: Measurement; candidate?: Measurement };
  weighted_control_device_kernel_us?: number;
  weighted_candidate_device_kernel_us?: number;
  weighted_control_us?: number;
  weighted_candidate_us?: number;
  sum_baseline_device_kernel_us?: number;
  sum_candidate_device_kernel_us?: number;
}

export interface EvidenceRecord {
  id: string;
  candidate_id: string;
  run_id?: string;
  evidence_type: string;
  created_at?: string;
  measurement_protocol_ref?: unknown;
  summary?: Measurement & {
    status?: string;
    accepted?: boolean;
    outcome?: string;
    promotion?: string;
    pair_results?: PairResult[];
    median_reduction_percent?: number;
    collector?: string;
    hardware_bottleneck_profile?: Fields;
    stage?: string;
    sandbox_mode?: string;
    sandbox_policy?: string;
    case?: string;
    reason?: string;
  };
}

export interface TaskEvent {
  id: number;
  type: string;
  created_at?: string;
  run_id?: string;
  payload?: Fields;
}

interface Artifact {
  filename?: string;
  sha256?: string;
  ticket_id?: string;
  run_id?: string;
  delivery_id?: string;
  export?: string;
  export_note?: string;
  integration?: unknown;
  research?: { paired?: { kind?: string } };
  conclusion?: string;
  task_acceptance?: Acceptance;
}

interface Acceptance {
  status?: string;
  missing?: string[];
  policy?: { mode?: string; min_improvement_percent?: number; unresolved?: string[] };
}

export interface Usage {
  wall_seconds?: number;
  experiment_runs?: number;
  physical_model_calls?: { total: number; pending: number };
}

export interface ProgressProjection {
  progress_kind?: 'agent_nonlinear' | 'legacy_continuous' | 'fixed_pipeline';
  research_progress?: {
    summary_line: string;
    activities: { kind: string; label: string; detail?: string; target_id?: string; planned?: boolean }[];
    waiting_for: string | null;
    batch: { total: number; settled: number; passed: number; failed: number; running: number; pending: number } | null;
    candidate_count: number;
    active_branch_count: number;
    champion: {
      candidate_id: string;
      control_id?: string;
      control_label?: string;
      e2e_reduction_percent?: number;
      kernel_reduction_percent?: number;
      device_kernel_us?: number;
      e2e_us?: number;
      cache_state?: string;
      paired_verified: boolean;
    } | null;
    route_state: { kind: string; label: string; reason?: string };
    deliveries: { count: number; has_delivery: boolean; latest_at?: string };
  } | null;
}

export interface TaskDetail extends ProgressProjection {
  id: string;
  title?: string;
  status: string;
  desired?: string;
  wait_reason?: string;
  lifecycle_status?: string;
  objective?: string;
  progress?: { completed?: number; total?: number };
  mandate_version?: number;
  mandate?: {
    version?: number;
    export?: string;
    target?: Fields;
    input?: { source_sha256?: string; source_identity?: { sha256?: string } };
    acceptance_policy?: Acceptance['policy'];
  };
  retry_target?: Fields | null;
  available_amendments?: string[];
  attention_items?: AttentionItem[];
  research_state?: { blocked_reason?: string; task_acceptance?: Acceptance; agent?: { task_acceptance?: Acceptance } };
  agent_state?: { task_acceptance?: Acceptance };
  continuous_parent?: { job_id: string; round: number };
  continuous?: {
    phase?: string;
    desired?: string;
    round?: number;
    active_ticket_id?: string;
    recent_rounds?: { round: number; status: string; ticket_id: string }[];
    original_baseline?: { source_sha256?: string };
    current_champion?: { ticket_id?: string; source_sha256?: string; round?: number };
    task_acceptance?: Acceptance;
    latest_delivery?: Artifact & { round?: number };
  };
  observability_ticket_id?: string;
  current_champion_candidate_id?: string;
  candidates?: Candidate[];
  evidences?: EvidenceRecord[];
  events?: TaskEvent[];
  stage_deliveries?: Artifact[];
  champion_deliveries?: Artifact[];
  latest_champion_delivery?: Artifact;
  delivery?: Artifact;
  task_acceptance?: Acceptance;
  runs?: { id: string; kind?: string; status?: string; result?: Fields; error?: string }[];
  engine_runs?: { id: string; run_type?: string; status?: string; run_output?: Fields }[];
}

export interface DeliveryRow {
  label: string;
  reference: DeliveryReference;
  local?: { taskId: string; path: string };
  recoverable?: boolean;
}

export interface TimingRow {
  key: string;
  label: string;
  version: string;
  run?: string;
  kernel?: number;
  endToEnd?: number;
  timingDelta?: number;
  timingDeltaShare?: number;
  correctness?: boolean;
  cache?: string;
}

export interface PairedTiming {
  key: string;
  label: string;
  baseline: TimingRow;
  candidate: TimingRow;
  cacheUnknown: boolean;
}

export const ticketId = isWorkspaceId;
export const taskId = isWorkspaceId;
export const number = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
export const valueText = (value: unknown, unit = '') => number(value)
  ? `${value.toLocaleString('zh-CN', { maximumFractionDigits: 6 })}${unit}` : '未记录';
export const asFields = (value: unknown): Fields => value && typeof value === 'object' && !Array.isArray(value) ? value as Fields : {};
const strings = (values: unknown) => Array.isArray(values) ? values.filter((value): value is string => typeof value === 'string') : [];

const statusNames: Record<string, string> = {
  preflight: '正在预检', queued: '已排队', running: '运行中', ready: '等待下一轮',
  pausing: '正在暂停', paused: '已暂停', cancelling: '正在取消', cancelled: '已取消',
  waiting_agent: '等候执行', waiting_model: '等候模型', waiting_resource: '等候设备', waiting_device: '等候设备',
  waiting_external: '等待外部条件', waiting_budget: '等候资源', resource_throttle: '等候资源', waiting_retry: '等待重试',
  waiting_storage: '等待磁盘空间', waiting_human: '等待用户确认', waiting_decision: '等待决定',
  waiting_preflight_environment: '等待预检环境', cooldown: '轮间冷却', stopping: '正在收尾', stopped: '已收尾',
  blocked: '遇到阻塞', failed: '失败', completed: '已完成', incomplete: '结束，目标未全部达成',
  exhausted: '已结束', budget_exhausted: '未通过验收', interrupted: '已中断', succeeded: '通过', passed: '通过', skipped: '已跳过',
  daily_model_budget: '等候资源', daily_experiment_budget: '等候资源',
  workspace_model_budget: '等候资源', workspace_device_budget: '等候资源',
  total_model_budget: '已结束', total_experiment_budget: '已结束', total_wall_budget: '已结束', total_npu_seconds_budget: '已结束',
};
export const statusLabel = (value?: string) => value ? (Object.hasOwn(statusNames, value) ? statusNames[value] : value) : '未记录';

export function acceptance(task: TaskDetail) {
  return task.task_acceptance ?? task.continuous?.task_acceptance ?? task.research_state?.task_acceptance
    ?? task.agent_state?.task_acceptance ?? task.research_state?.agent?.task_acceptance ?? task.delivery?.task_acceptance;
}

const acceptanceNames: Record<string, string> = {
  objective_met: '目标达成', stage_delivered: '已有阶段交付，目标待达成', budget_exhausted: '未通过验收',
  unresolved: '验收条件尚未满足', user_stopped: '研究已收尾，目标未达成',
};
export const acceptanceLabel = (value?: string) => (value && acceptanceNames[value]) || '等待验收证据';

const pairedOutcomes: Record<string, string> = {
  champion_retained: '保留当前冠军', slower_confirmed: '确认耗时增加', insufficient_samples: '配对样本不足',
  case_regression: '存在用例退步', slower_observed: '观察到耗时增加',
  device_improvement_observed: '观察到部分用例设备耗时降低', no_gain_observed: '本次配对未观察到收益',
  mechanism_hit_offset: '观察到部分用例设备耗时降低', paired_no_gain: '本次配对未观察到收益',
  timing_unresolved: '计时尚未分辨', equivalent: '落入预设等效区间', below_target: '低于预设收益阈值',
};

export function pairedOutcomeLabel(summary?: EvidenceRecord['summary']) {
  return pairedOutcomes[summary?.outcome ?? '']
    ?? (summary?.accepted === true ? '达到配对条件' : summary?.accepted === false ? '未达到配对条件' : statusLabel(summary?.status));
}

const cacheStates: Record<string, string> = { cold_l2_evicted: '是 · L2 已驱逐', warm_no_eviction: '否 · 未驱逐' };
export const cacheLabel = (value?: string) => (value && cacheStates[value]) || '未知';

export function championFor(task: TaskDetail, owner?: TaskDetail) {
  const carried = task.continuous?.current_champion;
  const evidenceOwner = task.continuous ? owner?.id === carried?.ticket_id ? owner : undefined : task;
  const candidates = evidenceOwner?.candidates ?? [];
  const candidate = task.continuous ? candidates.find(row => row.source_hash && row.source_hash === carried?.source_sha256)
    : candidates.find(row => row.id === task.current_champion_candidate_id);
  const id = task.continuous ? candidate?.id : task.current_champion_candidate_id;
  const source = carried?.source_sha256 ?? candidate?.source_hash;
  if (!id && !source) return null;
  const binding = evidenceOwner?.events?.slice().reverse().find(event => event.type === 'CHAMPION_CANDIDATE_BOUND'
    && Boolean(id && source) && event.payload?.candidate_id === id && event.payload?.source_hash === source);
  const proofIds = new Set(strings(binding?.payload?.triggering_evidence_ids));
  const pair = evidenceOwner?.evidences?.find(row => binding?.run_id && row.run_id === binding.run_id
    && row.candidate_id === id && row.evidence_type === 'PAIRED_COMPARISON' && proofIds.has(row.id)
    && row.summary?.accepted === true && row.summary.promotion !== 'stale_mandate');
  const previous = binding?.payload?.previous_champion_id;
  return { id, source, pair, previous: typeof previous === 'string' ? previous : undefined,
    ticket: carried?.ticket_id, round: carried?.round, binding };
}

const observedNames: Record<string, string> = {
  device_name: '设备', device: '设备', chip: '芯片', product: '产品', soc_version: 'SoC', npu_arch: 'NPU 架构',
  cann_version: 'CANN', runtime_version: '运行时', software_version: '软件', driver_version: '驱动',
  cuda_driver_version: 'CUDA 驱动', api: '接口', compute_capability: '计算能力',
};

export function describeTarget(input: unknown): string {
  const fields = asFields(input);
  return Object.entries(observedNames).flatMap(([key, label]) => {
    const value = fields[key];
    if (typeof value === 'string' && value) return [`${label} ${value}`];
    if (key === 'compute_capability' && Array.isArray(value) && value.every(number)) return [`${label} ${value.join('.')}`];
    return [];
  }).join(' · ');
}

export function observedRuns(task?: TaskDetail) {
  if (!task) return [];
  const rows = [
    ...(task.runs ?? []).flatMap(run => [{ id: run.id, value: run.result?.observed_target },
      { id: run.id, value: asFields(run.result?.candidate).observed_target, candidate: true }]),
    ...(task.engine_runs ?? []).map(run => ({ id: run.id, value: run.run_output?.observed_target })),
  ];
  return rows.map(row => ({ ...row, target: describeTarget(row.value) })).filter(row => row.target).reverse();
}

function makeDelivery(artifact: Artifact, owner: string, label: string, query = ''): DeliveryRow | undefined {
  if (query) return undefined;
  const reference = { href: `/api/tickets/${owner}/delivery`, sha256: artifact.sha256 ?? '', filename: artifact.filename };
  if (!isDeliveryReference(reference)) return undefined;
  return { label, reference };
}

export function deliveriesFor(task: TaskDetail) {
  const rows: DeliveryRow[] = [];
  const add = (row?: DeliveryRow) => { if (row && !rows.some(item => item.reference.href === row.reference.href)) rows.push(row); };
  const latest = task.progress_kind === 'agent_nonlinear' ? undefined : task.continuous?.latest_delivery;
  if (latest?.ticket_id) add(makeDelivery(latest, latest.ticket_id, latest.round ? `第 ${latest.round} 轮交付` : '最近轮次交付'));
  const championRecords = task.champion_deliveries ?? (task.latest_champion_delivery ? [task.latest_champion_delivery] : []);
  for (const record of championRecords.slice().reverse()) {
    const row = makeDelivery(record, task.id, '冠军归档', `?delivery_id=${record.delivery_id}`);
    if (row) row.local = { taskId: task.id, path: `champion-deliveries/${record.delivery_id}.zip` };
    add(row);
  }
  for (const record of task.stage_deliveries?.slice().reverse() ?? []) {
    add(makeDelivery(record, record.ticket_id ?? task.id, '阶段交付', `?run_id=${record.run_id}`));
  }
  const final = task.delivery;
  if (!task.continuous && final && ['completed', 'incomplete'].includes(task.status)
    && (!task.stage_deliveries?.length || task.progress_kind === 'agent_nonlinear')) {
    const row = makeDelivery(final, task.id, '任务交付');
    if (row) row.recoverable = task.mandate?.export === 'zip' && final.export === 'report' && Boolean(final.export_note)
      && Boolean(final.integration || final.research?.paired?.kind === 'ascendfirst.full_case_pairs');
    add(row);
  }
  return rows;
}

function timing(key: string, label: string, version: string, measurement?: Measurement, run?: string): TimingRow {
  return { key, label, version, run: measurement?.run_id ?? run, kernel: measurement?.device_kernel_us,
    endToEnd: measurement?.e2e_us, timingDelta: measurement?.timing_delta_us, timingDeltaShare: measurement?.timing_delta_ratio,
    correctness: measurement?.correctness_passed, cache: measurement?.cache_state };
}

function addCorrectness(timing: TimingRow, records: EvidenceRecord[]) {
  if (!timing.run || typeof timing.correctness === 'boolean') return timing;
  const status = records.find(row => row.run_id === timing.run && row.evidence_type === 'CORRECTNESS')?.summary?.status;
  if (status === 'passed' || status === 'failed') return { ...timing, correctness: status === 'passed' };
  return timing;
}

export function pairTiming(evidence: EvidenceRecord, records: EvidenceRecord[] = []): PairedTiming[] {
  return (evidence.summary?.pair_results ?? []).flatMap((pair, index) => {
    const label = `第 ${pair.pair ?? index + 1} 组${pair.order?.length ? ` · ${pair.order.map(side => ({ baseline: 'A', candidate: 'B' })[side] ?? '').join('')}` : ''}`;
    const rows: PairedTiming[] = [];
    const before = pair.native_measurement?.baseline;
    const after = pair.native_measurement?.candidate;
    const add = (suffix: string, basis: string, baseline?: Measurement, candidate?: Measurement) => {
      const key = `${index}-${suffix}`;
      const left = addCorrectness(timing(key, label, '基线', baseline), records);
      const right = addCorrectness(timing(key, label, '候选', candidate), records);
      rows.push({ key, label: `${label}${basis}`, baseline: left, candidate: right,
        cacheUnknown: !Object.hasOwn(cacheStates, left.cache ?? '') || !Object.hasOwn(cacheStates, right.cache ?? '') });
    };
    if (before || after) add('native', '', before, after);
    if ([pair.weighted_control_device_kernel_us, pair.weighted_candidate_device_kernel_us,
      pair.weighted_control_us, pair.weighted_candidate_us].some(number)) add('weighted', ' · 加权',
      { device_kernel_us: pair.weighted_control_device_kernel_us, e2e_us: pair.weighted_control_us, cache_state: before?.cache_state },
      { device_kernel_us: pair.weighted_candidate_device_kernel_us, e2e_us: pair.weighted_candidate_us, cache_state: after?.cache_state });
    if ([pair.sum_baseline_device_kernel_us, pair.sum_candidate_device_kernel_us].some(number)) add('sum', ' · 逐例求和',
      { device_kernel_us: pair.sum_baseline_device_kernel_us, cache_state: before?.cache_state },
      { device_kernel_us: pair.sum_candidate_device_kernel_us, cache_state: after?.cache_state });
    return rows;
  });
}

export function benchmarkTiming(task: TaskDetail): TimingRow[] {
  const candidates = task.candidates ?? [];
  const benchmarks = (task.evidences ?? []).filter(row => row.evidence_type === 'BENCHMARK' && row.summary?.status !== 'failed'
    && (number(row.summary?.device_kernel_us) || number(row.summary?.e2e_us)));
  const baselineHash = task.mandate?.input?.source_sha256 ?? task.mandate?.input?.source_identity?.sha256;
  const roots = candidates.filter(row => !row.parent_candidate_id && benchmarks.some(evidence => evidence.candidate_id === row.id));
  const baseline = (baselineHash ? candidates.find(row => row.source_hash === baselineHash) : undefined)
    ?? (roots.length === 1 ? roots[0] : undefined);
  const baselineRecord = benchmarks.slice().reverse().find(row => row.candidate_id === baseline?.id);
  const candidateRecord = benchmarks.slice().reverse().find(row => row.candidate_id !== baseline?.id
    && (baseline || candidates.some(candidate => candidate.id === row.candidate_id && candidate.parent_candidate_id)));
  const rows = [];
  if (baselineRecord) rows.push(timing(baselineRecord.id, baselineRecord.candidate_id, '基线', baselineRecord.summary, baselineRecord.run_id));
  if (candidateRecord) rows.push(timing(candidateRecord.id, candidateRecord.candidate_id, '候选', candidateRecord.summary, candidateRecord.run_id));
  const review = task.runs?.slice().reverse().find(run => run.kind === 'review' && run.result);
  for (const [label, result, have] of [['基线', review?.result, baselineRecord], ['候选', asFields(review?.result?.candidate), candidateRecord]] as const) {
    if (!have && result) {
      const native = asFields(result.native_measurement);
      const summary = { ...asFields(native.metrics), ...asFields(native.summary), cache_state: asFields(native.protocol).cache_state
        ?? asFields(native.summary).cache_state } as Measurement;
      if (number(summary.device_kernel_us) || number(summary.e2e_us)) rows.push(timing(label, label, label, summary, review?.id));
    }
  }
  return rows;
}
