<script setup lang="ts">
import { computed, ref } from 'vue';
import { copy } from '../../platform/context-menu';
import { executionChannelLabel, executionModeLabel, type ExecutionEnvironmentData } from './execution-environment';

const props = defineProps<{ configuration: ExecutionEnvironmentData; receipt?: boolean }>();

const summary = computed(() => props.configuration.summary ?? {});
const mode = computed(() => props.configuration.after_mode
  ?? (props.configuration.mode ? props.configuration.mode === 'local' ? 'local' : 'remote' : undefined));
const channel = computed(() => summary.value.transport ?? props.configuration.mode ?? undefined);
const fields = computed(() => {
  const item = summary.value;
  const rows = [
    { label: '节点别名', value: item.alias },
    { label: '连接地址', value: item.endpoint },
    { label: '远端端口', value: item.remote_port },
    { label: '工作目录', value: item.remote_work_root },
    { label: '环境脚本', value: item.remote_env },
    { label: '远端 Python', value: item.remote_python },
    { label: 'SSH 主机密钥记录', value: item.known_hosts },
    { label: '设备编号', value: item.device_ordinal },
    { label: '可见设备', value: item.visible_devices },
  ];
  return rows.map(({ label, value }) => ({ label, value: Array.isArray(value) ? value.join('、') : value }))
    .filter(({ value }) => value !== undefined && value !== '');
});

const credentials = computed(() => {
  const item = summary.value;
  const presence = props.configuration.token_env_presence ?? {};
  return [...new Set([item.token_env, item.jupyter_token_env, item.proxy_auth_env, ...Object.keys(presence)])]
    .filter((name): name is string => typeof name === 'string' && /^[A-Za-z_][A-Za-z0-9_]*$/.test(name))
    .map(name => ({ name, presence: presence[name] === true ? '已设置' : presence[name] === false ? '未设置' : '状态未知' }));
});

const probeLabels: Record<string, string> = {
  not_requested: '未请求', pending: '正在探测', ok: '通过', failed: '失败', auth_required: '需要认证',
  unavailable: '不可用', timed_out: '已超时',
};
const probeStatus = computed(() => {
  const status = props.configuration.probe?.status ?? 'not_requested';
  return Object.hasOwn(probeLabels, status) ? probeLabels[status] : '状态未知';
});
const probeSummary = computed(() => props.configuration.probe?.summary);
const probeTools = computed(() => ['ssh', 'cmake', 'bisheng', 'npu-smi']
  .filter(tool => probeSummary.value?.tools?.[tool] === true).join('、'));
const steps = computed(() => props.configuration.next_steps ?? []);
const unresolvedLabels: Record<string, string> = {
  mode: '执行模式和连接通道', alias: '节点别名', known_hosts: 'SSH 主机密钥记录', remote_python: '远端 Python',
  remote_env: '环境脚本', remote_work_root: '远端工作目录', endpoint: '连接地址', remote_port: '远端端口',
  token_env: '工作节点令牌的环境变量名', jupyter_token_env: 'Jupyter 令牌的环境变量名',
  proxy_auth_header: '代理认证请求头名称', proxy_auth_env: '代理凭据的环境变量名',
  config_override: '工作台启用了配置文件覆盖',
};
const unresolved = computed(() => (props.configuration.unresolved ?? [])
  .map(field => Object.hasOwn(unresolvedLabels, field) ? unresolvedLabels[field] : field));
const copyStatus = ref('');

async function copyContent(event: MouseEvent, text: string, success: string) {
  const origin = event.currentTarget;
  if (!(origin instanceof Element)) return;
  try {
    await copy(text, origin);
    copyStatus.value = success;
  } catch {
    copyStatus.value = '请选中文本后按 Ctrl+C。';
  }
}
</script>

