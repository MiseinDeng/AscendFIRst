import { isWorkspaceId } from '../../api/ids';
import { request, type Connection } from '../../api/workspace';

export interface RegisteredProject {
  id: string;
  name: string;
  root: string;
  version: number;
  archived: boolean | number;
  title?: string;
}

export interface IntakeTarget {
  project_id: string;
  project_name: string;
}

export type ProjectContract = Record<string, unknown> & {
  target?: unknown;
  stages?: Record<string, unknown>;
  metrics?: { name: string; unit?: string }[];
  acceptance?: { paired_pairs?: number };
  writable?: string[];
  budget?: Record<string, number>;
};

export interface ExecutionTarget {
  type: 'local' | 'ssh' | 'custom';
  host?: string;
  command?: string | string[];
  python?: string;
  env?: Record<string, string>;
  resource_id?: string;
  [key: string]: unknown;
}

function targetObject(value: unknown) {
  return (typeof value === 'string' ? { type: value } : value) as ExecutionTarget | undefined;
}

export function sameExecutionTarget(previous: unknown, next: ExecutionTarget) {
  const old = targetObject(previous);
  return old?.type === next.type
    && (next.type !== 'ssh' || (old.host === next.host &&
      (old.route_digest === undefined || next.route_digest === undefined || old.route_digest === next.route_digest)))
    && (next.type !== 'custom' || JSON.stringify(old.command) === JSON.stringify(next.command));
}

export function bindExecutionTarget(previous: unknown, selected: ExecutionTarget, knownFieldsOnly = false) {
  const { id, name, ...next } = selected;
  if (knownFieldsOnly) {
    // Keep this projection consistent with the workspace target operation.
    const fields = new Set(['type', 'host', 'command', 'python', 'resource_id', 'env', 'packages', 'timeout',
      'route_digest', 'environment_fingerprint', 'stage_launcher']);
    for (const key of Object.keys(next)) {
      if (!fields.has(key)) delete next[key];
    }
  }
  const old = targetObject(previous);
  if (!old || !sameExecutionTarget(old, next)) return next;
  return { ...old, ...next, ...(old.env || next.env ? { env: { ...old.env, ...next.env } } : {}) };
}

export function nativeProjectPath(payload: unknown): string | undefined {
  if (!payload || typeof payload !== 'object') return;
  const { paths } = payload as { paths?: unknown };
  if (Array.isArray(paths) && paths.length === 1 && typeof paths[0] === 'string' && paths[0]) return paths[0];
}

export function isFileDrag(event: DragEvent) {
  return event.dataTransfer?.types.includes('Files') ?? false;
}

export function isAbsolutePath(path: string) {
  return /^(?:[A-Za-z]:[\\/]|\/|\\\\)/.test(path.trim());
}

export function listProjects(connection: Connection, signal?: AbortSignal) {
  return request<{ projects: RegisteredProject[] }>('/projects', connection, undefined, { signal });
}

export function contractPath(id: string) {
  if (!isWorkspaceId(id)) throw new Error('工程编号无效。');
  return '/projects/' + id + '/contract';
}

export function loadContract(connection: Connection, id: string, signal?: AbortSignal) {
  return request<ProjectContract>(contractPath(id), connection, undefined, { signal });
}

export function saveContract(connection: Connection, id: string, contract: ProjectContract, signal?: AbortSignal) {
  return request<ProjectContract>(contractPath(id), connection, contract, { method: 'PUT', signal });
}
