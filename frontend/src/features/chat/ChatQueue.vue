<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import type { QueuedMessage, useChat } from './chat';
import { useQueueOrder } from './queueOrder';

const props = defineProps<{
  chat: ReturnType<typeof useChat>; connection?: Connection; disabled: boolean; projectId?: string;
}>();
const emit = defineEmits<{ sync: []; edit: [item: QueuedMessage]; focus: [] }>();
const { queue, epoch, activeTurn } = props.chat;
const pending = ref<number>();
const error = ref('');
const blocked = computed(() => !props.connection || props.disabled || !!pending.value);
const { rows, viewport, movable, drag, start, move, end, byKey } = useQueueOrder(queue, blocked, reorder);
watch([() => props.connection?.id, epoch], () => { error.value = ''; pending.value = undefined; });

async function reorder(id: number, ordered: QueuedMessage[], previous: number[]) {
  const connection = props.connection, before = epoch.value;
  if (!connection || blocked.value) return;
  const relevant = () => connection.id === props.connection?.id && epoch.value === before;
  pending.value = id;
  error.value = '';
  try {
    const ids = ordered.filter(item => !item.steering).map(item => item.id);
    await request('/chat/queue/reorder', connection, { turn_ids: ids, previous_turn_ids: previous });
    if (relevant() && movable.value.join() === previous.join()) queue.value = ordered;
  } catch (cause) {
    if (relevant()) error.value = messageFor(cause);
  } finally {
    if (relevant()) { pending.value = undefined; emit('sync'); }
  }
}

async function act(item: QueuedMessage, action: 'edit' | 'delete' | 'steer') {
  const connection = props.connection, before = epoch.value;
  const active = activeTurn.value;
  if (blocked.value || !connection || drag.value || item.steering) return;
  if (action === 'steer' && (!item.can_steer || !active || active.stopping || active.steering)) return;
  pending.value = item.id;
  error.value = '';
  const relevant = () => connection.id === props.connection?.id && epoch.value === before;
  try {
    // Editing withdraws exactly this entry. Never overwrite a local draft
    // when the worker has already claimed the message.
    const steer = action === 'steer';
    await request('/chat/queue/' + item.id + (steer ? '/steer' : '/delete'), connection,
      steer ? { active_turn_id: active!.id } : {});
    if (!relevant()) return;
    if (!steer) queue.value = queue.value.filter(row => row.id !== item.id);
    if (action === 'edit') emit('edit', item);
    else emit('focus');
  } catch (cause) {
    if (relevant()) error.value = messageFor(cause);
  } finally {
    if (relevant()) { pending.value = undefined; emit('sync'); }
  }
}
</script>

<template>
  <div v-if="error" class="queue-error" role="alert">
    {{ error }}<button type="button" aria-label="关闭提示" @click="error = ''"><WebIcon name="close" /></button>
  </div>
  <div ref="viewport" class="queue-viewport" :data-size="Math.min(rows.length, 4)" :class="{ moving: drag }"
    @pointermove="move" @pointerup="end" @pointercancel="end" @lostpointercapture="end">
    <TransitionGroup tag="ol" name="queued" class="chat-queue" aria-label="排队消息">
    <li v-for="(item, index) in rows" :key="item.id" :data-queue-id="item.id" :aria-busy="pending === item.id"
      :class="{ 'is-dragging': drag?.id === item.id }">
      <div class="queue-row">
      <button v-if="movable.length > 1 && !item.steering" class="queue-grip" type="button"
        :aria-label="'调整第 ' + (index + 1) + ' 条消息顺序'" title="拖动或用上下方向键排序"
        :aria-disabled="blocked" @pointerdown="start($event, item.id)" @keydown="byKey($event, item.id)">
        <svg width="14" height="16" viewBox="0 0 14 16" fill="currentColor" aria-hidden="true">
          <g v-for="y of [3,8,13]" :key="y"><circle cx="4.5" :cy="y" r="1.15"/><circle cx="9.5" :cy="y" r="1.15"/></g>
        </svg>
      </button>
      <span v-else class="queue-leading"><WebIcon :name="item.steering ? 'steer' : 'clock'" /></span>
      <small v-if="item.project_id !== (projectId || null)" :title="item.project_name || undefined">
        {{ item.project_name || (item.project_id ? '其他工程' : '默认工作区') }}
      </small>
      <span class="queued-text" :title="item.message">{{ item.message }}</span>
      <span v-if="item.steering" class="queue-state" role="status">等待当前操作完成</span>
      <template v-else>
        <button class="queue-secondary" type="button" aria-label="编辑" title="撤回到输入框，替换当前草稿" :disabled="disabled || !!pending"
          @click="act(item, 'edit')"><WebIcon name="edit" /></button>
        <button class="queue-secondary" type="button" aria-label="删除" title="从队列删除" :disabled="disabled || !!pending"
          @click="act(item, 'delete')"><WebIcon name="trash" /></button>
        <button v-if="item.can_steer" class="queue-steer" type="button" :disabled="disabled || !!pending"
          title="完成当前操作后，优先处理这条消息" @click="act(item, 'steer')">
          <WebIcon name="steer" />引导
        </button>
      </template>
      </div>
    </li>
    </TransitionGroup>
  </div>
