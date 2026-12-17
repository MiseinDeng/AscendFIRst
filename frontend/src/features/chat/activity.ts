import { isWorkspaceId } from '../../api/ids';
import { request, type Connection } from '../../api/workspace';
import { desktop } from '../../platform/desktop';
import type { AssessmentState, TicketWaitReason } from '../evidence/ticket';
import { workApprovalTicket, type Approval } from './approval';
export type { Approval } from './approval';

export interface BriefingDelivery {
  id: string;
  run_id: string;
  digest: string;
  status?: AssessmentState;
}

export interface TicketBriefing {
  work_counts?: { running: number; queued: number; waiting: number; total: number; planning: number; implementing: number };
  budget?: { max_evals?: number; max_physical_runs?: number };
  consumed?: { evals?: number; physical_runs?: number };
  last_delivery?: BriefingDelivery | null;
  last_met_delivery?: BriefingDelivery | null;
  assessment_status?: AssessmentState | null;
  current_phase?: string | null;
  wait_reason?: TicketWaitReason | null;
  stop_reason?: string | null;
}

export interface Task {
  id: string;
  title?: string;
  goal?: string;
  summary?: string;
  project_id?: string;
  status: string;
  version?: number;
  attempt_no?: number;
  updated_at?: string | null;
  queued_at?: string;
  champion_run_id?: string | null;
  ticket_briefing?: TicketBriefing | null;
  attention_count?: number;
}

export interface Attention {
  opened_event_id: number;
  attention_id: string;
  owner_ticket_id: string;
  parent_job_id?: string;
  reason: string;
  is_pending?: boolean;
  digest?: string;
  actions?: string[];
}

export interface TaskTarget {
  id: string;
  tab?: string;
  anchor?: string;
}

export interface Activity {
  tasks: Task[];
  approvals: Approval[];
  decisions: { total_pending: number; items: Attention[]; as_of?: number };
}

const active = new Set(['queued', 'running']);
const waiting = new Set(['paused', 'blocked']);
const labels: Record<string, string> = {
  queued: '已排队', running: '运行中', paused: '已暂停', blocked: '已阻塞',
  delivered: '已交付', completed: '已完成', failed: '失败', stopped: '已停止',
};
const phases: Record<string, string> = {
  baseline: '建立基线', planning: '规划器制定计划', coder: '编排器实施与评测', work: '处理委托',
  comparison: '复测对照', recovering: '恢复本轮', delivery: '冻结交付',
};
const waitReasons: Record<string, string> = {
  model_unavailable: '等待模型服务恢复', environment_unavailable: '等待评测环境恢复',
  waiting_storage: '等待存储空间', no_new_evidence: '等待新证据', work_approval: '等待工单审批',
  work_command: '命令执行中', work_dependency: '等待必要信息',
};
const tabs = ['overview', 'changes', 'evidence', 'history', 'lineage', 'audit'];
export const taskId = isWorkspaceId;
export const emptyActivity = (): Activity => ({ tasks: [], approvals: [], decisions: { total_pending: 0, items: [] } });

export async function getActivity(connection: Connection): Promise<Activity> {
  const [{ tickets }, { approvals }] = await Promise.all([
    request<{ tickets: Task[] }>('/tickets', connection),
    request<{ approvals: Approval[] }>('/approvals?status=pending', connection),
  ]);
  const pending = approvals.filter(item => item.status === 'pending' && isWorkspaceId(item.id));
  const items = pending.map((item, index) => {
    const args = item.arguments ?? item.params;
    const candidate = item.kind === 'workspace' ? (args?.params as { ticket_id?: unknown } | undefined)?.ticket_id : args?.ticket_id;
    const owner = workApprovalTicket(item) ?? (isWorkspaceId(candidate) ? candidate : '');
    return { opened_event_id: index + 1, attention_id: item.id, owner_ticket_id: owner, reason: item.kind,
      digest: item.digest, actions: ['approve', 'reject'], is_pending: true };
  });
  return {
    tasks: tickets.filter(task => taskId(task.id)).map(task => ({
      ...task, title: task.goal || task.title || task.id,
      attention_count: items.filter(item => item.owner_ticket_id === task.id).length,
    })),
    approvals: pending,
    decisions: { total_pending: pending.length, items },
  };
}