<template>
  <div class="environment-details" :class="{ 'environment-receipt': receipt }">
    <p v-if="receipt" class="environment-transition">
      <strong>执行模式</strong> {{ executionModeLabel(configuration.before_mode) }} → {{ executionModeLabel(mode) }}
    </p>
    <dl class="environment-fields">
      <template v-if="!receipt">
        <dt v-if="configuration.before_mode">当前模式</dt>
        <dd v-if="configuration.before_mode">{{ executionModeLabel(configuration.before_mode) }}</dd>
        <dt>提议模式</dt><dd>{{ executionModeLabel(mode) }}</dd>
      </template>
      <dt v-if="channel">连接通道</dt><dd v-if="channel">{{ executionChannelLabel(channel) }}</dd>
      <template v-for="field in fields" :key="field.label">
        <dt>{{ field.label }}</dt><dd><code>{{ field.value }}</code></dd>
      </template>
      <dt v-if="credentials.length">凭据环境变量</dt>
      <dd v-if="credentials.length" class="environment-credentials">
        <div v-for="item in credentials" :key="item.name"><code>{{ item.name }}</code> · {{ item.presence }}</div>
      </dd>
      <dt v-if="!receipt">确认后探测</dt><dd v-if="!receipt">{{ configuration.run_probe ? '请求探测' : '未请求' }}</dd>
      <dt v-if="receipt">探测结果</dt><dd v-if="receipt">{{ probeStatus }}</dd>
    </dl>
    <p v-if="receipt && configuration.probe?.message">{{ configuration.probe.message }}</p>
    <dl v-if="receipt && probeSummary" class="environment-fields">
      <template v-if="probeSummary.system || probeSummary.machine">
        <dt>运行系统</dt><dd>{{ [probeSummary.system, probeSummary.machine].filter(Boolean).join(' / ') }}</dd>
      </template>
      <template v-if="probeSummary.python_version">
        <dt>Python 版本</dt><dd>{{ probeSummary.python_version }}</dd>
      </template>
      <template v-if="probeTools"><dt>检测到的工具</dt><dd>{{ probeTools }}</dd></template>
      <template v-if="probeSummary.cann_env_present != null">
        <dt>检测到 CANN 环境</dt><dd>{{ probeSummary.cann_env_present ? '是' : '否' }}</dd>
      </template>
      <template v-if="probeSummary.devices">
        <dt>设备数</dt><dd>{{ probeSummary.devices.length }}</dd>
        <dt v-if="probeSummary.devices.length">设备标识</dt>
        <dd v-if="probeSummary.devices.length">{{ probeSummary.devices.join('、') }}</dd>
      </template>
      <template v-if="probeSummary.cann_candidate_count != null">
        <dt>CANN 候选数</dt><dd>{{ probeSummary.cann_candidate_count }}</dd>
      </template>
      <template v-if="probeSummary.python_count != null">
        <dt>Python 环境数</dt><dd>{{ probeSummary.python_count }}</dd>
      </template>
    </dl>
    <div v-if="!receipt && unresolved.length" role="status" class="environment-follow-up">
      <strong>待补充信息</strong>
      <ul><li v-for="(issue, index) in unresolved" :key="index">{{ issue }}</li></ul>
    </div>
    <div v-if="steps.length || configuration.open_tunnel_command" class="environment-follow-up">
      <div v-if="steps.length" class="environment-steps">
        <strong>后续步骤</strong>
        <button type="button" class="text-button" @click="copyContent($event, steps.join('\n'), '已复制后续步骤。')">复制后续步骤</button>
      </div>
      <ol v-if="steps.length"><li v-for="(step, index) in steps" :key="index">{{ step }}</li></ol>
      <div v-if="configuration.open_tunnel_command" class="environment-tunnel">
        <code>{{ configuration.open_tunnel_command }}</code>
        <button type="button" class="text-button"
          @click="copyContent($event, configuration.open_tunnel_command, '已复制隧道命令。')">复制隧道命令</button>
      </div>
      <p v-if="copyStatus" role="status">{{ copyStatus }}</p>
    </div>
  </div>
</template>

<style scoped>
.environment-details { margin-top: 6px; }
.environment-fields { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 4px 10px; margin: 6px 0 0; }
.environment-fields dt { color: var(--muted); }
.environment-fields dd { margin: 0; }
.environment-credentials { display: grid; gap: 3px; }
.environment-follow-up { margin-top: 8px; }
.environment-follow-up ul, .environment-follow-up ol { margin: 4px 0; padding-inline-start: 18px; }
.environment-follow-up li { white-space: pre-wrap; }
.environment-steps, .environment-tunnel { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
.environment-follow-up .text-button { min-height: 24px; padding: 0 5px; }
</style>
