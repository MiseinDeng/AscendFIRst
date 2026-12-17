import { isWorkspaceId } from '../../api/ids';
import { executionTarget, type TicketBudget, type TicketDetail } from '../evidence/ticket';
import { defaultWorkspaceLabel } from './webScope';

export interface ApprovalExecutionTarget {
  type: string;
  target_id?: string;
  name?: string;
  launcher?: boolean;
  host?: string;
  python?: string;
  resource_id?: string;
  product?: string;
  arch?: string;
  cann_version?: string;
  packages?: string[];
  environment_keys?: string[];
}

export interface ApprovalExecutionStage {
  name: string;
  command?: string | string[];
  script?: string;
  verify?: boolean;
  timeout?: number;
  stdout_json?: { verified?: string; metrics?: Record<string, string> };
}

export interface Approval {
  id: string;
  digest: string;
  kind: string;
  status: string;
  origin?: string;
  subject?: string;
  arguments?: Record<string, unknown>;
  params?: Record<string, unknown>;
  execution_target?: ApprovalExecutionTarget;
  target_preview?: { project_name?: string; target_name?: string; type?: string; host?: string };
  execution_stages?: ApprovalExecutionStage[];
  execution_budget?: TicketBudget & { deadline_at?: number };
  default_workspace?: boolean;
  command_target?: string;
  overwrites?: boolean;
  command_cancelled?: boolean;
  command_timed_out?: boolean;
  command_not_started?: boolean;
  terminal_op?: 'start' | 'write';
  workspace_op?: string;
  policy_changed?: boolean;
  running?: boolean;
  exit_code?: number | null;
  receipt?: unknown;
}

type ApprovalSource = Pick<Approval, 'kind' | 'origin' | 'params' | 'arguments'>;

function workArguments(item: ApprovalSource) {
  const work = (item.params ?? item.arguments)?.work;
  return item.kind === 'run_command' && work && typeof work === 'object' && !Array.isArray(work)
    ? work as Record<string, unknown> : undefined;
}

export function isWorkApproval(item: ApprovalSource) {
  return (typeof item.origin === 'string' && item.origin.startsWith('work:')) || !!workArguments(item);
}

export function workApprovalTicket(item: Approval) {
  const work = workArguments(item);
  return work && isWorkspaceId(work.ticket_id) && isWorkspaceId(work.work_id)
    && (!item.origin?.startsWith('work:') || item.origin === 'work:' + work.work_id)
    ? work.ticket_id : undefined;
}

export function workApprovalBlocked(item: Approval, task: TicketDetail, deadlineExpired: boolean) {
  const work = workArguments(item);
  if (item.status !== 'pending' || !work || workApprovalTicket(item) !== task.id) return '';
  if (deadlineExpired) return '工单授权已到期。';
  if (!['queued', 'running'].includes(task.status)) return '工单已暂停或结束，这项请求已失效。';
  const assignment = task.work_items?.find(value => value.id === work.work_id);
  if (assignment && ['finished', 'cancelled', 'blocked', 'failed'].includes(assignment.status)) return '原委托已结束，这项请求已失效。';
  const cut = task.cycles?.find(cycle => cycle.attempt_no === task.attempt_no)?.cut;
  const requestCut = work.input_cut;
  if (typeof requestCut === 'number' && ((cut !== undefined && cut > requestCut)
    || task.inputs?.some(input => input.seq > requestCut))) return '工单指令已更新，这项请求已失效。';
  return '';
}

export function approvalLabel(kind: string) {
  const names: Record<string, string> = {
    workspace: '工作区操作',
    run_command: '运行命令', save_contract: '保存工程契约', create_ticket: '创建工单',
    steer_ticket: '追加工单引导', resume_ticket: '恢复工单', restart_ticket: '重启工单',
    pause_ticket: '暂停工单', stop_ticket: '停止工单', write_file: '写入文件',
    edit_file: '修改文件', read_file: '读取文件', list_files: '列出文件', search_files: '搜索文件',
    create_memory: '保存经验', update_memory: '修改经验', overwrite_user_memory: '覆盖经验',
    create_private_skill: '保存私有技能',
    pin_memory: '置顶经验', delete_memory: '删除经验',
  };
  return names[kind] ?? kind;
}

export function workspaceOperationLabel(operation: string) {
  const names: Record<string, string> = {
    register_project: '登记工程', archive_project: '归档工程', save_target: '保存执行环境',
    bind_target: '绑定工程执行环境', replan: '重新规划工单', extend_budget: '增加工单预算',
    freeze_delivery: '冻结工单交付', distill: '提炼工单经验', add_skill: '添加技能',
    toggle_skill: '更改技能启用状态', mount_docs: '挂载本地资料', sync_docs: '同步资料库',
    restore_memory: '恢复经验版本', consult: '咨询工单进展',
  };
  return names[operation] ?? '工作区操作';
}

export function approvalTitle(item: Pick<Approval, 'kind' | 'params' | 'arguments' | 'workspace_op' | 'terminal_op'>) {
  const terminal = terminalOperation(item);
  if (terminal) return terminal === 'start' ? '启动终端' : '写入终端';
  const operation = (item.params ?? item.arguments)?.operation ?? item.workspace_op;
  return item.kind === 'workspace' && typeof operation === 'string'
    ? workspaceOperationLabel(operation) : approvalLabel(item.kind);
}

export function terminalOperation(item: Pick<Approval, 'kind' | 'params' | 'arguments' | 'terminal_op'>) {
  if (item.kind !== 'run_command') return undefined;
  const operation = item.params?.terminal_op ?? item.arguments?.terminal_op ?? item.terminal_op;
  return operation === 'start' || operation === 'write' ? operation : undefined;
}

