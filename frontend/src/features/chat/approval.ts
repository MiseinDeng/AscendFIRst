import type { TicketBudget } from '../evidence/ticket';
import { defaultWorkspaceLabel } from './webScope';

export interface ApprovalExecutionTarget {
  type: string;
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
  subject?: string;
  arguments?: Record<string, unknown>;
  params?: Record<string, unknown>;
  execution_target?: ApprovalExecutionTarget;
  target_preview?: { project_name?: string; target_name?: string; type?: string; host?: string };
  execution_stages?: ApprovalExecutionStage[];
  execution_budget?: TicketBudget & { deadline_at?: number };
  default_workspace?: boolean;
  command_not_started?: boolean;
  receipt?: unknown;
}

export function approvalLabel(kind: string) {
  const names: Record<string, string> = {
    workspace: '工作区操作',
    run_command: '运行命令', save_contract: '保存工程契约', create_ticket: '创建工单',
    steer_ticket: '追加工单引导', resume_ticket: '恢复工单', restart_ticket: '重启工单',
    pause_ticket: '暂停工单', stop_ticket: '停止工单', write_file: '写入文件',
    edit_file: '修改文件', read_file: '读取文件', list_files: '列出文件', search_files: '搜索文件',
    create_memory: '保存经验', update_memory: '修改经验', overwrite_user_memory: '覆盖经验',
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
    restore_memory: '恢复经验版本',
  };
  return names[operation] ?? '工作区操作';
}

export function approvalTitle(item: Approval) {
  const operation = (item.params ?? item.arguments)?.operation;
  return item.kind === 'workspace' && typeof operation === 'string'
    ? workspaceOperationLabel(operation) : approvalLabel(item.kind);
}

export function approvalSubject(item: Approval) {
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

export function webApprovalWorkspace(item: Approval) {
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

export function webApprovalState(item: Approval) {
  return webCommandNotStarted(item) ? '命令未启动' : approvalState(item.status);
}

