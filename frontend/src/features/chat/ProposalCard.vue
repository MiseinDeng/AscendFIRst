<script setup lang="ts">
import { computed, nextTick, ref, useTemplateRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import WebIcon from '../../app/WebIcon.vue';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { budgetLabels, continuousResearchLabel, criterionText, durationText, executionTarget, isBudgetCount, isBudgetValue, unsetResearchLimits,
  type CriteriaChanges, type TicketBudget } from '../evidence/ticket';
import WebReceipt from './WebReceipt.vue';
import ChatFileChange from './ChatFileChange.vue';
import { revealInFeed } from './revealInFeed';
import { approvalLabel, approvalState, approvalSubject, approvalTitle, isTemporaryWorkspacePath, isWorkApproval, terminalOperation, webApprovalState, webApprovalWorkspace, workCommandEnvironment,
  type Approval, type ApprovalExecutionStage, type ApprovalExecutionTarget } from './approval';

const props = defineProps<{ approval: Approval; connection?: Connection; disabled?: boolean; web?: boolean;
  historical?: boolean; expanded?: boolean; approvalBlocked?: string }>();
const emit = defineEmits<{ update: [approval: Approval]; reveal: [] }>();
const disclosure = useTemplateRef<HTMLElement>('disclosure');
const busy = ref(false);
const feedback = ref('');
const needsReadback = ref(false);
let reviewId: symbol | undefined;
const pending = computed(() => !props.historical && props.approval.status === 'pending');
function reveal(event: Event) {
  if (props.historical && event.target instanceof HTMLDetailsElement && event.target.open) emit('reveal');
  if (event.target === disclosure.value && event.target instanceof HTMLDetailsElement) {
    openPreview.value = event.target.open;
    if (props.web && openPreview.value) void nextTick(() => {
      if (openPreview.value) revealInFeed(disclosure.value);
    });
  }
}
const background = computed(() => isWorkApproval(props.approval));
const resumesTurn = computed(() => !background.value && ['run_command', 'read_file', 'list_files', 'search_files', 'write_file',
  'edit_file', 'save_contract', 'create_ticket', 'steer_ticket', 'resume_ticket', 'restart_ticket', 'workspace']
  .includes(props.approval.kind));
const validId = computed(() => isWorkspaceId(props.approval.id));
const reviewable = computed(() => validId.value && /^[0-9a-f]{64}$/.test(props.approval.digest));
const rejectable = computed(() => props.web ? validId.value : reviewable.value);
const parameters = computed(() => props.approval.params ?? props.approval.arguments ?? {});
const skill = computed(() => props.approval.kind === 'create_private_skill');
const openPreview = ref(!props.web || !!props.expanded);
watch(() => props.approval, () => {
  if (props.historical && openPreview.value) revealInFeed(disclosure.value);
}, { flush: 'post' });
const markdown = ref('');
const draftError = ref('');
const canApprove = computed(() => reviewable.value && !props.approvalBlocked && (!skill.value || !!markdown.value));
let draftVersion = 0;
async function previewSkill() {
  const c = props.connection, args = parameters.value, version = ++draftVersion;
  markdown.value = draftError.value = '';
  if (!c || !skill.value || !pending.value || !openPreview.value) return;
  if (!isWorkspaceId(args.draft_id) || typeof args.digest !== 'string' || !/^[0-9a-f]{64}$/.test(args.digest)) {
    draftError.value = '无法核对原草稿，请拒绝后重新发起。';
    return;
  }
  try {
    const draft = await request<{ draft_id: string; name: string; digest: string; scope: string; markdown: string }>(
      '/skills/drafts/' + args.draft_id, c);
    if (version !== draftVersion) return;
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(draft.markdown));
    const digest = Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, '0')).join('');
    if (version !== draftVersion) return;
    if (!draft.markdown || draft.scope !== 'workspace' || draft.draft_id !== args.draft_id ||
        draft.name !== args.name || draft.digest !== args.digest || digest !== args.digest) {
      draftError.value = '草稿和申请内容不一致，不能保存。';
      return;
    }
    markdown.value = draft.markdown;
  } catch (e) {
    if (version === draftVersion) draftError.value = e instanceof WorkspaceError && [404, 409].includes(e.status)
      ? '草稿已失效，请拒绝后在主对话重新发起。' : '暂时无法核对草稿。请检查连接或重新读取。';
  }
}
watch([() => props.approval.id, () => props.approval.digest, () => props.connection, pending, openPreview,
  () => parameters.value.draft_id, () => parameters.value.digest, () => parameters.value.name],
  previewSkill, { immediate: true, flush: 'sync' });
