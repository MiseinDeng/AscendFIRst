<script setup lang="ts">
import { computed } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { action, compactSteps, label, type ToolGroup } from './turnActivity';

const props = defineProps<{
  turnId: number; group: ToolGroup; settled?: boolean; elapsed?: string; embedded?: boolean;
}>();

const icon = (name?: string) => name === 'read_file' ? 'doc' : name === 'save_file' ? 'edit' :
  name === 'run_command' || name === 'terminal' ? 'terminal' :
  name?.startsWith('search_') || name === 'knowledge_search' ? 'find' :
  name === 'list_files' || name === 'list_projects' ? 'folder' : 'activity';
const current = computed(() => props.group.current);
const rows = computed(() => compactSteps(props.group.steps));
const totals = computed(() => {
  const { counts, steps } = props.group;
  if (counts?.length) return counts;
  const byName = new Map<string, { name: string; failed: number; succeeded: number }>();
  for (const step of steps) {
    const entry = byName.get(step.name) ?? { name: step.name, succeeded: 0, failed: 0 };
    ++entry[step.status];
    byName.set(step.name, entry);
  }
  return [...byName.values()];
});
const count = computed(() => totals.value.reduce((n, t) => n + t.failed + t.succeeded, 0));
const failed = computed(() => totals.value.reduce((n, t) => n + t.failed, 0));
const caption = computed(() => {
  const live = current.value;
  if (live) {
    const previous = props.group.steps.at(-1);
    const same = previous?.name === live.name && !live.target;
    const repeated = same ? totals.value.find(t => t.name === live.name) : undefined;
    const ordinal = repeated ? ' · 第 ' + (repeated.succeeded + repeated.failed + 1) + ' 次' : '';
    return '正在' + action(live.name, live.target) + ordinal;
  }
  const n = count.value;
  if (failed.value) return n === 1 ? label(totals.value[0].name) + '未成功'
    : '共 ' + n + ' 项操作，' + failed.value + ' 项未成功';
  if (totals.value.length === 1) {
    const { name } = totals.value[0];
    if (n === 1) return '已' + action(name, props.group.steps[0]?.target);
    if (name === 'terminal') return '终端操作 · ' + n + ' 次';
    if (name === 'run_command' && rows.value.length === 1 && rows.value[0].target)
      return '已运行 ' + rows.value[0].target + ' ' + n + ' 次';
    if (name === 'read_file' && props.group.steps.every(step => step.target)) {
      const files = [...new Set(props.group.steps.map(step => step.target))];
      if (files.length === n) {
        const names = files.join('、');
        return '已读取 ' + (n <= 3 && names.length <= 40 ? names : n + ' 个文件');
      }
    }
    return label(name) + ' ' + n + ' 次';
  }
  return props.settled ? '已完成 ' + n + ' 项操作' : n + ' 项操作 · ' + totals.value.map(t => label(t.name)).join('、');
});
</script>

<template>
  <component :is="embedded ? 'div' : 'details'" class="web-activity" :data-turn-id="turnId">
    <summary v-if="!embedded" :title="caption" :data-live="current ? true : undefined">
      <span class="activity-mark" aria-hidden="true">
        <template v-if="current">
          <WebIcon class="activity-live-icon" :name="icon(current.name)" />
          <span class="activity-pip"></span>
        </template>
        <WebIcon v-else :name="failed ? 'alert' : icon(group.steps.at(-1)?.name)" />
      </span>
      <span class="activity-caption" role="status">{{ caption }}</span>
      <span v-if="elapsed" class="activity-duration">{{ elapsed }}</span>
      <WebIcon class="activity-caret" name="right" />
    </summary>
    <ul class="web-activity-body" aria-label="工具记录">
      <li v-for="step in rows" :key="step.id">
        <WebIcon v-if="embedded" :name="step.status === 'failed' ? 'alert' : icon(step.name)" />
        <span>{{ step.status === 'succeeded' ? '已' : '' }}{{ action(step.name, step.target) }}</span>
        <small v-if="step.count > 1">{{ step.count }} 次</small>
        <small v-if="step.status === 'failed'" class="missed">未成功</small>
      </li>
      <li v-for="tool in group.counts" :key="tool.name">
        <span>{{ label(tool.name) }}</span>
        <small>{{ [tool.succeeded && tool.succeeded + ' 次成功', tool.failed && tool.failed + ' 次未成功'].filter(Boolean).join(' · ') }}</small>
      </li>
      <li v-if="current"><span>{{ action(current.name, current.target) }}</span><small>进行中</small></li>
    </ul>
  </component>
</template>

<style scoped>
.web-activity { min-width: 0; color: var(--muted); font-size: .85rem; line-height: 1.5; }
summary { display: flex; align-items: center; gap: .42rem; min-height: 1.95rem; width: fit-content; max-width: 100%;
  padding: .12rem .18rem .12rem 0; list-style: none; cursor: pointer; }
summary:is(:hover, :focus-visible) { color: var(--ink); }
summary::-webkit-details-marker { display: none; }
.activity-mark { flex: none; display: grid; place-items: center; width: 1rem; }
.activity-mark :deep(svg) { width: .91rem; height: .91rem; }
.activity-live-icon { display: none; }
.activity-caption { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
summary[data-live] .activity-caption { color: color-mix(in srgb, var(--ink) 76%, var(--muted)); }
.activity-duration { font-variant-numeric: tabular-nums; flex: none; white-space: nowrap; }
.activity-duration::before { content: '·'; margin-right: .4rem; }
.activity-caret { flex: none; width: .78rem; height: .78rem; }
details[open] .activity-caret { transform: rotate(90deg); }
.activity-pip { width: .38rem; height: .38rem; border-radius: 50%; background: var(--accent);
  box-shadow: 0 0 .32rem color-mix(in srgb, var(--accent) 28%, transparent);
  animation: activity-breathe 1.8s ease-in-out infinite; }
.web-activity-body { display: grid; gap: .25rem; margin: .18rem 0 .4rem .47rem; padding: .1rem 0 .1rem .96rem;
  list-style: none; border-inline-start: 1px solid var(--line); max-height: 32dvh; overflow: auto;
  overscroll-behavior: contain; scrollbar-width: thin; }
.web-activity-body li { display: flex; align-items: baseline; flex-wrap: wrap; gap: .12rem .75rem;
  overflow-wrap: anywhere; padding-block: .08rem; }
.web-activity-body small { font-size: .77rem; font-variant-numeric: tabular-nums; }
div.web-activity .web-activity-body { margin: 0; padding: 0; border: 0; max-height: none; overflow: visible; }
div.web-activity li { flex-wrap: nowrap; align-items: flex-start; gap: .45rem; }
div.web-activity li :deep(svg) { flex: none; width: 1em; height: 1em; margin-top: .23em; }
div.web-activity li span { min-width: 0; }
div.web-activity li small { flex: none; }
.missed { color: var(--error); }
@keyframes activity-breathe { 0%, 100% { opacity: .5; } 50% { opacity: 1; } }
@media (prefers-reduced-motion: reduce) { .activity-pip { animation: none; } }
</style>
