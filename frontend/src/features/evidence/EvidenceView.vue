<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { applyWorkActivity, workUpdates, type AssignmentUpdate } from './workActivity';
import { isWorkspaceId } from '../../api/ids';
import WebIcon from '../../app/WebIcon.vue';
import { copy } from '../../platform/context-menu';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { downloadDelivery, downloadRunSource, fetchVerifiedChampion, saveDownload, ticketDeliveryReference } from './download';
import AssessmentSummary from './AssessmentSummary.vue';
import RunEvidence from './RunEvidence.vue';
import ChatEdits from '../chat/ChatEdits.vue';
import RunResult from './RunResult.vue';
import TicketWork from './TicketWork.vue';
import TicketChanges from './TicketChanges.vue';
import TicketMetric from './TicketMetric.vue';
import TicketTimeline from './TicketTimeline.vue';
import TicketTools from './TicketTools.vue';
import TicketDelivery from './TicketDelivery.vue';
import TicketChampions from './TicketChampions.vue';
import { championVersions, evidenceGroups, primaryMetric, runMeasurement, runRole, sourceLabel, startedAt } from './ticketRuns';
import ProposalCard from '../chat/ProposalCard.vue';
import { workApprovalBlocked, type Approval } from '../chat/approval';
import { assessmentLabels, budgetLabels, continuousResearchLabel, criterionText, durationText, executionTarget, isBudgetCount, isBudgetValue, pairedCeiling,
  measurement, secondsFromHours, shortEvidence, ticketLabel, ticketStopReason, unsetResearchLimits, valueString, webResumeLabel, type FrozenDelivery,
  type CriterionDraft, type ModelUsageCounts,
  type TicketBudget, type TicketDetail, type TicketRun } from './ticket';

const props = defineProps<{ connection: Connection; taskId: string; tab?: string; anchor?: string; revision?: number;
  variant?: 'desktop' | 'web'; projectNames?: Record<string, string>; attentionCount?: number; approvals?: Approval[];
  actionsHost?: HTMLElement; taskTitle?: string }>();
const emit = defineEmits<{ navigate: [target: { id: string; tab?: string; anchor?: string }]; updated: []; revise: [];
  approval: [item: Approval] }>();
const desktopTabs = [{ id: 'overview', label: '概览' }, { id: 'evidence', label: '证据' },
  { id: 'lineage', label: '谱系' }, { id: 'audit', label: '审计' }] as const;
const webTabs = [{ id: 'overview', label: '工单详情' }, { id: 'changes', label: '文件改动' },
  { id: 'evidence', label: '评测详情' }, { id: 'history', label: '研发记录' }] as const;
const isWeb = computed(() => props.variant === 'web');
const tabs = computed(() => isWeb.value ? webTabs : desktopTabs);
const selected = computed(() => {
  const requested = props.tab === 'lineage' && isWeb.value ? 'changes' : props.tab === 'audit' && isWeb.value ? 'history' : props.tab;
  return tabs.value.find(tab => tab.id === requested)?.id ?? 'overview';
});
const view = ref<HTMLElement>();
const ticketIdText = ref<HTMLElement>();
const expandedTicketId = ref(false);
let focusedApproval = '';
let shownAnchor: string | undefined;
const task = ref<TicketDetail>();
const webGoal = computed(() => {
  const goal = task.value?.goal?.trim() ?? '';
  const firstLine = (task.value?.title?.trim() || props.taskTitle?.trim() || goal).split(/\r\n|\n|\r/, 1)[0].trimEnd();
  const limit = /\p{Script=Han}/u.test(firstLine) ? 44 : 76;
  const characters = Array.from(firstLine);
  if (characters.length <= limit) return { label: firstLine, compact: firstLine !== goal };
  const excerpt = characters.slice(0, limit).join('');
  const clause = excerpt.match(/^(.{10,}?)[。，；！？]/u)?.[1];
  return { label: clause ?? excerpt.replace(/\s+\S*$/, '').trimEnd() + '…', compact: true };
});
const loading = ref(false);
const busy = ref('');
const writeReadback = ref<'conflict' | 'unconfirmed'>();
const readError = ref('');
const writeError = ref('');
const error = computed(() => writeError.value || readError.value);
const notice = ref('');
const message = ref('');
const replanReason = ref('');
const showReplan = ref(false);
const replanSnapshot = ref<{ version: number; status: string }>();
const replanChanged = computed(() => !!task.value && !!replanSnapshot.value &&
  task.value.version !== replanSnapshot.value.version);
const replanQuestion = computed(() => {
  const current = task.value, previous = replanSnapshot.value;
  if (!current || !previous) return '';
  const label = ticketLabel(current.status);
  const changed = current.status !== previous.status
    ? '工单已从「' + ticketLabel(previous.status) + '」变为「' + label + '」。'
    : '工单已更新，当前状态为「' + label + '」。';
  const effect = current.status === 'running' ? '中断当前执行并重新排队' : '重新排队';
  return (replanChanged.value ? changed : '') + '重新规划会' + effect + '，可能消耗剩余额度。'
    + (replanChanged.value ? '按最新进展重新规划吗？' : '');
});
const showBudget = ref(false);
const budgetVersion = ref<number>();
const expandedBudget = ref<TicketBudget>({});
const expandedHours = ref<number | string>('');
const deadlineExtensionHours = ref<number | string>('');
const confirmStop = ref(false);
const confirmRestart = ref(false);
const projectName = computed(() => task.value ? props.projectNames?.[task.value.project_id] : undefined);
const operationsDisabled = computed(() => !!busy.value || (isWeb.value && (loading.value || !!writeReadback.value)));
const statusNotice = computed(() => {
  if (writeReadback.value === 'conflict') return loading.value ? '工单状态已变化，正在重新读取。' : '工单状态已变化，重新读取后可以继续操作。';
  if (writeReadback.value === 'unconfirmed') return loading.value ? '操作结果待确认，正在重新读取工单。' : '操作结果待确认，重新读取工单后核对结果。';
  return notice.value;
});
let pending: AbortController | undefined;
let stopped = false;

const canResumeDraft = computed(() => {
  const current = task.value;
  return current?.can_resume_draft === true || (current?.status === 'paused' && current.can_resume_draft === undefined);
});
const canQueueBeforeStart = computed(() => task.value?.status === 'paused' && task.value.consumed.cycles === 0);
const resumeLabel = computed(() => isWeb.value ? webResumeLabel(task.value)
  : canResumeDraft.value ? (canQueueBeforeStart.value ? '继续排队' : '继续当前草稿') : undefined);
const retrySource = computed(() => task.value?.champion_run_id ? '冠军' : task.value?.baseline_run_id ? '基线' : '原始版本');
const controls = computed(() => {
  const status = task.value?.status;
  return [
    ...(status === 'queued' || status === 'running' ? [{ key: 'pause', label: '暂停' }] : []),
    ...(resumeLabel.value ? [{ key: 'resume', label: resumeLabel.value }] : []),
    ...(status && ['queued', 'running', 'paused', 'blocked'].includes(status) ? [{ key: 'stop', label: '停止' }] : []),
    ...(status && ['paused', 'stopped', 'failed', 'blocked', 'completed', 'delivered'].includes(status)
      ? [{ key: 'restart', label: `从${retrySource.value}重试` }] : []),
  ];
});
const primaryControl = computed(() => controls.value.find(item => item.key === 'pause' || item.key === 'resume'));
const secondaryControls = computed(() => controls.value.filter(item => item !== primaryControl.value));
const failedRun = computed(() => {
  const current = task.value;
  if (current?.status !== 'blocked' && current?.status !== 'failed') return undefined;
  const last = current.runs?.filter(run => !run.probe && run.attempt_no === current.attempt_no).at(-1);
  return last?.diagnostic ? last : undefined;
});
const overviewSummary = computed(() => {
  const summary = task.value?.summary;
  if (task.value?.wait_reason === 'work_approval' && summary === '等待命令授权，其他已委托的工作已完成。') return undefined;
  if (summary && summary === task.value?.stop_reason) return undefined;
  if (isWeb.value && summary?.trim() === task.value?.goal?.trim()) return undefined;
  return summary && failedRun.value ? shortEvidence(summary) : summary;
});
const overviewReason = computed(() => {
  const reason = task.value?.blocked_reason;
  if (!reason || reason === task.value?.summary || reason === task.value?.stop_reason) return undefined;
  return failedRun.value ? shortEvidence(reason) : reason;
});
const summaryPreview = computed(() => {
  const summary = overviewSummary.value;
  if (!isWeb.value || !summary) return '';
  const excerpt = summary.trim().split(/\r\n|\n|\r/, 4).slice(0, 3).join('\n').trimEnd();
  const characters = Array.from(excerpt);
  if (characters.length <= 220 && excerpt === summary.trim()) return '';
  return characters.slice(0, 220).join('').trimEnd() + '…';
});
const stopReason = computed(() => {
  const current = task.value;
  return current && !['queued', 'running', 'paused'].includes(current.status) ? ticketStopReason(current.stop_reason) : '';
});
const pairs = computed(() => task.value?.spec?.contract?.acceptance?.paired_pairs ?? 0);
const target = computed(() => task.value?.spec?.contract?.target);
const deliveries = computed(() => task.value?.deliveries ?? (task.value?.last_delivery ? [task.value.last_delivery] : []));
const champions = computed(() => championVersions(task.value));
const lastMet = computed(() => deliveries.value.find(item =>
  item.manifest?.assessment?.status === 'met' && item.manifest.assessment.revision === task.value?.assessment?.revision));