export function activeTasks(tasks: Task[]) {
  return tasks.filter(task => taskId(task.id) && active.has(task.status));
}

export const taskStatus = (task: Task) => labels[task.status] ?? '状态待确认';

export function workState(task: Task) {
  if (task.status === 'queued' && task.ticket_briefing?.wait_reason === 'work_command') return 'running';
  return task.status === 'queued' && task.ticket_briefing?.wait_reason ? 'waiting' : task.status;
}

export function orderedTasks(tasks: Task[]) {
  return tasks.filter(task => taskId(task.id)).sort((a, b) =>
    (Date.parse(b.updated_at || b.queued_at || '') || 0) - (Date.parse(a.updated_at || a.queued_at || '') || 0));
}

export function taskGroups(tasks: Task[]) {
  const pending: Task[] = [];
  const recent: Task[] = [];
  for (const task of orderedTasks(tasks)) {
    (active.has(task.status) || waiting.has(task.status) || (task.attention_count ?? 0) > 0 ? pending : recent).push(task);
  }
  return { pending, recent };
}

export function taskTone(task: Task) {
  if (waiting.has(task.status) || (task.attention_count ?? 0) > 0) return 'attention';
  return workState(task) === 'running' ? 'live' : task.status === 'queued' ? 'attention' : 'quiet';
}

export function taskSubtitle(task: Task, briefing = task.ticket_briefing) {
  const actual = briefing?.consumed?.physical_runs;
  const limit = briefing?.budget?.max_physical_runs;
  return [taskProgress(task, briefing),
    actual != null && limit != null ? `设备运行 ${actual}/${limit}` : undefined,
    briefing?.last_delivery && task.status !== 'delivered' ? '可下载交付' : undefined].filter(Boolean).join(' · ');
}

export function taskProgress(task: Task, briefing = task.ticket_briefing) {
  const phase = briefing?.current_phase;
  const wait = task.status === 'queued' && briefing?.wait_reason ? waitReasons[briefing.wait_reason] : undefined;
  if (task.status === 'running' && phase === 'work' && briefing?.work_counts) {
    const { planning, implementing } = briefing.work_counts;
    const detail = [planning && `规划器 ${planning} 项`, implementing && `编排器 ${implementing} 项`].filter(Boolean);
    if (detail.length) return [taskStatus(task), ...detail].join(' · ');
  }
  return wait || [taskStatus(task), task.status === 'running' && phase ? phases[phase] : undefined].filter(Boolean).join(' · ');
}

export function webTaskDeliveryHint(task: Task) {
  const briefing = task.ticket_briefing;
  if (task.status === 'delivered' || (!taskId(briefing?.last_delivery?.id) && !taskId(briefing?.last_met_delivery?.id))) return '';
  return briefing?.assessment_status ? '有交付' : '有历史交付';
}

export function webTaskListStatus(task: Task) {
  const attention = (task.attention_count ?? 0) > 0 &&
    !(task.status === 'queued' && task.ticket_briefing?.wait_reason === 'work_approval') ? '待审批' : '';
  return [taskProgress(task), attention, webTaskDeliveryHint(task)].filter(Boolean).join(' · ');
}

export function taskLink(id: string, anchor = '', tab = 'overview'): string {
  const path = desktop.path();
  if (!taskId(id)) return path;
  const hash = new URLSearchParams({ task: id, tab: tabs.includes(tab) ? tab : 'overview' });
  if (/^[\w:.-]{1,160}$/.test(anchor)) hash.set('anchor', anchor);
  return `${path}#${hash}`;
}

export function taskTarget(hash: string): TaskTarget | undefined {
  const params = new URLSearchParams(hash.replace(/^#/, ''));
  const id = params.get('task');
  const anchor = params.get('anchor') ?? '';
  const tab = params.get('tab') ?? 'overview';
  if (!taskId(id)) return;
  const selected = /^run-[0-9a-f]{32}$/.test(anchor) ? 'evidence'
    : /^lineage-[0-9a-f]{32}$/.test(anchor) ? 'lineage'
    : /^approval-[0-9a-f]{32}$/.test(anchor) ? 'overview' : tabs.includes(tab) ? tab : 'overview';
  return { id, tab: selected, anchor: /^[\w:.-]{1,160}$/.test(anchor) ? anchor : undefined };
}