</template>

<style scoped>
.queue-viewport { --row: 2.32rem; --rows: 4; height: calc(var(--row) * var(--rows) + .94rem);
  position: relative; max-height: 23dvh; overflow-y: auto; overflow-x: hidden; overflow-anchor: none;
  scrollbar-width: thin; overscroll-behavior: contain; margin-inline: .08rem; }
.queue-viewport[data-size="0"] { height: 0; visibility: hidden; }
.queue-viewport[data-size="1"] { --rows: 1; }
.queue-viewport[data-size="2"] { --rows: 2; }
.queue-viewport[data-size="3"] { --rows: 3; }
.chat-queue { position: relative; list-style: none; padding: .32rem .4rem .62rem; margin: 0; }
.chat-queue li { position: relative; height: var(--row); }
.queue-row, .queue-error { display: flex; align-items: center; gap: .18rem; min-width: 0; height: var(--row, 2.2rem);
  color: var(--muted); font-size: .91rem; padding: 0 .15rem; border-radius: var(--menu-item-radius, .56rem); }
.queue-viewport:not(.moving) .queue-row:is(:hover,:focus-within) { background: var(--subtle); }
.queue-viewport:not(.moving) .queue-row:is(:hover,:focus-within) .queued-text, .is-dragging .queued-text { color: var(--ink); }
.queue-leading { flex: none; width: 1.75rem; display: grid; place-items: center; }
.queue-leading svg { width: .92rem; height: .92rem; }
.queue-viewport .queue-grip { cursor: grab; touch-action: none; }
.queue-viewport.moving, .queue-viewport.moving .queue-grip { cursor: grabbing; user-select: none; }
.chat-queue .is-dragging { z-index: 1; transition: none; }
.chat-queue .is-dragging .queue-row { background: var(--surface); translate: 0 var(--drag-y, 0px);
  box-shadow: 0 0 0 1px var(--line), 0 2px 7px #0001; }
.is-dragging .queue-grip { color: var(--ink); }
.queued-text, .chat-queue small { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.queued-text { color: var(--control); flex: 1; min-width: 0; margin-right: .5rem; }
.chat-queue small { max-width: 22%; font-size: .78rem; padding-right: .32rem; }
.queue-state { flex: none; padding-inline: .42rem; font-size: .83rem; }
.chat-queue button, .queue-error button { flex: none; display: inline-flex; align-items: center; justify-content: center;
  gap: .22rem; height: 1.75rem; min-width: 1.75rem; border: 0; border-radius: var(--pill, 4px);
  background: none; color: var(--muted); font-size: .84rem; padding: 0 .3rem; }
.chat-queue .queue-grip { color: var(--quiet); opacity: .76; }
.chat-queue .queue-steer { padding-inline: .35rem .48rem; gap: .27rem; }
@media (hover: hover) {
  .queue-row:not(:hover,:focus-within) .queue-secondary, .moving .queue-secondary { opacity: 0; pointer-events: none; }
  .moving .queue-steer { opacity: .4; }
}
.chat-queue button:hover:enabled, .queue-error button:hover { color: var(--ink); background: var(--wash); }
.chat-queue .queue-steer:is(:hover, :focus-visible):enabled,
.chat-queue button[aria-label="删除"]:hover:enabled { color: var(--error); }
.chat-queue button svg, .queue-error button svg { width: .96rem; height: .96rem; }
.queue-error { justify-content: space-between; color: var(--error); }
@media (prefers-reduced-motion: no-preference) {
  .queue-viewport { transition: height .2s cubic-bezier(.22,.8,.28,1), visibility .2s; }
  .queued-move, .queued-enter-active, .queued-leave-active { transition: transform .16s ease-out, opacity .14s; }
  .queued-enter-from, .queued-leave-to { opacity: 0; transform: translateY(4px); }
  .queued-leave-active { position: absolute !important; inset-inline: .35rem; pointer-events: none; }
  .queue-row { transition: translate .13s ease-out, scale .13s ease-out, box-shadow .13s, background-color .13s; }
  .is-dragging .queue-row { scale: 1.008 1.04; transition-property: scale, box-shadow, background-color; }
  .chat-queue button { transition: background-color .12s, color .12s, opacity .12s; }
}
</style>
