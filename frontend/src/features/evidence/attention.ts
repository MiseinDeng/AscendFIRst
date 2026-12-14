import { isWorkspaceId } from '../../api/ids';
import { sha256Pattern } from './download';

export interface AttentionItem {
  attention_id?: string;
  id?: string;
  digest?: string;
  owner_ticket_id?: string | null;
  parent_job_id?: string | null;
  opened_event_id?: number;
  round?: number | null;
  mandate_version?: number | null;
  is_current?: boolean;
  is_pending?: boolean;
  status?: string;
  reason?: string;
  actions?: string[];
  decision?: string;
  assignment_id?: string;
  research_assignment_id?: string;
}

export const attentionActionLabels: Record<string, string> = { approve: '批准', reject: '拒绝' };

export function attentionRequest(item: AttentionItem, decision: string) {
  const id = item.attention_id ?? item.id;
  if (!isWorkspaceId(id) || (decision !== 'approve' && decision !== 'reject') || !item.digest
    || !sha256Pattern.test(item.digest) || item.is_pending === false || item.is_current === false
    || (item.status && item.status !== 'pending')) return null;
  return { path: `/approvals/${id}/${decision}`, body: { expected_digest: item.digest } };
}
