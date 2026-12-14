export interface TicketBudget {
  max_cycles?: number;
  max_evals?: number;
  max_physical_runs?: number;
  max_repairs_per_cycle?: number;
  max_model_calls_per_cycle?: number;
  max_seconds?: number;
  max_model_calls?: number;
}

export interface ModelUsageCounts {
  logical_calls: number;
  http_attempts: number;
  unknown_requests: number;
  input_tokens?: number;
  output_tokens?: number;
  input_tokens_reported_requests: number;
  output_tokens_reported_requests: number;
  cache_comparable_requests: number;
  cache_hit_rate: number | null;
}
export interface ModelUsage {
  total: ModelUsageCounts;
  by_role: Record<string, ModelUsageCounts>;
  unmetered_logical_calls: number;
}

export interface StageArtifact {
  sample: number;
  stage: string;
  name: string;
  hash: string;
  size: number;
}

export const criterionOps = { at_most: '不高于', at_least: '不低于', improve_percent: '改善至少', below: '低于', above: '高于' } as const;
export type CriterionOp = keyof typeof criterionOps;
export const verificationCriterionLabel = '通过独立校验并完成契约测量';
export type CriterionDraft = { metric: string; op: CriterionOp; value: number; unit?: string }
  | { requirement: string } | { op: 'verified' };
export type CriteriaChanges = Record<string, CriterionDraft | null>;
export type AssessmentState = 'met' | 'unmet' | 'insufficient' | 'unspecified';
export interface AssessmentCriterion {
  id: string;
  metric?: string;
  op?: CriterionOp | 'verified';
  value?: number;
  unit?: string;
  requirement?: string;
  state: Exclude<AssessmentState, 'unspecified'>;
  actual?: number;
  baseline?: number;
  baseline_basis?: 'initial_source' | 'first_qualified_repair';
  metric_unit?: string;
  paired_improvements?: number[];
  mixed_directions?: boolean;
  reason?: string;
}
export interface Assessment {
  status: AssessmentState;
  revision: number;
  continue_research: boolean;
  champion_run_id: string | null;
  baseline_run_id: string | null;
  evidence_run_id: string | null;
  initial_run_id?: string;
  performance_baseline?: { basis: 'initial_source' | 'first_qualified_repair'; run_id: string; initial_run_id?: string };
  measured_protocol?: string | Record<string, unknown>;
  sampling_note?: string;
  criteria: AssessmentCriterion[];
}
export const assessmentLabels: Record<AssessmentState, string> = {
  met: '已达标', unmet: '未达标', insufficient: '缺少证据', unspecified: '未设验收条款',
};
const assessmentReasons: Record<string, string> = {
  'Requires independent review': '需要独立复核。',
  'Metric not declared in the project contract': '工程契约未声明该指标。',
  'No verified champion': '暂无已通过独立校验的冠军。',
  'Metric not measured for this source': '这版源码没有该指标的测量结果。',
  'No comparable measurement against the original baseline': '缺少与起始基线可比的测量。',
  'Missing or undefined relative measurement': '相对改善幅度缺数据或无法计算。',
};
export const assessmentReason = (reason: string) => assessmentReasons[reason] ?? reason;
const numberFormat = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 9 });
export function measurement(value: number, unit?: string) {
  return numberFormat.format(value) + (unit === '%' ? '%' : unit ? ` ${unit}` : '');
}
export function criterionText(criterion: Partial<AssessmentCriterion>) {
  if (criterion.op === 'verified') return verificationCriterionLabel;
  if (typeof criterion.requirement === 'string' && criterion.requirement) return criterion.requirement;
  if (criterion.metric && criterion.op && criterionOps[criterion.op] && typeof criterion.value === 'number') {
    return `${criterion.metric} ${criterionOps[criterion.op]} ${measurement(criterion.value, criterion.op === 'improve_percent' ? '%' : criterion.unit)}`;
  }
  return '条款需核对';
}
const executionLabels: Record<string, string> = { local: '本地设备', ssh: 'SSH', custom: '自定义执行器' };
export function executionTarget(target: unknown) {
  if (typeof target === 'string') return executionLabels[target] ?? target;
  if (!target || typeof target !== 'object') return '未设置';
  const item = target as { type?: unknown; name?: unknown; host?: unknown };
  const label = typeof item.type === 'string' ? executionLabels[item.type] ?? item.type : '执行目标';
  const detail = typeof item.name === 'string' ? item.name : item.type === 'ssh' && typeof item.host === 'string' ? item.host : '';
  return detail ? `${label} · ${detail}` : label;
}