const terminal = computed(() => props.web ? terminalOperation(props.approval) : undefined);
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
const state = computed(() => busy.value && pending.value ? '正在提交决定…'
  : pending.value && props.approvalBlocked ? '申请已失效' : webApprovalState(props.approval));
const awaiting = computed(() => pending.value && !props.approvalBlocked);
const needsReview = computed(() => ['failed', 'unknown'].includes(props.approval.status));
const icon = computed(() => {
  if (pending.value) return 'shield';
  if (needsReview.value) return 'alert';
  if (props.approval.status === 'expired') return 'clock';
  if (props.approval.status === 'rejected') return 'close';
  switch (props.approval.kind) {
    case 'run_command': return 'terminal';
    case 'write_file': case 'edit_file': return 'edit';
    case 'workspace': return 'folder';
    default: return 'shield';
  }
});
const webWorkspace = computed(() => props.web ? webApprovalWorkspace(props.approval) : '');
const commandEnvironment = computed(() => workCommandEnvironment(props.approval));
const operationDescription = computed(() => background.value ? approvalSubject(props.approval) : props.approval.subject ?? '');
const commandWorkspace = computed(() => {
  if (parameters.value.workspace === 'scratch') return '一次性临时目录';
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
  if (commandEnvironment.value) return '在工单环境中运行命令';
  if (terminal.value || workspaceOperation.value || (props.web && !pending.value)) return approvalTitle(props.approval);
  if (kind === 'run_command' && commandWorkspace.value) return `在${commandWorkspace.value}中运行命令`;
  if (kind === 'write_file') return props.approval.overwrites === true ? '覆盖文件' :
    props.approval.overwrites === false ? '新增文件' : '写入文件（可能覆盖原件）';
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

const operationSubject = computed(() => {
  const item = props.approval;
  if (commandEnvironment.value) return commandEnvironment.value.location;
  if (props.web && (item.kind === 'write_file' || item.kind === 'edit_file') && operationFacts.value.path)
    return approvalSubject(item);
  if (props.web && !terminal.value && !background.value && item.kind === 'run_command')
    return item.command_target || (pending.value && commandWorkspace.value ? '' : commandWorkspace.value);
  return webWorkspace.value || approvalSubject(item);
});
const caption = computed(() => [operationLabel.value, operationSubject.value].filter(Boolean).join(' '));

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
  needsReadback.value = false;
}, { flush: 'sync' });

watch(() => props.approval, (item, previous) => {
  if (!needsReadback.value || (item.status === 'pending' && item.digest === previous.digest)) return;
  needsReadback.value = false;
  feedback.value = '';
});

watch(pending, (isPending, wasPending) => {
  const card = disclosure.value;
  if (!wasPending || isPending || feedback.value || !(card instanceof HTMLDetailsElement) || !card.open) return;
  const restoreFocus = card.contains(document.activeElement);
  card.open = false;
  if (restoreFocus) card.querySelector('summary')?.focus({ preventScroll: true });
});

async function refreshDecision(connection: Connection, id: string, key: symbol) {
  try {
    const latest = await request<Approval>(`/approvals/${id}`, connection);
    if (reviewId !== key || latest.id !== id) return;
    needsReadback.value = false;
    feedback.value = latest.status === 'pending' ? '目前仍显示待审批，请核对后再决定。' : '';
    emit('update', latest);
    return;
  } catch { /* Keep the last known decision until the workspace confirms it. */ }
  if (reviewId === key) feedback.value = '暂时无法确认审批状态。';
}

