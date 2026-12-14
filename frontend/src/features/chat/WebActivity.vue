<script setup lang="ts">
import { computed } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import type { ToolCount } from './chat';

const props = defineProps<{
  turnId: number; tools: ToolCount[]; current?: string; progress?: string;
}>();

const names: Record<string, string> = {
  list_projects: '查看工程', list_files: '浏览目录', read_file: '读取文件', search_files: '搜索文件',
  list_tickets: '查看工单列表', read_ticket: '查看工单', probe_environment: '检查执行环境',
  run_command: '处理命令', save_file: '处理文件写入', save_contract: '处理工程规则',
  list_knowledge: '查看资料库', search_materials: '检索参考资料', knowledge_search: '搜索资料库',
  read_knowledge: '阅读资料', search_official_docs: '检索官方文档', read_official_doc: '阅读官方文档',
  list_official_docs: '查看文档目录', check_sdk_declaration: '核对接口声明',
};
const label = (name: string) => names[name] || '执行操作';
const caption = computed(() => {
  if (props.progress && props.progress !== '正在处理') return props.progress;
  if (props.current) return '正在' + label(props.current);
  const failed = props.tools.reduce((n, tool) => n + tool.failed, 0);
  const done = props.tools.reduce((n, tool) => n + tool.succeeded, 0);
  if (failed) return '共 ' + (done + failed) + ' 项操作，' + failed + ' 项未成功';
  return '已完成 ' + done + ' 项操作';
});
</script>

<template>
  <details class="web-activity" :data-turn-id="turnId">
    <summary>
      <span v-if="progress" class="pulse" aria-hidden="true"></span>
      <WebIcon v-else name="list" />
      <span role="status">{{ caption }}</span><WebIcon name="down" />
    </summary>
    <ul class="web-activity-body">
      <li v-for="tool in tools" :key="tool.name">
        {{ label(tool.name) }}
        <span v-if="tool.succeeded">{{ tool.succeeded }} 次</span>
        <span v-if="tool.failed" class="failure">{{ tool.failed }} 次未成功</span>
      </li>
      <li v-if="current">{{ label(current) }} <span>进行中</span></li>
    </ul>
  </details>
</template>

<style scoped>
.web-activity { color: var(--muted); font-size: .9rem; min-width: 0; }
summary { display: flex; align-items: center; gap: .5rem; min-height: 2.5rem; width: fit-content;
  list-style: none; cursor: pointer; }
summary:hover { color: var(--ink); }
summary::-webkit-details-marker { display: none; }
summary :deep(svg) { width: 1rem; height: 1rem; flex: none; }
summary :deep(svg:last-child) { width: .85rem; }
details[open] summary :deep(svg:last-child) { transform: rotate(180deg); }
.web-activity-body { margin: .1rem 0 .55rem .47rem; padding-left: 1rem; list-style: none;
  border-left: 1px solid var(--line); max-height: 32vh; overflow: auto; }
li { padding: .25rem 0; }
li span { margin-left: .55rem; font-variant-numeric: tabular-nums; }
.failure { color: var(--error); }
</style>
