import { computed, ref } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { request, WorkspaceError, type Connection } from '../../api/workspace';
import type { ProgressProjection } from '../evidence/evidence';
import type { ModelEfforts, RoleModels } from './composerModels';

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
  phase?: 'commentary' | 'final';
  content: string | { id: string; kind: string; status: string; digest?: string;
    default_workspace?: boolean; command_not_started?: boolean; workspace_op?: string; policy_changed?: boolean;
    terminal_op?: 'start' | 'write'; running?: boolean; exit_code?: number | null };
  created_at: string;
  ticket_id?: string;
  meta?: { origin?: string; kind?: string; question_id?: string; notice_ticket_id?: string; steer_from?: number;
    workspace?: { active_project_id?: string | null; active_project_name?: string; default_workspace?: boolean;
      answer_to?: { id: string; question: string; ticket_id?: string } } };
}

export interface Turn {
  stream_id?: string;
  thinking_stream_id?: string;
  stream_phase?: 'commentary' | 'final';
  waiting_ticket_id?: string;
  stopping?: boolean;
  steering?: boolean;
  id: number;
  status: string;
  epoch: number;
  client_key?: string;
  created_at?: string;
}

export interface QueuedMessage {
  id: number;
  message: string;
  project_id: string | null;
  project_name?: string | null;
  can_steer: boolean;
  steering: boolean;
}
export interface ToolCount { name: string; succeeded: number; failed: number }
export interface FileEdit {
  id: string; turn_id: number; path: string; kind: 'created' | 'modified' | 'unchanged';
  added?: number; removed?: number; sha256?: string; action_ids?: string[];
}
export interface TraceGroup {
  after: number; through?: number; last_id: number;
  steps: (ToolCount & { target?: string })[]; thoughts: number;
}
export interface TurnTrace { turn_id: number; groups: TraceGroup[]; stopped?: boolean }
export type TraceItem = (Omit<ToolStep, 'status'> & { kind: 'tool'; elapsed_ms?: number; edit_id?: string;
  status: ToolStep['status'] | 'cancelled' | 'not_started' })
  | { kind: 'thought'; id: number; text: string };
export interface TracePage { epoch: number; turn_id: number; items: TraceItem[]; more: boolean }
export interface ActiveTool { turn_id: number; name: string; target?: string }
export interface ToolStep { id: number; name: string; target?: string; status: 'succeeded' | 'failed' }
export interface ToolTimeline { turn_id: number; steps: ToolStep[]; omitted?: number; failed?: number }
export interface ThinkingTimeline { turn_id: number; items: { id: number; text: string }[]; omitted?: number }
export interface ChatPage {
  messages: ConversationRow[];
  epoch: number;
  has_more: boolean;
  turn: Turn | null;
  active_turn?: Turn | null;
  queue?: QueuedMessage[];
  activity?: { turn_id: number; tools: ToolCount[] }[];
  active_tool?: ActiveTool | null;
  timeline?: ToolTimeline[];
  traces?: TurnTrace[];
  file_edits?: FileEdit[];
  thinking?: ThinkingTimeline[];
  active_step?: ActiveTool | null;
  pending_approvals?: { id: string; turn_id: number }[];
}

export interface ChatReceipt {
  turn_id: number;
  status: string;
  turn?: Turn;
}

interface DraftSubmission {
  message: string;
  model_id?: string;
  project_id?: string | null;
  question_id?: string;
  role_models?: RoleModels;
  model_efforts?: ModelEfforts;
}

function mergeThinking(previous: ThinkingTimeline, incoming: ThinkingTimeline, older: boolean): ThinkingTimeline {
  if (!older && !incoming.omitted) return incoming;
  const snapshots = older ? [incoming, previous] : [previous, incoming];
  const byId = new Map(snapshots.flatMap(snapshot => snapshot.items.map(item => [item.id, item] as const)));
  const newest = [...byId.values()].sort((a, b) => b.id - a.id);
  const items: ThinkingTimeline['items'] = [];
  // Cache at most the same per-turn count and page text budget used by the server.
  let remaining = 256 * 1024;
  for (const item of newest.slice(0, 32)) {
    if (item.text.length > remaining) break;
    items.push(item);
    remaining -= item.text.length;
  }
  const total = Math.max(...snapshots.map(snapshot => snapshot.items.length + (snapshot.omitted ?? 0)));
  const omitted = total - items.length;
  return { turn_id: incoming.turn_id, items: items.reverse(),
    ...(omitted > 0 || previous.omitted !== undefined || incoming.omitted !== undefined ? { omitted: Math.max(0, omitted) } : {}) };
}