async function recheck() {
  const connection = props.connection;
  if (!connection || busy.value || !needsReadback.value) return;
  const key = reviewId = Symbol();
  busy.value = true;
  try {
    await refreshDecision(connection, props.approval.id, key);
  } finally {
    if (reviewId === key) busy.value = false;
  }
}

async function decide(decision: 'approve' | 'reject') {
  const connection = props.connection;
  const allowed = decision === 'approve' ? canApprove.value : rejectable.value;
  if (!connection || !pending.value || !allowed || busy.value || props.disabled || needsReadback.value) return;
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
    else if (reviewId === key) {
      needsReadback.value = true;
      await refreshDecision(connection, id, key);
    }
  } catch (error) {
    if (reviewId !== key) return;
    const conflict = error instanceof WorkspaceError && error.status === 409;
    const invalid = error instanceof WorkspaceError && error.status >= 400 && error.status < 500 &&
      ![408, 409, 429].includes(error.status);
    needsReadback.value = !invalid;
    feedback.value = conflict ? '申请状态已变化，正在核对结果。'
      : invalid ? messageFor(error) : '未收到提交回执，正在核对审批状态。';
    if (needsReadback.value) await refreshDecision(connection, id, key);
  } finally {
    if (reviewId === key) busy.value = false;
  }
}
</script>

