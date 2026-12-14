<script setup lang="ts">
import { computed } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { taskLink } from './activity';
import { isTemporaryWorkspacePath, webApprovalWorkspace, webCommandNotStarted, type Approval } from './approval';

const props = defineProps<{ approval: Approval; argumentsText: string; receiptText: string }>();
function fields(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}
const args = computed(() => props.approval.params ?? props.approval.arguments ?? {});
const params = computed(() => props.approval.kind === 'workspace' ? fields(args.value.params) : args.value);
const receipt = computed(() => fields(props.approval.receipt));
const workspace = computed(() => webApprovalWorkspace(props.approval));
const commandNotStarted = computed(() => webCommandNotStarted(props.approval));
const message = computed(() => {
  if (commandNotStarted.value) return '工作目录未通过检查，命令未启动。';
  switch (props.approval.status) {
    case 'rejected': return '已拒绝，未执行这项操作。';
    case 'expired': return '批准请求已过期。';
    case 'running': return '操作仍在执行，完成后会更新结果。';
    case 'unknown': return '未能确认执行结果，请先核对实际状态。';
    case 'failed': return '操作未成功。';
  }
  return '';
});
const facts = computed(() => {
  const r = receipt.value, p = params.value;
  const list: [string, string][] = [];
  function add(key: string, value: unknown) {
    if (typeof value === 'number' || (typeof value === 'string' && value.trim())) list.push([key, String(value)]);
  }
  const op = args.value.operation;
  add(op === 'register_project' ? '工程' : op === 'save_target' || op === 'bind_target' ? '执行环境' : '名称', r.name ?? p.name);
  if (workspace.value) add('工作区', workspace.value);
  else add('工程目录', p.root);
  add('路径', p.path);
  if (!isTemporaryWorkspacePath(r.working_directory)) add('工作目录', r.working_directory);
  if (props.approval.kind === 'run_command') {
    const cmd = p.command ?? p.argv;
    add('命令', Array.isArray(cmd) ? JSON.stringify(cmd) : cmd);
    add('退出码', r.exit_code);
    if (r.timed_out === true) add('执行状态', '已超时');
    else if (r.cancelled === true) add('执行状态', '已取消');
  }
  if (r.archived === true) add('工程状态', '已归档');
  if (typeof r.enabled === 'boolean') add('技能状态', r.enabled ? '已启用' : '已停用');
  add('提炼条数', r.cards);
  add('版本', r.version);
  if (!commandNotStarted.value) add('错误', r.error);
  add('清理错误', r.cleanup_error);
  return list;
});
const output = computed(() => {
  const streams = { '标准输出': receipt.value.stdout, '错误输出': receipt.value.stderr };
  return Object.entries(streams).flatMap(([name, data]) => {
    if (typeof data !== 'string' || !data.trim()) return [];
    return [{ name, text: data.length > 2400 ? data.slice(0, 2400) + '\n…其余内容见执行回执' : data }];
  });
});
const delivery = computed(() => {
  const id = params.value.ticket_id, version = receipt.value.id;
  return props.approval.status === 'succeeded' && args.value.operation === 'freeze_delivery' &&
    isWorkspaceId(id) && isWorkspaceId(version) ? taskLink(id, 'delivery-' + version) : '';
});
</script>
<template>
  <div class="web-receipt">
    <p v-if="message">{{ message }}</p>
    <dl v-if="facts.length" class="proposal-facts">
      <template v-for="[key, value] in facts" :key="key">
        <dt>{{ key }}</dt><dd>{{ value }}</dd>
      </template>
    </dl>
    <div v-for="stream in output" :key="stream.name">
      <small>{{ stream.name }}</small><pre>{{ stream.text }}</pre>
    </div>
    <a v-if="delivery" :href="delivery">查看交付版本</a>
    <details v-if="receiptText">
      <summary>执行回执</summary><pre>{{ receiptText }}</pre>
    </details>
    <details>
      <summary>操作参数与摘要</summary>
      <pre v-if="argumentsText !== '{}'">{{ argumentsText }}</pre>
      <dl class="proposal-facts">
        <dt>审批编号</dt><dd><code>{{ approval.id }}</code></dd>
        <dt>摘要</dt><dd><code>{{ approval.digest || '未返回' }}</code></dd>
      </dl>
    </details>
  </div>
</template>
<style scoped>
.web-receipt { display: grid; grid-template-columns: minmax(0, 1fr); gap: .42rem; }
.web-receipt dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: .3rem 1rem; margin: 0; }
.web-receipt :is(small, dt, summary) { color: var(--muted); }
.web-receipt summary { padding-block: .32rem; cursor: pointer; }
.web-receipt pre { max-height: min(18rem, 38vh); overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
.web-receipt dd { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
