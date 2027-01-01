<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';

const statusLabels = {
  disconnected: '未连接',
  checking: '正在检查连接…',
  missing: '未找到 Codex CLI',
  login_required: '需要登录',
  pending: '等待登录',
  ready: '已连接',
  error: '连接检查失败',
} as const;
const actionLabels = {
  connect: '正在检查连接…',
  login: '正在准备登录…',
  cancel: '正在取消…',
  disconnect: '正在断开连接…',
} as const;
const modeLabels = { isolated: '独立登录', shared: '复用本机 Codex 登录' } as const;
type Action = keyof typeof actionLabels;
type LoginMode = keyof typeof modeLabels;
interface CodexStatus {
  status: keyof typeof statusLabels;
  enabled: boolean;
  mode: LoginMode;
  model: string;
  effort: string;
  message?: string;
  login_url?: string;
}

const props = defineProps<{ connection: Connection }>();
const emit = defineEmits<{ updated: [] }>();
const info = ref<Omit<CodexStatus, 'login_url'>>();
const mode = ref<LoginMode>('isolated');
const loginLink = ref('');
const busy = ref<Action>();
const error = ref('');
const enabled = computed(() => info.value?.enabled === true);
const connected = computed(() => info.value?.status === 'ready' && enabled.value);
const status = computed(() => info.value?.status === 'ready' && !connected.value ? 'disconnected' : info.value?.status);
const canChooseMode = computed(() => !!info.value && !enabled.value && status.value !== 'pending' && status.value !== 'checking');
const connectMode = computed(() => enabled.value ? info.value?.mode ?? 'isolated' : mode.value);
const canLogIn = computed(() => status.value === 'login_required' && info.value?.mode === 'isolated' && connectMode.value === 'isolated');
const confirmReuse = computed(() => canChooseMode.value && mode.value === 'shared');
const connectLabel = computed(() => confirmReuse.value ? '确认复用并连接'
  : status.value === 'disconnected' || info.value?.mode !== connectMode.value ? '连接' : '重新检查');
const statusText = computed(() => busy.value ? actionLabels[busy.value] :
  status.value ? statusLabels[status.value] : error.value ? '' : '正在读取状态…');
let life: AbortSignal | undefined;
let currentRead: AbortController | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;

function safeLoginLink(value?: string): string {
  if (!value) return '';
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : '';
  } catch {
    return '';
  }
}

function apply({ login_url, ...next }: CodexStatus, action?: Action) {
  const wasEnabled = info.value?.enabled ?? false;
  info.value = next;
  if (next.status !== 'pending' || next.mode !== 'isolated') loginLink.value = '';
  else if (action === 'login') loginLink.value = safeLoginLink(login_url);
  if (action === 'disconnect' && next.status === 'disconnected' && !next.enabled) mode.value = 'isolated';
  if (next.enabled !== wasEnabled || action === 'disconnect' && !next.enabled) emit('updated');
}

function stopPolling() {
  clearTimeout(timer);
  currentRead?.abort();
  currentRead = undefined;
}

function scheduleStatusRead(signal: AbortSignal) {
  if (status.value === 'pending' || status.value === 'checking')
    timer = setTimeout(() => void readStatus(signal), 1200);
}

async function readStatus(active = life) {
  if (!active || active.aborted || currentRead || busy.value) return;
  const read = currentRead = new AbortController();
  const signal = AbortSignal.any([active, read.signal]);
  try {
    const result = await request<CodexStatus>('/codex', props.connection, undefined, { signal });
    signal.throwIfAborted();
    error.value = '';
    apply(result);
  } catch (cause) {
    if (!signal.aborted) error.value = messageFor(cause);
  } finally {
    if (currentRead === read) {
      currentRead = undefined;
      scheduleStatusRead(active);
    }
  }
}

async function perform(action: Action) {
  const signal = life;
  if (!signal || signal.aborted || busy.value || action === 'login' && !canLogIn.value) return;
  stopPolling();
  busy.value = action;
  error.value = '';
  const body = action !== 'connect' ? {}
    : connectMode.value === 'shared' ? { mode: 'shared', confirm_reuse: true } : { mode: 'isolated' };
  try {
    const result = await request<CodexStatus>('/codex/' + action, props.connection, body, { signal, timeout: 35000 });
    signal.throwIfAborted();
    apply(result, action);
  } catch (cause) {
    if (!signal.aborted) error.value = messageFor(cause);
  } finally {
    if (!signal.aborted) {
      busy.value = undefined;
      scheduleStatusRead(signal);
    }
  }
}

watch(() => props.connection, (_connection, _previous, cleanup) => {
  const active = new AbortController();
  life = active.signal;
  cleanup(() => {
    active.abort();
    stopPolling();
  });
  info.value = undefined;
  mode.value = 'isolated';
  loginLink.value = error.value = '';
  busy.value = undefined;
  void readStatus();
}, { immediate: true, flush: 'sync' });
</script>

