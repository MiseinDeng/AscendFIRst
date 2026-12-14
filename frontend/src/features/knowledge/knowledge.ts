import { isWorkspaceId } from '../../api/ids';

export interface MemoryCitation {
  ref: string;
  hash: string;
  relation: string;
  conditions?: Record<string, unknown>;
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
  updated_at: string;
}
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
  source_url: string;
  source_sha256: string;
  document_version: string | null;
  version_channel: string;
  version_relation?: 'exact' | 'channel_only' | 'different';
  product_scope: string[];
  reference: string;
}
export interface OfficialSourcePage extends OfficialSource {
  content: string;
  next_line: number | null;
}
export interface OfficialSearchResult {
  status: 'ok' | 'target_required' | 'version_mismatch' | 'offline' | 'unavailable' | 'no_match';
  results: OfficialSource[];
  target_evidence: { cann_version?: string; version_conflicts: Record<string, string> };
}
export const officialStatus = {
  ok: '',
  target_required: '请选择工程或填写 CANN 版本。',
  version_mismatch: '原文声明的版本与当前目标不一致。',
  offline: '当前工程限制外部查询。仍可查看已保存的原文。',
  unavailable: '官方资料暂时不可达或该版本目录尚无法读取。',
  no_match: '已查目录未找到匹配。成员函数可加上所属类。',
};
export const sourceLabels: Record<string, string> = {
  user: '用户', assistant: '助手建议', ticket: '工单提炼', import: '导入资料',
};
export const stateLabels = { active: '启用', disabled: '停用', deleted: '已删除' };
export const memoryPath = (id: string) => {
  if (!isWorkspaceId(id)) throw new Error('经验卡编号无效。');
  return '/memory/' + id;
};