export function useChat(includeActivity = false, includeQueue = false, includeThinking = false, compactTrace = false) {
  const activityQuery = includeActivity ? '&activity=1' + (includeThinking ? '&thinking=1' : '')
    + (compactTrace ? '&trace=summary' : '') : '';
  const traces = ref(new Map<number, TurnTrace>());
  const onDemand = ref(false);
  const toolRuns = ref(new Map<number, ToolCount[]>());
  const timelines = ref(new Map<number, ToolTimeline>());
  const edits = ref(new Map<number, FileEdit[]>());
  const thinking = ref(new Map<number, ThinkingTimeline>());
  const approvalTurns = ref(new Map<string, number>());
  const activeTool = ref<ActiveTool | null>(null);
  const rows = ref<ConversationRow[]>([]);
  const epoch = ref(0);
  const latest = ref<Turn | null>(null);
  const activeTurn = ref<Turn | null>(null);
  const queue = ref<QueuedMessage[]>([]);
  const history = ref(false);
  const inFlight = computed(() => !!activeTurn.value || !!queue.value.length ||
    ['queued', 'pending', 'running'].includes(latest.value?.status ?? ''));
  let workspace = '';
  let generation = 0;
  // A failed submission in A must keep its idempotency key while a draft in B is sent.
  const retries = new Map<string, { fingerprint: string; key: string }>();

  // The server can store the handoff receipt and the model's identical reply
  // as two messages. Keep both for pagination, render the linked receipt once.
  const displayRows = computed(() => {
    const receipts = new Map<number, Set<string>>();
    return rows.value.filter(row => {
      if (row.role !== 'assistant' || typeof row.content !== 'string' || row.meta?.kind) return true;
      const text = row.content.trim();
      const seen = receipts.get(row.turn_id);
      if (!isWorkspaceId(row.ticket_id)) return !seen?.has(text);
      if (seen) seen.add(text);
      else receipts.set(row.turn_id, new Set([text]));
      return true;
    });
  });
  const ordered = computed(() => displayRows.value.flatMap(row => {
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
    // Most tool updates contain no new message. Keep the existing rows and
    // their derived Markdown and commentary intact while the live line changes.
    if (direction === 'load' || page.messages.length) {
      const existing = direction === 'load' ? [] : rows.value;
      const combined = new Map(existing.map(row => [row.id, row]));
      for (const row of page.messages) {
        if (Number.isSafeInteger(row.id) && row.id > 0) combined.set(row.id, row);
      }
      rows.value = [...combined.values()].sort((a, b) => a.id - b.id);
    }
    if (includeActivity) {
      if (direction === 'load') {
        toolRuns.value.clear();
        timelines.value.clear();
        traces.value.clear();
        onDemand.value = Array.isArray(page.traces);
        edits.value.clear();
      }
      for (const trace of page.traces ?? []) {
        if (direction !== 'before' || !traces.value.has(trace.turn_id))
          traces.value.set(trace.turn_id, trace);
      }
      const byTurn = new Map<number, FileEdit[]>();
      for (const item of page.file_edits ?? []) {
        if (!isWorkspaceId(item.id) || !Number.isSafeInteger(item.turn_id)) continue;
        const group = byTurn.get(item.turn_id) ?? [];
        group.push(item);
        byTurn.set(item.turn_id, group);
      }
      for (const [turn, changes] of byTurn) {
        if (direction !== 'before' || !edits.value.has(turn)) edits.value.set(turn, changes);
      }
      for (const item of page.activity ?? []) {
        // An empty ordered projection is authoritative too. An operation
        // with its own approval card must not reappear via the legacy totals.
        if (direction === 'before' && (toolRuns.value.has(item.turn_id) || timelines.value.has(item.turn_id))) continue;
        if (page.timeline !== undefined) {
          toolRuns.value.delete(item.turn_id);
          timelines.value.delete(item.turn_id);
        } else {
          toolRuns.value.set(item.turn_id, item.tools);
        }
      }
      for (const item of page.timeline ?? []) {
        if (direction !== 'before' || !timelines.value.has(item.turn_id))
          timelines.value.set(item.turn_id, item);
      }
      if (includeThinking) {
        if (direction === 'load') thinking.value.clear();
        for (const item of page.thinking ?? []) {
          // Different pages can spend their shared text budget on other turns.
          // An incomplete snapshot should not erase thoughts already received.
          const previous = thinking.value.get(item.turn_id);
          thinking.value.set(item.turn_id, previous ? mergeThinking(previous, item, direction === 'before') : item);
        }
      }
      if (direction !== 'before') {
        const running = page.active_step === undefined ? page.active_tool : page.active_step;
        activeTool.value = running && running.turn_id === page.active_turn?.id ? running : null;
        if (changed) approvalTurns.value.clear();
        // Once the approval is claimed it disappears from pending_approvals.
        // Keep its origin until the persisted receipt arrives, possibly after a later turn.
        for (const item of page.pending_approvals ?? []) approvalTurns.value.set(item.id, item.turn_id);
      }
    }
    if (direction !== 'after') history.value = page.has_more;
    if (direction !== 'before') {
      // Withdrawing the newest pending turn can legitimately move the tail back.
      if (page.queue !== undefined || direction === 'load' || !latest.value ||
          (page.turn && page.turn.id >= latest.value.id)) latest.value = page.turn;
      queue.value = includeQueue ? page.queue ?? [] : [];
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

  async function resume(connection: Connection) {
    if (workspace !== connection.id) return load(connection);
    // Invalidate reads against the old connection and recover the full gap from
    // the message cursor. A chat epoch change triggers a fresh page in changes().
    generation++;
    await changes(connection);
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
    const planner = input.role_models?.planner || undefined;
    const coder = input.role_models?.coder || undefined;
    const levels: ModelEfforts = {};
    if (input.model_id && input.model_efforts?.main) levels.main = input.model_efforts.main;
    if (planner && input.model_efforts?.planner) levels.planner = input.model_efforts.planner;
    if (coder && input.model_efforts?.coder) levels.coder = input.model_efforts.coder;
    const submission: DraftSubmission = {
      message: input.message,
      model_id: input.model_id,
      project_id: input.project_id,
      question_id: input.question_id,
      ...(planner || coder ? { role_models: { planner, coder } } : {}),
      ...(Object.keys(levels).length ? { model_efforts: levels } : {}),
    };
    const fingerprint = JSON.stringify([connection.id, epoch.value, submission]);
    const scope = input.question_id ? 'question:' + input.question_id : input.project_id ?? '';
    const previous = retries.get(scope);
    const pending = previous?.fingerprint === fingerprint ? previous : { fingerprint, key: crypto.randomUUID() };
    retries.set(scope, pending);
    try {
      const result = await request<ChatReceipt>('/chat/messages', connection,
        { ...submission, client_turn_id: pending.key });
      if (retries.get(scope) !== pending) return result;
      retries.delete(scope);
      const turn = result.turn;
      if (turn && turn.epoch === epoch.value && (!latest.value || turn.id > latest.value.id)) latest.value = turn;
      return result;
    } catch (error) {
      if (retries.get(scope) === pending && error instanceof WorkspaceError && error.status >= 400 && error.status < 500
          && ![408, 429].includes(error.status)) retries.delete(scope);
      throw error;
    }
  }

  function clear() {
    generation += 1;
    traces.value.clear();
    onDemand.value = false;
    toolRuns.value.clear();
    timelines.value.clear();
    edits.value.clear();
    thinking.value.clear();
    approvalTurns.value.clear();
    activeTool.value = null;
    rows.value = [];
    latest.value = null;
    activeTurn.value = null;
    queue.value = [];
    history.value = false;
    workspace = '';
    retries.clear();
  }

  return { rows: displayRows, ordered, handoffsByMessage, epoch, latest, activeTurn, queue, history, inFlight,
    toolRuns, timelines, traces, onDemand, edits, thinking, activeTool, approvalTurns, load, resume, changes, older, send, clear };
}
