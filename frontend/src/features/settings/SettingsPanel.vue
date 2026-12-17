<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { sameWorkspace } from './unsaved';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { secondsFromHours } from '../evidence/ticket';
import '../models/management.css';

const props = defineProps<{ error: string; connection?: Connection; webPage?: 'policy' | 'advanced'; revision?: number }>();
const emit = defineEmits<{
  updated: [];
  models: []; project: []; skills: []; knowledge: [];
}>();

type Mode = 'confirm' | 'project_turbo' | 'unrestricted_turbo';
interface Approval {
  version: number; mode: Mode; roots: string[]; mounts: string[]; budget_grant: Record<string, number>;
}
interface Advanced {
  version: number;
  model_context_window: number | null;
  max_output_tokens: number | null;
  history_hot_cap: number;
  thinking_mode: 'auto' | 'off' | 'on' | 'adaptive';
  model_timeout: number;
  max_chat_calls: number | null;
  max_cycles: number | null;
  max_evals: number | null;
  max_repairs_per_cycle: number | null;
  auto_distill: boolean;
  protocol_compatibility: 'auto' | 'modern' | 'legacy';
}
const modes: { id: Mode; label: string; description: string; webDescription?: string }[] = [
  { id: 'confirm', label: '逐项确认', description: '模型修改文件、运行命令或创建工单前，需要逐项批准。' },
  { id: 'project_turbo', label: '工程内自动',
    description: '默认模式。当前工程可在预算内自动建单、运行副本命令。程序使用本机账户权限，可访问副本外文件和网络。',
    webDescription: '可在已授权工程内写新文件、在副本里运行命令并按额度建单。命令可访问本机账户可用的文件和网络。覆盖原件或超出范围时，助手可申请单次授权。' },
  { id: 'unrestricted_turbo', label: '全范围自动', description: '允许模型在工作台权限范围内修改文件和执行命令。新工单仍受授权预算约束。',
    webDescription: '允许按本机账户权限修改文件和执行命令，包括后台研发。已有预算和执行环境授权仍有效。超出范围时，助手可申请单次授权。' },
];
const approval = ref<Approval>();
const advanced = ref<Advanced>();
let savedAdvanced: Advanced | undefined;
let savedPolicy: Pick<Approval, 'mode'> & { roots: string; researchHours: string | number } | undefined;

function applyAdvanced(value: Advanced) {
  savedAdvanced = { ...value };
  advanced.value = value;
}
const roots = ref('');
const researchHours = ref<number | string>('');
const localError = ref('');
const notice = ref('');
const saving = ref('');
const loading = ref(false);
let reading: AbortController | undefined;
const numericBefore = [
  ['model_context_window', '全局上下文上限', 1], ['max_output_tokens', '全局单次生成上限（含思考）', 1],
  ['history_hot_cap', '历史热窗上限（主对话、规划器和编排器）', 1],
] as const;
const numericAfter = [
  ['model_timeout', '模型超时（秒）', 1], ['max_chat_calls', '每轮主对话调用上限', 1], ['max_cycles', '普通工单默认研究周期上限', 1],
  ['max_evals', '普通工单默认逻辑评测上限', 1], ['max_repairs_per_cycle', '单周期局部修复', 0],
] as const;

function nullableCount(key: string): key is 'max_chat_calls' | 'max_cycles' | 'max_evals' | 'max_repairs_per_cycle' {
  return key === 'max_chat_calls' || key === 'max_cycles' || key === 'max_evals' || key === 'max_repairs_per_cycle';
}

function applyPolicy(policy: Approval) {
  approval.value = policy;
  roots.value = policy.roots.join('\n');
  researchHours.value = policy.budget_grant.max_seconds === undefined ? '' : policy.budget_grant.max_seconds / 3600;
  savedPolicy = { mode: policy.mode, roots: roots.value, researchHours: researchHours.value };
}

function advancedChanges() {
  const fields = Object.entries(advanced.value ?? {});
  return Object.fromEntries(fields.filter(([key, value]) => key !== 'version' && value !== savedAdvanced?.[key as keyof Advanced]));
}

function hasUnsavedChanges() {
  if (props.webPage === 'advanced') return Object.keys(advancedChanges()).length > 0;
  return !!approval.value && !!savedPolicy && (approval.value.mode !== savedPolicy.mode || roots.value !== savedPolicy.roots ||
    researchHours.value !== savedPolicy.researchHours);
}
const dirty = computed(hasUnsavedChanges);

async function load(clear = false) {
  reading?.abort();
  const connection = props.connection;
  if (clear) {
    approval.value = advanced.value = undefined;
    localError.value = notice.value = '';
  }
  if (!connection) return;
  const cancel = reading = new AbortController();
  loading.value = true;
  localError.value = '';
  try {
    const [policy, options] = await Promise.all([
      props.webPage !== 'advanced' ? request<Approval>('/settings/approval', connection, undefined, { signal: cancel.signal }) : undefined,
      props.webPage !== 'policy' ? request<Advanced>('/settings/advanced', connection, undefined, { signal: cancel.signal }) : undefined,
    ]);
    if (cancel.signal.aborted) return;
    if (policy) applyPolicy(policy);
    if (options) applyAdvanced(options);
  } catch (error) { if (!cancel.signal.aborted) localError.value = messageFor(error); }
  finally { if (reading === cancel) loading.value = false; }
}

