<script setup lang="ts">
import { computed, ref } from 'vue';
import { messageFor, type Connection } from '../../api/workspace';
import { downloadDelivery, isDeliveryReference } from '../evidence/download';
import { taskId, taskLink, taskStatus, taskTarget, type TaskTarget } from './activity';
import { visibleMessageText, type EvidenceRef, type Message } from './chat';

const props = defineProps<{ message: Message; connection?: Connection }>();
const emit = defineEmits<{ openTask: [event: MouseEvent, id: string, tab?: string, anchor?: string] }>();
const details = computed(() => ({ ...props.message.metadata, ...props.message }));
const card = computed(() => details.value.card);
const milestone = computed(() => details.value.kind === 'milestone');
const tickets = computed(() => {
  const item = card.value;
  return item?.tickets ?? [...item?.needs_attention ?? [], ...item?.newly_finished ?? [], ...item?.active ?? []];
});
const refs = computed(() => [
  ...details.value.evidence_refs ?? [],
  ...card.value?.evidence_refs ?? [],
]);
const delivery = computed(() => refs.value.find(ref => ref.kind === 'delivery' && isDeliveryReference(ref)));
const types: Record<string, string> = {
  task_briefing: '工单简报', comparison_card: '证据对照', diagnosis_card: '诊断证据',
  digest_card: '工作台摘要', decision_card: '决策记录',
};
const milestones: Record<string, string> = {
  human_block: '待处理', stage_delivery: '阶段交付', champion_upgrade: '冠军晋升',
  research_wait: '等待新证据', resource_throttle: '等候资源', completion: '任务完成', failure: '执行中断',
};
const milestoneKind = computed(() => details.value.milestone_kind);
const heading = computed(() => milestone.value
  ? milestones[milestoneKind.value ?? ''] ?? '任务进展'
  : types[card.value?.type ?? '']);
const acceptanceLabels: Record<string, string> = {
  met: '目标达成', not_met: '目标未达成', pending: '等待验收', budget_exhausted: '未通过验收',
};
const conclusion = computed(() => {
  if (milestone.value) {
    if (milestoneKind.value === 'resource_throttle') return undefined;
    if (milestoneKind.value === 'completion') return props.message.text.replace(/(持续研究已结束)，累计预算已用完$/, '$1');
    return visibleMessageText(props.message);
  }
  const item = card.value;
  const ticket = tickets.value[0];
  switch (item?.type) {
    case 'decision_card': return item.decision || item.title;
    case 'diagnosis_card': return item.diagnoses?.[0]?.diagnosis?.summary || item.diagnoses?.[0]?.diagnosis?.action;
    case 'comparison_card':
      if (item.comparability?.unknown_fields?.includes('cache_state')) return '观察值 · 缓存未知';
      if (item.comparability?.status === 'comparable') return '已记录可比的实测条件。';
      return '已记录测量值，比较条件见证据。';
    case 'digest_card':
      return `${item.needs_attention?.length ?? 0} 项待处理 · ${item.newly_finished?.length ?? 0} 项已结束`;
    case 'task_briefing':
      if (ticket?.progress_kind === 'agent_nonlinear') {
        return [ticket.title, ticket.research_progress?.summary_line].filter(Boolean).join(' · ');
      }
      return [ticket?.title, acceptanceLabels[ticket?.acceptance_state ?? ''] ||
        (ticket?.status && ticket ? taskStatus({ id: ticket.ticket_id, status: ticket.status }) : '')].filter(Boolean).join(' · ');
  }
  return undefined;
});
const otherResearch = computed(() => {
  const rows = card.value?.type === 'task_briefing' ? tickets.value.slice(1)
    : card.value?.type === 'digest_card' ? tickets.value : [];
  return rows.filter(ticket => ticket.progress_kind === 'agent_nonlinear' && ticket.research_progress?.summary_line);
});
const numbers = computed(() => {
  const comparison = card.value?.timing_summaries?.[0];
  const ticket = tickets.value[0];
  if (card.value?.type === 'comparison_card') {
    return [format(comparison?.pair_count, '', ' 组配对'), format(comparison?.median_reduction_percent, '中位数降幅 ', '%')].filter(Boolean);
  }
  if (ticket?.progress_kind === 'agent_nonlinear') return [];
  return [format(ticket?.best_kernel_us, '纯核 ', ' μs'), format(ticket?.best_e2e_us, '端到端 ', ' μs')].filter(Boolean);
});
function format(value: unknown, prefix: string, suffix: string) {
  return typeof value === 'number' && Number.isFinite(value) ? `${prefix}${Number(value.toPrecision(5))}${suffix}` : '';
}

