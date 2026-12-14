import { computed, ref, type Ref } from 'vue';
import { request, type Connection } from '../../api/workspace';
import type { Message, Target } from '../chat/chat';

export type Citation = { kind: 'message'; message_id: number }
  | { kind: 'episode'; episode_id: string }
  | { kind: 'episode_chunk'; ref_id: string };

export interface ComposerCitation {
  label: string;
  reference?: Citation;
  text?: string;
}

interface DecisionFields {
  title: string;
  decision: string;
  entity_refs: Target[];
  steer_planner: boolean;
}

interface EpisodeDraft extends DecisionFields {
  id: number;
  revision: number;
  covered_through_message_id: number | null;
}

export interface Episode {
  id: string;
  topic_id: number;
  scope_key: string;
  title: string;
  anchor_message_id: number | null;
  last_message_id: number | null;
  status: 'active' | 'concluded' | 'archived_without_conclusion';
  updated_at: string;
  revision: number;
  message_count: number;
  has_draft: boolean;
  draft?: EpisodeDraft | null;
  chunks?: { message_count: number }[];
  entity_refs: Target[];
}

export interface Decision extends DecisionFields {
  id: number;
  revision: number;
  status: 'active' | 'superseded' | 'retracted';
  episode_id: string | null;
  topic_id: number;
  card_message_id: number | null;
  supersedes_id: number | null;
}

export interface EpisodeChange {
  episode?: Episode;
  decision?: Decision;
  message?: Message | null;
  folded_message_ids?: number[];
}

export interface FoldSelection {
  start: number;
  end?: number;
  count: number;
  eligible: boolean;
}

export const episodeStatus = {
  active: '讨论中', concluded: '已发布结论', archived_without_conclusion: '已归档',
};

export const decisionStatus = { active: '生效中', superseded: '已被替代', retracted: '已撤回' };

export const foldedEpisodeId = (message: Message) => message.folded_into_episode_id ?? message.metadata?.folded_into_episode_id;
export const messageDecisionId = (message: Message) => message.decision_id ?? message.metadata?.decision_id;
export const canFold = (message: Message) => message.status === 'completed' && !foldedEpisodeId(message) && !messageDecisionId(message);

export function useEpisodeFold(messages: Ref<Message[]>) {
  const start = ref<number>();
  const end = ref<number>();
  const foldSelection = computed<FoldSelection | undefined>(() => {
    if (start.value === undefined) return;
    const first = Math.min(start.value, end.value ?? start.value);
    const last = Math.max(start.value, end.value ?? start.value);
    const range = messages.value.filter(message => message.id >= first && message.id <= last);
    return {
      start: start.value, end: end.value, count: range.length,
      eligible: range.length > 0 && range.length <= 50 && range.every(canFold) &&
        range[0]?.id === first && range.at(-1)?.id === last,
    };
  });
  function selectFold(id: number) {
    if (start.value === undefined || end.value !== undefined) {
      start.value = id;
      end.value = undefined;
    } else end.value = id;
  }
  function clearFold() { start.value = end.value = undefined; }
  return { foldSelection, selectFold, clearFold };
}

export const entityReference = ({ kind, id }: Target) => ({ kind, id });

export function episodePath(id: string, operation: 'draft' | 'publish' | 'archive' | 'reopen') {
  return `/chat/episodes/${encodeURIComponent(id)}/${operation}`;
}

export function episodeList(connection: Connection, before?: number) {
  return request<{ episodes: Episode[]; next_before?: number | null }>(
    `/chat/episodes?limit=30${before ? `&before=${before}` : ''}`, connection);
}

export function decisionList(connection: Connection, episodeId?: string, before?: number) {
  return request<{ decisions: Decision[]; has_more: boolean }>(
    `/chat/decisions?limit=30${episodeId ? `&episode_id=${encodeURIComponent(episodeId)}` : ''}${before ? `&before=${before}` : ''}`,
    connection);
}

export function requestKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}

export function decisionCitation(decision: Pick<Decision, 'title' | 'decision' | 'revision' | 'card_message_id'>): ComposerCitation {
  return {
    label: `决策 · ${decision.title} · 第 ${decision.revision} 版`,
    text: `引用决策《${decision.title}》（第 ${decision.revision} 版）\n${decision.decision}`,
    ...(decision.card_message_id ? { reference: { kind: 'message', message_id: decision.card_message_id } } : {}),
  };
}

export function workItemDraft(title: string, decision: string, target?: Target) {
  const name = title.trim().replaceAll(/\s+/g, ' ');
  const content = decision.trim();
  if (target && target.kind !== 'project') return `更新目标：${name}。${content.replaceAll(/\s+/g, ' ')}`;
  return `创建工单：${name}\n目标：${content}`;
}