watch(() => props.connection, (connection, previous) => {
  if (props.webPage && sameWorkspace(connection, previous) && dirty.value) return;
  void load(true);
}, { immediate: true });
watch(() => props.revision, () => {
  if (!dirty.value && !saving.value) void load();
});
onBeforeUnmount(() => reading?.abort());

async function save(which: 'approval' | 'advanced') {
  const connection = props.connection;
  if (!connection || saving.value || loading.value) return;
  saving.value = which;
  localError.value = notice.value = '';
  try {
    if (which === 'approval' && approval.value) {
      const policy = approval.value;
      const budget = { ...policy.budget_grant };
      if (researchHours.value === '') delete budget.max_seconds;
      else {
        const seconds = secondsFromHours(researchHours.value);
        if (seconds === undefined) throw new Error('请输入有效的正数小时。');
        budget.max_seconds = seconds;
      }
      const saved = await request<Approval>('/settings/approval', connection, {
        expected_version: policy.version, mode: policy.mode, roots: roots.value.split('\n').map(path => path.trim()).filter(Boolean),
        mounts: policy.mounts, budget_grant: budget,
      }, { method: 'PUT' });
      if (connection !== props.connection) return;
      applyPolicy(saved);
    } else if (which === 'advanced' && advanced.value) {
      const changes = advancedChanges();
      for (const [key, , minimum] of [...numericBefore, ...numericAfter]) {
        if (!(key in changes)) continue;
        const value = changes[key];
        const optional = nullableCount(key) || key === 'model_context_window' || key === 'max_output_tokens';
        if (!(optional && value === null) && (typeof value !== 'number' || !Number.isSafeInteger(value) || value < minimum)) {
          throw new Error('请输入有效的整数设置。');
        }
      }
      if (advanced.value.model_timeout > 3600) throw new Error('模型超时最多 3600 秒。');
      const saved = await request<Advanced>('/settings/advanced', connection,
        { ...changes, expected_version: advanced.value.version }, { method: 'PUT' });
      if (connection !== props.connection) return;
      applyAdvanced(saved);
    }
    notice.value = '设置已保存。';
    emit('updated');
  } catch (error) {
    if (error instanceof WorkspaceError && error.status === 409) {
      try {
        if (which === 'approval') {
          const current = await request<Approval>('/settings/approval', connection);
          if (connection !== props.connection) return;
          const mode = approval.value?.mode;
          const draftRoots = roots.value;
          const draftHours = researchHours.value;
          const previous = savedPolicy;
          applyPolicy(current);
          if (props.webPage && previous) {
            if (mode && mode !== previous.mode && approval.value) approval.value.mode = mode;
            if (draftRoots !== previous.roots) roots.value = draftRoots;
            if (draftHours !== previous.researchHours) researchHours.value = draftHours;
          }
        } else {
          const current = await request<Advanced>('/settings/advanced', connection);
          if (connection !== props.connection) return;
          const changes = props.webPage ? advancedChanges() : {};
          applyAdvanced(current);
          Object.assign(advanced.value!, changes);
        }
        localError.value = props.webPage ? '设置已在其他窗口更新。请核对当前内容后再保存。'
          : '设置已在其他窗口更新，已载入最新版本。请核对后再保存。';
      } catch (cause) { localError.value = messageFor(cause); }
    } else localError.value = messageFor(error);
  } finally { saving.value = ''; }
}

function numeric(field: (typeof numericBefore)[number][0] | (typeof numericAfter)[number][0], event: Event) {
  if (!advanced.value) return;
  const text = (event.target as HTMLInputElement).value;
  if (field === 'model_context_window' || field === 'max_output_tokens' || nullableCount(field)) {
    advanced.value[field] = text === '' ? null : Number(text);
  } else advanced.value[field] = Number(text);
}

defineExpose({ hasUnsavedChanges, isSaving: () => !!saving.value });
</script>

