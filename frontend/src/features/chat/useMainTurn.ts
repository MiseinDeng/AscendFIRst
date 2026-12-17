import { computed, ref, shallowRef, watch, type Ref } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, readChatStream, request, type Connection } from '../../api/workspace';
import { desktop } from '../../platform/desktop';
import { createStreamDeltaBatcher } from '../../vendor/streamDeltaBatcher';
import type { useChat } from './chat';
import { turnActivities } from './turnActivity';

function useTurnStream(connection: Ref<Connection | undefined>, streamId: Ref<string | undefined>,
    turnId: Ref<number | undefined>, interval: number) {
  const preview = ref('');
  watch([connection, streamId, turnId], ([c, id], _, cleanup) => {
    preview.value = '';
    if (!c || !id) return;
    const control = new AbortController();
    const web = !desktop.available;
    const batch = createStreamDeltaBatcher({
      delayMs: interval,
      schedule: (flush, ms) => window.setTimeout(flush, preview.value.length > 8000 ? Math.max(ms, 140) : ms),
      cancel: timer => clearTimeout(timer),
    });
    let retryTimer: number | undefined;
    let retryDelay = 250;
    cleanup(() => {
      control.abort();
      batch.clearAll();
      clearTimeout(retryTimer);
    });
    function retry() {
      if (!web || control.signal.aborted) return;
      retryTimer = window.setTimeout(connectPreview, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 2000);
    }
    const connectPreview = () => {
      if (control.signal.aborted) return;
      // Every new connection replays the same immutable prefix from byte zero.
      // Skip its already visible UTF-16 units, even across different chunk boundaries.
      let replay = preview.value.length;
      const paint = (delta: string) => { if (!control.signal.aborted) preview.value += delta; };
      void readChatStream(c, id, control.signal, chunk => {
        if (control.signal.aborted) return;
        const delta = chunk.slice(replay);
        replay = Math.max(0, replay - chunk.length);
        if (!delta) return;
        retryDelay = 250;
        if (!preview.value) paint(delta);
        else batch.enqueue(id, delta, paint);
      }).then(result => {
        batch.flush(id);
        if (result === 'retry') retry();
      }).catch(() => {
        if (control.signal.aborted) return;
        if (web) batch.flushBefore(id, retry);
        else {
          batch.clear(id);
          preview.value = '';
        }
      });
    };
    connectPreview();
  }, { immediate: true });
  return preview;
}

export function useMainTurn(chat: ReturnType<typeof useChat>, connection: Ref<Connection | undefined>,
    connecting: Ref<boolean>, sync: (c: Connection) => void, onError: (message: string) => void) {
  const { rows, latest, activeTurn, inFlight } = chat;
  const stopping = shallowRef<{ connection: Connection; turnId: number }>();
  const stoppingTurn = computed(() => !!stopping.value && stopping.value.connection === connection.value &&
    stopping.value.turnId === activeTurn.value?.id);
  const waitingTicket = computed(() => {
    const turn = activeTurn.value ?? latest.value;
    return inFlight.value && !turn?.stopping && !stoppingTurn.value && isWorkspaceId(turn?.waiting_ticket_id)
      ? turn.waiting_ticket_id : undefined;
  });

  const streamingTurn = computed(() => {
    const turn = activeTurn.value;
    return !connecting.value && turn && !turn.stopping && !turn.steering && !stoppingTurn.value && turn.epoch === chat.epoch.value
      ? turn : undefined;
  });
  const streamTurnId = computed(() => streamingTurn.value?.id);
  const streamId = computed(() => streamingTurn.value?.stream_id);
  const thinkingStreamId = computed(() => {
    const id = streamingTurn.value?.thinking_stream_id;
    return !desktop.available && isWorkspaceId(id) ? id : undefined;
  });
  const thinkingTurn = computed(() => thinkingStreamId.value ? streamTurnId.value : undefined);
  const preview = useTurnStream(connection, streamId, streamTurnId, desktop.available ? 60 : 32);
  const thinking = useTurnStream(connection, thinkingStreamId, thinkingTurn, 60);
  const processes = computed(() => turnActivities(rows.value, chat.timelines.value, chat.toolRuns.value,
    chat.activeTool.value, activeTurn.value?.id, chat.thinking.value, thinkingTurn.value));
  const previewTurn = computed(() => preview.value ? activeTurn.value?.id : undefined);
  const finalizing = computed(() => activeTurn.value?.stream_phase === 'final' ? previewTurn.value : undefined);

  const status = computed(() => {
    const active = activeTurn.value;
    // The web composer already shows its queue and stop button. A gap
    // between two events conveys no additional information.
    if (!desktop.available && inFlight.value) {
      if (active?.stopping || stoppingTurn.value) return '正在停止本轮';
      return waitingTicket.value ? '正在等待工单结果' : '';
    }
    if (active) {
      const queued = !chat.queue.value.length && latest.value && latest.value.id > active.id &&
        ['pending', 'queued'].includes(latest.value.status);
      if (active.steering && !stoppingTurn.value) return '';
      // The inline tool or growing answer already conveys progress. Leave
      // the dock for waiting, queue information and the stable stop control.
      if (!active.stopping && !stoppingTurn.value && !active.waiting_ticket_id &&
          (preview.value || chat.activeTool.value?.turn_id === active.id)) return queued ? '新消息已排队' : '';
      const state = active.stopping || stoppingTurn.value ? '正在停止本轮' :
        active.waiting_ticket_id ? '正在等待工单结果' : '正在处理';
      return queued ? state + ' · 新消息已排队' : state;
    }
    const last = latest.value;
    if (!inFlight.value) {
      if (last && chat.traces.value.get(last.id)?.stopped) return '';
      if (!last || !['failed', 'interrupted'].includes(last.status) ||
          rows.value.some(row => row.turn_id === last.id && row.meta?.kind === 'error')) return '';
      return last.status === 'failed' ? '本轮处理失败' : '本轮已中断';
    }
    if (last?.waiting_ticket_id) return '正在等待工单结果';
    return last?.status === 'running' ? '正在处理' : '消息已排队';
  });

  async function stopTurn() {
    const c = connection.value, turn = activeTurn.value;
    if (!c || !turn || turn.stopping || stoppingTurn.value) return;
    const pending = { connection: c, turnId: turn.id };
    stopping.value = pending;
    try {
      const result = await request<{ turn_id: number; stopping: boolean }>('/chat/stop', c, { turn_id: turn.id });
      if (c !== connection.value) return;
      if (result.stopping && result.turn_id === turn.id && activeTurn.value?.id === turn.id)
        activeTurn.value = { ...activeTurn.value, stopping: true };
      sync(c);
    } catch (e) {
      if (c === connection.value) onError(messageFor(e));
    } finally {
      if (stopping.value === pending) stopping.value = undefined;
    }
  }
  return { processes, preview, previewTurn, thinking, thinkingTurn, finalizing, waitingTicket, status, stoppingTurn, stopTurn };
}
