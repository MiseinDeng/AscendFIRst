<script setup lang="ts">
import { computed } from 'vue';
import type { TicketWorkCounts, TicketWorkItem } from './ticket';

const props = defineProps<{ items?: TicketWorkItem[]; counts?: TicketWorkCounts; live?: boolean; history?: boolean }>();
const roles: Record<TicketWorkItem['role'], string> = { planner: '规划器', coder: '编排器' };
const clock = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
function startTime(time?: string) {
  const stamp = Date.parse(time ?? '');
  return Number.isFinite(stamp) ? clock.format(stamp) : '';
}
const states: Record<TicketWorkItem['status'], string> = {
  queued: '已排队', running: '进行中', waiting: '等待中', finished: '已完成',
  suspended: '已暂停', cancelled: '已取消', blocked: '受阻', failed: '失败',
};
function displayBrief(item: TicketWorkItem) {
  const brief = item.brief?.trim() ?? '';
  if (item.kind === 'initial') {
    if (brief === 'Assess the objective and decide how to proceed.') return '分析目标并确定后续方案';
    if (brief === 'Implement and verify the approved request.') return '实施并验证已批准的任务';
  }
  if (item.kind === 'review') {
    if (brief === 'Review the new evidence against the current objective.') return '对照目标复核新证据';
    if (brief === 'Assess the returned evidence and decide whether more work is useful.') return '复核交回的证据并判断是否继续';
  }
  return brief;
}
const items = computed(() => (props.items ?? []).map(item => ({
  ...item, brief: displayBrief(item), summary: item.summary?.trim() ?? '',
  action: item.status === 'running' && typeof item.activity?.text === 'string' ? item.activity.text.trim() : '',
})));
const totals = computed(() => props.counts ?? {
  running: items.value.filter(item => item.status === 'running').length,
  queued: items.value.filter(item => item.status === 'queued').length,
  waiting: items.value.filter(item => item.status === 'waiting' || item.status === 'suspended').length,
  total: items.value.length,
});
const caption = computed(() => {
  const { running, queued, waiting, total } = totals.value;
  return [running && `${running} 项进行中`, queued && `${queued} 项排队`, waiting && `${waiting} 项等待`]
    .filter(Boolean).join(' · ') || `共 ${total} 项`;
});
// A refresh may reorder the most recently updated assignments. Keep concurrent
// workers still while their action text changes.
const active = computed(() => items.value.filter(item => item.status === 'running').sort((a, b) =>
  (a.role === b.role ? 0 : a.role === 'planner' ? -1 : 1)
    || (a.created_at ?? '').localeCompare(b.created_at ?? '') || a.id.localeCompare(b.id)));
const pending = computed(() => items.value.filter(item => ['queued', 'waiting', 'suspended'].includes(item.status)));
const feedback = computed(() => items.value.filter(item => item.summary && item.summary !== item.brief)
  .sort((a, b) => (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0)));
const pendingLabel = computed(() => {
  const { queued, waiting } = totals.value;
  return [queued && `${queued} 项排队`, waiting && `${waiting} 项等待`].filter(Boolean).join(' · ');
});
const notListed = computed(() => Math.max(0, totals.value.running - active.value.length));
const runningLabel = computed(() => {
  const { planning, implementing } = props.counts ?? {};
  if (typeof planning === 'number' && typeof implementing === 'number' && planning + implementing === totals.value.running) {
    return [planning && `规划器 ${planning}`, implementing && `编排器 ${implementing}`].filter(Boolean).join(' · ');
  }
  return `${totals.value.running} 项进行中`;
});
</script>