const previousMet = computed(() => deliveries.value.find(item => item.manifest?.assessment?.status === 'met'));
const primaryDelivery = computed(() => lastMet.value ?? deliveries.value[0]);
const secondaryDeliveries = computed(() => deliveries.value.filter(item => item.id !== primaryDelivery.value?.id));
const changeRuns = computed(() => [...(task.value?.runs ?? [])].reverse());
const selectedRun = computed(() => isWeb.value && selected.value === 'evidence' && props.anchor?.startsWith('run-')
  ? changeRuns.value.find(item => 'run-' + item.id === props.anchor) : undefined);
const deliveryHistory = computed(() => selected.value === 'history' && props.anchor === 'deliveries');
const historyKey = computed(() => deliveryHistory.value ? 'deliveries' : 'history');
const seriesMode = ref<'all' | 'best'>('all');
const highlightedDelivery = ref<string>();
const pageSize = 40;
const pageLimits = () => ({ history: pageSize, deliveries: pageSize, runs: pageSize, trials: pageSize });
const limits = ref(pageLimits());
const openRecords = ref(new Set<string>());
let inspectedRecords = false;
// Open one actionable failure on first inspection. An explicit run link, an
// ongoing assessment or a user's own choice of record always takes precedence.
watch([selected, () => props.anchor, task], ([tab, anchor, current]) => {
  if (!isWeb.value || tab !== 'evidence' || anchor || inspectedRecords || !current ||
      ['queued', 'running'].includes(current.status)) return;
  const failures = changeRuns.value.filter(run => !run.verified && run.status !== 'running' &&
    run.diagnostic?.run_id === run.id);
  if (failures.length === 1 && groups.value.some(group => group.runs.includes(failures[0]))) {
    inspectedRecords = true;
    openRecords.value.add(failures[0].id);
  }
});
function toggleRecord(id: string, event: Event) {
  if (!isWeb.value || selectedRun.value) return;
  inspectedRecords = true;
  if ((event.currentTarget as HTMLDetailsElement).open) openRecords.value.add(id);
  else openRecords.value.delete(id);
}
const screenTitle = computed(() => deliveryHistory.value ? '交付记录' : selectedRun.value ? (selectedRun.value.probe ? '临时试验' : '评测记录')
  : webTabs.find(item => item.id === selected.value)?.label);
const recordCount = computed(() => {
  const trials = task.value?.runs?.filter(run => run.probe).length ?? 0;
  const measured = (task.value?.runs?.length ?? 0) - trials;
  return [measured && measured + ' 次评测', trials && trials + ' 次试验'].filter(Boolean).join(' · ');
});
const groups = computed(() => {
  const entries = isWeb.value ? evidenceGroups(selectedRun.value ? [selectedRun.value] : changeRuns.value)
    : [{ label: '运行证据', runs: task.value?.runs ?? [], trials: false }];
  return entries.map(group => {
    const key = group.trials ? 'trials' as const : 'runs' as const;
    const limit = isWeb.value ? limits.value[key] : group.runs.length;
    return { ...group, key, runs: group.runs.slice(0, limit), more: group.runs.length > limit };
  });
});
const metricName = computed(() => primaryMetric(task.value));
const runIds = computed(() => new Set(changeRuns.value.map(run => run.id)));
const verifiedAssessment = computed(() => changeRuns.value.find(run => run.id === task.value?.assessment?.evidence_run_id
  && !run.probe && run.verified && run.status === 'independent_reference_verified'));
const showAssessment = computed(() => {
  const assessment = task.value?.assessment;
  if (!isWeb.value) return !!assessment;
  return !!task.value?.comparison_budget || !!assessment && (
    assessment.status !== 'unspecified' || !!assessment.evidence_run_id || !!assessment.baseline_run_id
    || !!assessment.champion_run_id || !!assessment.initial_run_id);
});
const requirement = computed(() => {
  const criteria = task.value?.assessment?.criteria ?? [];
  if (criteria.length === 1) {
    const rule = criteria[0];
    if (rule.op === 'improve_percent' && rule.metric && typeof rule.value === 'number' && rule.value > 0) {
      const metric = task.value?.spec?.contract?.metrics?.find(item => item.name === rule.metric);
      const direction = metric?.direction;
      const verb = direction === 'min' || direction === 'lower' ? '降低'
        : direction === 'max' || direction === 'higher' ? '提高' : '改善';
      return `${metric?.label || rule.metric} 至少${verb} ${measurement(rule.value, '%')}`;
    }
    return criterionText(rule);
  }
  if (criteria.length > 1) return criteria.length + ' 项验收条件';
  return webGoal.value.compact ? '查看完整目标' : projectName.value || '工单信息';
});
const metricUnits = computed(() => Object.fromEntries((task.value?.spec?.contract?.metrics ?? [])
  .filter(metric => typeof metric.name === 'string' && typeof metric.unit === 'string').map(metric => [metric.name, metric.unit!])));
const canFreeze = computed(() => {
  const current = task.value;
  return !!current?.champion_run_id && ['completed', 'delivered', 'blocked', 'failed', 'stopped'].includes(current.status)
    && !deliveries.value.some(item => item.attempt_no === current.attempt_no && item.run_id === current.champion_run_id
      && item.manifest?.assessment?.revision === current.assessment?.revision
      && item.manifest?.assessment?.status === current.assessment?.status
      && item.manifest?.assessment?.baseline_run_id === current.assessment?.baseline_run_id
      && item.manifest?.assessment?.evidence_run_id === current.assessment?.evidence_run_id);
});
const modelUsage = computed(() => task.value?.model_usage);
const modelRoles = { ticket_planner: '规划器', ticket_coder: '编排器', distill: '提炼经验' } as Record<string, string>;
const counts = new Intl.NumberFormat('zh-CN');
const percentages = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
const dates = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
const deadlineDates = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' });
const timingReceived = ref(performance.now());
const timingNow = ref(timingReceived.value);
const wallTime = ref(Date.now());
const ticking = computed(() => !!task.value?.timing && !task.value.timing.ended_at
  && ['queued', 'running', 'paused'].includes(task.value.status));
const sinceReceipt = computed(() => ticking.value ? Math.max(0, (timingNow.value - timingReceived.value) / 1000) : 0);
const elapsedTime = computed(() => {
  const timing = task.value?.timing;
  if (!isWeb.value || typeof timing?.elapsed_seconds !== 'number') return '';
  return (timing.ended_at ? '历时 ' : '已过 ') + durationText(timing.elapsed_seconds + sinceReceipt.value);
});
const runtimeTime = computed(() => {
  const remaining = task.value?.timing?.remaining_seconds;
  return isWeb.value && typeof remaining === 'number' && ticking.value
    ? '授权剩余 ' + durationText(remaining - sinceReceipt.value) : '';
});
const waitMessages = {
  model_unavailable: '正在等待模型服务恢复。等待期间不调用模型，工作台会自动重试。',
  waiting_storage: '正在等待保存研究成果所需的存储空间。等待期间不调用模型。',
  no_new_evidence: '暂时没有新证据可推进。到点只检查变化，不调用模型。提交追加目标或重新规划可唤醒工单。',
  environment_unavailable: '评测环境暂时不可用。工作台会在已授权范围内重试同一方案，每次重试使用评测额度。',
  work_approval: '有委托正在等待批准。可以独立推进的工作仍会继续。',
  work_command: '命令正在后台执行，收到结果后会自动继续。',
  work_dependency: '有一项工作还缺少必要信息。需要你判断时，助手会在主对话提问。',
};
const webNoNewEvidence = '暂时没有新材料可推进。定时检查只核对变化，无变化时不调用模型。';
const waitReason = computed(() => task.value?.status === 'queued'
  ? task.value.wait_reason ?? (!isWeb.value && task.value.wait_reason === undefined && task.value.retry_at ? 'model_unavailable' : undefined) : undefined);
const ordinaryDraftWaiting = computed(() => waitReason.value === 'no_new_evidence' && task.value?.assessment?.continue_research === false
  && task.value.cycles?.find(item => item.attempt_no === task.value?.attempt_no)?.progress?.resume_draft === true);
const webPhase = computed(() => ticketLabel(task.value?.current_phase));
const comparisonShortfall = computed(() => {
  const shortfall = task.value?.comparison_budget?.shortfall;
  const missing = [
    isBudgetCount(shortfall?.max_evals) ? `${shortfall.max_evals} 次逻辑评测` : '',
    isBudgetCount(shortfall?.max_physical_runs) ? `${shortfall.max_physical_runs} 次物理运行` : '',
  ];
  return missing.filter(Boolean).join('、');
});
const retryTime = computed(() => localTime(task.value?.retry_at));
const authorizationExpired = computed(() => Date.parse(task.value?.timing?.deadline_at ?? '') <= wallTime.value);
const waitingExpired = computed(() => !!waitReason.value && authorizationExpired.value);
const runtimeHeading = computed(() => {
  const current = task.value;
  if (!isWeb.value || !current) return '工单状态';
  if (current.work_counts?.running || current.work_counts?.waiting || current.work_counts?.queued
    || (current.status === 'running' && current.current_phase && !['work', 'running'].includes(current.current_phase))
    || overviewSummary.value || overviewReason.value || stopReason.value
    || waitReason.value || failedRun.value) return '工单进展';
  return '';
});
const workApprovals = computed(() => {
  const items = (props.approvals ?? []).filter(item => isWorkspaceId(item.id));
  const pending = items.filter(item => item.status === 'pending' || item.status === 'running');
  const receipts = items.filter(item => item.status !== 'pending' && item.status !== 'running').slice(-5).reverse();
  const anchored = items.find(item => props.anchor === 'approval-' + item.id);
  return [
    ...pending, ...receipts,
    ...(anchored && !pending.includes(anchored) && !receipts.includes(anchored) ? [anchored] : []),
  ];
});
const pendingWorkApprovals = computed(() => workApprovals.value.filter(item => item.status === 'pending').length);
const otherPending = computed(() => Math.max(0, (props.attentionCount ?? 0) - pendingWorkApprovals.value));
const overviewSections = computed(() => {
  if (!isWeb.value) return ['progress', 'assessment', 'delivery'];
  return pendingWorkApprovals.value ? ['approvals', 'progress', 'delivery'] : ['progress', 'delivery', 'approvals'];
});
const unsetLimits = computed(() => task.value
  ? unsetResearchLimits(task.value.budget, !!task.value.timing?.deadline_at) : '');
