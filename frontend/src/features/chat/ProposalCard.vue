<script setup lang="ts">
import { computed, ref, useTemplateRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { budgetLabels, continuousResearchLabel, criterionText, durationText, executionTarget, isBudgetCount, isBudgetValue, unsetResearchLimits,
  type CriteriaChanges, type TicketBudget } from '../evidence/ticket';
import WebReceipt from './WebReceipt.vue';
import { approvalLabel, approvalState, approvalSubject, approvalTitle, isTemporaryWorkspacePath, webApprovalState, webApprovalWorkspace,
  type Approval, type ApprovalExecutionStage, type ApprovalExecutionTarget } from './approval';

const props = defineProps<{ approval: Approval; connection?: Connection; disabled?: boolean; web?: boolean; historical?: boolean }>();
const emit = defineEmits<{ update: [approval: Approval]; reveal: [] }>();
const disclosure = useTemplateRef<HTMLElement>('disclosure');
const busy = ref(false);
const feedback = ref('');
let reviewId: symbol | undefined;
const pending = computed(() => !props.historical && props.approval.status === 'pending');
function reveal(event: Event) {
  if (props.historical && event.target instanceof HTMLDetailsElement && event.target.open) emit('reveal');
}
const resumesTurn = computed(() => ['run_command', 'read_file', 'list_files', 'search_files', 'write_file',
  'edit_file', 'save_contract', 'create_ticket', 'steer_ticket', 'resume_ticket', 'restart_ticket', 'workspace']
  .includes(props.approval.kind));
const validId = computed(() => isWorkspaceId(props.approval.id));
const reviewable = computed(() => validId.value && /^[0-9a-f]{64}$/.test(props.approval.digest));
const rejectable = computed(() => props.web ? validId.value : reviewable.value);
const parameters = computed(() => props.approval.params ?? props.approval.arguments ?? {});
const workspaceOperation = computed(() => props.approval.kind === 'workspace' && typeof parameters.value.operation === 'string'
  ? parameters.value.operation : undefined);
const binding = computed(() => props.web && workspaceOperation.value === 'bind_target'
  ? props.approval.target_preview ?? {} : undefined);
const targetType = computed(() => ({ local: '本机', ssh: 'SSH', custom: '自定义' } as Record<string, string>)[binding.value?.type ?? '']);
const workspaceDetails = computed(() => {
  const values = parameters.value.params;
  if (!workspaceOperation.value || !values || typeof values !== 'object' || Array.isArray(values)) return [];
  const labels: Record<string, string> = {
    root: '工程目录', project_id: '工程编号', ticket_id: '工单编号', name: '名称', target: '执行目标',
    target_id: '目标编号', reason: '原因', budget: '额度', skill_id: '技能编号', enabled: '状态',
    path: '路径', url: '资料来源', ref: '版本引用', card_id: '记忆编号', target_version: '目标版本',
  };
  return Object.entries(values).map(([key, value]) => ({ key, label: labels[key] ?? key,
    value: typeof value === 'boolean' ? (value ? '启用' : '停用') : typeof value === 'string' ? value : reviewText(value),
    structured: value !== null && typeof value === 'object' }));
});
const argumentsText = computed(() => reviewText(parameters.value));
const receiptText = computed(() => props.approval.receipt == null ? '' : reviewText(props.approval.receipt));
const state = computed(() => busy.value && pending.value ? '正在提交决定…' : webApprovalState(props.approval));
const webWorkspace = computed(() => props.web ? webApprovalWorkspace(props.approval) : '');
const commandWorkspace = computed(() => {
  if (webWorkspace.value) return webWorkspace.value;
  const mode = parameters.value.workspace;
  if (mode === 'copy') return props.web ? '本轮临时工作目录' : '同轮工程副本';
  if (mode === 'fresh') return '全新工程副本';
  if (mode === 'project') return '原工程';
  return '';
});
const budgetDates = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });

function reviewText(value: unknown) {
  return JSON.stringify(value, (key, item) => {
    if (key === 'env') return item && typeof item === 'object' && !Array.isArray(item) ? Object.keys(item).sort() : [];
    return item;
  }, 2);
}