<template>
  <template v-if="live">
    <div v-if="active.length || totals.running || pendingLabel" class="ticket-activity" aria-label="委托活动">
      <ul v-if="active.length" class="live-assignments" :aria-label="'进行中 · ' + runningLabel">
        <li v-for="item in active" :key="item.id">
          <details class="assignment">
            <summary>
              <span class="actor">
                <svg viewBox="0 0 20 20" aria-hidden="true">
                  <g v-if="item.role === 'planner'"><circle cx="10" cy="10" r="7.7" /><path d="m13.6 6.4-2.2 5-5 2.2 2.2-5z" /></g>
                  <path v-else d="m6 5.5-4.3 4.4L6 14.5m8-9 4.3 4.4-4.3 4.6M11.6 3.2 8.4 16.8" />
                </svg>{{ roles[item.role] }}
              </span>
              <span v-if="item.action" class="action">{{ item.action }}</span>
              <span v-else-if="item.brief" class="assignment-brief">{{ item.brief }}</span>
              <span v-else class="action">{{ states[item.status] }}</span>
              <i class="working" aria-hidden="true"><i></i></i>
            </summary>
            <p v-if="item.action && item.brief && item.brief !== item.action"><span>委托</span>{{ item.brief }}</p>
            <div class="assignment-context">
              <span v-if="item.read_only">只读</span>
              <span v-if="item.kind === 'question'">咨询</span>
              <span v-if="startTime(item.created_at)">创建于 {{ startTime(item.created_at) }}</span>
              <span v-if="item.action && startTime(item.activity?.since)">当前动作始于 {{ startTime(item.activity?.since) }}</span>
            </div>
            <p v-if="item.summary && item.summary !== item.brief && item.summary !== item.action"><span>上次反馈</span>{{ item.summary }}</p>
          </details>
        </li>
      </ul>
      <p v-if="notListed" class="work-limit">{{ runningLabel }}<template v-if="active.length">，另有 {{ notListed }} 项未列出</template></p>
      <details v-if="pendingLabel && pending.length" class="pending-assignments">
        <summary>{{ pendingLabel }}</summary>
        <p v-for="item in pending" :key="item.id">
          <span>{{ roles[item.role] }} · {{ states[item.status] }}</span>{{ item.summary || item.brief }}
        </p>
      </details>
      <p v-else-if="pendingLabel" class="work-limit">{{ pendingLabel }}</p>
    </div>
  </template>
  <section v-else-if="history && (items.length || totals.total)" class="feedback">
    <h3>{{ feedback.length ? '近期反馈' : '委托记录' }}</h3>
    <ul v-if="feedback.length" class="feedback-list">
      <li v-for="item in feedback" :key="item.id">
        <div class="feedback-heading">
          <strong>{{ roles[item.role] }}</strong>
          <span v-if="item.brief" :title="item.brief">{{ item.brief }}</span>
          <time v-if="startTime(item.updated_at)" :datetime="item.updated_at">{{ startTime(item.updated_at) }}</time>
        </div>
        <p>{{ item.summary }}</p>
      </li>
    </ul>
    <TicketWork :items="items" :counts="counts" />
  </section>
  <details v-else-if="items.length || totals.total" class="ticket-work">
    <summary>委托进展<span> · {{ caption }}</span></summary>
    <ul v-if="items.length" aria-label="最近委托">
      <li v-for="item in items" :key="item.id">
        <p class="work-state">
          <strong>{{ roles[item.role] }} · {{ states[item.status] }}</strong>
          <span v-if="item.kind === 'question'">咨询</span>
          <span v-if="item.read_only">只读</span>
        </p>
        <p v-if="item.brief" class="work-text">{{ item.brief }}</p>
        <p v-if="item.summary && item.summary !== item.brief" class="work-text">
          <span>{{ item.status === 'finished' ? '结论' : item.status === 'failed' ? '原因' : '进展' }}</span> {{ item.summary }}
        </p>
      </li>
    </ul>
    <p v-if="!items.length" class="work-limit">暂无可显示的委托记录。</p>
    <p v-else-if="totals.total > items.length" class="work-limit">显示最近 {{ items.length }} 项，共 {{ totals.total }} 项。</p>
  </details>
</template>