const budgetFields = computed(() => (Object.keys(budgetLabels) as (keyof typeof budgetLabels)[])
  .filter(key => isBudgetValue(key, task.value?.budget[key])));
const absoluteDeadline = computed(() => {
  const value = task.value?.budget.deadline_at;
  return isWeb.value && isBudgetValue('deadline_at', value) ? value : undefined;
});
const canAddBudget = computed(() => !!task.value && !['queued', 'running'].includes(task.value.status)
  && (!!budgetFields.value.length || absoluteDeadline.value !== undefined));

watch(task, () => { timingReceived.value = timingNow.value = performance.now(); wallTime.value = Date.now(); }, { flush: 'sync' });
watch(() => ticking.value || showBudget.value, (enabled, _, onCleanup) => {
  if (!enabled) return;
  const timer = window.setInterval(() => { timingNow.value = performance.now(); wallTime.value = Date.now(); }, 1000);
  onCleanup(() => window.clearInterval(timer));
});

function localTime(value?: string | null) {
  const timestamp = value ? Date.parse(value) : NaN;
  return Number.isFinite(timestamp) ? dates.format(timestamp) : '';
}

function usageWithLimit(value: number, limit?: number, unit = '', showUnset = false) {
  if (isBudgetCount(limit)) return `${counts.format(value)} / ${counts.format(limit)}${unit}`;
  return `${counts.format(value)}${unit}${showUnset ? '（未设上限）' : ''}`;
}

function runTitle(run: TicketRun) {
  const role = run.probe ? '临时试验' : run.id === task.value?.champion_run_id ? '当前冠军'
    : run.id === task.value?.baseline_run_id ? '基线' : run.id === task.value?.assessment?.evidence_run_id ? '验收证据' : '';
  return [`第 ${run.attempt_no} 轮`, role, ticketLabel(run.status)].filter(Boolean).join(' · ');
}

function reportedTokens(usage: ModelUsageCounts, direction: 'input' | 'output') {
  const total = usage[`${direction}_tokens`];
  const reported = usage[`${direction}_tokens_reported_requests`];
  const amount = typeof total === 'number' ? counts.format(total) : '未报告';
  return usage.http_attempts && reported < usage.http_attempts ? `${amount}（${reported}/${usage.http_attempts} 次上报）` : amount;
}

function cacheRate(usage: ModelUsageCounts) {
  return typeof usage.cache_hit_rate === 'number'
    ? `${percentages.format(usage.cache_hit_rate)}（${usage.cache_comparable_requests}/${usage.http_attempts} 次可计算）`
    : '无可计算记录';
}
const expandedDeadline = computed(() => {
  const original = absoluteDeadline.value;
  if (original === undefined || deadlineExtensionHours.value === '' || Number(deadlineExtensionHours.value) === 0) return original;
  const increment = secondsFromHours(deadlineExtensionHours.value);
  return increment === undefined ? NaN : Math.ceil(original + increment);
});
const budgetChanged = computed(() => {
  const old = task.value?.budget;
  const changes: TicketDetail['budget'] = Object.fromEntries(budgetFields.value.flatMap(key => {
    const value = key === 'max_seconds' ? secondsFromHours(expandedHours.value) ?? NaN : expandedBudget.value[key];
    return value === old?.[key] ? [] : [[key, value]];
  }));
  if (expandedDeadline.value !== undefined && expandedDeadline.value !== old?.deadline_at) changes.deadline_at = expandedDeadline.value;
  return changes;
});
const changingTimeBudget = computed(() => budgetChanged.value.max_seconds !== undefined || budgetChanged.value.deadline_at !== undefined);
const expandedPhysicalCeiling = computed(() => {
  const evals = expandedBudget.value.max_evals;
  const ceiling = isBudgetCount(evals) ? pairedCeiling(evals, pairs.value) : undefined;
  return isBudgetCount(ceiling) ? ceiling : undefined;
});
const projectedDeadline = computed(() => {
  const seconds = secondsFromHours(expandedHours.value);
  const approved = Date.parse(task.value?.timing?.approved_at ?? '');
  const durationDeadline = seconds !== undefined && Number.isFinite(approved) ? approved + seconds * 1000 : Infinity;
  if (!isWeb.value && !Number.isFinite(durationDeadline)) return undefined;
  const contractDeadline = isWeb.value ? expandedDeadline.value : task.value?.budget.deadline_at;
  const deadline = new Date(Math.min(durationDeadline, (contractDeadline ?? Infinity) * 1000));
  return Number.isFinite(deadline.getTime()) ? deadline : undefined;
});
const expiryInPreview = computed(() => !!projectedDeadline.value && projectedDeadline.value.getTime() <= wallTime.value);

const path = () => {
  if (!isWorkspaceId(props.taskId)) throw new Error('工单编号无效。');
  return `/tickets/${props.taskId}`;
};

function revealAnchor() {
  const anchor = props.anchor;
  if (!anchor || (isWeb.value && shownAnchor === anchor)) return;
  const element = anchor ? document.getElementById(anchor) : undefined;
  if (!element || !view.value?.contains(element)) return;
  shownAnchor = anchor;
  if (element instanceof HTMLDetailsElement) element.open = true;
  if (!selectedRun.value) element.scrollIntoView({ block: 'nearest' });
  if (anchor?.startsWith('approval-') && focusedApproval !== anchor) {
    focusedApproval = anchor;
    element.querySelector('summary')?.focus({ preventScroll: true });
  }
}

const duringRead = new Map<string, AssignmentUpdate>();
let workSync: number | undefined;
function syncAssignments() {
  if (stopped || workSync !== undefined) return;
  workSync = window.setTimeout(() => {
    workSync = undefined;
    if (stopped) return;
    if (loading.value) syncAssignments();
    else void load();
  }, 300);
}
const subscribeWork = inject(workUpdates, undefined);
const leaveWork = subscribeWork?.(update => {
  if (!isWeb.value || update.ticket !== props.taskId) return;
  if (loading.value) duringRead.set(update.id, update);
  const known = applyWorkActivity(task.value, update);
  // A new assignment or an exit can change counts. Coalesce the burst of
  // lifecycle events without reloading the whole ticket for every tool.
  if (!known || !update.activity) syncAssignments();
});

async function load() {
  pending?.abort();
  if (stopped) return;
  duringRead.clear();
  window.clearTimeout(workSync);
  workSync = undefined;
  const current = pending = new AbortController();
  const { taskId, connection } = props;
  loading.value = true;
  try {
    const item = await request<TicketDetail>(path(), connection, undefined, { signal: current.signal });
    if (pending !== current || current.signal.aborted) return;
    if (item.id !== taskId) throw new Error('返回的工单与当前工单不符。');
    if (isWeb.value && task.value && item.version < task.value.version) {
      if (writeReadback.value) throw new Error('读到旧版本，请重新读取工单。');
      return;
    }
    for (const update of duringRead.values()) applyWorkActivity(item, update);
    duringRead.clear();
    task.value = item;
    readError.value = '';
    if (writeReadback.value) {
      notice.value = writeReadback.value === 'conflict' ? (showReplan.value && replanChanged.value ? '' : '已读取最新工单，请核对后操作。')
        : '已读取当前工单。操作回执未返回，请核对状态和记录。';
      writeReadback.value = undefined;
      writeError.value = '';
    }
    await nextTick();
    revealAnchor();
    return item;
  } catch (cause) {
    if (pending === current && !current.signal.aborted) readError.value = messageFor(cause);
  } finally {
    if (pending === current) loading.value = false;
  }
}

function go(tab: string, anchor?: string) {
  if (isWorkspaceId(props.taskId)) emit('navigate', { id: props.taskId, tab, anchor });
}

function chooseCommand(operation: string) {
  if (operationsDisabled.value) return;
  confirmStop.value = confirmRestart.value = showReplan.value = showBudget.value = false;
  if (operation === 'budget') editBudget();
  else if (operation === 'replan') toggleReplan();
  else control(operation);
  void nextTick(() => {
    const review = view.value?.querySelector<HTMLElement>('.confirmation, .ticket-form');
    if (review) {
      review.scrollIntoView({ block: 'nearest' });
      review.querySelector<HTMLElement>('input, button:last-child')?.focus({ preventScroll: true });
    }
  });
}
function dismissReview(event: KeyboardEvent) {
  if (!isWeb.value || event.isComposing || event.defaultPrevented || event.repeat) return;
  if (!confirmStop.value && !confirmRestart.value && !showBudget.value && !showReplan.value) return;
  event.preventDefault();
  confirmStop.value = confirmRestart.value = showReplan.value = showBudget.value = false;
  props.actionsHost?.querySelector<HTMLButtonElement>('.disclosure > button')?.focus({ preventScroll: true });
}

