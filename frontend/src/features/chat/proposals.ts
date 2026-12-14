import { request, type Connection } from '../../api/workspace';
import { statusLabel } from '../evidence/evidence';
import type { ExecutionEnvironmentData } from './execution-environment';

export interface ProposalReceipt extends ExecutionEnvironmentData {
  ticket_id?: string;
  title?: string;
  action: string;
  before_status?: string | null;
  after_status?: string;
  before_version?: number | null;
  after_version?: number;
}

export const grantLabels = {
  allow_local: '允许在该工程本地执行构建及验证',
  allow_agent_model: '允许本任务使用模型开展自主研发',
} as const;
export type Grant = keyof typeof grantLabels;
export const isGrant = (key: string): key is Grant => Object.hasOwn(grantLabels, key);

export interface AcceptanceThreshold {
  min_improvement_percent?: number;
  max_metric?: number;
  max_metric_exclusive?: boolean;
  max_metric_per_case?: boolean;
}

export interface AcceptancePolicy extends AcceptanceThreshold {
  version?: number;
  mode?: 'research' | 'performance' | 'verification';
  max_regression_percent?: number;
  required_cases?: string[];
  focus_cases?: string[];
  all_cases?: boolean;
  any_of?: AcceptanceThreshold[];
  require_candidate?: boolean;
  require_qualified_candidate?: boolean;
  require_independent_comparison?: boolean;
  unresolved?: string[];
  origin?: string;
}

export interface AcceptanceEdit {
  policy?: AcceptancePolicy;
  error?: string;
}

export interface CharterSummary {
  optimization_target: string;
  evaluation_inputs: string;
  success_criteria: string;
  stop_criteria: string;
}

interface Draft {
  mode?: string;
  title?: string;
  objective?: string;
  text?: string;
  subject?: string;
  project_id?: string;
  acceptance_policy?: AcceptancePolicy;
  [key: string]: unknown;
}

interface Preview extends ExecutionEnvironmentData {
  ready?: boolean;
  issues?: string[];
  required_authorizations?: string[];
  workspace_grants?: string[];
  retry_reason?: string;
  completion_mode?: 'on_outcome' | 'until_stopped';
  charter_summary?: CharterSummary;
  unresolved?: string[];
  acceptance_policy?: AcceptancePolicy;
  metric?: string;
  metric_unit?: 'us' | 'ms' | null;
  metric_direction?: 'min' | 'max';
  action_binding?: { turn_digest?: string };
  model_binding?: { model?: string; coding_model?: string; profile_id?: string; coding_profile_id?: string };
  [key: string]: unknown;
}

interface Target {
  id: string;
  title?: string;
  status: string;
  version: number;
  desired?: string | null;
  round?: number | null;
  active_ticket_id?: string | null;
  retry?: {
    kind: string;
    run_id?: string | null;
    assignment_id?: string | null;
    failure_event_id?: number | null;
    active_ticket_id?: string | null;
    recovery_reason_sha256?: string | null;
    recovery_wake_at?: string | null;
  };
}

export interface Proposal {
  id: number;
  topic_id: number;
  message_id: number;
  turn_id: number;
  scope_key: string;
  status: string;
  action: string;
  version: number;
  digest: string;
  updated_at: string;
  draft: Draft | null;
  preview: Preview | null;
  target: Target | null;
  receipt: ProposalReceipt | null;
}

export type ProposalOperation = 'preview' | 'confirm' | 'dismiss';

export function hasFingerprint(proposal: Proposal): boolean {
  return Number.isSafeInteger(proposal.id) && proposal.id > 0
    && Number.isSafeInteger(proposal.version) && proposal.version > 0
    && /^[a-f0-9]{64}$/.test(proposal.digest);
}

export function matchesProposal(value: unknown, expected: Proposal): value is Proposal {
  if (!value || typeof value !== 'object') return false;
  const item = value as Proposal;
  return item.id === expected.id && item.topic_id === expected.topic_id && item.message_id === expected.message_id
    && item.turn_id === expected.turn_id && item.scope_key === expected.scope_key && item.action === expected.action
    && typeof item.status === 'string' && typeof item.updated_at === 'string'
    && item.version >= expected.version && hasFingerprint(item);
}

export async function applyProposal(connection: Connection, proposal: Proposal, operation: ProposalOperation,
  extra: Record<string, unknown> = {}): Promise<Proposal | undefined> {
  const probing = operation === 'confirm' && proposal.action === 'configure_execution_environment' && proposal.preview?.run_probe;
  const result = await request<{ session: { topic_id: number }; proposal: unknown }>(
    `/chat/proposals/${proposal.id}/${operation}`, connection,
    { ...extra, version: proposal.version, digest: proposal.digest }, probing ? { timeout: 60000 } : undefined,
  );
  if (result.session?.topic_id === proposal.topic_id && matchesProposal(result.proposal, proposal)) return result.proposal;
}

const actions: Record<string, string> = {
  create_task: '创建任务', pause: '暂停任务', resume: '恢复任务', retry: '重试任务', cancel: '取消任务',
  stop_continuous: '停止持续研究', finish_with_evidence: '以现有证据结束任务', update_objective: '更新任务目标',
  add_constraint: '追加约束', suggest_research: '调整研究方向', retain_baseline: '保留基线',
  preserve_interface: '保留接口', verify: '补充验证', verify_mechanism: '验证机制', verify_variant: '验证变体',
  approve_preflight_local: '授予本地执行权限', approve_preflight_model: '授予模型研究权限',
  resolve_attention: '处理待决事项', configure_execution_environment: '配置执行环境',
};

export const hasAction = (action: string) => Object.hasOwn(actions, action);
export const actionLabel = (action: string) => hasAction(action) ? actions[action] : '任务操作';

const statuses: Record<string, string> = {
  preflight: '预检中', queued: '已排队', running: '运行中', pausing: '正在暂停', paused: '已暂停',
  cancelling: '正在取消', cancelled: '已取消', waiting_agent: '等候执行', waiting_resource: '等候设备',
  waiting_model: '等候模型', waiting_human: '等候确认', waiting_preflight_environment: '等候预检环境',
  completed: '已完成', incomplete: '未达成', failed: '失败', blocked: '受阻',
};

export const proposalTaskStatus = (status: string) => Object.hasOwn(statuses, status) ? statuses[status] : statusLabel(status);