function commandText(command: unknown) {
  if (typeof command === 'string') return command;
  if (Array.isArray(command) && command.every(argument => typeof argument === 'string')) return JSON.stringify(command);
  return '';
}

const ticketProposal = computed(() => {
  const kind = props.approval.kind;
  if (kind !== 'create_ticket' && kind !== 'steer_ticket') return undefined;
  const params = parameters.value;
  const options = (kind === 'create_ticket' ? params.options : params.changes) as {
    criteria?: CriteriaChanges; continue_research?: boolean; budget_grant?: TicketBudget;
    environment?: { python?: string; env?: Record<string, unknown>; packages?: string[] };
  } | null | undefined;
  const contract = params.contract as { target?: string | (ApprovalExecutionTarget & { command?: unknown; env?: Record<string, unknown> });
    writable?: string[]; trusted_execution?: string[]; trusted_execution_paths?: string[];
    stages?: Record<string, unknown> } | undefined;
  const inlineTarget = typeof contract?.target === 'object' ? contract.target : undefined;
  const target = props.approval.execution_target ?? inlineTarget;
  const location = target ? executionTarget({ type: target.type, host: target.host }) :
    contract ? executionTarget(contract.target ?? 'local') : '';
  const environment = options?.environment;
  const changedKeys = Object.keys(environment?.env ?? {}).sort();
  const environmentKeys = changedKeys.length ? changedKeys : target?.environment_keys ?? Object.keys(inlineTarget?.env ?? {}).sort();
  const packages = target?.packages ?? environment?.packages ?? [];
  const python = target?.python ?? (props.approval.execution_target ? undefined : environment?.python);
  const device = [target?.product, target?.arch, target?.cann_version && `CANN ${target.cann_version}`].filter(Boolean).join(' · ');
  const orderedStages = props.approval.execution_stages;
  const specs = orderedStages ?? Object.entries(contract?.stages ?? {}).map(([name, raw]) => {
    const stage = raw && typeof raw === 'object' && !Array.isArray(raw)
      ? raw as Omit<ApprovalExecutionStage, 'name'> : { command: commandText(raw) };
    return { ...stage, name };
  });
  const stages = specs.map(stage => {
    const script = typeof stage.script === 'string' ? stage.script : undefined;
    return { name: stage.name, command: commandText(stage.command), verify: stage.verify ?? stage.name === 'verify',
      timeout: stage.timeout, verifiedField: stage.stdout_json?.verified, metricFields: Object.entries(stage.stdout_json?.metrics ?? {}),
      script, shortScript: !!script && script.length <= 720 && script.split('\n').length <= 12 };
  });
  const protectedPaths = [...new Set([...(contract?.trusted_execution ?? []), ...(contract?.trusted_execution_paths ?? [])])];
  const originals = Array.isArray(params.originals) ? params.originals.filter(item => item && typeof item.content === 'string')
    .map(item => ({ id: item.id, content: item.content as string })) : [];
  const fallback = kind === 'create_ticket' ? params.goal : params.message;
  const effectiveBudget = props.approval.execution_budget;
  const budget = effectiveBudget ?? options?.budget_grant ?? {};
  const hasDeadline = isBudgetValue('deadline_at', effectiveBudget?.deadline_at);
  return { originals: originals.length ? originals : typeof fallback === 'string' ? [{ id: 'goal', content: fallback }] : [],
    criteria: Object.entries(options?.criteria ?? {}), continueResearch: options?.continue_research,
    root: typeof params.root === 'string' ? params.root : undefined, contract, stages, protectedPaths,
    hasExecution: kind === 'create_ticket' && (!!contract || stages.length > 0), orderedStages: !!orderedStages,
    hasScript: stages.some(stage => stage.script !== undefined),
    hasOutputMapping: stages.some(stage => stage.verifiedField || stage.metricFields.length),
    wrapper: commandText(inlineTarget?.command), location, remote: (target?.type ?? contract?.target) === 'ssh',
    python: python || (target?.type === 'ssh' || contract?.target === 'ssh' ? 'python3（默认）' : '工作台默认 Python'),
    device: device || target?.resource_id, environmentKeys, changedEnvironment: changedKeys.length > 0, packages,
    budget: Object.entries(budget).filter(([key, value]) => isBudgetValue(key, value)),
    hasTimeLimit: isBudgetValue('max_seconds', budget.max_seconds) || hasDeadline,
    missingCounts: kind === 'create_ticket' && effectiveBudget && !options?.continue_research &&
      !isBudgetValue('max_seconds', budget.max_seconds) && !hasDeadline
      ? (['max_cycles', 'max_evals'] as const).filter(key => !isBudgetCount(budget[key])) : [],
    hasEffectiveBudget: effectiveBudget != null,
    unsetLimits: unsetResearchLimits(budget, hasDeadline),
  };
});