const links = computed(() => {
  const item = card.value;
  const metadata = details.value;
  const tab = item?.type === 'decision_card' ? 'audit' : 'evidence';
  const targets = new Map<string, TaskTarget & { title?: string }>();
  function add(id: unknown, target: { tab?: string; anchor?: string; title?: string } = {}) {
    if (taskId(id) && !targets.has(id)) targets.set(id, { id, tab, ...target });
  }
  if (milestone.value) {
    add(metadata.owner_ticket_id, metadata.attention_id
      ? { tab: 'overview', anchor: `attention-${metadata.attention_id}` }
      : { ...milestoneTarget(refs.value, metadata.source_event_id) });
    add(metadata.parent_job_id, { tab: 'overview', title: '持续研究' });
    add(metadata.focus?.ticket_id);
  }
  for (const ticket of tickets.value) add(ticket.ticket_id, { title: ticket.title });
  for (const ref of item?.entity_refs ?? []) if (ref.kind !== 'project') add(ref.id);
  for (const target of item?.sync_amendment_targets ?? []) add(target.ticket_id, { title: target.title });
  if (heading.value) {
    for (const ref of refs.value) add(ref.ticket_id ?? taskTarget(ref.href ?? '')?.id);
    for (const ref of props.message.referenced_tickets ?? []) add(ref.id, { title: ref.title });
  }
  return [...targets.values()];
});

function milestoneTarget(items: EvidenceRef[], sourceEvent?: number) {
  const comparison = items.find(ref => ref.kind === 'comparison');
  if (comparison) return { tab: 'evidence', anchor: comparison.anchor };
  if (sourceEvent && items.some(ref => ref.kind === 'run')) return { tab: 'audit', anchor: `event-${sourceEvent}` };
  return { tab: 'evidence' };
}

const busy = ref(false);
const error = ref('');
async function download() {
  const reference = delivery.value;
  if (!props.connection || !reference || !isDeliveryReference(reference) || busy.value) return;
  busy.value = true;
  error.value = '';
  try { await downloadDelivery(props.connection, reference); }
  catch (cause) { error.value = messageFor(cause); }
  finally { busy.value = false; }
}
</script>

<template>
  <section v-if="heading" class="read-card" :data-card="milestone ? 'milestone' : card?.type">
    <strong>{{ heading }}</strong>
    <p v-if="conclusion">{{ conclusion }}</p>
    <p v-for="ticket in otherResearch" :key="ticket.ticket_id">
      {{ ticket.title || ticket.ticket_id }} · {{ ticket.research_progress?.summary_line }}
    </p>
    <p v-if="numbers.length" class="read-metrics">{{ numbers.join(' · ') }}</p>
    <div v-if="links.length || delivery" class="read-actions">
      <a v-for="(target, index) in links" :key="target.id" :href="taskLink(target.id, target.anchor, target.tab)"
        :title="target.title" :data-context-task="target.id" :data-context-tab="target.tab" :data-context-anchor="target.anchor"
        @click="emit('openTask', $event, target.id, target.tab, target.anchor)">
        {{ index === 0 ? '查看证据' : target.title || target.id }}
      </a>
      <a v-if="links[0]" :href="taskLink(links[0].id)" :data-context-task="links[0].id"
        @click="emit('openTask', $event, links[0].id, 'overview')">查看最新</a>
      <button v-if="delivery" class="text-button" type="button" :disabled="busy" @click="download">下载交付</button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </section>
</template>
