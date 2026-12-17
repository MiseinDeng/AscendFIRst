import type { InjectionKey } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import type { WorkspaceEvent } from '../../api/workspace';
import type { TicketDetail, TicketWorkItem } from './ticket';

export interface AssignmentUpdate {
  ticket: string;
  id: string;
  role: TicketWorkItem['role'];
  activity: TicketWorkItem['activity'];
  timestamp?: string;
}

type Listener = (update: AssignmentUpdate) => void;
export const workUpdates: InjectionKey<(listener: Listener) => () => void> = Symbol('work.activity');

// Share the authenticated event stream. Do not retain a history of transient
// actions or invalidate every ticket when one worker changes its current tool.
export function workActivityFeed() {
  const listeners = new Set<Listener>();
  function subscribe(listener: Listener) {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  }
  function accept(event: WorkspaceEvent) {
    const { ticket_id: ticket, payload } = event;
    if (!listeners.size || event.type !== 'work.activity' || !isWorkspaceId(ticket)) return;
    const { work_id: id, role, active, text, since } = payload;
    if (!isWorkspaceId(id) || (role !== 'planner' && role !== 'coder') || typeof active !== 'boolean') return;
    if (active && (typeof text !== 'string' || !text.trim())) return;
    const activity = active ? { text: String(text).trim(), since: typeof since === 'string' ? since : undefined } : undefined;
    const timestamp = event.timestamp;
    for (const listener of listeners) listener({ ticket, id, role, activity, ...(timestamp && { timestamp }) });
  }
  return { subscribe, accept };
}

// Membership and totals belong to the server snapshot. A tool transition can
// update a known row immediately without modifying those totals or its brief.
export function applyWorkActivity(task: TicketDetail | undefined, update: AssignmentUpdate) {
  if (task?.id !== update.ticket || task.status !== 'running') return false;
  const row = task.work_items?.find(item => item.id === update.id && item.role === update.role);
  if (row?.status !== 'running') return false;
  const since = update.activity?.since ?? update.timestamp;
  if (since && row.activity?.since && Date.parse(since) < Date.parse(row.activity.since)) return true;
  row.activity = update.activity;
  return true;
}