const operationLabel = computed(() => {
  const kind = props.approval.kind;
  if (workspaceOperation.value || (props.web && !pending.value)) return approvalTitle(props.approval);
  if (kind === 'run_command' && commandWorkspace.value) return `在${commandWorkspace.value}中运行命令`;
  if (kind === 'write_file') return '写入文件（可能覆盖原件）';
  if (kind === 'edit_file') return '修改原件';
  if (kind === 'create_ticket' && ticketProposal.value?.remote) return '上传源码副本并远端评测';
  if (kind === 'steer_ticket' && ticketProposal.value?.budget.length) return '调整工单额度';
  return approvalLabel(kind);
});

const operationFacts = computed(() => {
  const { root, path, ticket_id: ticketId, project_id: projectId } = parameters.value;
  return {
    root: typeof root === 'string' ? root : '',
    path: typeof path === 'string' ? path : '',
    ticketId: typeof ticketId === 'string' ? ticketId : '',
    projectId: typeof projectId === 'string' ? projectId : '',
  };
});

const operationSubject = computed(() => webWorkspace.value || approvalSubject(props.approval));

function plannedBudgetLabel(key: string) {
  return key === 'deadline_at' ? '授权截止' : budgetLabels[key as keyof TicketBudget] ?? key;
}

function plannedBudgetValue(key: string, value: number) {
  if (key === 'max_seconds') return durationText(value);
  if (key === 'deadline_at') {
    const timestamp = new Date(value * 1000);
    return Number.isFinite(timestamp.getTime()) ? budgetDates.format(timestamp) : '未记录';
  }
  return value;
}

watch([() => props.approval.id, () => props.connection?.id, () => props.connection?.origin,
  () => props.connection?.token], () => {
  reviewId = undefined;
  feedback.value = '';
  busy.value = false;
}, { flush: 'sync' });

watch(pending, (isPending, wasPending) => {
  const card = disclosure.value;
  if (!wasPending || isPending || feedback.value || !(card instanceof HTMLDetailsElement) || !card.open) return;
  const restoreFocus = card.contains(document.activeElement);
  card.open = false;
  if (restoreFocus) card.querySelector('summary')?.focus({ preventScroll: true });
});

async function decide(decision: 'approve' | 'reject') {
  const connection = props.connection;
  const allowed = decision === 'approve' ? reviewable.value : rejectable.value;
  if (!connection || !pending.value || !allowed || busy.value || props.disabled) return;
  const { id, digest } = props.approval;
  const key = Symbol();
  reviewId = key;
  busy.value = true;
  feedback.value = '';
  try {
    const result = await request<{ approval: Approval }>(`/approvals/${id}/${decision}`, connection,
      { expected_digest: reviewable.value ? digest : undefined,
        ...(resumesTurn.value ? { continue_turn: true } : {}) },
      { timeout: 120_000 });
    if (reviewId === key && result.approval.id === id) emit('update', result.approval);
  } catch (error) {
    if (reviewId !== key) return;
    feedback.value = error instanceof WorkspaceError && error.status === 409
      ? '动作状态已变更，请核对后再决定。' : messageFor(error);
    try {
      const latest = await request<Approval>(`/approvals/${id}`, connection);
      if (reviewId === key && latest.id === id) emit('update', latest);
    } catch { /* On reconnect the workspace reloads authoritative approval state. */ }
  } finally {
    if (reviewId === key) busy.value = false;
  }
}
</script>