<template>
  <component :is="web ? 'details' : 'section'" ref="disclosure" class="proposal-card approval-card" @toggle="reveal" :open="expanded || undefined"
    :class="{ 'web-approval': web }" :data-approval-disclosure="web ? '' : undefined"
    :aria-label="web ? operationLabel : `审批：${approvalLabel(approval.kind)}`">
    <summary v-if="web" class="approval-summary" :class="{ awaiting, 'needs-review': needsReview }"
      :aria-label="caption + '，' + state" :title="caption">
      <WebIcon class="approval-icon" :name="icon" />
      <span class="approval-caption">
        {{ operationLabel }}<span v-if="operationSubject" class="approval-subject">{{ operationSubject }}</span>
      </span>
      <span class="approval-state" :role="historical ? undefined : 'status'">{{ state }}</span>
      <WebIcon class="approval-chevron" name="right" />
    </summary>
    <div v-if="web && !pending" class="approval-body">
      <slot>
        <WebReceipt :approval="approval" :arguments-text="argumentsText" :receipt-text="receiptText" />
      </slot>
    </div>
    <div v-else class="approval-body">
      <div v-if="!web" class="panel-head">
        <strong>{{ operationLabel }}</strong>
        <small role="status">{{ busy ? '正在提交决定…' : commandEnvironment ? state : approvalState(approval.status) }}</small>
      </div>
      <template v-if="skill">
        <p class="approval-note">批准后把这份说明保存为本工作区的私有技能。其他工程也可按需使用。仅写入 SKILL.md，不会执行其中的命令。</p>
        <pre v-if="markdown" class="skill-preview">{{ markdown }}</pre>
        <p v-else-if="draftError" class="error" role="alert">{{ draftError }}
          <button class="text-button" type="button" :disabled="busy" @click="previewSkill">重新读取</button>
        </p>
        <p v-else role="status">正在核对草稿…</p>
      </template>
      <p v-else-if="binding" class="approval-note">将更新工程的执行环境，后续工单会使用这个目标。绑定本身不会启动评测。</p>
      <p v-else-if="approvalBlocked" class="approval-note">{{ approvalBlocked }} 可拒绝以关闭请求。</p>
      <p v-else-if="web && background && pending" class="approval-note">工单中其他已获授权的工作可以继续。</p>
      <p v-if="!skill && !commandEnvironment && operationDescription && (background || !web || !isTemporaryWorkspacePath(operationDescription))">
        {{ operationDescription }}
      </p>
      <dl v-if="binding" class="proposal-facts">
        <dt>工程</dt><dd>{{ binding.project_name || '无法核对原工程' }}</dd>
        <dt>执行环境</dt><dd>{{ binding.target_name || '无法核对原目标' }}<template v-if="targetType"> · {{ targetType }}</template></dd>
        <template v-if="binding.host"><dt>SSH 目标</dt><dd>{{ binding.host }}</dd></template>
      </dl>
      <dl v-else-if="workspaceDetails.length" class="proposal-facts">
        <template v-for="detail in workspaceDetails" :key="detail.key">
          <dt>{{ detail.label }}</dt>
          <dd><pre v-if="detail.structured">{{ detail.value }}</pre><template v-else-if="web">{{ detail.value }}</template><code v-else>{{ detail.value }}</code></dd>
        </template>
      </dl>
      <dl v-if="commandEnvironment" class="proposal-facts">
        <dt>执行环境</dt><dd>{{ commandEnvironment.location }}</dd>
        <template v-if="operationDescription">
          <dt>申请理由</dt><dd>{{ operationDescription }}</dd>
        </template>
        <template v-if="commandEnvironment.launcher">
          <dt>启动方式</dt><dd>环境启动器</dd>
        </template>
        <template v-if="typeof parameters.timeout === 'number'">
          <dt>运行时限</dt><dd>{{ parameters.timeout }} 秒</dd>
        </template>
      </dl>
      <dl v-else-if="web && approval.kind !== 'write_file' && (operationFacts.path || operationFacts.ticketId || (operationFacts.projectId && !operationFacts.root) ||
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
        <template v-if="terminal === 'write'">
          <dt>终端会话</dt><dd><code>{{ parameters.session_id || '未返回' }}</code></dd>
        </template>
        <template v-else-if="approval.kind === 'run_command'">
          <dt>执行位置</dt><dd>本机</dd>
          <dt>工作目录</dt><dd>{{ commandWorkspace || '未返回' }}</dd>
        </template>
      </dl>
      <p v-if="commandEnvironment">
        工作台按目标环境账户的权限执行命令。<template v-if="commandEnvironment.launcher">实际权限还取决于启动器配置。</template>
        命令可能读写工作目录之外的文件、使用设备或访问网络。
        <template v-if="commandEnvironment.type === 'ssh'">SSH 会将委托草稿的临时副本传到目标机。</template>
        <template v-else-if="commandEnvironment.type">命令或启动器可能直接在运行工作台的电脑上执行。</template>
      </p>
      <p v-else-if="terminal === 'write'">批准后将下方输入发送给该终端会话。</p>
      <p v-else-if="approval.kind === 'run_command'">
        <template v-if="parameters.workspace === 'scratch'">命令在空目录中运行，结束后自动清理该目录。</template>
        <template v-else-if="web && approval.default_workspace">命令在默认工作区运行，文件改动会保留。</template>
        <template v-else-if="parameters.workspace === 'copy' && web">同轮命令共享工作目录。有工程时使用工程副本。</template>
        <template v-else-if="parameters.workspace === 'copy'">同轮命令共享工程副本。建单时可以选取其中的文件。</template>
        <template v-else-if="background">本次使用委托草稿的临时副本。</template>
        <template v-else-if="parameters.workspace === 'fresh'">本次使用原工程的全新副本，执行完即移除。</template>
        <template v-else-if="!web || parameters.workspace === 'project'">在原工程中运行，文件改动会保留。</template>
        命令使用本机账户权限，仍可访问工作目录以外的资源。
      </p>
      <template v-if="web && approval.kind === 'write_file'">
        <p class="approval-note write-destination">{{ approval.overwrites === false ? '新建' : '写入' }}到 {{ webWorkspace || operationFacts.root }}{{ webWorkspace ? ' · ' : '/' }}{{ operationFacts.path }}</p>
        <ChatFileChange v-if="openPreview && pending" :connection="connection" :proposal="approval" />
        <p v-if="approval.overwrites !== false" class="approval-note">批准后将覆盖原文件。</p>
      </template>
      <p v-if="web && approval.kind === 'edit_file'">
        {{ approval.default_workspace ? '本次操作会修改目标文件，改动将保留在默认工作区。' : '本次操作会修改目标文件，改动将保留在工程中。' }}
      </p>
      <details v-if="web && approval.kind === 'run_command' && commandText(parameters.command)"
        :open="pending || undefined">
        <summary>{{ terminal === 'write' ? '核对终端输入' : terminal === 'start' ? '核对启动命令' : '核对执行命令' }}</summary>
        <pre><code>{{ terminal === 'write' ? JSON.stringify(parameters.command) : commandText(parameters.command) }}</code></pre>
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
        <dl v-else class="proposal-facts approval-digest">
          <dt>审批编号</dt><dd><code>{{ approval.id }}</code></dd>
          <dt>摘要</dt><dd><code>{{ approval.digest || '未返回' }}</code></dd>
        </dl>
      </details>
      <details v-if="receiptText">
        <summary>执行回执</summary>
        <pre>{{ receiptText }}</pre>
      </details>
      <p v-if="feedback" class="error" role="alert">{{ feedback }}</p>
      <button v-if="needsReadback" class="text-button" type="button" :disabled="busy || !connection" @click="recheck">重新读取审批状态</button>
      <p v-if="web && pending && !validId" class="approval-note">审批编号无法核对，暂时无法提交决定。</p>
      <p v-else-if="web && pending && !reviewable" class="approval-note">审批摘要无法核对。可以拒绝这项操作。</p>
      <div v-if="pending" class="panel-actions">
        <button class="secondary" type="button" :disabled="busy || disabled || !connection || !rejectable || needsReadback" @click="decide('reject')">拒绝</button>
        <button class="primary" type="button" :disabled="busy || disabled || !connection || !canApprove || needsReadback" @click="decide('approve')">{{ skill ? '保存技能' : !web && resumesTurn ? '批准并继续' : '批准' }}</button>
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
.approval-summary {
  display: flex;
  align-items: center;
  gap: .56rem;
  width: fit-content;
  max-width: 100%;
  min-height: 1.9rem;
  font-size: .96rem;
  line-height: 1.56;
  color: var(--quiet);
  border-radius: .38rem;
  list-style: none;
  cursor: pointer;
}
.approval-summary::-webkit-details-marker { display: none; }
.approval-summary:is(:hover, :focus-visible, .needs-review) { color: var(--control); }
.approval-icon, .approval-chevron { flex: none; }
.approval-icon { width: 1.12rem; height: 1.12rem; }
.approval-caption { min-width: 0; white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
.approval-subject { margin-inline-start: .36em; }
.approval-state { flex: none; max-width: 50%; font-size: .9em; color: var(--muted); }
.approval-summary.awaiting { color: var(--ink); }
.awaiting .approval-icon { color: var(--accent); }
.awaiting .approval-subject { color: var(--control); }
.awaiting .approval-state { color: var(--error); font-weight: 500; }
.needs-review .approval-state { color: var(--control); }
.approval-chevron { width: .9rem; height: .9rem; margin-left: -.25rem; color: var(--muted); }
.web-approval[open] > .approval-summary .approval-chevron { transform: rotate(90deg); }
@media (hover: hover) {
  .web-approval:not([open]) > .approval-summary:not(.awaiting,:hover,:focus-visible) .approval-chevron { opacity: 0; }
}
@media (prefers-reduced-motion: no-preference) {
  .approval-summary { transition: color .13s; }
  .approval-chevron { transition: transform .15s, opacity .15s; }
}
.web-approval[open] > .approval-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: .55rem;
  border-inline-start: 1px solid var(--line);
  margin: .45rem 0 .42rem .56rem;
  padding-inline-start: 1.12rem;
}
.web-approval .approval-body {
  min-width: 0;
  color: var(--ink);
  overflow-wrap: anywhere;
  font-size: .9rem;
  line-height: 1.62;
}
.web-approval .proposal-facts { margin: 0; gap: .28rem 1rem; }
.web-approval .proposal-facts dt, .web-approval .approval-digest, .approval-note { color: var(--muted); }
.web-approval .panel-actions button { min-height: 2rem; padding-inline: .98rem; }
.web-approval .write-destination { font-size: .88em; overflow-wrap: anywhere; }
.web-approval .panel-actions { margin-top: .12rem; }
@media (any-pointer: coarse) {
  .web-approval :is(.approval-summary, .panel-actions button) { min-height: 44px; }
}
.skill-preview { max-height: 40dvh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