export interface FrozenDelivery {
  id: string;
  run_id: string;
  attempt_no: number;
  digest: string;
  created_at: string;
  manifest?: { size?: number; source_hash?: string; artifacts?: StageArtifact[]; assessment?: Assessment };
}

export interface RunDiagnostic {
  code: string;
  error: string;
  next_step: string;
  run_id: string;
  stage?: string;
  exit_code?: number | null;
  failed_side?: 'reference' | 'candidate';
  report_excerpt?: string;
  artifacts?: string[];
  preparation?: {
    step?: string;
    category?: string;
    packages?: string[];
    attempts?: { source: string; step: string; category?: string; status: string }[];
  };
}

export interface TicketRun {
  id: string;
  attempt_no: number;
  parent_run_id?: string | null;
  ref_run_id?: string | null;
  source_hash: string;
  eval_key: string;
  status: string;
  verified: boolean;
  source_available?: boolean;
  probe?: { through_stage: string; temporary_files: string[] };
  units: number;
  metrics?: Record<string, number>;
  stages?: { name: string; exit_code?: number; timed_out?: boolean; cancelled?: boolean }[];
  paired?: Record<string, unknown>;
  artifacts?: StageArtifact[];
  diagnostic?: RunDiagnostic;
}

export interface TicketDetail {
  id: string;
  project_id: string;
  goal: string;
  version: number;
  summary?: string;
  status: string;
  can_resume_draft?: boolean;
  assessment?: Assessment;
  attempt_no: number;
  baseline_run_id?: string | null;
  champion_run_id?: string | null;
  baseline_status: string;
  current_phase: string;
  blocked_reason?: string | null;
  stop_reason?: string | null;
  budget: TicketBudget & { deadline_at?: number };
  physical_eval_ceiling?: number | null;
  comparison_budget?: { pairs: number; evals: number; physical_runs: number;
    shortfall: Partial<Pick<TicketBudget, 'max_evals' | 'max_physical_runs'>> } | null;
  retry_at?: string | null;
  wait_reason?: 'model_unavailable' | 'waiting_storage' | 'no_new_evidence' | 'environment_unavailable' | null;
  timing?: {
    approved_at?: string | null;
    deadline_at?: string | null;
    elapsed_seconds?: number | null;
    remaining_seconds?: number | null;
    ended_at?: string | null;
  } | null;
  consumed: { cycles: number; evals: number; physical_runs: number; model_calls: number; repairs: number };
  model_usage?: ModelUsage;
  last_delivery?: FrozenDelivery | null;
  deliveries?: FrozenDelivery[];
  runs?: TicketRun[];
  cycles?: { attempt_no: number; status: string; cut: number; base_run_id?: string;
    plan?: { attempt_no?: number; status?: string; result?: object; reason?: string };
    progress?: { phase?: string; outcome?: string; model_calls?: number; repairs?: number; resume_draft?: boolean;
      handoff?: { note?: string } } }[];
  inputs?: { seq: number; kind: string; action_id: string; body: unknown }[];
  spec?: { contract?: { target?: unknown; acceptance?: { paired_pairs?: number }; metrics?: { name: string; unit?: string }[] } };
}

export function webResumeLabel(ticket?: TicketDetail) {
  if (!ticket || ticket.can_resume_draft === false) return;
  if (ticket.status === 'paused') {
    const cycle = ticket.cycles?.find(item => item.attempt_no === ticket.attempt_no);
    if (cycle?.status === 'queued' || (!cycle && ticket.consumed.cycles === 0)) return '继续排队';
    if (ticket.can_resume_draft === true && ticket.baseline_run_id) return '继续当前草稿';
    return '继续工单';
  }
  if (['blocked', 'failed', 'delivered'].includes(ticket.status) && ticket.can_resume_draft === true) return '继续当前草稿';
}

