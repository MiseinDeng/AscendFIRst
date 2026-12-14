import { taskId, type Activity, type Task } from '../features/chat/activity';
import { desktop } from './desktop';

interface Notice {
  body: string;
  tone: 'success' | 'warn' | 'error';
  anchor: string;
}

const outcomes: ReadonlyMap<string, Notice> = new Map([
  ['delivered', { body: '工单已冻结交付', tone: 'success', anchor: 'task-delivery' }],
  ['completed', { body: '工单已完成', tone: 'success', anchor: 'task-status' }],
  ['failed', { body: '工单失败', tone: 'error', anchor: 'task-status' }],
  ['blocked', { body: '工单等待处理阻塞项', tone: 'warn', anchor: 'task-status' }],
]);

interface Snapshot {
  workspaceId: string;
  tasks: Map<string, Task>;
  approvals: Set<string>;
}

export class DesktopNotifications {
  private previous?: Snapshot;

  observe(workspaceId: string, activity: Activity) {
    if (!desktop.available) return;
    const before = this.previous?.workspaceId === workspaceId ? this.previous : undefined;
    const tasks = new Map(activity.tasks.filter(task => taskId(task.id)).map(task => [task.id, task]));
    const pending = activity.approvals.filter(action => action.status === 'pending' && taskId(action.id));
    this.previous = { workspaceId, tasks, approvals: new Set(pending.map(action => action.id)) };
    if (!before || (!document.hidden && document.hasFocus())) return;

    const notify = (id: string, notice: Notice) => {
      const task = tasks.get(id);
      const title = task?.title || task?.goal || id;
      void desktop.invoke('desktop_notify', { title, taskId: id, tab: 'overview', ...notice }).catch(() => {});
    };
    const announced = new Set<string>();
    for (const action of pending) {
      const ticket = action.arguments?.ticket_id;
      if (!taskId(ticket) || !tasks.has(ticket) || announced.has(ticket) || before.approvals.has(action.id)) continue;
      notify(ticket, { body: '工单有待审批动作', tone: 'warn', anchor: 'task-attention' });
      announced.add(ticket);
    }
    for (const [id, task] of tasks) {
      if (announced.has(id) || before.tasks.get(id)?.status === task.status) continue;
      const notice = outcomes.get(task.status);
      if (notice) notify(id, notice);
    }
  }
}
