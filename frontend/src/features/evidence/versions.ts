import { request, type Connection } from '../../api/workspace';
import { startedAt } from './ticketRuns';

export interface SavedVersion {
  version_id: string;
  source_hash: string;
  kind: string;
  parents: string[];
  created_at: string;
  note?: string;
}
export interface VersionList {
  versions: SavedVersion[];
  baseline?: string;
  champion?: string;
  next_offset: number | null;
}
export interface VersionEntry {
  path: string;
  change?: 'added' | 'removed' | 'modified';
}
export interface VersionFiles extends SavedVersion {
  files: VersionEntry[];
  total: number;
  next_offset: number | null;
}
export interface VersionText {
  version_id: string;
  path: string;
  binary?: boolean;
  content?: string;
  next_offset?: number | null;
}

export function readVersion<T>(connection: Connection, ticket: string, query: {
  version_id?: string; compare_to?: string; path?: string; offset?: number;
}, signal: AbortSignal) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined) params.set(key, String(value));
  }
  return request<T>('/tickets/' + ticket + '/versions' + (params.size ? '?' + params : ''), connection, undefined, { signal });
}

const kinds: Record<string, string> = {
  baseline: '授权快照', evaluation: '评测版本', checkpoint: '保存版本', handoff: '交接版本',
  return: '交回版本', pick: '选取文件', merge: '合并版本', legacy: '运行快照',
};

export function versionLabel(id: string, index: VersionList, version?: SavedVersion, parents?: string[]) {
  const labels = [
    parents?.includes(id) && '父版本',
    index.champion === id && '当前冠军',
    index.baseline === id && '当前基线',
  ].filter(Boolean);
  if (!labels.length && version) labels.push(kinds[version.kind] ?? version.kind);
  return [...labels, id.slice(0, 8), version && startedAt(version)].filter(Boolean).join(' · ');
}

// Version ancestry is independent of performance references and evaluation order.
// A merge has two equally real parents. Let the user choose which to compare.
export function soleParent(version?: SavedVersion) {
  return version?.parents.length === 1 ? version.parents[0] : undefined;
}

export function compareOptions(version: SavedVersion, list: VersionList) {
  const ids = new Set([...version.parents, list.baseline, list.champion, ...list.versions.map(item => item.version_id)]);
  const byId = new Map(list.versions.map(item => [item.version_id, item]));
  return [...ids].filter((id): id is string => !!id && id !== version.version_id)
    .map(id => ({ id, label: versionLabel(id, list, byId.get(id), version.parents) }));
}
