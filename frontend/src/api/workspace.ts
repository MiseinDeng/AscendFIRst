import { desktop } from '../platform/desktop';
import { isWorkspaceId } from './ids';

export interface SessionResponse {
  token: string;
  csrf_token?: string;
  workspace_id: string;
  workspace_name?: string;
  state_dir?: string;
  default_workspace?: string;
  event_epoch: string;
  event_cursor: number;
  models?: { id: string; name?: string; model?: string; default?: boolean }[];
  approval_policy?: { mode: string; version: number };
  advanced_settings?: Record<string, unknown>;
}

export interface Bootstrap {
  ready: boolean;
  url?: string;
  token?: string;
  workspace_id?: string;
  error?: string;
}

export interface Connection {
  id: string;
  name: string;
  token: string;
  origin: string;
  eventEpoch?: string;
  eventCursor?: number;
  session?: SessionResponse;
}

export interface DesktopDiagnostics {
  connected: boolean;
  pid?: number;
  log_path?: string;
  state_dir?: string;
  log_tail?: string;
  last_error?: string;
  active_count?: number;
}

export class WorkspaceError extends Error {
  constructor(message: string, readonly status: number, readonly details: Record<string, unknown>) {
    super(message);
  }

  get currentVersion(): number | undefined {
    const version = this.details.current_version;
    return typeof version === 'number' && Number.isSafeInteger(version) ? version : undefined;
  }
}

export const pageClientId = crypto.randomUUID();

export function messageFor(error: unknown): string {
  if (typeof error === 'string') return error;
  if (error instanceof Error && error.name === 'TimeoutError') return '请求超时，请重试。';
  if (error instanceof Error && error.name !== 'TypeError') return error.message;
  if (error instanceof TypeError) return '无法连接工作台，请重试。';
  return '操作未完成，请重试。';
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH';
  signal?: AbortSignal;
  timeout?: number;
  headers?: Record<string, string>;
  keepalive?: boolean;
}

async function responseError(response: Response) {
  const body = await response.json().catch(() => null);
  const text = body?.error?.message ?? body?.error ?? body?.message;
  return new WorkspaceError(typeof text === 'string' ? text : `请求失败（HTTP ${response.status}）`,
    response.status, body && typeof body === 'object' ? body : {});
}

export async function request<T>(path: string, connection?: Connection, body?: object,
    options?: RequestOptions): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json', 'X-Client-ID': pageClientId, ...options?.headers };
  if (connection) headers['X-Workspace-Token'] = connection.token;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const timeout = AbortSignal.timeout(options?.timeout ?? 8000);
  const response = await fetch(`${connection?.origin ?? ''}/api${path}`, {
    cache: 'no-store',
    credentials: 'omit',
    redirect: 'error',
    headers,
    signal: options?.signal ? AbortSignal.any([options.signal, timeout]) : timeout,
    method: options?.method ?? (body === undefined ? 'GET' : 'POST'),
    body: body === undefined ? undefined : JSON.stringify(body),
    keepalive: options?.keepalive,
  });
  if (!response.ok) throw await responseError(response);
  return response.status === 204 ? undefined as T : response.json();
}

export interface WorkspaceEvent {
  id: number;
  type: string;
  timestamp?: string;
  ticket_id?: string | null;
  payload: Record<string, unknown>;
}

export async function readEventStream(connection: Connection, cursor: number, epoch: string,
    signal: AbortSignal, receive: (event: WorkspaceEvent) => void) {
  const query = new URLSearchParams({ after: String(cursor), event_epoch: epoch });
  const response = await fetch(`${connection.origin}/api/events?${query}`, {
    headers: { Accept: 'text/event-stream', 'X-Workspace-Token': connection.token, 'X-Client-ID': pageClientId },
    cache: 'no-store', credentials: 'omit', redirect: 'error', signal,
  });
  if (!response.ok) throw await responseError(response);
  if (!response.body || !response.headers.get('Content-Type')?.includes('text/event-stream')) {
    throw new Error('工作台未返回事件流。');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let data: string[] = [];
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done || signal.aborted) break;
      buffer += decoder.decode(value, { stream: true });
      let newline = buffer.indexOf('\n');
      while (newline >= 0 && !signal.aborted) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
        else if (!line && data.length) {
          const event = JSON.parse(data.join('\n')) as WorkspaceEvent;
          data = [];
          if (!Number.isSafeInteger(event.id) || event.id < 0 || typeof event.type !== 'string') {
            throw new Error('工作台返回了无效事件。');
          }
          receive(event);
        }
        newline = buffer.indexOf('\n');
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function connect(boot?: Bootstrap): Promise<Connection> {
  let provisional: Connection | undefined;
  if (desktop.available) {
    const result = boot ?? await desktop.invoke<Bootstrap>('desktop_bootstrap');
    if (!result.ready) throw new Error(result.error ?? '本地引擎尚未就绪。');
    if (!result.url || !/^http:\/\/127\.0\.0\.1:\d{1,5}\/?$/.test(result.url) || !result.token || !isWorkspaceId(result.workspace_id)) {
      throw new Error('本地引擎返回了无效的连接信息。');
    }
    provisional = { origin: new URL(result.url).origin, token: result.token, id: result.workspace_id, name: '' };
  }
  const session = await request<SessionResponse>('/session', provisional);
  const token = session.csrf_token || session.token;
  if (!token || !isWorkspaceId(session.workspace_id) || (provisional && provisional.id !== session.workspace_id)
      || typeof session.event_epoch !== 'string' || !Number.isSafeInteger(session.event_cursor) || session.event_cursor < 0) {
    throw new Error('工作台会话无效，请重连。');
  }
  return {
    origin: provisional?.origin ?? '', token, id: session.workspace_id,
    name: session.workspace_name || session.state_dir?.split(/[\\/]/).filter(Boolean).at(-1) || '工作区',
    eventEpoch: session.event_epoch, eventCursor: session.event_cursor, session,
  };
}
