<script setup lang="ts">
import { computed } from 'vue';
import type { Connection } from '../../api/workspace';
import type { ActiveTool, FileEdit, TurnTrace } from './chat';
import type { Comment } from './turnActivity';
import type { TraceReceipt } from './webFeed';
import { traceBlocks } from './trace';
import ReplyText from './ReplyText.vue';
import WebTraceGroup from './WebTraceGroup.vue';
import WebIcon from '../../app/WebIcon.vue';

const props = defineProps<{
  connection?: Connection; epoch: number; turnId: number; trace?: TurnTrace; edits?: FileEdit[];
  comments?: Comment[]; current?: ActiveTool | null; live: boolean; thinkingLive?: boolean; thinking?: string;
  receipts?: ReadonlyMap<number, TraceReceipt[]>;
}>();
const blocks = computed(() => traceBlocks(props.trace, props.comments ?? [], props.live));
</script>

<template>
  <div class="web-process web-trace" :data-turn-id="turnId">
    <template v-for="block in blocks" :key="block.kind === 'comment' ? 'message-' + block.id : 'tools-' + block.group.after">
      <article v-if="block.kind === 'comment'" class="web-commentary" :data-message-id="block.id">
        <ReplyText :text="block.text" :connection="connection" hide-copy />
      </article>
      <WebTraceGroup v-else-if="block.group.last_id || current || thinkingLive" :group="block.group"
        :connection="connection" :epoch="epoch" :turn-id="turnId" :edits="edits" :live="block.live"
        :receipts="receipts?.get(block.group.after)"
        :current="current" :thinking-live="thinkingLive" :thinking="block.live ? thinking : undefined" />
      <p v-else-if="block.live" class="web-activity trace-pending" role="status">
        <WebIcon name="activity" class="activity-live-icon" />正在处理
      </p>
    </template>
    <p v-if="trace?.stopped" class="web-activity trace-pending" role="status">
      <WebIcon name="hold" />本轮已中断
    </p>
  </div>
</template>

<style scoped>
.web-trace { min-width: 0; display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--process-gap); }
.web-commentary { min-width: 0; overflow-wrap: anywhere; }
.trace-pending { margin: 0; display: flex; gap: .56rem; align-items: center; min-height: 1.9rem; }
.trace-pending svg { width: 1.12rem; height: 1.12rem; }
</style>
