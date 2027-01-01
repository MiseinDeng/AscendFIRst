import { orderedTasks, taskProgress, workState, type Task } from '../chat/activity';
import { workApprovalTicket, type Approval } from '../chat/approval';
import type { RegisteredProject } from '../intake/intake';
import { isWorkspaceId } from '../../api/ids';

export interface ProjectGroup {
  id: string;
  name: string;
  project?: RegisteredProject;
  rows: ReturnType<typeof projectTicket>[];
}

function projectTicket(task: Task, approval?: string) {
  const state = workState(task);
  const live = state === 'running';
  const needsAction = !!approval || (task.attention_count ?? 0) > 0;
  const title = task.goal?.trim() || task.title?.trim() || task.id;
  const icon = approval ? 'shield' : state === 'blocked' || state === 'failed' ? 'alert'
    : state === 'waiting' || state === 'queued' ? 'clock'
    : state === 'paused' || state === 'stopped' ? 'hold' : state === 'delivered' ? 'box'
    : state === 'completed' ? 'ok' : 'doc';
  return {
    id: task.id, state, title, live, icon, needsAction, approval,
    keep: needsAction || live || state === 'queued' || state === 'waiting' || state === 'blocked',
    subtitle: approval ? '待审批' : taskProgress(task).replace(/^运行中 · /, ''),
  } as const;
}

export function groupProjects(projects: RegisteredProject[], tasks: Task[], pending: Approval[]) {
  const groups = new Map<string, ProjectGroup>();
  const byId = new Map(projects.map(p => [p.id, p]));
  const approvals = new Map<string, string>();
  for (const item of pending) {
    const owner = workApprovalTicket(item);
    if (owner && item.status === 'pending' && isWorkspaceId(item.id) && !approvals.has(owner))
      approvals.set(owner, item.id);
  }
  function group(id: string) {
    const current = groups.get(id);
    if (current) return current;
    const project = byId.get(id);
    const name = project?.name || (id ? '工程 ' + id.slice(0, 6) : '未关联工程');
    const entry: ProjectGroup = { id, name, project, rows: [] };
    groups.set(id, entry);
    return entry;
  }
  // Keep a stable place for each ticket while its phase and counts change.
  // Project metadata can arrive later, or be archived after a ticket is created.
  for (const task of orderedTasks(tasks)) {
    group(task.project_id || '').rows.push(projectTicket(task, approvals.get(task.id)));
  }
  for (const project of projects) {
    if (isWorkspaceId(project.id) && !project.archived) group(project.id);
  }
  return Array.from(groups.values());
}

export function groupPreview(rows: ProjectGroup['rows'], selected?: string, expanded = false) {
  if (expanded) return rows;
  return rows.filter((row, i) => i < 4 || row.keep || row.id === selected);
}

export interface SearchPoint {
  query: string;
  href: string;
  ticketId: string;
  offset: number;
  scrollTop: number;
}