<template>
  <component :is="web ? 'details' : 'section'" ref="disclosure" class="proposal-card approval-card" @toggle="reveal"
    :class="{ 'web-approval': web }" :data-approval-disclosure="web ? '' : undefined"
    :aria-label="`审批：${approvalLabel(approval.kind)}`">
    <summary v-if="web" class="approval-summary">
      <span class="approval-caption" :title="operationSubject ? `${operationLabel} · ${operationSubject}` : operationLabel">
        <strong>{{ operationLabel }}</strong><template v-if="operationSubject"> · {{ operationSubject }}</template>
      </span>
      <small class="approval-state" :class="{ 'needs-approval': pending }" role="status">{{ state }}</small>
      <span class="approval-chevron" aria-hidden="true"></span>
    </summary>
    <div v-if="web && !pending" class="approval-body">
      <slot>
        <WebReceipt :approval="approval" :arguments-text="argumentsText" :receipt-text="receiptText" />
      </slot>
    </div>
    <div v-else class="approval-body">
      <div v-if="!web" class="panel-head">
        <strong>{{ operationLabel }}</strong>
        <small role="status">{{ busy ? '正在提交决定…' : approvalState(approval.status) }}</small>
      </div>
      <p v-if="binding" class="approval-note">将更新工程的执行环境，后续工单会使用这个目标。绑定本身不会启动评测。</p>
      <p v-else-if="web && pending" class="approval-note">这项操作需要批准。你可以继续对话，其他已授权的操作仍可进行。</p>
      <p v-if="approval.subject && (!web || !isTemporaryWorkspacePath(approval.subject))">{{ approval.subject }}</p>
      <dl v-if="binding" class="proposal-facts">
        <dt>工程</dt><dd>{{ binding.project_name || '无法核对原工程' }}</dd>
        <dt>执行环境</dt><dd>{{ binding.target_name || '无法核对原目标' }}<template v-if="targetType"> · {{ targetType }}</template></dd>
        <template v-if="binding.host"><dt>SSH 目标</dt><dd>{{ binding.host }}</dd></template>
      </dl>
      <dl v-else-if="workspaceDetails.length" class="proposal-facts">
        <template v-for="detail in workspaceDetails" :key="detail.key">
          <dt>{{ detail.label }}</dt>
          <dd><pre v-if="detail.structured">{{ detail.value }}</pre><code v-else>{{ detail.value }}</code></dd>
        </template>
      </dl>
      <dl v-if="web && (operationFacts.path || operationFacts.ticketId || (operationFacts.projectId && !operationFacts.root) ||
        (!ticketProposal && operationFacts.root) || webWorkspace || approval.kind === 'run_command')" class="proposal-facts">
        <template v-if="webWorkspace && approval.kind !== 'run_command'">
          <dt>工作区</dt><dd>{{ webWorkspace }}</dd>
        </template>
        <template v-else-if="!ticketProposal && operationFacts.root && !webWorkspace">
          <dt>工程</dt><dd><code>{{ operationFacts.root }}</code></dd>
        </template>
        <template v-if="operationFacts.path">
          <dt>文件</dt><dd><code>{{ operationFacts.path }}</code></dd>
        </template>
        <template v-if="operationFacts.ticketId">
          <dt>工单</dt><dd><code>{{ operationFacts.ticketId }}</code></dd>
        </template>
        <template v-if="operationFacts.projectId && !operationFacts.root">
          <dt>工程编号</dt><dd><code>{{ operationFacts.projectId }}</code></dd>
        </template>
        <template v-if="approval.kind === 'run_command'">
          <dt>执行位置</dt><dd>本机</dd>
          <dt>工作目录</dt><dd>{{ commandWorkspace || '未返回' }}</dd>
        </template>
      </dl>
      <p v-if="approval.kind === 'run_command'">
        <template v-if="web && approval.default_workspace">命令在默认工作区运行，文件改动会保留。</template>
        <template v-else-if="parameters.workspace === 'copy' && web">同轮命令共享工作目录。有工程时使用工程副本。</template>
        <template v-else-if="parameters.workspace === 'copy'">同轮命令共享工程副本。建单时可以选取其中的文件。</template>
        <template v-else-if="parameters.workspace === 'fresh'">本次使用原工程的全新副本，执行完即移除。</template>
        <template v-else-if="!web || parameters.workspace === 'project'">在原工程中运行，文件改动会保留。</template>
        命令使用本机账户权限，仍可访问工作目录以外的资源。
      </p>
      <p v-if="web && approval.kind === 'write_file'">如果目标文件已经存在，本次写入将覆盖原件。</p>
      <p v-if="web && approval.kind === 'edit_file'">
        {{ approval.default_workspace ? '本次操作会修改目标文件，改动将保留在默认工作区。' : '本次操作会修改目标文件，改动将保留在工程中。' }}
      </p>
      <details v-if="web && approval.kind === 'run_command' && typeof parameters.command === 'string'">
        <summary>核对执行命令</summary>
        <pre><code>{{ parameters.command }}</code></pre>
      </details>
      <template v-if="ticketProposal">
        <div v-if="ticketProposal.originals.length" class="proposal-originals">
          <strong>{{ approval.kind === 'create_ticket' ? '委托原话' : '修订原话' }}</strong>
          <p v-for="(original, index) in ticketProposal.originals" :key="original.id ?? index">{{ original.content }}</p>
        </div>
        <p v-if="ticketProposal.continueResearch">
          <strong>{{ continuousResearchLabel }}</strong>。
          <template v-if="approval.kind === 'create_ticket' && ticketProposal.unsetLimits">{{ ticketProposal.unsetLimits }}。</template>
          已有授权和预算上限仍有效，已冻结的阶段版本可随时下载。
        </p>
        <dl v-if="(web && approval.kind === 'create_ticket') || ticketProposal.root || ticketProposal.contract || ticketProposal.location || ticketProposal.stages.length || ticketProposal.environmentKeys.length || ticketProposal.packages.length || ticketProposal.budget.length" class="proposal-facts">
          <dt v-if="ticketProposal.root">工程</dt><dd v-if="ticketProposal.root"><code>{{ ticketProposal.root }}</code></dd>
          <template v-if="ticketProposal.location">
            <dt>执行目标</dt><dd>{{ ticketProposal.location }}</dd>
            <dt>Python 解释器</dt><dd><code>{{ ticketProposal.python }}</code></dd>
          </template>
          <template v-else-if="web && approval.kind === 'create_ticket'">
            <dt>执行目标</dt><dd>未返回</dd>
          </template>
          <template v-if="ticketProposal.device">
            <dt>设备与版本</dt><dd>{{ ticketProposal.device }}</dd>
          </template>
          <template v-if="ticketProposal.environmentKeys.length">
            <dt>{{ ticketProposal.changedEnvironment ? '变更环境变量' : '环境变量' }}</dt>
            <dd><code>{{ ticketProposal.environmentKeys.join('、') }}</code></dd>
          </template>
          <template v-if="ticketProposal.packages.length">
            <dt>安装包</dt><dd><code>{{ ticketProposal.packages.join('、') }}</code></dd>
          </template>
          <template v-if="ticketProposal.contract">
            <dt>可写范围</dt><dd>{{ ticketProposal.contract.writable?.join('、') || (web && !ticketProposal.contract.writable ? '未返回' : '无') }}</dd>
          </template>
          <template v-else-if="web && approval.kind === 'create_ticket'">
            <dt>可写范围</dt><dd>未返回</dd>
          </template>
          <template v-if="ticketProposal.stages.length">
            <dt>评测阶段</dt><dd>{{ ticketProposal.stages.map(stage => stage.name).join('、') }}</dd>
          </template>
          <template v-for="[key, value] in ticketProposal.budget" :key="key">
            <dt>{{ plannedBudgetLabel(key) }}</dt><dd>{{ plannedBudgetValue(key, value) }}</dd>
          </template>
          <template v-for="key in ticketProposal.missingCounts" :key="key">
            <dt>{{ budgetLabels[key] }}</dt><dd>未设上限</dd>
          </template>
          <template v-if="web && approval.kind === 'create_ticket' && !ticketProposal.hasEffectiveBudget && !ticketProposal.budget.length">
            <dt>额度</dt><dd>未返回</dd>
          </template>
        </dl>
        <p v-if="approval.kind === 'create_ticket' && (ticketProposal.continueResearch || ticketProposal.hasTimeLimit)">
          批准后可关闭界面，保持工作台服务运行即可。<template v-if="ticketProposal.hasTimeLimit">时长上限不代表费用上限。</template>
        </p>
        <p v-if="ticketProposal.packages.length">工单批准的包及必要依赖只安装到评测临时虚拟环境，优先使用工程 wheelhouse。远端连不上 PyPI 时，工作台按目标平台从 PyPI 下载并转送 wheel，目标机仍会校验。</p>
        <p v-if="ticketProposal.hasExecution">评测使用冻结的源码副本，远端评测会上传该副本。命令和脚本以所选环境的账户权限运行，源码副本不提供系统级隔离。</p>
        <details v-if="ticketProposal.hasExecution" class="proposal-execution"
          :open="!web && (ticketProposal.hasOutputMapping || ticketProposal.hasScript) || undefined">
          <summary>{{ ticketProposal.hasScript ? '核对执行命令、校验字段与脚本' : ticketProposal.hasOutputMapping ? '核对命令与结果字段' : '核对执行命令与受保护文件' }}</summary>
          <component :is="ticketProposal.orderedStages ? 'ol' : 'ul'" v-if="ticketProposal.stages.length">
            <li v-for="stage in ticketProposal.stages" :key="stage.name">
              <strong>{{ stage.name }}</strong>
              <small v-if="stage.verify"> · 独立校验</small><small v-if="stage.timeout"> · 超时 {{ stage.timeout }} 秒</small>
              <pre v-if="stage.command">{{ stage.command }}</pre>
              <div v-if="stage.verifiedField || stage.metricFields.length" class="proposal-output">
                <small>标准输出 JSON</small>
                <p v-if="stage.verifiedField">正确性读取 <code>{{ stage.verifiedField }}</code>（布尔值）</p>
                <p v-for="[metric, field] in stage.metricFields" :key="metric">
                  指标 <code>{{ metric }}</code> 读取 <code>{{ field }}</code>
                </p>
              </div>
              <p v-else-if="stage.verify" class="proposal-output">正确性读取 <code>{result_path}</code> 中的 <code>verified</code>（布尔值）</p>
              <details v-if="stage.script !== undefined" class="proposal-script" :open="stage.shortScript || undefined">
                <summary>脚本正文 <code>{script}</code></summary>
                <pre><code>{{ stage.script }}</code></pre>
              </details>
            </li>
          </component>
          <p v-if="ticketProposal.wrapper">自定义执行器</p><pre v-if="ticketProposal.wrapper">{{ ticketProposal.wrapper }}</pre>
          <p v-if="ticketProposal.protectedPaths.length">受保护文件 {{ ticketProposal.protectedPaths.join('、') }}</p>
        </details>
        <template v-if="ticketProposal.criteria.length">
          <strong>验收条款</strong>
          <ul><li v-for="[id, criterion] in ticketProposal.criteria" :key="id">
            {{ criterion ? criterionText(criterion) : `删除条款 ${id}` }}
          </li></ul>
        </template>
        <p v-else-if="web && approval.kind === 'create_ticket'">验收条款未返回。</p>
        <p v-if="ticketProposal.continueResearch === false || (web && approval.kind === 'create_ticket' && !ticketProposal.continueResearch)">达标后收尾</p>
      </template>
      <details :open="!web && pending && !ticketProposal || undefined">
        <summary>已冻结的操作参数</summary>
        <pre>{{ argumentsText }}</pre>
        <p v-if="!web" class="approval-digest">摘要 <code>{{ approval.digest }}</code></p>
      </details>
      <details v-if="receiptText">
        <summary>执行回执</summary>
        <pre>{{ receiptText }}</pre>
      </details>
      <dl v-if="web" class="proposal-facts approval-digest">
        <dt>审批编号</dt><dd><code>{{ approval.id }}</code></dd>
        <dt>摘要</dt><dd><code>{{ approval.digest || '未返回' }}</code></dd>
      </dl>
      <p v-if="feedback" class="error" role="alert">{{ feedback }}</p>
      <p v-if="web && pending && !validId" class="approval-note">审批编号无法核对，暂时无法提交决定。</p>
      <p v-else-if="web && pending && !reviewable" class="approval-note">审批摘要无法核对。可以拒绝这项操作。</p>
      <p v-if="web && pending && resumesTurn" class="approval-note">原轮次仍可续接时，主聊会根据你的决定继续。</p>
      <div v-if="pending" class="panel-actions">
        <button class="secondary" type="button" :disabled="busy || disabled || !connection || !rejectable" @click="decide('reject')">拒绝</button>
        <button class="primary" type="button" :disabled="busy || disabled || !connection || !reviewable" @click="decide('approve')">{{ !web && resumesTurn ? '批准并继续' : '批准' }}</button>
      </div>
    </div>
  </component>
