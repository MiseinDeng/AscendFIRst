<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { attentionActionLabels, attentionRequest, type AttentionItem } from './attention';

const props = defineProps<{ connection: Connection; item: AttentionItem; compact?: boolean }>();
const emit = defineEmits<{ updated: [] }>();
const busy = ref('');
const error = ref('');
const submitted = ref('');
const id = computed(() => props.item.attention_id ?? props.item.id);
const record = computed(() => `${props.connection.id}/${props.item.owner_ticket_id}/${props.item.opened_event_id ?? id.value}`);
const actions = computed(() => (props.item.actions ?? []).filter(action => attentionRequest(props.item, action)));
const resolved = computed(() => props.item.status === 'resolved' || props.item.is_pending === false || Boolean(submitted.value));
const decision = computed(() => props.item.decision ?? submitted.value);

watch(record, () => { busy.value = ''; error.value = ''; submitted.value = ''; });

async function decide(action: string) {
  const change = attentionRequest(props.item, action);
  if (!change || busy.value || resolved.value) return;
  const current = record.value;
  busy.value = action;
  error.value = '';
  try {
    await request(change.path, props.connection, change.body);
    if (record.value === current) submitted.value = action;
  } catch (problem) {
    if (record.value === current) error.value = messageFor(problem);
  } finally {
    if (record.value === current) {
      busy.value = '';
      emit('updated');
    }
  }
}
</script>

<template>
  <article :id="!compact && id ? `attention-${id}` : undefined" class="evidence-attention" :class="{ compact }" tabindex="-1">
    <p>{{ item.reason || '待确认事项' }}</p>
    <p v-if="item.owner_ticket_id || item.round != null || item.mandate_version != null" class="metadata">
      <span v-if="item.owner_ticket_id">工单 {{ item.owner_ticket_id }}</span>
      <span v-if="item.round != null">第 {{ item.round }} 轮</span>
      <span v-if="item.mandate_version != null">授权 v{{ item.mandate_version }}</span>
    </p>
    <p v-if="resolved" class="metadata" role="status">
      {{ decision === 'approve' ? '已批准。' : decision === 'reject' ? '已拒绝。' : '事项已处理。' }}
    </p>
    <p v-else-if="item.is_current === false" class="metadata">关联轮次已结束。</p>
    <div v-else-if="actions.length" class="actions">
      <button v-for="action in actions" :key="action" type="button" class="secondary" :disabled="Boolean(busy)" @click="decide(action)">
        {{ busy === action ? '正在提交…' : attentionActionLabels[action] }}
      </button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <slot></slot>
  </article>
</template>

<style scoped>
.evidence-attention { padding: 11px 13px; border: 1px solid var(--line); border-radius: 9px; overflow-wrap: anywhere; }
.evidence-attention.compact { padding: 8px 9px; }
.evidence-attention:focus { outline: 2px solid var(--accent); outline-offset: 2px; }
p { margin: 0; }
.metadata { display: flex; flex-wrap: wrap; gap: 4px 12px; margin-top: 3px; color: var(--muted); font-size: 12px; }
.actions { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 8px; }
.error { margin-top: 5px; }
</style>
