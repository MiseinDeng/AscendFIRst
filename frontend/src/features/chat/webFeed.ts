import { isWorkspaceId } from '../../api/ids';
import { isWorkApproval, terminalOperation, type Approval } from './approval';
import type { ConversationRow, FileEdit, TurnTrace } from './chat';

type OperationRow = { role: 'operation'; id: string; content: Exclude<ConversationRow['content'], string> };
export type TraceReceipt = {
  kind: 'receipt'; id: number; record: OperationRow['content']; detail?: Approval;
};
type ActivityRow = {
  role: 'activity'; id: string; turn_id: number; receipts?: Map<number, TraceReceipt[]>;
};
type PreviewRow = { role: 'preview'; id: string; turn_id: number };
type WorkspaceHeading = { role: 'workspace-operations'; id: string };
type EditsRow = { role: 'edits'; id: string; changes: FileEdit[] };
type WebFeedRow = ConversationRow | OperationRow | ActivityRow | WorkspaceHeading | PreviewRow | EditsRow;

export function webFeed(
  rows: readonly ConversationRow[],
  approvals: readonly Approval[],
  approvalTurns: ReadonlyMap<string, number>,
  hasActivity: (turnId: number) => boolean,
  previewTurn?: number,
  thinkingTurn?: number,
  edits?: ReadonlyMap<number, FileEdit[]>,
  traces?: ReadonlyMap<number, TurnTrace>,
): WebFeedRow[] {
  const received = new Map(approvals.map(item => [item.id, item]));
  const latestReceipt = new Map<string, number>();
  const lastMessage = new Map<number, number>();
  const visibleTurns = new Set<number>();
  const handoffs = new Set<string>();
  const workApprovals = new Set(approvals.filter(isWorkApproval).map(item => item.id));
  for (const row of rows) {
    if (row.role === 'approval') {
      if (typeof row.content !== 'string' && isWorkspaceId(row.content.id)
          && !workApprovals.has(row.content.id) && !isWorkApproval(row.content)) latestReceipt.set(row.content.id, row.id);
      continue;
    }
    // A later background notice can share a turn without being part of its reply.
    if (row.meta?.kind !== 'notice') lastMessage.set(row.turn_id, row.id);
    if (row.role === 'user') visibleTurns.add(row.turn_id);
    if (isWorkspaceId(row.ticket_id)) handoffs.add(row.ticket_id);
  }

  const anchored = new Map<number, OperationRow[]>();
  const receipts = new Map<number, Map<number, TraceReceipt[]>>();
  const unplaced: OperationRow[] = [];
  function place(content: OperationRow['content'], turnId?: number) {
    const detail = received.get(content.id);
    const current = detail ?? content;
    if (turnId !== undefined && current.kind === 'write_file' && current.status === 'succeeded'
        && lastMessage.has(turnId) && edits?.get(turnId)?.some(edit =>
          edit.id === content.id || edit.action_ids?.includes(content.id))) return;
    const row: OperationRow = { role: 'operation', id: content.id, content };
    if (turnId === undefined || !visibleTurns.has(turnId)) {
      unplaced.push(row);
      return;
    }
    // Only a persisted receipt has a position in the tool stream. A pending
    // decision or an uncertain result must never disappear behind a disclosure.
    const seq = latestReceipt.get(content.id);
    if (seq && traces && hasActivity(turnId) && ['succeeded', 'expired', 'rejected'].includes(current.status)
        && !terminalOperation(current) && (!detail || (detail.kind === content.kind &&
          (!content.digest || detail.digest === content.digest) &&
          (detail.status === content.status || ['pending', 'running'].includes(content.status))))) {
      const group = traces.get(turnId)?.groups.find(g => g.steps.length && g.after < seq && (!g.through || seq < g.through));
      if (group) {
        const byGroup = receipts.get(turnId) ?? new Map<number, TraceReceipt[]>();
        const lines = byGroup.get(group.after) ?? [];
        lines.push({ kind: 'receipt', id: seq, record: content, detail });
        byGroup.set(group.after, lines);
        receipts.set(turnId, byGroup);
        return;
      }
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
    if (workApprovals.has(approval.id) || latestReceipt.has(approval.id)) continue;
    const receipt = approval.receipt as { id?: unknown } | undefined;
    if (approval.kind === 'create_ticket' && approval.status === 'succeeded'
        && isWorkspaceId(receipt?.id) && handoffs.has(receipt.id)) continue;
    place(approval, approvalTurns.get(approval.id));
  }

  const entries: WebFeedRow[] = [];
  const placed = new Set<number>();
  for (const row of rows) {
    if (row.role === 'approval') continue;
    const process = hasActivity(row.turn_id);
    if (row.role === 'user') entries.push(row);
    // A page can begin midway through a turn. Keep its process available
    // until the user loads the preceding messages and the original prompt.
    if (process && !placed.has(row.turn_id) && row.meta?.kind !== 'notice') {
      placed.add(row.turn_id);
      entries.push({ role: 'activity', id: 'tools-' + row.turn_id, turn_id: row.turn_id, receipts: receipts.get(row.turn_id) });
    }
    if (row.role === 'assistant' && (!process || row.phase !== 'commentary' || row.meta?.kind || row.ticket_id))
      entries.push(row);
    if (lastMessage.get(row.turn_id) === row.id) {
      if (previewTurn === row.turn_id) entries.push({ role: 'preview', id: 'preview-' + row.turn_id, turn_id: row.turn_id });
      const changes = edits?.get(row.turn_id);
      if (changes?.length) entries.push({ role: 'edits', id: 'edits-' + row.turn_id, changes });
      entries.push(...(anchored.get(row.turn_id) ?? []));
    }
  }
  if (thinkingTurn !== undefined && !placed.has(thinkingTurn) && hasActivity(thinkingTurn))
    entries.push({ role: 'activity', id: 'tools-' + thinkingTurn, turn_id: thinkingTurn });
  if (previewTurn !== undefined && !lastMessage.has(previewTurn))
    entries.push({ role: 'preview', id: 'preview-' + previewTurn, turn_id: previewTurn });
  if (unplaced.length) entries.push({ role: 'workspace-operations', id: 'workspace-operations' }, ...unplaced);
  return entries;
}
