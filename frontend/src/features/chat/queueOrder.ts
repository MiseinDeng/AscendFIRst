import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue';
import type { QueuedMessage } from './chat';

export function moveQueueItem(ids: readonly number[], from: number, to: number): number[] {
  const result = ids.slice();
  if (from >= 0 && from < ids.length && to >= 0 && to < ids.length)
    result.splice(to, 0, ...result.splice(from, 1));
  return result;
}

type Drag = {
  id: number; pointer: number; start: number; y: number; scroll: number; size: number;
  from: number; to: number; offset: number; ids: number[];
};

export function useQueueOrder(queue: Ref<QueuedMessage[]>, disabled: Ref<boolean>,
    commit: (id: number, ordered: QueuedMessage[], previous: number[]) => Promise<void>) {
  const viewport = ref<HTMLElement>();
  const movable = computed(() => queue.value.filter(row => !row.steering).map(row => row.id));
  const drag = ref<Drag>();
  const staged = ref<QueuedMessage[]>();
  const rows = computed(() => staged.value ?? queue.value);
  let frame = 0;
  function arranged(ids: number[]) {
    const byId = new Map(queue.value.map(item => [item.id, item]));
    return [...queue.value.filter(item => item.steering), ...ids.map(id => byId.get(id)!)];
  }
  async function place(id: number, ids: number[], from: number, to: number) {
    if (from === to) { staged.value = undefined; return; }
    const ordered = arranged(moveQueueItem(ids, from, to));
    staged.value = ordered;
    try { await commit(id, ordered, ids); }
    finally { staged.value = undefined; }
  }
  function byKey(event: KeyboardEvent, id: number) {
    if (disabled.value || drag.value || event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return;
    const ids = movable.value, from = ids.indexOf(id);
    const to = ({ ArrowUp: from - 1, ArrowDown: from + 1, Home: 0, End: ids.length - 1 } as Record<string, number>)[event.key];
    if (to === undefined || from < 0) return;
    event.preventDefault();
    if (to < 0 || to >= ids.length || to === from) return;
    const handle = event.currentTarget as HTMLElement;
    void place(id, ids, from, to);
    requestAnimationFrame(() => {
      if (!handle.isConnected) return;
      handle.focus({ preventScroll: true });
      handle.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
  }

  function update() {
    const d = drag.value, el = viewport.value;
    if (!d || !el) return;
    const distance = d.y - d.start + el.scrollTop - d.scroll;
    const offset = Math.max(-d.from * d.size, Math.min((d.ids.length - 1 - d.from) * d.size, distance));
    const delta = Math.round(offset / d.size);
    d.offset = offset - delta * d.size;
    el.style.setProperty('--drag-y', d.offset + 'px');
    if (d.to !== d.from + delta) {
      d.to = d.from + delta;
      staged.value = arranged(moveQueueItem(d.ids, d.from, d.to));
    }
  }
  function autoScroll() {
    frame = 0;
    const d = drag.value, el = viewport.value;
    if (!d || !el) return;
    const rect = el.getBoundingClientRect();
    const edge = Math.min(d.size * .72, rect.height / 4);
    const step = Math.max(-9, Math.min(9, (Math.min(0, d.y - rect.top - edge)
      + Math.max(0, d.y - rect.bottom + edge)) * .36));
    const before = el.scrollTop;
    el.scrollTop += step;
    update();
    if (el.scrollTop !== before) frame = requestAnimationFrame(autoScroll);
  }
  function move(event: PointerEvent) {
    const d = drag.value;
    if (!d || d.pointer !== event.pointerId) return;
    d.y = event.clientY;
    update();
    if (!frame) frame = requestAnimationFrame(autoScroll);
  }
  function end(event?: PointerEvent) {
    const d = drag.value;
    if (!d || (event && event.pointerId !== d.pointer)) return;
    if (event?.type === 'pointerup') move(event);
    cancelAnimationFrame(frame);
    frame = 0;
    drag.value = undefined;
    window.removeEventListener('blur', cancel);
    window.removeEventListener('keydown', escape, true);
    const el = viewport.value;
    el?.style.removeProperty('--drag-y');
    if (el?.hasPointerCapture(d.pointer)) el.releasePointerCapture(d.pointer);
    if (event?.type === 'pointerup' && !disabled.value) void place(d.id, d.ids, d.from, d.to);
    else staged.value = undefined;
  }
  function cancel() { end(); }
  function escape(event: KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    cancel();
  }
  function start(event: PointerEvent, id: number) {
    const el = viewport.value, ids = movable.value;
    const from = ids.indexOf(id);
    const row = (event.currentTarget as HTMLElement).closest('li');
    if (disabled.value || !row || !el || drag.value || !event.isPrimary || event.button !== 0 ||
        from < 0 || ids.length < 2) return;
    event.preventDefault();
    // Capture on the fixed viewport. The grip itself moves in the DOM while reordering.
    el.setPointerCapture(event.pointerId);
    drag.value = { id, pointer: event.pointerId, start: event.clientY, y: event.clientY, scroll: el.scrollTop,
      size: row.getBoundingClientRect().height, from, to: from, offset: 0, ids };
    window.addEventListener('blur', cancel);
    window.addEventListener('keydown', escape, true);
  }

  // A claim or an edit in another window wins over a stale drag.
  watch(() => movable.value.join(','), () => {
    if (drag.value) cancel();
    else staged.value = undefined;
  }, { flush: 'sync' });
  onBeforeUnmount(cancel);
  return { rows, viewport, movable, drag, start, move, end, byKey };
}