function tabKeyboard(event: KeyboardEvent) {
  const visibleTabs = tabs.value;
  const index = visibleTabs.findIndex(tab => tab.id === selected.value);
  const next = event.key === 'ArrowRight' ? (index + 1) % visibleTabs.length
    : event.key === 'ArrowLeft' ? (index + visibleTabs.length - 1) % visibleTabs.length
      : event.key === 'Home' ? 0 : event.key === 'End' ? visibleTabs.length - 1 : -1;
  if (next < 0) return;
  event.preventDefault();
  go(visibleTabs[next].id);
  document.getElementById('task-tab-' + visibleTabs[next].id)?.focus();
}

async function act(label: string, job: () => Promise<void>, write = true) {
  if (busy.value || (write && operationsDisabled.value)) return;
  const id = props.taskId;
  const connection = props.connection;
  readError.value = writeError.value = notice.value = '';
  busy.value = label;
  try { await job(); }
  catch (cause) {
    if (stopped || props.taskId !== id || props.connection !== connection) return;
    const conflict = cause instanceof WorkspaceError && cause.status === 409;
    const uncertain = cause instanceof Error && (cause.name === 'TimeoutError' || cause instanceof TypeError || cause instanceof SyntaxError);
    if (isWeb.value && write && (conflict || uncertain)) {
      writeReadback.value = conflict ? 'conflict' : 'unconfirmed';
      if (label === 'budget') showBudget.value = false;
      if (label === 'replan' && uncertain) showReplan.value = false;
      await load();
      if (stopped || props.taskId !== id || props.connection !== connection) return;
      emit('updated');
    } else {
      writeError.value = conflict ? '工单状态已变化，请刷新后核对操作。' : messageFor(cause);
    }
  } finally { if (props.taskId === id && props.connection === connection) busy.value = ''; }
}

function toggleReplan() {
  if (operationsDisabled.value || !task.value) return;
  confirmStop.value = confirmRestart.value = false;
  replanSnapshot.value = { version: task.value.version, status: task.value.status };
  showReplan.value = !showReplan.value;
}

function control(operation: string, reviewedVersion = replanSnapshot.value?.version) {
  if (operationsDisabled.value) return;
  if (operation === 'replan' && isWeb.value && (!showReplan.value || !replanSnapshot.value ||
      !Number.isSafeInteger(reviewedVersion) || task.value?.version !== reviewedVersion)) return;
  if (isWeb.value && operation !== 'replan') showReplan.value = false;
  if (isWeb.value && ['pause', 'resume', 'stop', 'restart'].includes(operation)
    && !controls.value.some(item => item.key === operation)) return;
  if (operation === 'stop' && !confirmStop.value) {
    confirmRestart.value = false;
    confirmStop.value = true;
    return;
  }
  if (isWeb.value && operation === 'restart' && !confirmRestart.value) {
    confirmStop.value = false;
    confirmRestart.value = true;
    return;
  }
  confirmStop.value = confirmRestart.value = false;
  const { taskId, connection } = props;
  void act(operation, async () => {
    const body = operation === 'steer' ? { message: message.value } : operation === 'replan'
      ? { reason: replanReason.value, ...(isWeb.value ? { expected_version: reviewedVersion } : {}) } : {};
    await request(`${path()}/${operation}`, connection, body);
    if (stopped || props.taskId !== taskId || props.connection !== connection) return;
    if (operation === 'steer') message.value = '';
    if (operation === 'replan') { replanReason.value = ''; showReplan.value = false; }
    if (operation === 'distill') notice.value = '经验提炼已结束，可在长期记忆中查看。';
    await load();
    if (isWeb.value && (stopped || props.taskId !== taskId || props.connection !== connection)) return;
    emit('updated');
  });
}

function editBudget() {
  if (!task.value) return;
  expandedBudget.value = { ...task.value.budget };
  expandedHours.value = task.value.budget.max_seconds === undefined ? '' : task.value.budget.max_seconds / 3600;
  deadlineExtensionHours.value = '';
  budgetVersion.value = task.value.version;
  showBudget.value = !showBudget.value;
}

function saveBudget() {
  const values = budgetChanged.value;
  if (!task.value || (isWeb.value && !canAddBudget.value) || !Object.keys(values).length) return;
  if (isWeb.value && task.value.version !== budgetVersion.value) {
    showBudget.value = false;
    notice.value = '工单版本已更新，请按当前额度重新打开预算。';
    return;
  }
  if (values.deadline_at !== undefined && (!isBudgetCount(values.deadline_at) || !projectedDeadline.value)) {
    writeError.value = '请输入有效的截止延后时长。';
    return;
  }
  if (changingTimeBudget.value && projectedDeadline.value && projectedDeadline.value.getTime() <= Date.now()) {
    writeError.value = isWeb.value ? '调整后的授权截止仍已过期，请核对时长上限和已有截止。'
      : '新授权截止仍已过期，请将时长延至当前时间之后。';
    return;
  }
  if (!Object.entries(values).every(([key, value]) => isBudgetCount(value, key === 'max_repairs_per_cycle' ? 0 : 1)
    && value >= (task.value!.budget[key as keyof TicketDetail['budget']] ?? 0))) {
    writeError.value = '新额度须为不低于当前额度的整数。';
    return;
  }
  const { taskId, connection } = props;
  void act('budget', async () => {
    const updated = await request<TicketDetail>(`${path()}/budget`, connection, {
      budget: values, expected_version: budgetVersion.value,
    }, { method: 'PUT' });
    if (stopped || props.taskId !== taskId || props.connection !== connection) return;
    if (updated.id !== taskId) throw new Error('返回的工单与当前工单不符。');
    if (!task.value || updated.version >= task.value.version) {
      // Budget receipts omit the GET-only history projection.
      const refresh = isWeb.value && !!task.value?.metric_track && updated.metric_track === undefined;
      task.value = updated;
      if (refresh) await load();
    }
    showBudget.value = false;
    emit('updated');
  });
}

function download(item: FrozenDelivery) {
  void act(item.id, async () => {
    await downloadDelivery(props.connection, ticketDeliveryReference(props.taskId, item.id, item.digest));
  }, false);
}

function downloadCandidate(run: TicketRun) {
  if (run.source_available !== true) return;
  void act(`source-${run.id}`, () => downloadRunSource(props.connection, props.taskId, run.id), false);
}

function downloadChampion(run: TicketRun) {
  // Older archives may have a published ZIP but no separately saved execution tree.
  if (!run.source_available) {
    const archived = deliveries.value.find(item => item.run_id === run.id);
    if (archived) download(archived);
    return;
  }
  const { connection, taskId } = props;
  void act(`champion-${run.id}`, async () => {
    saveDownload(await fetchVerifiedChampion(connection, taskId, run.id));
  }, false);
}

async function copyTicketId(event: MouseEvent) {
  const id = props.taskId;
  const connection = props.connection;
  try {
    await copy(id, event.currentTarget as HTMLButtonElement);
    if (!stopped && props.taskId === id && props.connection === connection) notice.value = '已复制工单编号。';
  } catch {
    if (stopped || props.taskId !== id || props.connection !== connection) return;
    expandedTicketId.value = true;
    notice.value = '无法访问剪贴板，可手动复制编号。';
    await nextTick();
    const element = ticketIdText.value;
    const selection = element?.ownerDocument.getSelection();
    if (!element || !selection || element.textContent !== id) return;
    const range = element.ownerDocument.createRange();
    range.selectNodeContents(element);
    selection.removeAllRanges();
    selection.addRange(range);
  }
}

function freeze() {
  if (!task.value || !canFreeze.value) return;
  const { id, version } = task.value;
  const connection = props.connection;
  void act('freeze', async () => {
    await request<FrozenDelivery>(`${path()}/deliveries`, connection, { expected_version: version });
    if (stopped || props.taskId !== id || props.connection !== connection) return;
    const refreshed = await load();
    if (isWeb.value && (stopped || props.taskId !== id || props.connection !== connection)) return;
    notice.value = isWeb.value && !refreshed ? '冻结已确认，重新读取工单后可查看交付。' : '已冻结，可下载并校验 ZIP。';
    emit('updated');
  });
}

function openRun(id: string) { if (isWorkspaceId(id) && runIds.value.has(id)) go('evidence', `run-${id}`); }

function describeInput(body: unknown) {
  if (!body || typeof body !== 'object' || !('changes' in body || 'message' in body)) return undefined;
  const source = body as { message?: string; changes?: { criteria?: Record<string, CriterionDraft | null>; continue_research?: boolean } };
  return { message: source.message, criteria: Object.entries(source.changes?.criteria ?? {}),
    continueResearch: source.changes?.continue_research };
}
const approvedInputs = computed(() => task.value?.inputs?.map(item => ({ ...item, detail: describeInput(item.body) })) ?? []);

watch([() => props.connection.id, () => props.connection.origin, () => props.connection.token, () => props.taskId], () => {
  task.value = undefined;
  busy.value = readError.value = writeError.value = notice.value = message.value = replanReason.value = '';
  showReplan.value = showBudget.value = confirmStop.value = confirmRestart.value = false;
  replanSnapshot.value = undefined;
  writeReadback.value = undefined;
  expandedTicketId.value = false;
  limits.value = pageLimits();
  openRecords.value.clear();
  inspectedRecords = false;
  shownAnchor = undefined;
  seriesMode.value = 'all';
  void load();
}, { immediate: true });
watch(() => props.revision, () => { void load(); });
watch(selected, () => {
  highlightedDelivery.value = undefined;
  if (isWeb.value) confirmStop.value = confirmRestart.value = showReplan.value = showBudget.value = false;
});
watch(() => task.value?.version, () => {
  if (!isWeb.value) return;
  confirmStop.value = confirmRestart.value = false;
  if (!canAddBudget.value) showBudget.value = false;
});
watch(() => props.anchor, async anchor => {
  focusedApproval = '';
  shownAnchor = undefined;
  if (!anchor) return;
  await nextTick();
  revealAnchor();
});
watch(() => workApprovals.value.find(item => props.anchor === 'approval-' + item.id)?.id, async id => {
  if (!id || focusedApproval) return;
  await nextTick();
  revealAnchor();
});
onBeforeUnmount(() => { stopped = true; pending?.abort(); leaveWork?.(); window.clearTimeout(workSync); });
</script>

