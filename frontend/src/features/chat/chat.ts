import { computed, ref } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { request, WorkspaceError, type Connection } from '../../api/workspace';
import type { ProgressProjection } from '../evidence/evidence';

const phases = {
  queued: '等待工作通道', projecting: '正在整理关联证据', thinking: '正在生成答复',
  completed: '处理完成', interrupted: '处理已中断',
};
export type Phase = keyof typeof phases;
export const phaseLabel = (phase: Phase) => phases[phase];

export interface Target {
  kind: 'project' | 'ticket' | 'continuous_job';
  id: string;
  title?: string;
}

export type ComposerBinding = Target | { kind: 'workspace_environment' };

export interface EvidenceRef {
  kind?: string;
  ticket_id?: string;
  label?: string;
  href?: string;
  sha256?: string;
  tab?: string;
  anchor?: string;
  previous_value?: number;
  candidate_value?: number;
}

export interface TicketSnapshot extends ProgressProjection {
  ticket_id: string;
  title?: string;
  status?: string;
  acceptance_state?: string;
  champion_candidate_id?: string;
  best_kernel_us?: number;
  best_e2e_us?: number;
  has_delivery?: boolean;
}

export interface ReadCard {
  type: string;
  title?: string;
  tickets?: TicketSnapshot[];
  needs_attention?: TicketSnapshot[];
  newly_finished?: TicketSnapshot[];
  active?: TicketSnapshot[];
  decision?: string;
  revision?: number;
  status?: 'active' | 'superseded' | 'retracted';
  steer_planner?: boolean;
  entity_refs?: Target[];
  sync_amendment_targets?: TicketSnapshot[];
  evidence_refs?: EvidenceRef[];
  comparability?: { status: string; unknown_fields?: string[] };
  timing_summaries?: { pair_count?: number; median_reduction_percent?: number }[];
  diagnoses?: { diagnosis?: { summary?: string; action?: string; status?: string } }[];
}

interface MessageDetails {
  source?: string | null;
  card?: ReadCard;
  choices?: Target[];
  operation_choices?: Target[];
  kind?: string;
  milestone_kind?: string;
  owner_ticket_id?: string;
  parent_job_id?: string;
  attention_id?: string;
  source_event_id?: number;
  evidence_refs?: EvidenceRef[];
  focus?: { ticket_id?: string };
  folded_into_episode_id?: string;
  decision_id?: number;
}

export interface Message extends MessageDetails {
  id: number;
  topic_id: number;
  turn_id: number;
  scope_key?: string;
  role: 'user' | 'assistant';
  status: string;
  text: string;
  updated_at: string;
  referenced_tickets?: { id: string; title?: string }[];
  metadata?: MessageDetails;
}

export const visibleMessageText = (message: Message) => message.text;

export interface ConversationRow {
  id: number;
  turn_id: number;
  role: 'user' | 'assistant' | 'approval';
  content: string | { id: string; kind: string; status: string; digest?: string;
    default_workspace?: boolean; command_not_started?: boolean };
  created_at: string;
  ticket_id?: string;
  meta?: { origin?: string; workspace?: { active_project_id?: string | null; active_project_name?: string; default_workspace?: boolean } };
}

export interface Turn {
  waiting_ticket_id?: string;
  stopping?: boolean;
  id: number;
  status: string;
  epoch: number;
  client_key?: string;
  created_at?: string;
}

export interface ToolCount { name: string; succeeded: number; failed: number }
interface ActiveTool { turn_id: number; name: string }
export interface ChatPage {
  messages: ConversationRow[];
  epoch: number;
  has_more: boolean;
  turn: Turn | null;
  active_turn?: Turn | null;
  activity?: { turn_id: number; tools: ToolCount[] }[];
  active_tool?: ActiveTool | null;
  pending_approvals?: { id: string; turn_id: number }[];
}

export interface ChatReceipt {
  turn_id: number;
  status: string;
  turn?: Turn;
}

interface DraftSubmission { message: string; model_id?: string; project_id?: string | null }

