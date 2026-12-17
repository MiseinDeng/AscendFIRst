import { computed, ref, type Ref } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, pageClientId, request, WorkspaceError, type Connection } from '../../api/workspace';

export interface SideMessage { role: 'user' | 'assistant'; content: string }
interface SideTab {
  id: string;
  title: string;
  messages: SideMessage[];
  draft: string;
  busy: boolean;
  error: string;
  notice?: string;
  unconfirmed?: boolean;
}
interface SideSelection { modelId: string; reasoningEffort?: string }
interface PendingMessage { message: string; previous: SideMessage[] }

export function useSideChats(connection: Ref<Connection | undefined>) {
  const headers = { 'X-Client-ID': pageClientId };
  const tabs = ref<SideTab[]>([]);
  const activeId = ref('');
  const active = computed(() => tabs.value.find(item => item.id === activeId.value));
  const creating = ref(false);
  const error = ref('');
  const requests = new Map<string, AbortController>();
  const pending = new Map<string, PendingMessage>();
  let nextTitle = 1;
  let generation = 0;

  function tab(id: string) { return tabs.value.find(item => item.id === id); }
  function path(id: string, action = '') { return `/side-chats/${id}${action ? `/${action}` : ''}`; }

  async function create(projectId?: string, selection?: SideSelection) {
    const current = connection.value;
    const revision = generation;
    if (!current || creating.value) return;
    creating.value = true;
    error.value = '';
    try {
      const result = await request<{ id: string }>('/side-chats', current, {
        ...(projectId ? { project_id: projectId } : {}),
        ...(selection ? { model_id: selection.modelId } : {}),
        ...(selection?.reasoningEffort ? { reasoning_effort: selection.reasoningEffort } : {}),
      }, { headers });
      if (!isWorkspaceId(result.id)) throw new Error('工作台返回了无效的临时对话标识。');
      if (revision !== generation) {
        void request(path(result.id), current, undefined, { method: 'DELETE', headers, keepalive: true }).catch(() => {});
        return;
      }
      tabs.value.push({ id: result.id, title: `临时对话 ${nextTitle++}`, messages: [], draft: '', busy: false, error: '' });
      activeId.value = result.id;
    } catch (cause) {
      if (revision === generation) error.value = messageFor(cause);
    } finally {
      if (revision === generation) creating.value = false;
    }
  }

  function discard(id: string) {
    requests.get(id)?.abort();
    requests.delete(id);
    pending.delete(id);
    tabs.value = tabs.value.filter(item => item.id !== id);
    if (activeId.value === id) activeId.value = '';
  }

  function expire(id: string) {
    discard(id);
    error.value = '临时对话已结束。';
  }

  async function close(id: string) {
    const current = connection.value;
    discard(id);
    if (current) {
      await request(path(id), current, undefined, { method: 'DELETE', headers }).catch(() => {});
    }
  }

  function clear(current?: Connection) {
    const ids = tabs.value.map(item => item.id);
    generation += 1;
    for (const id of ids) discard(id);
    creating.value = false;
    error.value = '';
    if (current) {
      for (const id of ids) void request(path(id), current, undefined,
        { method: 'DELETE', headers, keepalive: true }).catch(() => {});
    }
  }

  async function refresh(id: string, current: Connection, signal?: AbortSignal) {
    const result = await request<{ messages: SideMessage[] }>(path(id, 'messages'), current, undefined, { headers, signal });
    const entry = tab(id);
    if (entry && !signal?.aborted) entry.messages = result.messages;
  }

  async function resolveSubmission(entry: SideTab, current: Connection, signal: AbortSignal) {
    const submission = pending.get(entry.id);
    if (!submission) return;
    try {
      await refresh(entry.id, current, signal);
      if (signal.aborted || !tab(entry.id)) return;
      const { previous, message } = submission;
      const messages = entry.messages;
      const changed = previous.length !== messages.length || previous.some((item, index) =>
        item.role !== messages[index]?.role || item.content !== messages[index]?.content);
      if (changed && messages.slice().reverse().find(item => item.role === 'user')?.content === message) {
        if (entry.draft === message) entry.draft = '';
        entry.error = '';
      }
      pending.delete(entry.id);
      entry.unconfirmed = false;
    } catch (cause) {
      if (!signal.aborted && connection.value === current && cause instanceof WorkspaceError && cause.status === 404) expire(entry.id);
    }
  }

  async function reconcile() {
    const current = connection.value;
    const entry = active.value;
    if (!current || !entry?.unconfirmed || entry.busy) return;
    const control = new AbortController();
    requests.set(entry.id, control);
    entry.busy = true;
    try { await resolveSubmission(entry, current, control.signal); }
    finally {
      if (requests.get(entry.id) === control) requests.delete(entry.id);
      if (tab(entry.id)) entry.busy = false;
    }
  }

  async function send() {
    const current = connection.value;
    const entry = active.value;
    if (!current || !entry || entry.busy) return;
    if (entry.unconfirmed) { await reconcile(); return; }
    if (!entry.draft.trim()) return;
    const { id, draft: message } = entry;
    const previous = entry.messages.slice();
    const control = new AbortController();
    requests.set(id, control);
    entry.busy = true;
    entry.error = '';
    entry.messages.push({ role: 'user', content: message });
    try {
      const reply = await request<SideMessage & { notice?: string }>(path(id, 'messages'), current, { message },
        { headers, signal: control.signal, timeout: 180_000 });
      if (!tab(id) || control.signal.aborted) return;
      if (entry.draft === message) entry.draft = '';
      entry.notice = reply.notice;
      if (reply.content) entry.messages.push({ role: 'assistant', content: reply.content });
      await refresh(id, current, control.signal).catch(() => { /* The reply was already confirmed. */ });
    } catch (cause) {
      if (!tab(id) || control.signal.aborted) return;
      if (cause instanceof WorkspaceError && cause.status === 404) { expire(id); return; }
      entry.error = messageFor(cause);
      entry.messages = previous;
      if (cause instanceof WorkspaceError && [400, 401, 403, 409, 422].includes(cause.status)) return;
      // A lost response may have followed a successful POST. Read the session
      // before permitting the same draft to be sent again.
      pending.set(id, { message, previous });
      entry.unconfirmed = true;
      await resolveSubmission(entry, current, control.signal);
    } finally {
      if (requests.get(id) === control) requests.delete(id);
      if (tab(id)) entry.busy = false;
    }
  }

  async function forward(id: string, message: string) {
    const current = connection.value;
    if (!current || !tab(id) || !message.trim()) throw new Error('临时对话或转交内容已失效。');
    try { return await request(path(id, 'forward'), current, { message }, { headers }); }
    catch (cause) {
      if (cause instanceof WorkspaceError && cause.status === 404) expire(id);
      throw cause;
    }
  }

  async function heartbeat() {
    const current = connection.value;
    if (!current) return;
    await Promise.allSettled(tabs.value.map(async item => {
      try { await request(path(item.id, 'heartbeat'), current, {}, { headers }); }
      catch (cause) {
        if (connection.value === current && cause instanceof WorkspaceError && cause.status === 404) expire(item.id);
      }
    }));
  }

  return { tabs, activeId, active, creating, error, create, close, clear, send, reconcile, forward, heartbeat };
}