export function approvalSubject(item: Approval) {
  if (isWorkApproval(item)) {
    return (item.subject ?? '').replace(/^(?:Run with host permissions in an isolated work copy|在工单绑定环境中执行命令)(?: · |$)/, '').trim();
  }
  const preview = item.target_preview;
  if (preview?.project_name && preview.target_name) return preview.project_name + ' → ' + preview.target_name;
  const args = item.params ?? item.arguments;
  const values = item.kind === 'workspace' ? args?.params : args;
  const data = values && typeof values === 'object' ? values as Record<string, unknown> : {};
  const file = data.path || data.root;
  const name = typeof file === 'string' ? file.split(/[\\/]+/).filter(Boolean).at(-1) : '';
  const result = item.receipt as { name?: unknown } | undefined;
  const title = typeof result?.name === 'string' ? result.name : typeof data.name === 'string' ? data.name : '';
  return (title || (data.path ? name : '') || item.subject || name || '').replace(/\s+/g, ' ').trim();
}

export function isTemporaryWorkspacePath(value: unknown) {
  return typeof value === 'string' && value.split(/[\\/]+/).some(part => /^ascendfirst-scratch-[a-z0-9_]+$/i.test(part));
}

export function workCommandEnvironment(item: Approval) {
  if (item.kind !== 'run_command' || !isWorkApproval(item)) return undefined;
  const target = item.execution_target;
  if (target && (target.type === 'ssh' || target.type === 'custom' || target.type === 'local')) {
    const id = target.target_id;
    const name = (typeof target.name === 'string' && target.name.trim()) ||
      (id === 'ticket' || (target.type === 'local' && id === 'local') ? '' : id);
    return { type: target.type, location: executionTarget({ type: target.type, name }), launcher: target.launcher === true };
  }
  const receipt = item.receipt as { execution_location?: unknown } | undefined;
  if (receipt?.execution_location === 'ticket_environment') return { type: undefined, location: '工单绑定环境', launcher: false };
}

function workCommandCleanup(item: Approval) {
  if (!workCommandEnvironment(item)) return undefined;
  const receipt = item.receipt as { cleanup?: { status?: unknown; terminal_status?: unknown } } | undefined;
  return receipt?.cleanup;
}

export function workCommandCleanupUnknown(item: Approval) {
  return workCommandCleanup(item)?.status === 'unknown';
}

export function workCommandCleanupResolution(item: Approval) {
  const cleanup = workCommandCleanup(item);
  if (cleanup?.status !== 'released') return '';
  switch (cleanup.terminal_status) {
    case 'completed': return '作业已完成';
    case 'failed': return '作业失败';
    case 'cancelled': return '作业已取消';
    case 'not_submitted': return '作业未提交';
    default: return '';
  }
}

export function webApprovalWorkspace(item: Approval) {
  if (workCommandEnvironment(item)) return '';
  if (isWorkApproval(item)) return '委托草稿副本';
  if (item.default_workspace === true) return defaultWorkspaceLabel;
  const parameters = item.params ?? item.arguments;
  const receipt = item.receipt as { working_directory?: unknown } | undefined;
  if ([item.subject, parameters?.root, receipt?.working_directory].some(isTemporaryWorkspacePath)) return '临时工作区';
  return '';
}

export function webCommandNotStarted(item: Approval) {
  if (item.kind !== 'run_command' || !['unknown', 'failed'].includes(item.status)) return false;
  const receipt = item.receipt as { error?: unknown; started?: unknown } | undefined;
  return item.command_not_started === true || receipt?.started === false
    || receipt?.error === 'The command copy is no longer available.';
}

export function approvalState(status: string) {
  const states: Record<string, string> = {
    pending: '待审批', rejected: '已拒绝', expired: '已过期', running: '执行中',
    succeeded: '已执行', failed: '执行失败', unknown: '执行结果未知',
  };
  return states[status] ?? status;
}

export function policyChanged(item: Approval) {
  const receipt = item.receipt as { error?: unknown } | undefined;
  return item.status === 'expired' && (item.policy_changed || receipt?.error === 'Approval policy changed');
}

export function webApprovalState(item: Approval) {
  if (policyChanged(item)) return '已失效';
  const resolution = workCommandCleanupResolution(item);
  if (resolution) return '人工核实 · ' + resolution;
  if (workCommandCleanupUnknown(item)) return '清理状态未知';
  const terminal = terminalOperation(item);
  if (webCommandNotStarted(item)) return terminal === 'write' ? '输入未发送' : '命令未启动';
  if (item.kind === 'run_command') {
    const r = item.receipt as { cancelled?: boolean; timed_out?: boolean; cleanup_error?: unknown } | undefined;
    if (item.command_cancelled || r?.cancelled) return r?.cleanup_error ? '中止后清理异常' : '已中止';
    if (item.command_timed_out || r?.timed_out) return '运行超时';
  }
  if (!terminal || item.status !== 'succeeded') return approvalState(item.status);
  const receipt = item.receipt as { running?: unknown; exit_code?: unknown } | undefined;
  const running = receipt?.running ?? item.running;
  const exitCode = receipt?.exit_code ?? item.exit_code;
  const hasExitCode = typeof exitCode === 'number' && Number.isInteger(exitCode);
  if (running === false || (running !== true && hasExitCode)) {
    const exited = hasExitCode ? '命令已退出（退出码 ' + exitCode + '）' : '终端已退出';
    return terminal === 'write' ? '输入已接收 · ' + exited : exited;
  }
  if (isWorkApproval(item)) return '终端已启动';
  return terminal === 'write' ? '输入已接收' : running === true ? '命令运行中' : '终端已启动';
}

