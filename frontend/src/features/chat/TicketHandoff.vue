<script setup lang="ts">
import { computed } from 'vue';
import { taskLink, taskProgress, webTaskDeliveryHint, type Task } from './activity';

const props = defineProps<{
  ticketId: string; messageId: number; turnId: number; text: string; task?: Task;
  prompt?: string; projectName?: string;
}>();
const emit = defineEmits<{ open: [event: MouseEvent] }>();
const title = computed(() => {
  const candidate = props.task?.title?.trim() || props.task?.goal?.trim();
  return candidate && !repeatsLongPrompt(candidate) ? candidate : props.projectName?.trim() || '后台工单';
});
const handoffDescription = computed(() => props.text && !repeatsLongPrompt(props.text) ? props.text : undefined);
const stage = computed(() => props.task ? taskProgress(props.task) : '等待工单状态');
const deliveryHint = computed(() => props.task && webTaskDeliveryHint(props.task) ? '有交付' : '');

function repeatsLongPrompt(text: string) {
  const original = props.prompt?.trim();
  if (!original) return false;
  const limit = /\p{Script=Han}/u.test(original) ? 24 : 64;
  const prompt = original.replace(/\s+/g, ' ');
  const candidate = text.trim().replace(/\s+/g, ' ');
  return Array.from(prompt).length > limit && candidate.includes(prompt) ||
    /[\r\n]/.test(original) && candidate === prompt;
}

</script>

<template>
  <article class="message assistant ticket-handoff web-handoff" aria-label="后台研发工单" tabindex="-1"
    :data-message-id="messageId" :data-handoff-ticket="ticketId" :data-handoff-turn="turnId">
    <a class="handoff-link" :href="taskLink(ticketId)" :title="[title, stage, deliveryHint].filter(Boolean).join(' · ')"
      :aria-description="handoffDescription" @click="emit('open', $event)">
      <strong class="handoff-title">{{ title }}</strong>
      <small class="handoff-progress" aria-live="polite">
        <span class="handoff-stage">{{ stage }}</span><span v-if="deliveryHint" class="handoff-delivery"> · {{ deliveryHint }}</span>
      </small>
      <span class="handoff-arrow" aria-hidden="true">→</span>
    </a>
  </article>
</template>

<style scoped>
.message.ticket-handoff { border-inline-start: 2px solid var(--line); padding: 2px 12px; }
.handoff-state { margin-top: 4px; color: var(--muted); font-size: 13px; }
.handoff-summary { margin-top: 3px; }
.message-links { align-items: center; margin-top: 6px; }
.message-links button { font-size: inherit; }
.message.web-handoff {
  align-self: stretch;
  padding: 0;
  border: 0;
  border-block: 1px solid var(--line);
}
.handoff-link {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: .6rem;
  min-height: 44px;
  padding: .32rem .5rem;
  color: var(--ink);
  text-decoration: none;
}
.handoff-link:hover { background: var(--wash); }
.handoff-link:hover .handoff-title { text-decoration: underline; }
.handoff-title, .handoff-stage {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.handoff-progress { display: flex; min-width: 0; max-width: 40vw; color: var(--muted); }
.handoff-delivery { flex: none; white-space: pre; }
.handoff-arrow { color: var(--muted); }
</style>
