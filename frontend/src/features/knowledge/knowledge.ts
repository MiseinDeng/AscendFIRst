import { isWorkspaceId } from '../../api/ids';

export interface MemoryCitation {
  ref: string;
  hash: string;
  relation: string;
  conditions?: Record<string, unknown>;
}
export interface MemoryPreference {
  phase: 'task' | 'selection' | 'usage';
  environment_id?: string;
}
export interface MemoryProvenance {
  kind?: string;
  message_id?: number | string;
}
export interface MemoryCard {
  id: string;
  version: number;
  title: string;
  topic: string;
  body: string;
  scope: string;
  source: string;
  author?: string;
  anchors: string[];
  tags?: string[];
  state: 'active' | 'disabled' | 'deleted';
  pinned: boolean;
  confirmed: boolean;
  ticket_id?: string | null;
  digest: string;
  evidence_status?: string;
  evidence_refs?: MemoryCitation[];
  preference?: MemoryPreference | null;
  provenance?: MemoryProvenance;
  updated_at: string;
}
export interface MemoryScopeOption { id: string; name: string }
export interface MemoryIndex {
  path: string;
  project_id: string | null;
  revision: string;
  entries: Pick<MemoryCard, 'id' | 'version' | 'title' | 'scope'>[];
  next_reference: string | null;
}
export interface RepositoryRule { path: string; version: string; body: string }
export interface Mount {
  id: string;
  name: string;
  source_type: 'local' | 'git';
  source_location: string;
  requested_ref?: string | null;
  resolved_revision?: string | null;
  enabled?: boolean;
}
export interface SearchHit { path: string; line: number; text: string }
export interface OfficialSource {
  title: string;
  source_url?: string | null;
  source_sha256: string;
  document_version: string | null;
  version_channel: string;
  version_relation?: 'exact' | 'channel_only' | 'different' | 'unconfirmed';
  source_kind?: 'devkit' | 'manual' | 'knowledge_card' | 'ascend_doc' | 'ascend_repo';
  excerpt_only?: boolean;
  source_revision?: string | null;
  source_path?: string | null;
  product_scope: string[];
  reference: string;
}
export interface OfficialSourcePage extends OfficialSource {
  content: string;
  next_line: number | null;
}
export interface OfficialSearchResult {
  status: keyof typeof officialStatus;
  results: OfficialSource[];
  target_version?: string | null;
  query_target?: { cann_version?: string | null; product?: string | null; source?: string };
  target_evidence?: { cann_version?: string | null; version_conflicts?: Record<string, string> };
  attempts?: OfficialSearchAttempt[];
}
export interface OfficialSearchAttempt {
  source: string;
  status: string;
  reason?: string;
}
export const officialStatus = {
  ok: '',
  partial: '部分来源未查完。下方显示已找到的资料。',
  target_required: '请选择工程或填写 CANN 版本。',
  version_mismatch: '来源所列版本与查询版本不同。',
  version_unavailable: '已查来源未提供该版本。',
  unconfigured: '当前没有配置可用的资料来源。',
  offline: '当前工程限制外部查询。仍可查看已保存的原文。',
  unavailable: '资料来源暂时无法读取。',
  no_match: '已查目录未找到匹配。成员函数可加上所属类。',
};
const officialSourceLabels: Record<string, string> = {
  devkit: 'asc-devkit', manual: '昇腾文档', knowledge_card: '公开知识条目', ascend_doc: '昇腾文档服务',
  ascend_repo: '昇腾开源仓库',
};
const attemptStatusLabels: Record<string, string> = {
  ok: '已找到资料', partial: '部分完成', target_required: '需要查询目标',
  version_mismatch: '版本不同', version_unavailable: '未提供该版本',
  offline: '离线', unavailable: '无法读取', unconfigured: '未配置', no_match: '未找到匹配',
};

export function officialQueryLabel(result: OfficialSearchResult) {
  const version = result.query_target?.cann_version ?? result.target_version;
  const projectVersion = result.target_evidence?.cann_version;
  const differs = version && projectVersion && version !== projectVersion && result.target_evidence?.version_conflicts?.request;
  return [version && '查询版本 ' + version, result.query_target?.product,
    differs && '工程版本 ' + projectVersion].filter(Boolean).join(' · ');
}

export function officialSourceLabel(source: OfficialSource, saved = false) {
  const version = source.document_version || (source.version_channel && '版本通道 ' + source.version_channel);
  const relation = source.version_relation === 'unconfirmed' ? '版本未确认'
    : !saved && source.version_relation === 'different' ? '与查询版本不同' : undefined;
  return [source.source_kind && officialSourceLabels[source.source_kind], version, relation,
    source.excerpt_only && '仅有上游摘录'].filter(Boolean).join(' · ');
}

export function officialAttemptLabel(attempt: OfficialSearchAttempt) {
  let reason = attempt.reason;
  if (reason === 'timeout') reason = '超时';
  else if (reason && /^http_\d{3}$/.test(reason)) reason = 'HTTP ' + reason.slice(5);
  return [officialSourceLabels[attempt.source] ?? attempt.source, attemptStatusLabels[attempt.status] ?? attempt.status, reason]
    .filter(Boolean).join(' · ');
}

export function officialSourceUrl(source: OfficialSource) {
  return /^https?:\/\//i.test(source.source_url ?? '') ? source.source_url : undefined;
}
export const sourceLabels: Record<string, string> = {
  user: '用户', assistant: '助手建议', ticket: '工单提炼', import: '导入资料',
};
export const stateLabels = { active: '启用', disabled: '停用', deleted: '已删除' };
export const agreementStateLabels = { ...stateLabels, disabled: '已撤销' };

export function agreementsInScope(cards: MemoryCard[], projectId: string) {
  const scopes = new Set(projectId ? ['workspace', projectId, 'project:' + projectId] : ['workspace']);
  return cards.filter(card => card.preference && card.state !== 'deleted' && scopes.has(card.scope));
}

export function agreementScope(scope: string, projects: MemoryScopeOption[]) {
  if (scope === 'workspace') return '工作区通用';
  const project = projects.find(item => item.id === scope.replace(/^project:/, ''));
  return project ? '工程 ' + project.name : '指定工程';
}

export function agreementApplies(rule: MemoryPreference, targets: MemoryScopeOption[]) {
  const phases = { task: '处理委托时', selection: '选择环境时', usage: '使用环境时' };
  const environment = rule.environment_id;
  const target = environment === 'local' ? '本地环境' : targets.find(item => item.id === environment)?.name;
  return [phases[rule.phase], target ?? (environment ? '指定环境' : '')].filter(Boolean).join(' · ');
}

export function agreementSource(card: MemoryCard) {
  const source = card.provenance;
  if (source?.kind === 'user_quote') return ['主对话中的用户原话', source.message_id && `消息 ${source.message_id}`]
    .filter(Boolean).join(' · ');
  if (source?.kind === 'manual_edit') return '用户手动修订';
  if (source?.kind === 'manual') return '用户手动记录';
  return sourceLabels[card.source] || card.source;
}

export function memoryReferencePath(view: 'index' | 'project-rules', projectId: string, reference?: string) {
  const query = new URLSearchParams();
  if (projectId) query.set('project_id', projectId);
  if (view === 'index' && reference) query.set('reference', reference);
  return '/memory/' + view + (query.size ? '?' + query : '');
}

export const memoryPath = (id: string) => {
  if (!isWorkspaceId(id)) throw new Error('经验卡编号无效。');
  return '/memory/' + id;
};