<template>
  <form v-if="!webPage" method="dialog" class="panel-head">
    <h2 id="settings-title">工作区设置</h2>
    <button class="icon-button" aria-label="关闭设置">×</button>
  </form>
  <div class="management" :class="{ 'settings-editor': webPage }">
    <section v-if="!webPage" class="management-card">
      <h3>模型服务</h3>
      <div class="management-actions"><button type="button" class="secondary" :disabled="!connection" @click="emit('models')">模型、凭据和默认选择</button></div>
    </section>
    <section v-if="!webPage" class="management-card">
      <h3>当前工程与执行目标</h3>
      <div class="management-actions"><button type="button" class="secondary" :disabled="!connection" @click="emit('project')">管理工程与执行目标</button></div>
    </section>
    <section v-if="webPage !== 'advanced'" class="management-card">
      <h3>审批模式</h3>
      <form v-if="approval" class="management-stack" @submit.prevent="save('approval')">
        <fieldset class="management-stack" :disabled="!!saving || loading">
          <label v-for="mode in modes" :key="mode.id" class="management-check" :class="{ 'settings-policy-choice': webPage }">
            <input v-model="approval.mode" type="radio" name="approval-mode" :value="mode.id">
            <span><strong>{{ mode.label }}</strong><span v-if="!webPage"> · </span><span :class="{ 'management-muted': webPage }">{{ (webPage && mode.webDescription) || mode.description }}</span></span>
          </label>
          <label v-if="approval.mode === 'project_turbo'" class="management-stack">
            {{ webPage ? '额外允许的工程根目录，每行一个' : '允许工程根目录，每行一个' }}
            <textarea v-model="roots" rows="2"></textarea>
          </label>
          <label v-if="approval.mode !== 'confirm'" class="management-stack">单轮长时研发预授权（小时，可选）
            <input v-model.number="researchHours" type="number" min="0" step="any" placeholder="留空时按委托执行">
          </label>
          <p v-if="approval.mode !== 'confirm'" class="management-muted">{{ webPage
            ? '新工单会沿用此额度。工程规则也设有时长上限时采用较小值，超过上限需单次明确授权。'
            : '此值是主对话自动授权上限。持续委托没有另设时长时会沿用，超过上限可单次明确授权。' }}</p>
          <p v-if="approval.mode === 'unrestricted_turbo'" class="error" role="alert">
            模型可以当前账号的权限修改宿主机文件和执行命令，可能影响工作区外的数据。
          </p>
        </fieldset>
        <div class="management-actions"><button :class="webPage ? 'send' : 'secondary'" :disabled="!!saving || loading || (webPage === 'policy' && !dirty)">{{ saving ? '保存中…' : webPage ? '保存审批设置' : '保存审批模式' }}</button></div>
      </form>
      <p v-else-if="!localError" class="management-muted" role="status">{{ connection ? '正在读取审批模式…' : '连接工作台后可配置。' }}</p>
    </section>
    <section v-if="!webPage" class="management-card">
      <h3>技能与资料来源</h3>
      <div class="management-actions">
        <button type="button" class="secondary" :disabled="!connection" @click="emit('skills')">管理 Skills</button>
        <button type="button" class="secondary" :disabled="!connection" @click="emit('knowledge')">资料来源与长期记忆</button>
      </div>
    </section>
    <component :is="webPage === 'advanced' ? 'section' : 'details'" v-if="webPage !== 'policy'"
      :class="webPage === 'advanced' ? 'management-card' : 'management-details'">
      <summary v-if="!webPage">高级设置</summary>
      <h3 v-else>调用与研发</h3>
      <form v-if="advanced" class="management-stack" @submit.prevent="save('advanced')">
        <fieldset class="management-fields" :disabled="!!saving || loading">
          <label v-for="[key, title, min] in numericBefore" :key="key">{{ title }}
            <input type="number" step="1" :min="min" :value="advanced[key] ?? ''"
              :placeholder="key === 'history_hot_cap' ? undefined : '留空沿用模型设置'"
              :required="key === 'history_hot_cap'" @input="numeric(key, $event)">
          </label>
          <label>模型思考模式<select v-model="advanced.thinking_mode">
            <option value="auto">自动</option><option value="off">关闭</option><option value="on">开启</option><option value="adaptive">自适应</option>
          </select></label>
          <label v-for="[key, title, min] in numericAfter" :key="key">{{ title }}
            <input type="number" step="1" :min="min" :max="key === 'model_timeout' ? 3600 : undefined" :value="advanced[key] ?? ''"
              :placeholder="nullableCount(key) ? '留空不设默认上限' : undefined"
              :required="!nullableCount(key)" @input="numeric(key, $event)">
          </label>
          <label class="management-check"><input v-model="advanced.auto_distill" type="checkbox">对已授权工单自动提炼经验</label>
          <label>模型协议兼容字段<select v-model="advanced.protocol_compatibility">
            <option value="auto">自动</option><option value="modern">现代</option><option value="legacy">旧版兼容</option>
          </select></label>
        </fieldset>
        <p class="management-muted">主对话默认不限调用次数。设置上限后，同一条消息的主对话、临时编排器、建单准备和审批续接共用该上限。后台工单沿用各自的预算。</p>
        <p class="management-muted">热窗控制每个会话何时翻页。设得过小会频繁重读历史，降低缓存复用率。工单切换研究周期时可以继续当前会话。</p>
        <div class="management-actions"><button :class="webPage ? 'send' : 'secondary'" :disabled="!!saving || loading || (webPage === 'advanced' && !dirty)">{{ saving ? '保存中…' : '保存高级设置' }}</button></div>
      </form>
      <p v-else-if="!localError" class="management-muted" role="status">{{ loading ? '正在读取高级设置…' : '高级设置暂不可用。' }}</p>
    </component>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="error || localError" class="error" role="alert">{{ error || localError }}</p>
    <div v-if="webPage && localError && !approval && !advanced" class="management-actions">
      <button type="button" class="secondary" :disabled="loading" @click="load()">重新读取设置</button>
    </div>
  </div>
</template>