<template>
  <section ref="view" class="evidence-view" :class="{ 'web-evidence': isWeb }" aria-label="工单与证据"
    :data-context-selection="isWeb ? undefined : ''">
    <p v-if="loading && !task" class="notice" role="status">正在读取工单…</p>
    <div v-if="error" class="notice notice-error" role="alert">
      <p class="error">{{ error }}</p>
      <button class="secondary" :disabled="loading" type="button" @click="writeError = ''; load()">重新读取</button>
    </div>
    <p v-if="statusNotice" class="notice" role="status">{{ statusNotice }}</p>
    <template v-if="task">
      <header id="task-detail-heading" tabindex="-1" :data-context-task="isWeb ? undefined : task.id"
        :data-context-tab="isWeb ? undefined : selected">
        <template v-if="isWeb && selected === 'overview'">
          <Teleport v-if="actionsHost" :to="actionsHost">
            <TicketTools :primary="primaryControl" :secondary="secondaryControls" :can-add-budget="canAddBudget"
              :disabled="operationsDisabled" @command="chooseCommand" @copy="copyTicketId" />
          </Teleport>
          <div class="ticket-heading">
            <h2 id="task-tab-overview" :class="{ 'ticket-goal-compact': webGoal.compact }">{{ webGoal.label || '工单详情' }}</h2>
            <p class="run-state" :data-state="waitReason === 'work_command' ? 'running' : waitReason ? 'waiting' : task.status">
              {{ waitReason === 'work_command' ? '命令执行中' : waitReason ? '等待中' : ticketLabel(task.status) }}
            </p>
          </div>
          <p v-if="expandedTicketId" class="metadata ticket-id"><code ref="ticketIdText">{{ task.id }}</code></p>
          <details class="ticket-goal" id="task-assessment" :open="anchor === 'task-assessment' || undefined">
            <summary>
              <span class="requirement">{{ requirement }}</span>
              <span v-if="task.assessment && task.assessment.status !== 'unspecified'" class="verdict">
                <WebIcon v-if="task.assessment.status === 'met'" name="ok" />{{ assessmentLabels[task.assessment.status] }}
              </span>
              <WebIcon name="right" class="disclose" />
            </summary>
            <div class="goal-body">
              <p v-if="webGoal.compact" class="goal-text">{{ task.goal }}</p>
              <div class="metadata">
                <span v-if="projectName" class="ticket-project" :title="task.project_id"><WebIcon name="folder" />{{ projectName }}</span>
                <span v-if="elapsedTime" :title="'自授权起计，含排队和暂停时间'">{{ elapsedTime }}</span>
                <code v-if="!expandedTicketId">{{ task.id }}</code>
              </div>
              <template v-if="showAssessment">
                <h3>当前验收</h3>
                <AssessmentSummary v-if="task.assessment" :assessment="task.assessment" :metric-units="metricUnits"
                  web :verified-run="verifiedAssessment" @run="openRun" />
                <p v-if="task.comparison_budget" class="muted">
                  还需 {{ task.comparison_budget.pairs }} 组配对复测，共 {{ task.comparison_budget.evals }} 次逻辑评测、
                  {{ task.comparison_budget.physical_runs }} 次物理运行。
                  <strong v-if="comparisonShortfall">尚缺 {{ comparisonShortfall }}额度。</strong>
                </p>
              </template>
            </div>
          </details>
        </template>
        <template v-else-if="isWeb">
          <h2 :id="'task-tab-' + selected">{{ screenTitle }}</h2>
          <p class="metadata subpage-title">{{ webGoal.label }}</p>
        </template>
        <div v-else class="title-line"><div>
          <p class="metadata"><span>{{ ticketLabel(task.status) }}</span><code>{{ task.id }}</code></p>
          <h2>{{ task.goal }}</h2>
        </div></div>
        <p v-if="!isWeb && overviewSummary" class="objective">{{ overviewSummary }}</p>
        <dl v-if="!isWeb" class="result-summary">
          <div><dt>基线</dt><dd>{{ ticketLabel(task.baseline_status) }}</dd></div>
          <div><dt>当前冠军</dt><dd><code>{{ task.champion_run_id ?? '尚未确定' }}</code></dd></div>
          <div><dt>研究周期</dt><dd>第 {{ task.attempt_no }} 轮 · {{ ticketLabel(task.current_phase) }}</dd></div>
          <div><dt>冻结交付</dt><dd><button class="plain" type="button" @click="go('overview', 'task-delivery')">{{ deliveries.length }} 份</button></dd></div>
        </dl>
      </header>

      <div v-if="!isWeb" class="tabs" role="tablist" aria-label="工单详情" @keydown="tabKeyboard">
        <button v-for="tab in tabs" :id="'task-tab-' + tab.id" :key="tab.id" role="tab" type="button"
          aria-controls="task-result-panel" :aria-selected="selected === tab.id" :tabindex="selected === tab.id ? 0 : -1"
          @click="go(tab.id)">{{ tab.label }}</button>
      </div>

      <div id="task-result-panel" class="content" :class="{ 'overview-page': isWeb && selected === 'overview' }"
        :role="isWeb ? 'region' : 'tabpanel'" :aria-labelledby="'task-tab-' + selected" :tabindex="isWeb ? undefined : 0">
        <template v-if="selected === 'overview'">
          <template v-for="part in overviewSections" :key="part">
          <section v-if="part === 'approvals' && workApprovals.length" class="card approval-section"
            :class="{ 'approval-section-pending': pendingWorkApprovals }" aria-labelledby="ticket-approvals-heading">
            <div class="title-line">
              <h3 id="ticket-approvals-heading">工单审批</h3>
              <p v-if="pendingWorkApprovals" class="approval-pending-count">{{ pendingWorkApprovals }} 项待审批</p>
            </div>
            <div v-for="item in workApprovals" :id="'approval-' + item.id" :key="item.id" class="ticket-approval">
              <ProposalCard web :approval="item" :connection="connection" :expanded="anchor === 'approval-' + item.id"
                :approval-blocked="workApprovalBlocked(item, task, authorizationExpired)"
                @update="emit('approval', $event)" />
            </div>
          </section>
          <section v-else-if="part === 'progress'" id="task-status" class="card runtime-card" :class="{ 'runtime-card-quiet': !runtimeHeading }"
            tabindex="-1" @keydown.esc="dismissReview">
            <div v-if="confirmStop" class="confirmation">
              <p>停止当前工单？已冻结的交付仍可下载。</p>
              <div class="buttons"><button class="secondary" type="button" :disabled="operationsDisabled" @click="control('stop')">确认停止</button>
                <button class="text-button" type="button" @click="confirmStop = false">{{ isWeb ? '取消' : '返回' }}</button></div>
            </div>
            <div v-if="confirmRestart" class="confirmation">
              <p>从{{ retrySource }}重试会另起工作副本，保留已有本地草稿。</p>
              <p v-if="task.champion_run_id || task.baseline_run_id" class="muted">重试起点 <code>{{ task.champion_run_id || task.baseline_run_id }}</code></p>
              <div class="buttons">
                <button class="secondary" type="button" :disabled="operationsDisabled" @click="control('restart')">确认重试</button>
                <button class="text-button" type="button" @click="confirmRestart = false">取消</button>
              </div>
            </div>
            <form v-if="showReplan" class="ticket-form" @submit.prevent="control('replan')">
              <p v-if="isWeb" role="status">{{ replanQuestion }}</p>
              <label v-if="!isWeb">重新规划原因<textarea v-model="replanReason" rows="2" maxlength="8000"></textarea></label>
              <div class="buttons">
                <button v-if="isWeb && replanChanged" type="button" class="secondary" :key="task.version"
                  :disabled="operationsDisabled" @click="control('replan', task.version)">按最新进展重新规划</button>
                <button v-else class="secondary" :disabled="operationsDisabled">{{ isWeb ? '确认重新规划' : '提交重新规划' }}</button>
                <button v-if="isWeb" class="text-button" type="button" @click="showReplan = false">取消</button>
              </div>
            </form>
            <form v-if="showBudget" class="ticket-form" @submit.prevent="saveBudget">
              <label v-for="name in budgetFields" :key="name">{{ budgetLabels[name] }}{{ name === 'max_seconds' ? '（小时）' : '' }}
                <input v-if="name === 'max_seconds'" v-model.number="expandedHours" type="number" step="any" :min="(task.budget.max_seconds ?? 0) / 3600" required>
                <input v-else v-model.number="expandedBudget[name]" type="number" step="1" :min="task.budget[name] ?? 0" required>
              </label>
              <label v-if="absoluteDeadline !== undefined">
                延后已有截止（小时）
                <small class="muted">原定截止 {{ deadlineDates.format(absoluteDeadline * 1000) }}</small>
                <input v-model.number="deadlineExtensionHours" type="number" min="0" step="any" placeholder="留空保持原截止">
              </label>
              <p v-if="projectedDeadline && (!isWeb || changingTimeBudget)" class="muted">
                <template v-if="isWeb">
                  调整后授权截止 {{ deadlineDates.format(projectedDeadline) }}。
                  <template v-if="budgetChanged.max_seconds !== undefined">研发时长从原授权时刻累计。</template>
                </template>
                <template v-else>时长从原授权时刻累计。新截止 {{ dates.format(projectedDeadline) }}。</template>
                {{ expiryInPreview ? '此截止已过，请将授权延至当前时间之后。' : `从现在起剩余约 ${durationText((projectedDeadline.getTime() - wallTime) / 1000)}。` }}
              </p>
              <p v-if="expandedPhysicalCeiling !== undefined" class="muted">调整后契约推算上界 {{ expandedPhysicalCeiling }} 次物理运行。</p>
              <p v-if="isWeb" class="muted">保存后仍需手动继续工单。</p>
              <div class="buttons">
                <button class="secondary" :disabled="operationsDisabled || !Object.keys(budgetChanged).length || (changingTimeBudget && expiryInPreview)">授权追加额度</button>
                <button v-if="isWeb" class="text-button" type="button" @click="showBudget = false">取消</button>
              </div>
            </form>
            <h3 v-if="!isWeb">{{ runtimeHeading }}</h3>
            <div v-if="isWeb && (waitReason || waitingExpired)" class="wait-note" role="status">
              <WebIcon :name="waitReason === 'work_command' ? 'terminal' : 'clock'" />
              <div>
                <p v-if="waitingExpired">授权时长已到，等待工作台结算。</p>
                <template v-else-if="waitReason">
                  <p>{{ waitReason === 'no_new_evidence' ? webNoNewEvidence : waitMessages[waitReason] }}</p>
                  <p v-if="ordinaryDraftWaiting" class="muted">已保留当前草稿。可在主对话补充材料，或从更多操作重新规划。</p>
                  <p v-if="!['work_approval', 'work_command', 'work_dependency'].includes(waitReason) && retryTime && Date.parse(task.retry_at ?? '') > wallTime" class="muted">
                    {{ ['model_unavailable', 'environment_unavailable'].includes(waitReason) ? '预计重试' : '下次检查' }} {{ retryTime }}
                  </p>
                </template>
              </div>
            </div>
            <TicketMetric v-if="isWeb" :task="task" :highlight="highlightedDelivery" @run="openRun" @details="go('evidence')" />
            <div :class="isWeb ? 'runtime-flow' : 'desktop-flow'">
            <h3 v-if="isWeb && (task.work_counts?.running || task.work_items?.some(item => item.status === 'running'))">进行中</h3>
            <TicketWork v-if="isWeb" live :items="task.work_items" :counts="task.work_counts" />
            <template v-if="isWeb">
              <p v-if="task.status === 'running' && task.current_phase && task.current_phase !== 'work' && task.current_phase !== task.status" class="runtime-phase">{{ webPhase }}</p>
              <p v-if="otherPending" class="needs-attention">有 {{ otherPending }} 项待处理</p>
              <details v-if="summaryPreview" :key="task.id" class="runtime-summary">
                <summary>
                  <span class="summary-text summary-preview">{{ summaryPreview }}</span>
                  <span class="summary-expand">查看完整进展</span>
                  <span class="summary-collapse">收起完整进展</span>
                </summary>
                <p class="summary-text">{{ overviewSummary }}</p>
              </details>
              <p v-else-if="overviewSummary" class="summary-text">{{ overviewSummary }}</p>
            </template>
            <p v-if="overviewReason">{{ overviewReason }}</p>
            <p v-if="stopReason">{{ stopReason }}<template v-if="deliveries.length">已冻结的交付仍可下载。</template></p>
            <p v-if="!isWeb && waitingExpired" class="muted" role="status">授权时长已到，等待工作台结算。</p>
            <p v-else-if="!isWeb && waitReason && waitMessages[waitReason]" class="muted" role="status">
              {{ waitMessages[waitReason] }}
              <template v-if="!['work_approval', 'work_command', 'work_dependency'].includes(waitReason) && retryTime && Date.parse(task.retry_at ?? '') > wallTime">{{ ['model_unavailable', 'environment_unavailable'].includes(waitReason) ? '预计重试' : '下次检查' }} {{ retryTime }}。</template>
            </p>
            <template v-if="failedRun">
              <p><button type="button" class="plain" @click="openRun(failedRun.id)">查看最新评测诊断</button></p>
              <p v-if="failedRun.diagnostic?.code === 'cleanup_unknown'" class="muted">
                评测清理未确认。目标资源保持隔离，等待确认清理后再继续评测。
              </p>
            </template>
            </div>
            <component :is="isWeb ? 'details' : 'div'" class="runtime-details">
              <summary v-if="isWeb">用量与环境<span v-if="runtimeTime" class="runtime-time">{{ runtimeTime }}</span></summary>
              <dl class="fields">
              <template v-if="!isWeb || task.current_phase && task.current_phase !== task.status">
                <dt>{{ isWeb ? '当前阶段' : '本轮阶段' }}</dt><dd>{{ isWeb ? webPhase : ticketLabel(task.current_phase) }}</dd>
              </template>
              <template v-if="task.assessment && (isWeb || task.assessment.continue_research)">
                <dt>委托方式</dt><dd>{{ task.assessment.continue_research ? continuousResearchLabel : '普通研发' }}<template v-if="unsetLimits"> · {{ unsetLimits }}</template></dd>
              </template>
              <template v-if="isWeb && task.environment">
                <dt>本单环境</dt><dd>{{ task.environment.name }}
                  <template v-if="task.environment.type !== 'local'"> · {{ executionTarget(task.environment.type) }}</template>
                  <template v-if="task.environment.method_version"> · 方法 v{{ task.environment.method_version }}</template>
                </dd>
                <template v-if="task.environment.observed_at">
                  <dt>最近核对</dt><dd>{{ localTime(task.environment.observed_at) }}
                    <template v-if="task.environment.connection === 'stale'"> · 已过期</template>
                    <template v-else-if="task.environment.connection === 'responded'"> · 已响应，探测未完成</template>
                    <template v-else-if="task.environment.connection !== 'verified'"> · 未确认</template>
                  </dd>
                </template>
              </template>
              <template v-else-if="target"><dt>执行目标</dt><dd>{{ executionTarget(target) }}</dd></template>
              <template v-if="task.budget.max_seconds !== undefined">
                <dt>研发时长上限</dt><dd>{{ durationText(task.budget.max_seconds) }}</dd>
              </template>
              <template v-if="task.timing">
                <template v-if="localTime(task.timing.approved_at)"><dt>授权时间</dt><dd>{{ localTime(task.timing.approved_at) }}</dd></template>
                <template v-if="localTime(task.timing.deadline_at)"><dt>授权截止</dt><dd>{{ localTime(task.timing.deadline_at) }}</dd></template>
                <template v-if="typeof task.timing.elapsed_seconds === 'number'">
                  <dt>已用墙钟时间</dt><dd>{{ durationText(task.timing.elapsed_seconds + sinceReceipt) }}</dd>
                </template>
                <template v-if="typeof task.timing.remaining_seconds === 'number' && !task.timing.ended_at">
                  <dt>剩余授权时间</dt><dd>{{ durationText(task.timing.remaining_seconds - sinceReceipt) }}</dd>
                </template>
                <template v-if="localTime(task.timing.ended_at)"><dt>结束时间</dt><dd>{{ localTime(task.timing.ended_at) }}</dd></template>
              </template>
              <dt>{{ isWeb ? '已启动的研究周期' : '研究周期' }}</dt><dd>{{ usageWithLimit(task.consumed.cycles, task.budget.max_cycles, '', true) }}</dd>
              <dt>{{ isWeb ? '内置评测记录' : '逻辑评测' }}</dt>
              <dd>{{ usageWithLimit(task.consumed.evals, task.budget.max_evals, isWeb ? ' 次' : '', !isWeb) }}</dd>
              <dt>{{ isWeb ? '测试启动次数' : '物理运行' }}</dt>
              <dd>{{ usageWithLimit(task.consumed.physical_runs, task.budget.max_physical_runs, isWeb ? ' 次' : '') }}
                <small v-if="isWeb" class="usage-note">仅统计内置评测器。每次启动一份快照计一次，含准备失败，不含自行运行的命令。</small>
              </dd>
              <template v-if="isBudgetCount(task.budget.max_evals) && isBudgetCount(task.physical_eval_ceiling)">
                <dt>契约推算上界</dt><dd>{{ task.physical_eval_ceiling }}{{ pairs ? ` 次（每次候选 ${pairs} 组配对）` : ' 次' }}</dd>
              </template>
              <dt>{{ isWeb ? '模型调用' : '逻辑模型调用' }}</dt><dd>{{ usageWithLimit(task.consumed.model_calls, task.budget.max_model_calls, ' 次') }}</dd>
              <template v-if="modelUsage">
                <dt>已记录 HTTP 尝试</dt><dd>{{ counts.format(modelUsage.total.http_attempts) }} 次</dd>
                <template v-if="modelUsage.total.http_attempts">
                  <dt>服务商上报 Token</dt><dd>输入 {{ reportedTokens(modelUsage.total, 'input') }} · 输出 {{ reportedTokens(modelUsage.total, 'output') }}</dd>
                  <dt>缓存命中率（按 Token）</dt><dd>{{ cacheRate(modelUsage.total) }}</dd>
                </template>
                <template v-if="modelUsage.total.unknown_requests || modelUsage.unmetered_logical_calls">
                  <dt>计量缺口</dt><dd>
                    <span v-if="modelUsage.total.unknown_requests">{{ modelUsage.total.unknown_requests }} 次 HTTP 尝试缺完整用量</span>
                    <span v-if="modelUsage.total.unknown_requests && modelUsage.unmetered_logical_calls"> · </span>
                    <span v-if="modelUsage.unmetered_logical_calls">{{ modelUsage.unmetered_logical_calls }} 次逻辑调用缺请求计量</span>
                  </dd>
                </template>
              </template>
            </dl>
            <p v-if="modelUsage?.total.http_attempts" class="muted">用量为已报告数据，费用以服务商账单为准。</p>
            <details v-if="modelUsage && Object.keys(modelUsage.by_role).length">
              <summary>分角色用量</summary>
              <ul class="records"><li v-for="(usage, role) in modelUsage.by_role" :key="role">
                <strong>{{ modelRoles[role] ?? role }}</strong> · 逻辑调用 {{ usage.logical_calls }} 次 · HTTP {{ usage.http_attempts }} 次
                <div v-if="usage.http_attempts">
                  输入 {{ reportedTokens(usage, 'input') }} · 输出 {{ reportedTokens(usage, 'output') }} · 缓存 {{ cacheRate(usage) }}
                  <span v-if="usage.unknown_requests"> · {{ usage.unknown_requests }} 次缺完整用量</span>
                </div>
              </li></ul>
              </details>
            </component>
            <div v-if="!isWeb" class="buttons">
              <button v-for="item in controls" :key="item.key" class="secondary" type="button" :disabled="!!busy" @click="control(item.key)">{{ item.label }}</button>
              <button class="secondary" type="button" :disabled="!!busy" @click="showReplan = !showReplan">重新规划</button>
              <button v-if="!['queued', 'running'].includes(task.status) && budgetFields.length" class="secondary" type="button" :disabled="!!busy" @click="editBudget">追加预算</button>
            </div>
            <template v-else>
              <p v-if="task.status === 'paused' && task.can_resume_draft === false" class="muted">
                {{ authorizationExpired ? '研发授权时长已用完。' : '当前无法继续原草稿。' }}
              </p>
              <p v-else-if="resumeLabel === '继续当前草稿'" class="muted">继续会沿用保留的本地草稿。</p>
            </template>
            <p v-if="!isWeb && controls.some(item => item.key === 'restart')" class="muted">
              <template v-if="canResumeDraft && !canQueueBeforeStart && task.can_resume_draft === true">继续会沿用已保留的本地草稿。</template>
              <template v-else-if="task.status === 'paused' && task.can_resume_draft === false">当前无法继续原草稿。</template>
              从{{ retrySource }}重试会另起工作副本，保留已有本地草稿。
            </p>
            <form v-if="!isWeb" class="ticket-form" @submit.prevent="control('steer')">
              <label>追加目标或约束<textarea v-model="message" rows="2" maxlength="8000" required></textarea></label>
              <button class="secondary" :disabled="!!busy || !message.trim()">提交追加目标</button>
            </form>
          </section>
          <section v-else-if="part === 'assessment' && showAssessment" id="task-assessment" class="card assessment-card">
            <div class="title-line"><h3>目标验收</h3>
              <button class="text-button" type="button" @click="emit('revise')">在主对话修订条款</button></div>
            <AssessmentSummary v-if="task.assessment" :assessment="task.assessment" :metric-units="metricUnits"
              :verified-run="verifiedAssessment" @run="openRun" />
            <p v-else class="muted">暂无当前验收记录。</p>
          </section>

          <TicketDelivery v-else-if="isWeb && part === 'delivery' && (champions.visible || deliveries.length || canFreeze || anchor === 'task-delivery' || anchor?.startsWith('delivery-'))"
            :task="task" :primary="primaryDelivery" :others="secondaryDeliveries" :previous-met="previousMet" :metric-units="metricUnits"
            :anchor="anchor" :can-freeze="canFreeze" :disabled="operationsDisabled" :busy="busy"
            @freeze="freeze" @download="download" @run="openRun" @highlight="highlightedDelivery = $event"
            @delivery="go('overview', 'delivery-' + $event)"
            @history="go('history', 'deliveries')" @changes="go('changes', 'lineage-' + $event)">
            <template v-if="champions.visible" #default>
              <TicketChampions :key="task.id" :task="task" :versions="champions" :metric-units="metricUnits"
                :busy="busy" @run="openRun" @changes="go('changes', 'lineage-' + $event)" @download="downloadChampion"
                @highlight="highlightedDelivery = $event" />
            </template>
          </TicketDelivery>
          <section v-else-if="!isWeb && part === 'delivery'" id="task-delivery" class="card delivery-card" tabindex="-1">
            <h3>交付归档</h3>
            <TicketChampions v-if="champions.visible" :key="task.id" :task="task" :versions="champions" :metric-units="metricUnits"
              :busy="busy" @run="openRun" @changes="go('lineage', 'lineage-' + $event)" @download="downloadChampion" />
            <p v-if="lastMet && lastMet.id !== deliveries[0]?.id">
              最新交付尚未证明达到当前目标。第 {{ lastMet.attempt_no }} 轮的交付已有达标证据。
              <button class="secondary" type="button" :disabled="!!busy" @click="download(lastMet)">下载最近达标版</button>
            </p>
            <div v-if="canFreeze" class="buttons">
              <button class="secondary" type="button" :disabled="operationsDisabled" @click="freeze">{{ busy === 'freeze' ? '正在冻结…' : '冻结已验证版本' }}</button>
            </div>
            <p v-if="!deliveries.length && !champions.visible" class="muted">暂无冻结交付。</p>
            <ul v-if="deliveries.length" class="records">
              <li v-for="item in deliveries" :key="item.id">
                <strong>第 {{ item.attempt_no }} 轮交付</strong> · <code>{{ item.run_id }}</code>
                <details v-if="item.manifest?.assessment">
                  <summary>{{ assessmentLabels[item.manifest.assessment.status] }} · 验收修订 {{ item.manifest.assessment.revision }}</summary>
                  <AssessmentSummary :assessment="item.manifest.assessment" :metric-units="metricUnits" @run="openRun" />
                </details>
                <p><code>SHA-256 {{ item.digest }}</code></p>
                <div class="buttons"><button class="secondary" type="button" :disabled="!!busy" @click="download(item)">
                  {{ busy === item.id ? '正在验证交付…' : '下载并校验 ZIP' }}</button></div>
              </li>
            </ul>
          </section>
          </template>
          <nav v-if="isWeb" class="ticket-links" aria-label="查看工单记录">
            <button type="button" id="task-tab-changes" @click="go('changes')">
              <WebIcon name="edit" />文件改动<span></span><WebIcon name="right" />
            </button>
            <button type="button" id="task-tab-history" @click="go('history')">
              <WebIcon name="history" />研发记录<span>{{ recordCount }}</span><WebIcon name="right" />
            </button>
          </nav>
        </template>

        <section v-else-if="selected === 'changes'" id="task-lineage" class="card" tabindex="-1">
          <ChatEdits v-if="isWeb && !anchor?.startsWith('lineage-')" :key="task.id" :ticket-id="task.id" :connection="connection" />
          <TicketChanges :key="task.id + ':' + (anchor ?? '')" :ticket="task" :connection="connection"
            :anchor="anchor" :metric-units="metricUnits" :busy="busy" @run="openRun" @download="downloadCandidate" />
        </section>

        <template v-else-if="selected === 'evidence'">
          <TicketMetric v-if="isWeb && !selectedRun" v-model:mode="seriesMode" :task="task" expanded @run="openRun" />
          <section id="task-dual-timing" class="card" tabindex="-1">
            <h3 v-if="!isWeb || !groups.length">运行证据</h3>
            <p v-if="!task.runs?.length" class="muted">{{ isWeb ? '尚无内置评测或试验记录。' : '暂无运行记录。' }}</p>
            <template v-for="group in groups" :key="group.label">
            <div v-if="isWeb && !selectedRun" class="evidence-heading">
              <h3>{{ group.label }}</h3>
              <span v-if="group.trials">不参与选优</span>
              <span v-if="metricName && !group.trials">{{ metricName }}</span>
            </div>
            <ul class="records run-records">
              <li v-for="run in group.runs" :id="'run-' + run.id" :key="run.id">
                <details :open="anchor === 'run-' + run.id || (isWeb && openRecords.has(run.id)) || undefined"
                  @toggle="toggleRecord(run.id, $event)">
                  <summary v-if="isWeb" class="run-summary" :class="{ 'current-run': run.id === task.champion_run_id }">
                    <span class="run-subject">
                      <strong>{{ run.probe?.through_stage || runRole(task, run) }}</strong>
                      <code v-if="run.source_hash" :title="'源码 SHA-256 ' + run.source_hash">{{ sourceLabel(run) }}</code>
                    </span>
                    <span class="run-status" :class="{ 'run-error': run.diagnostic && !run.verified }">{{ ticketLabel(run.status) }}</span>
                    <time v-if="startedAt(run)" :datetime="run.created_at" :title="'开始于 ' + localTime(run.created_at)">{{ startedAt(run) }}</time>
                    <span v-else></span>
                    <span class="run-value">{{ runMeasurement(run, metricName, metricUnits) }}</span>
                    <WebIcon name="right" />
                  </summary>
                  <summary v-else class="run-summary">
                    <strong>{{ runTitle(run) }}</strong>
                    <span class="run-meta"><time v-if="localTime(run.created_at)" :datetime="run.created_at">{{ localTime(run.created_at) }}</time>
                      <code v-else>{{ run.id.slice(0, 8) }}</code><span> · {{ run.units }} 次物理运行</span></span>
                  </summary>
                  <div v-if="!isWeb || selectedRun || openRecords.has(run.id)" class="run-body">
                    <p v-if="isWeb" class="run-origin">
                      <span v-if="localTime(run.created_at)">开始于 {{ localTime(run.created_at) }}</span>
                      <span v-if="run.units">启动 {{ run.units }} 次</span>
                      <button v-if="run.parent_run_id && runIds.has(run.parent_run_id)" class="plain" type="button"
                        @click="openRun(run.parent_run_id)">查看父运行</button>
                      <button v-if="!run.paired && run.ref_run_id && runIds.has(run.ref_run_id)" class="plain" type="button"
                        @click="openRun(run.ref_run_id)">查看本次评测对照</button>
                    </p>
                    <p v-if="run.probe" class="muted">
                      临时试验运行至 {{ run.probe.through_stage }}，用于排查问题。
                      <span v-if="run.probe.temporary_files.length">临时替换了 {{ run.probe.temporary_files.join('、') }}。</span>
                    </p>
                    <RunResult :run="run" :metric-units="metricUnits" :reference-available="!!run.ref_run_id && runIds.has(run.ref_run_id)"
                      @reference="openRun" />
                    <button v-if="isWeb" :id="'changes-' + run.id" class="plain run-link" type="button"
                      @click="go('changes', 'lineage-' + run.id)">查看本次源码改动</button>
                    <div v-else-if="run.source_available === true" class="candidate-source">
                      <button class="secondary" type="button" :disabled="!!busy" :aria-describedby="'candidate-source-' + run.id"
                        @click="downloadCandidate(run)">{{ busy === 'source-' + run.id ? '正在下载候选源码…' : '下载候选源码' }}</button>
                      <p :id="'candidate-source-' + run.id" class="muted">
                        本次实际运行的源码快照，供查看与排查。<template v-if="!run.verified">本次运行尚未通过独立校验。</template>正式交付请在交付归档查看。
                      </p>
                    </div>
                    <RunEvidence v-if="run.status !== 'running'" :connection="connection" :ticket-id="task.id" :run="run"
                      :mode="isWeb ? 'artifacts' : undefined" />
                    <details class="run-identities">
                      <summary>源码 SHA-256 与运行阶段</summary>
                      <dl class="fields">
                        <dt>运行编号</dt><dd><code>{{ run.id }}</code></dd>
                        <template v-if="isWeb && run.version_id"><dt>源码版本</dt><dd><code>{{ run.version_id }}</code></dd></template>
                        <dt>源码 SHA-256</dt><dd><code>{{ run.source_hash }}</code></dd>
                        <template v-if="isWeb && run.ref_run_id"><dt>本次评测对照</dt><dd><code>{{ run.ref_run_id }}</code></dd></template>
                        <dt>评测身份</dt><dd><code>{{ run.eval_key }}</code></dd>
                        <template v-if="run.comparison_context_digest"><dt>{{ isWeb ? '测量环境指纹' : '配对环境指纹' }}</dt><dd><code>{{ run.comparison_context_digest }}</code></dd></template>
                        <template v-for="stage in run.stages" :key="stage.name"><dt>{{ stage.name }}</dt>
                          <dd>{{ stage.cancelled ? '已取消' : stage.timed_out ? '已超时' : stage.exit_code == null ? '未记录退出码' : '退出码 ' + stage.exit_code }}</dd></template>
                      </dl>
                    </details>
                  </div>
                </details>
              </li>
            </ul>
            <button v-if="group.more" class="web-quiet earlier-runs" type="button" @click="limits[group.key] += pageSize">
              查看更早{{ group.trials ? '试验' : '评测' }}<WebIcon name="down" />
            </button>
            </template>
          </section>
          <section v-if="!selectedRun && deliveries.some(item => item.manifest?.artifacts?.length)" class="card">
            <h3>交付收录的阶段工件</h3>
            <template v-for="item in deliveries" :key="item.id">
              <details v-if="item.manifest?.artifacts?.length">
                <summary>第 {{ item.attempt_no }} 轮 · {{ item.manifest.artifacts.length }} 件工件</summary>
                <ul class="records"><li v-for="artifact in item.manifest.artifacts" :key="artifact.sample + '/' + artifact.stage + '/' + artifact.name">
                  {{ artifact.stage }} / {{ artifact.name }} · 样本 {{ artifact.sample }} · {{ artifact.size }} 字节
                  <code>{{ artifact.hash }}</code>
                </li></ul>
              </details>
            </template>
          </section>
        </template>

        <section v-else-if="selected === 'lineage'" id="task-lineage" class="card" tabindex="-1">
          <h3>评测谱系</h3>
          <p v-if="!task.runs?.length" class="muted">暂无已记录谱系。</p>
          <ul v-else class="records">
            <li v-for="run in task.runs" :id="'lineage-' + run.id" :key="run.id">
              <button class="plain" type="button" @click="go('evidence', 'run-' + run.id)">{{ run.id }}</button>
              <span>{{ ticketLabel(run.status) }} · 第 {{ run.attempt_no }} 轮</span>
              <dl class="fields"><dt>父运行</dt><dd><code>{{ run.parent_run_id || '无' }}</code></dd>
                <dt>配对参考</dt><dd><code>{{ run.ref_run_id || '无' }}</code></dd></dl>
            </li>
          </ul>
        </section>

        <template v-else>
          <TicketTimeline v-if="isWeb" :task="task" :deliveries="deliveries" :units="metricUnits" :only-deliveries="deliveryHistory"
            :limit="limits[historyKey]" @older="limits[historyKey] += pageSize"
            @run="openRun" @delivery="go('overview', 'delivery-' + $event)" />
          <template v-if="!deliveryHistory">
          <TicketWork v-if="isWeb" history :items="task.work_items" :counts="task.work_counts" />
          <section class="card">
            <h3>{{ isWeb ? '执行记录' : '周期记录' }}</h3>
            <p v-if="!task.cycles?.length" class="muted">暂无周期记录。</p>
            <ul v-else class="records" :class="{ 'cycle-list': isWeb }">
              <li v-for="cycle in task.cycles" :key="cycle.attempt_no">
              <p v-if="isWeb && cycle.progress?.handoff?.note" class="handoff-note">
                <span>编排器交接</span>{{ cycle.progress.handoff.note }}
              </p>
              <details>
                <summary>第 {{ cycle.attempt_no }} 轮 · {{ ticketLabel(cycle.status) }}
                  <span v-if="isWeb && cycle.progress?.model_calls">模型调用 {{ cycle.progress.model_calls }} 次</span>
                </summary>
                <dl class="fields"><dt>输入截点</dt><dd>{{ cycle.cut }}</dd>
                  <template v-if="!isWeb || typeof cycle.progress?.model_calls === 'number'">
                    <dt>模型调用</dt><dd>{{ cycle.progress?.model_calls ?? 0 }}</dd>
                  </template>
                  <template v-if="!isWeb || typeof cycle.progress?.repairs === 'number'">
                    <dt>修复次数</dt><dd>{{ cycle.progress?.repairs ?? 0 }}</dd>
                  </template>
                  <template v-if="cycle.plan?.status && cycle.plan.status !== 'not_requested'">
                    <dt>规划器建议</dt><dd>
                      <span v-if="cycle.plan.attempt_no && cycle.plan.attempt_no !== cycle.attempt_no">沿用第 {{ cycle.plan.attempt_no }} 轮记录 · </span>
                      {{ ticketLabel(cycle.plan.status) }}
                    </dd>
                  </template>
                  <template v-if="!isWeb && cycle.progress?.handoff?.note">
                    <dt>编排器交接</dt><dd>{{ cycle.progress.handoff.note }}</dd>
                  </template>
                  <template v-if="isWeb && cycle.base_run_id">
                    <dt>起点运行</dt><dd><button class="plain" type="button" @click="openRun(cycle.base_run_id)">{{ cycle.base_run_id }}</button></dd>
                  </template>
                </dl>
                <pre v-if="cycle.plan?.result" class="raw">{{ valueString(cycle.plan.result) }}</pre>
              </details>
            </li></ul>
          </section>
          <section v-if="approvedInputs.length" class="card">
            <h3>已授权的工单输入</h3>
            <ul class="records"><li v-for="item in approvedInputs" :key="item.seq">
              <strong>{{ ticketLabel(item.kind) }}</strong> <code>{{ item.action_id }}</code>
              <pre v-if="typeof item.body === 'string'" class="raw">{{ item.body }}</pre>
              <template v-else-if="item.detail">
                <pre v-if="item.detail.message" class="raw">{{ item.detail.message }}</pre>
                <ul v-if="item.detail.criteria.length">
                  <li v-for="[id, criterion] in item.detail.criteria" :key="id">{{ criterion ? criterionText(criterion) : `删除条款 ${id}` }}</li>
                </ul>
                <p v-if="typeof item.detail.continueResearch === 'boolean'">{{ item.detail.continueResearch ? continuousResearchLabel : '达标后收尾' }}</p>
              </template>
              <pre v-else-if="isWeb && item.body && Object.keys(item.body).length" class="raw">{{ valueString(item.body) }}</pre>
            </li></ul>
          </section>
          <div v-if="task.runs?.length && !['queued', 'running'].includes(task.status)" class="buttons">
            <button type="button" class="secondary" :disabled="operationsDisabled" @click="control('distill')">提炼经验</button>
          </div>
          </template>
        </template>
      </div>
    </template>
  </section>
</template>

<style scoped src="./evidence.css"></style>
<style scoped>
.ticket-form { display: grid; justify-items: start; gap: 6px; padding-top: 6px; }
.ticket-form label { display: grid; gap: 4px; width: 100%; }
.ticket-form textarea, .ticket-form input { min-width: 0; color: var(--ink); background: var(--surface); border: 1px solid var(--line); border-radius: 6px; padding: 6px; }
.candidate-source { display: grid; justify-items: start; gap: 4px; margin-block: 6px; }
.raw { padding: 8px; margin: 4px 0 0; background: var(--wash); border-radius: 6px; max-height: 27rem; overflow: auto; white-space: pre-wrap; }
</style>