<style scoped>
.ticket-work { border: 0; padding-block: 5px; min-width: 0; }
.ticket-work > summary {
  list-style: none; color: var(--muted); display: flex; align-items: center; flex-wrap: wrap; gap: .3rem;
  min-height: 1.9rem; font-size: .82rem;
}
.ticket-work > summary:hover { color: var(--ink); }
.ticket-work > summary::before {
  content: ''; width: .41rem; height: .41rem; margin-right: .34rem; border: solid currentColor;
  border-width: 0 1.3px 1.3px 0; transform: rotate(-45deg);
}
.ticket-work[open] > summary::before { transform: translate(.12rem, -.06rem) rotate(45deg); }
.feedback { min-width: 0; }
.feedback h3 { margin: 0 0 .55rem; font-size: .95rem; font-weight: 650; }
.feedback .feedback-list { border: 0; margin: 0; padding: 0; }
.feedback-list li { border: 0; padding: .44rem 0 .52rem; margin: 0; }
.feedback-heading { display: flex; gap: .66rem; align-items: baseline; font-size: .81rem; color: var(--muted); }
.feedback-heading strong { color: var(--control); font-size: .84rem; font-weight: 565; flex: none; }
.feedback-heading span { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.feedback-heading time { flex: none; margin-inline-start: auto; font-size: .75rem; font-variant-numeric: tabular-nums; }
.feedback-list p { margin: .35rem 0 0; font-size: .89rem; line-height: 1.74; overflow-wrap: anywhere; white-space: pre-wrap; }
summary { cursor: pointer; font-size: .88em; }
summary span, .work-state span, .work-text span, .work-limit { color: var(--muted); }
ul { list-style: none; padding: 0 0 0 10px; margin: 6px 0 0; border-inline-start: 1px solid var(--line); }
li { padding: 4px 0; }
li + li { margin-top: 4px; padding-top: 8px; border-top: 1px solid var(--line); }
.work-state { display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap; }
.work-text { margin-top: 3px; overflow-wrap: anywhere; white-space: pre-wrap; }
.work-limit { margin-top: 6px; }
.ticket-activity { min-width: 0; padding-block: .09rem; }
.live-assignments { border: 0; margin: 0; padding: 0; }
.live-assignments li { padding: 0; border: 0; margin: 0; }
.assignment, .pending-assignments { padding: 0; margin: 0; border: 0; }
.assignment summary {
  min-height: 2.56rem; display: grid; align-items: center; grid-template-columns: 4.9rem minmax(0, 1fr) 1rem;
  column-gap: .86rem; color: var(--ink); font-size: .89rem; line-height: 1.55; margin-inline: -.55rem; padding: .45rem .55rem;
  list-style: none; border-radius: var(--control-radius);
}
.assignment summary:hover, .assignment[open] summary { background: var(--ticket-wash); }
.assignment summary::-webkit-details-marker, .pending-assignments summary::-webkit-details-marker { display: none; }
.assignment .actor { display: flex; align-items: center; gap: .52rem; font-size: .83rem; font-weight: 500; color: var(--control); }
.actor svg { width: 1.03rem; height: 1.03rem; fill: none; stroke: currentColor; stroke-linecap: round; stroke-linejoin: round; stroke-width: 1.45; }
.assignment .assignment-brief, .assignment .action {
  display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: var(--ink);
}
.assignment[open] :is(.assignment-brief, .action) { white-space: normal; overflow-wrap: anywhere; }
.ticket-activity p span { color: var(--muted); margin-right: .62rem; font-size: .79rem; }
.ticket-activity p, .assignment-context { color: var(--muted); font-size: .82rem; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.assignment-context { display: flex; flex-wrap: wrap; gap: .2rem 1rem; font-size: .77rem; }
.assignment p, .assignment-context:not(:empty) { padding: .44rem .25rem .38rem 5.76rem; }
.working { width: 14px; height: 13px; display: flex; align-items: center; justify-content: center; gap: 2px; color: var(--muted); }
.working::before, .working::after, .working i { content: ""; height: 5px; width: 2px; background: currentColor; border-radius: 2px; }
.working i { height: 10px; }
.assignment summary:hover .working, .assignment[open] .working { height: 7px; width: 7px; margin-inline: 3px;
  border-bottom: 1.3px solid currentColor; border-right: 1.3px solid currentColor; transform: rotate(-45deg); }
.assignment[open] summary .working { transform: rotate(45deg); }
.assignment:is(:hover, [open]) summary .working::before, .assignment:is(:hover, [open]) summary .working::after,
.assignment:is(:hover, [open]) summary .working i { display: none; }
.pending-assignments summary { display: flex; gap: .58rem; align-items: center; width: fit-content;
  min-height: 2rem; list-style: none; font-size: .8rem; color: var(--muted); }
.pending-assignments summary:hover { color: var(--ink); }
.pending-assignments summary::after { content: ''; width: .38rem; height: .38rem; border: solid currentColor;
  border-width: 0 1.25px 1.25px 0; transform: translateY(-1px) rotate(45deg); }
.pending-assignments[open] summary::after { transform: translateY(2px) rotate(225deg); }
.pending-assignments p { padding: .28rem 0; }
@media (prefers-reduced-motion: no-preference) {
  .working::before, .working::after, .working i { animation: work-pulse 1.9s ease-in-out infinite; }
  .working::before { animation-delay: -.55s; }
  .working::after { animation-delay: -.22s; }
  li:nth-child(even) .working { animation: work-breathe 2.8s ease-in-out infinite; }
  .assignment summary { transition: background-color .15s; }
}
@keyframes work-pulse { 0%, 65%, 100% { transform: scaleY(.72); } 31% { transform: scaleY(1.4); } }
@keyframes work-breathe { 50% { opacity: .65; } }
@container (max-width: 33rem) {
  .assignment summary { grid-template-columns: 4.2rem minmax(0, 1fr) 1rem; gap: .03rem .46rem; }
  .assignment .actor { gap: .35rem; }
  .assignment p, .assignment-context:not(:empty) { padding-inline-start: 4.66rem; }
}
</style>