</template>

<style scoped>
.approval-card { margin: 8px 0; padding: 12px; border: 1px solid var(--line); border-radius: 12px; }
.approval-card pre { white-space: pre-wrap; overflow: auto; overflow-wrap: anywhere; max-height: 180px; }
.proposal-originals p { white-space: pre-wrap; overflow-wrap: anywhere; }
.proposal-facts { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 4px 12px; }
.proposal-facts dd { margin: 0; overflow-wrap: anywhere; }
.proposal-execution pre { margin-block: 4px 10px; }
.proposal-script { margin-bottom: 10px; }
.proposal-script pre { max-height: 300px; white-space: pre; overflow-wrap: normal; }
.proposal-output { margin-bottom: 8px; overflow-wrap: anywhere; }
.proposal-output p { margin: 2px 0; }
.approval-digest { overflow-wrap: anywhere; font-size: .85em; }
.web-approval {
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
  border-radius: 0;
}
.web-approval:not([open]) > .approval-body { display: none; }
.web-approval[open] > .approval-body { border-left: 2px solid var(--line); margin: .35rem .45rem; padding-left: 1rem; }
.web-approval .approval-caption strong { font-weight: 500; }
.web-approval .approval-caption { font-size: .93rem; }
.web-approval .approval-caption::before {
  content: ''; display: inline-block; margin-right: .57rem; width: .44rem; height: .44rem;
  border-radius: 50%; background: var(--muted); vertical-align: .15rem;
}
.web-approval:has(.needs-approval) .approval-caption::before { background: var(--accent); }
.approval-summary {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: .6rem;
  min-height: 44px;
  padding: .25rem .1rem;
  list-style: none;
  cursor: pointer;
}
.approval-summary::-webkit-details-marker { display: none; }
.approval-summary:hover { background: var(--wash); }
.approval-caption, .approval-state {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.approval-state { max-width: 40vw; color: var(--muted); }
.approval-state.needs-approval { color: var(--accent); font-weight: 600; }
.approval-chevron {
  width: .48rem;
  height: .48rem;
  margin-inline: .15rem;
  border-block-end: 1.5px solid currentColor;
  border-inline-end: 1.5px solid currentColor;
  color: var(--muted);
  transform: rotate(-45deg);
}
.web-approval[open] > .approval-summary .approval-chevron { transform: rotate(45deg); }
.web-approval .approval-body {
  min-width: 0;
  padding: .25rem .5rem .85rem;
  overflow-wrap: anywhere;
  font-size: .9em;
}
.web-approval .approval-digest, .approval-note { color: var(--muted); }
.web-approval .panel-actions button { min-height: 44px; }
</style>