<template>
  <section class="management-card" aria-labelledby="codex-connection-title">
    <div class="management-section-head">
      <h4 id="codex-connection-title">Codex CLI</h4>
      <small role="status">{{ statusText }}<template v-if="enabled && !busy && info"> · {{ modeLabels[info.mode] }}</template></small>
    </div>
    <p v-if="connected || canChooseMode" class="management-muted">
      {{ connected ? '规划器和编排器' : '接入后，规划器和编排器' }}可分别选用 Codex CLI<template
        v-if="connected && info?.model">（{{ info.model }}）</template>，相应的工单和临时协助内容将交给所选账号的 Codex 处理。
      主对话和临时对话仍使用普通模型。Codex 自带的终端在隔离目录中运行，不能直接联网。保存改动和正式评测沿用工作台授权。
      工单环境命令按工作台的审批设置和目标权限执行。SSH 会临时传输委托草稿。本地和自定义启动器可能直接在运行工作台的电脑上执行，需单独批准。
    </p>
    <p v-if="status === 'pending'" class="management-muted">
      {{ loginLink ? '请在浏览器中完成登录，工作台会自动更新连接状态。' : '如果还没有打开登录页面，可以取消后重新发起。' }}
    </p>
    <p v-else-if="status === 'checking'" class="management-muted">正在检查 Codex CLI、账号、模型和沙箱。</p>
    <p v-else-if="status === 'missing'" class="management-muted">请在运行工作台的电脑上安装 Codex CLI，再重新检查。</p>
    <p v-else-if="status === 'login_required' && info?.mode === 'shared'" class="management-muted">
      请先在运行工作台的电脑上登录 Codex，再重新检查。<template v-if="enabled">如要改用独立登录，请先断开连接。</template>
    </p>
    <p v-else-if="status === 'login_required'" class="management-muted">请为工作台的独立 Codex CLI 会话登录 ChatGPT。</p>
    <p v-else-if="status === 'error'" class="management-muted" :title="info?.message">
      {{ info?.message && /[\u4e00-\u9fff]/.test(info.message) ? info.message : '请确认运行工作台的电脑能使用 Codex CLI，再重试。' }}
    </p>
    <fieldset v-if="canChooseMode" class="codex-mode" :disabled="!!busy">
      <legend>登录方式</legend>
      <label v-for="(label, value) in modeLabels" :key="value">
        <input type="radio" name="codex-login-mode" :value="value" :checked="mode === value" @change="mode = value">
        {{ label }}
      </label>
    </fieldset>
    <p v-if="confirmReuse" id="codex-shared-warning" class="codex-shared-warning" role="alert">
      复用运行工作台的电脑上的 Codex 登录，共用同一账号的额度。CLI 会读取个人配置。
      工作台会关闭记忆、插件和已识别的 MCP 服务，其他个人配置或组织策略仍可能生效。断开接入后仍保留本机 Codex 登录。
    </p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <div v-if="info || error" class="management-actions">
      <template v-if="status === 'pending'">
        <a v-if="loginLink && !busy" class="secondary codex-login" :href="loginLink" target="_blank" rel="noopener noreferrer">在浏览器中打开登录页面</a>
        <button type="button" class="text-button" :disabled="!!busy" @click="perform('cancel')">取消登录</button>
      </template>
      <button v-else-if="status === 'checking'" type="button" class="text-button" :disabled="!!busy" @click="perform('cancel')">取消检查</button>
      <button v-else-if="canLogIn" type="button" class="secondary" :disabled="!!busy" @click="perform('login')">登录 ChatGPT</button>
      <button v-else-if="info && !connected" type="button" class="secondary" :disabled="!!busy"
        :aria-describedby="confirmReuse ? 'codex-shared-warning' : undefined" @click="perform('connect')">
        {{ connectLabel }}
      </button>
      <button v-else-if="!info" type="button" class="secondary" @click="readStatus()">重新读取</button>
      <button v-if="enabled" type="button" class="secondary" :disabled="!!busy" @click="perform('disconnect')">断开连接</button>
    </div>
  </section>
</template>

<style scoped>
.codex-login { display: inline-flex; align-items: center; text-decoration: none; }
.codex-mode { display: flex; flex-wrap: wrap; gap: .25rem 1rem; }
.codex-mode legend { margin-bottom: .25rem; padding: 0; font-size: .85rem; }
.codex-mode label { display: flex; align-items: center; gap: .35rem; font-size: .85rem; }
.codex-mode input[type="radio"] { width: auto; min-height: 0; margin: 0; padding: 0; accent-color: var(--brand-red); }
.codex-shared-warning { padding: .38rem .55rem; border-inline-start: 2px solid var(--brand-red); background: var(--brand-wash); font-size: .85rem; }
</style>
