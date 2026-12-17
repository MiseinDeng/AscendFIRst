<script setup lang="ts">
import { computed, ref } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, type Connection } from '../../api/workspace';
import { downloadDelivery, sha256Pattern, ticketDeliveryReference } from '../evidence/download';
import { assessmentLabels, shortEvidence, ticketStopReason } from '../evidence/ticket';
import { taskLink, taskProgress, webTaskDeliveryHint, type BriefingDelivery, type Task } from './activity';

const props = defineProps<{
  ticketId: string; messageId: number; turnId: number; text: string; task?: Task; connection?: Connection; web?: boolean;
  prompt?: string; projectName?: string;
}>();
const emit = defineEmits<{ open: [event: MouseEvent] }>();
const downloading = ref('');
const error = ref('');
const briefing = computed(() => props.task?.ticket_briefing);
const title = computed(() => {
  const candidate = props.task?.title?.trim() || props.task?.goal?.trim();
  return candidate && !repeatsLongPrompt(candidate) ? candidate : props.projectName?.trim() || '后台工单';
});
const handoffDescription = computed(() => props.text && !repeatsLongPrompt(props.text) ? props.text : undefined);
const stage = computed(() => props.task ? taskProgress(props.task) : '等待工单状态');
const deliveryHint = computed(() => props.web && props.task && webTaskDeliveryHint(props.task) ? '有交付' : '');
const recent = computed(() => validDelivery(briefing.value?.last_delivery));
const met = computed(() => validDelivery(briefing.value?.last_met_delivery));
const assessment = computed(() => {
  const current = briefing.value?.assessment_status;
  if (current && assessmentLabels[current]) return `当前验收 · ${assessmentLabels[current]}`;
  const archived = briefing.value?.last_delivery?.status;
  return archived && assessmentLabels[archived] ? `最近交付验收 · ${assessmentLabels[archived]}` : '';
});
const stopReason = computed(() => shortEvidence(ticketStopReason(briefing.value?.stop_reason)));
const summary = computed(() => {
  const result = props.task?.summary;
  return result && result !== briefing.value?.stop_reason ? shortEvidence(result) : '';
});

function validDelivery(item?: BriefingDelivery | null) {
  return item && isWorkspaceId(item.id) && sha256Pattern.test(item.digest) ? item : undefined;
}

function repeatsLongPrompt(text: string) {
  const original = props.prompt?.trim();
  if (!original) return false;
  const limit = /\p{Script=Han}/u.test(original) ? 24 : 64;
  const prompt = original.replace(/\s+/g, ' ');
  const candidate = text.trim().replace(/\s+/g, ' ');
  return Array.from(prompt).length > limit && candidate.includes(prompt) ||
    /[\r\n]/.test(original) && candidate === prompt;
}

async function download(item: BriefingDelivery) {
  if (!props.connection || downloading.value) return;
  downloading.value = item.id;
  error.value = '';
  try { await downloadDelivery(props.connection, ticketDeliveryReference(props.ticketId, item.id, item.digest)); }
  catch (cause) { error.value = messageFor(cause); }
  finally { downloading.value = ''; }
}
</script>

<template>
  <article class="message assistant ticket-handoff" :class="{ 'web-handoff': web }" aria-label="后台研发工单" tabindex="-1"
    data-context-selection :data-message-id="messageId" :data-handoff-ticket="ticketId" :data-handoff-turn="turnId">
    <a v-if="web" class="handoff-link" :href="taskLink(ticketId)" :title="[title, stage, deliveryHint].filter(Boolean).join(' · ')"
      :aria-description="handoffDescription" @click="emit('open', $event)">
      <strong class="handoff-title">{{ title }}</strong>
      <small class="handoff-progress" aria-live="polite">
        <span class="handoff-stage">{{ stage }}</span><span v-if="deliveryHint" class="handoff-delivery"> · {{ deliveryHint }}</span>
      </small>
      <span class="handoff-arrow" aria-hidden="true">→</span>
    </a>
    <template v-else>
      <p>{{ text }}</p>
      <div class="handoff-state" aria-live="polite">
        <p><strong>{{ stage }}</strong><template v-if="assessment"> · {{ assessment }}</template><template v-if="stopReason"> · {{ stopReason }}</template></p>
        <p v-if="summary" class="handoff-summary">{{ summary }}</p>
      </div>
      <div class="message-links">
        <a :href="taskLink(ticketId)" @click="emit('open', $event)">查看工单</a>
        <button v-if="recent" type="button" class="text-button" :disabled="!!downloading || !connection" @click="download(recent)">
          {{ downloading === recent.id ? '正在校验下载…' : '下载交付' }}
        </button>
        <button v-if="met && met.id !== recent?.id" type="button" class="text-button" :disabled="!!downloading || !connection" @click="download(met)">
          {{ downloading === met.id ? '正在校验下载…' : '下载最近达标版' }}
        </button>
      </div>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
    </template>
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