export function useChat(includeActivity = false) {
  const activityQuery = includeActivity ? '&activity=1' : '';
  const toolRuns = ref(new Map<number, ToolCount[]>());
  const approvalTurns = ref(new Map<string, number>());
  const activeTool = ref<ActiveTool | null>(null);
  const rows = ref<ConversationRow[]>([]);
  const epoch = ref(0);
  const latest = ref<Turn | null>(null);
  const activeTurn = ref<Turn | null>(null);
  const history = ref(false);
  const inFlight = computed(() => !!activeTurn.value || ['queued', 'pending', 'running'].includes(latest.value?.status ?? ''));
  let workspace = '';
  let generation = 0;
  // A failed submission in A must keep its idempotency key while a draft in B is sent.
  const retries = new Map<string, { fingerprint: string; key: string }>();

  const ordered = computed(() => rows.value.flatMap(row => {
    if ((row.role !== 'user' && row.role !== 'assistant') || typeof row.content !== 'string') return [];
    return [{ id: row.id, turn_id: row.turn_id, role: row.role, text: row.content,
      ticketId: row.role === 'assistant' && isWorkspaceId(row.ticket_id) ? row.ticket_id : undefined,
      forwarded: row.meta?.origin === 'forwarded' }];
  }));

  const handoffsByMessage = computed(() => {
    const sourceByTurn = new Map(ordered.value.filter(row => row.role === 'user').map(row => [row.turn_id, row.id]));
    const grouped = new Map<number, { id: number; turn_id: number; text: string; ticketId: string }[]>();
    for (const row of ordered.value) {
      if (!row.ticketId) continue;
      const anchor = sourceByTurn.get(row.turn_id) ?? row.id;
      const handoff = { ...row, ticketId: row.ticketId };
      const entries = grouped.get(anchor);
      if (entries) entries.push(handoff);
      else grouped.set(anchor, [handoff]);
    }
    return grouped;
  });

  function apply(page: ChatPage, direction: 'load' | 'after' | 'before') {
    const changed = epoch.value !== page.epoch;
    if (changed && direction !== 'load') return false;
    if (changed) retries.clear();
    epoch.value = page.epoch;
    const existing = direction === 'load' ? [] : rows.value;
    const combined = new Map(existing.map(row => [row.id, row]));
    for (const row of page.messages) {
      if (Number.isSafeInteger(row.id) && row.id > 0) combined.set(row.id, row);
    }
    rows.value = [...combined.values()].sort((a, b) => a.id - b.id);
    if (includeActivity) {
      if (direction === 'load') toolRuns.value.clear();
      for (const item of page.activity ?? []) {
        // The snapshot is cumulative. Repeated SSE reads must never increment counts.
        if (direction !== 'before' || !toolRuns.value.has(item.turn_id))
          toolRuns.value.set(item.turn_id, item.tools);
      }
      if (direction !== 'before') {
        activeTool.value = page.active_tool?.turn_id === page.active_turn?.id ? page.active_tool ?? null : null;
        approvalTurns.value = new Map((page.pending_approvals ?? []).map(item => [item.id, item.turn_id]));
      }
    }
    if (direction !== 'after') history.value = page.has_more;
    if (direction !== 'before') {
      latest.value = page.turn;
      activeTurn.value = page.active_turn === undefined
        ? (page.turn?.status === 'running' ? page.turn : null) : page.active_turn;
    }
    return true;
  }

  async function load(connection: Connection) {
    const current = ++generation;
    const page = await request<ChatPage>('/chat/messages?limit=50' + activityQuery, connection);
    if (current !== generation) return;
    const sameHistory = workspace === connection.id && epoch.value === page.epoch;
    if (!sameHistory) retries.clear();
    workspace = connection.id;
    // A fresh snapshot on reconnect may overlap pages the user already read.
    // Keep the prefix only when the returned range proves there is no gap.
    const keep = sameHistory && page.has_more && rows.value.some(row => row.id === page.messages[0]?.id);
    apply(page, keep ? 'after' : 'load');
  }

  async function changes(connection: Connection) {
    const current = generation;
    for (;;) {
      const after = rows.value.at(-1)?.id ?? 0;
      const page = await request<ChatPage>(`/chat/messages?after=${after}&limit=100` + activityQuery, connection);
      if (current !== generation) return;
      if (!apply(page, 'after')) return load(connection);
      if (!page.has_more || (rows.value.at(-1)?.id ?? 0) <= after) return;
    }
  }

  async function older(connection: Connection) {
    const before = rows.value[0]?.id;
    const current = generation;
    if (before === undefined || !history.value) return;
    const page = await request<ChatPage>(`/chat/messages?before=${before}&limit=50` + activityQuery, connection);
    if (current !== generation) return;
    if (!apply(page, 'before')) await load(connection);
  }

  async function send(connection: Connection, input: DraftSubmission) {
    const fingerprint = JSON.stringify([connection.id, epoch.value, input]);
    const scope = input.project_id ?? '';
    const previous = retries.get(scope);
    const pending = previous?.fingerprint === fingerprint ? previous : { fingerprint, key: crypto.randomUUID() };
    retries.set(scope, pending);
    try {
      const result = await request<ChatReceipt>('/chat/messages', connection,
        { ...input, client_turn_id: pending.key });
      if (retries.get(scope) !== pending) return result;
      retries.delete(scope);
      const turn = result.turn;
      if (turn && turn.epoch === epoch.value && (!latest.value || turn.id >= latest.value.id)) latest.value = turn;
      return result;
    } catch (error) {
      if (retries.get(scope) === pending && error instanceof WorkspaceError && error.status >= 400 && error.status < 500
          && ![408, 429].includes(error.status)) retries.delete(scope);
      throw error;
    }
  }

  function clear() {
    generation += 1;
    toolRuns.value.clear();
    approvalTurns.value.clear();
    activeTool.value = null;
    rows.value = [];
    latest.value = null;
    activeTurn.value = null;
    history.value = false;
  }

  return { rows: computed(() => rows.value), ordered, handoffsByMessage, epoch, latest, activeTurn, history, inFlight,
    toolRuns, activeTool, approvalTurns, load, changes, older, send, clear };
}
