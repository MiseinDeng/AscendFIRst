import { isWorkspaceId } from '../../api/ids';
import type { Approval } from './approval';
import type { ConversationRow } from './chat';

type OperationRow = { role: 'operation'; id: string; content: Exclude<ConversationRow['content'], string> };
type ActivityRow = { role: 'activity'; id: string; turn_id: number };
type WorkspaceHeading = { role: 'workspace-operations'; id: string };
type WebFeedRow = ConversationRow | OperationRow | ActivityRow | WorkspaceHeading;

export function webFeed(
  rows: readonly ConversationRow[],
  approvals: readonly Approval[],
  approvalTurns: ReadonlyMap<string, number>,
  hasActivity: (turnId: number) => boolean,
): WebFeedRow[] {
  const latestReceipt = new Map<string, number>();
  const lastMessage = new Map<number, number>();
  const visibleTurns = new Set<number>();
  const handoffs = new Set<string>();
  for (const row of rows) {
    if (row.role === 'approval') {
      if (typeof row.content !== 'string' && isWorkspaceId(row.content.id)) latestReceipt.set(row.content.id, row.id);
      continue;
    }
    lastMessage.set(row.turn_id, row.id);
    if (row.role === 'user') visibleTurns.add(row.turn_id);
    if (isWorkspaceId(row.ticket_id)) handoffs.add(row.ticket_id);
  }

  const anchored = new Map<number, OperationRow[]>();
  const unplaced: OperationRow[] = [];
  function place(content: OperationRow['content'], turnId?: number) {
    const row: OperationRow = { role: 'operation', id: content.id, content };
    if (turnId === undefined || !visibleTurns.has(turnId)) {
      unplaced.push(row);
      return;
    }
    const group = anchored.get(turnId) ?? [];
    group.push(row);
    anchored.set(turnId, group);
  }

  // A receipt can be written after newer turns. Use its origin, keeping
  // the approval ID so the open disclosure survives a move or refresh.
  for (const row of rows) {
    if (row.role === 'approval' && typeof row.content !== 'string' && latestReceipt.get(row.content.id) === row.id) {
      place(row.content, row.turn_id);
    }
  }
  for (const approval of approvals) {
    if (latestReceipt.has(approval.id)) continue;
    const receipt = approval.receipt as { id?: unknown } | undefined;
    if (approval.kind === 'create_ticket' && approval.status === 'succeeded'
        && isWorkspaceId(receipt?.id) && handoffs.has(receipt.id)) continue;
    place(approval, approvalTurns.get(approval.id));
  }

  const entries: WebFeedRow[] = [];
  for (const row of rows) {
    if (row.role === 'approval') continue;
    entries.push(row);
    if (row.role === 'user' && hasActivity(row.turn_id)) {
      entries.push({ role: 'activity', id: 'tools-' + row.turn_id, turn_id: row.turn_id });
    }
    if (lastMessage.get(row.turn_id) === row.id) entries.push(...(anchored.get(row.turn_id) ?? []));
  }
  if (unplaced.length) entries.push({ role: 'workspace-operations', id: 'workspace-operations' }, ...unplaced);
  return entries;
}