export const budgetLabels = {
  max_cycles: '研究周期', max_evals: '逻辑评测', max_physical_runs: '物理运行',
  max_repairs_per_cycle: '单周期修复', max_model_calls_per_cycle: '单周期模型调用',
  max_seconds: '研发时长上限', max_model_calls: '规划和编码总调用',
} as const;

export const continuousResearchLabel = '持续优化，直到叫停';

export function isBudgetCount(value: unknown, minimum = 1): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= minimum;
}

export function isBudgetValue(key: string, value: unknown): value is number {
  if (key === 'max_seconds' || key === 'deadline_at') {
    return typeof value === 'number' && Number.isFinite(value) && value > 0;
  }
  return isBudgetCount(value, key === 'max_repairs_per_cycle' ? 0 : 1);
}

export function unsetResearchLimits(budget: TicketBudget, hasDeadline = false) {
  return [
    !hasDeadline && !isBudgetValue('max_seconds', budget.max_seconds) && '未设时长上限',
    ![budget.max_cycles, budget.max_evals, budget.max_physical_runs, budget.max_model_calls]
      .some(value => isBudgetCount(value)) && '未设总次数上限',
  ].filter(Boolean).join('，');
}

export function secondsFromHours(hours: number | string) {
  const seconds = Math.round(Number(hours) * 3600);
  return Number.isSafeInteger(seconds) && seconds > 0 ? seconds : undefined;
}

export function durationText(seconds: number) {
  const whole = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor(whole / 60) % 60;
  const remainder = whole % 60;
  const parts = [hours && `${hours} 小时`, minutes && `${minutes} 分钟`, remainder && `${remainder} 秒`];
  return parts.filter(Boolean).join(' ') || '0 秒';
}

export function pairedCeiling(evaluations: number, pairs: number) {
  if (!Number.isSafeInteger(evaluations) || evaluations < 1 || !Number.isSafeInteger(pairs) || pairs < 0) return 0;
  return pairs ? 1 + (evaluations - 1) * 2 * pairs : evaluations;
}

const labels: Record<string, string> = {
  queued: '已排队', running: '运行中', paused: '已暂停', blocked: '已阻塞', delivered: '已交付', completed: '已完成',
  failed: '失败', stopped: '已停止', stale: '旧代次结果', unmeasured: '未评测', independent_reference_verified: '独立验证通过',
  stages_passed: '阶段通过', unverified: '未获独立验证', cancelled: '已取消', timed_out: '已超时',
  protected_changed: '受保护文件已变化', snapshot_changed: '快照已变化', cleanup_unknown: '清理状态未知',
  environment_unavailable: '执行环境不可用', measurement_incomplete: '测量证据不足',
  baseline: '建立基线', planning: '制定计划', coder: '实施与评测', delivery: '冻结交付',
  sliced: '本轮调用已用完，保留咨询进度', succeeded: '已答复', interrupted: '已中断',
  budget_reserved: '留出最后一次调用给编码，未取得建议', output_limit: '输出达到上限，未取得建议',
  context_limit: '上下文容量不足，未取得建议', no_progress: '重复读取相同结果，未取得建议',
  steer: '追加目标', replan: '重新规划', budget_extension: '追加预算',
  pause_ticket: '暂停工单', resume_ticket: '恢复工单', restart_ticket: '重启工单', stop_ticket: '停止工单',
};
export const ticketLabel = (value?: string) => value ? labels[value] ?? value : '未记录';

export function shortEvidence(text: string) {
  const line = text.replace(/\s+/g, ' ').trim();
  return line.length > 180 ? `${line.slice(0, 180)}…` : line;
}

const budgetStopReasons: Record<string, string> = {
  time: '授权研发时间已用完。', cycle: '研究周期额度已用完。', evaluation: '评测额度已用完。',
  'physical run': '物理运行额度已用完。', 'total model calls': '模型调用总额度已用完。',
};

export function ticketStopReason(reason?: string | null) {
  if (!reason) return '';
  const budget = /^Authorized ticket (.+) budget is exhausted$/.exec(reason)?.[1];
  return (budget && budgetStopReasons[budget]) || reason;
}

export function valueString(value: unknown) {
  if (typeof value === 'string') return value;
  if (value === undefined || value === null) return '未记录';
  return typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value);
}
