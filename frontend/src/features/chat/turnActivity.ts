import type { ActiveTool, ConversationRow, ThinkingTimeline, ToolCount, ToolStep, ToolTimeline } from './chat';

export type Comment = { kind: 'comment'; id: number; text: string };
type Thought = { kind: 'thought'; id: number; text: string };
export type ToolGroup = {
  kind: 'tools'; id: string; steps: ToolStep[]; current?: ActiveTool; counts?: ToolCount[];
};
export interface TurnActivity {
  turnId: number;
  parts: Array<Comment | Thought | ToolGroup>;
  total: number;
  failed: number;
  omitted: number;
  hasThinking: boolean;
  thinkingOmitted: number;
  answered: boolean;
  elapsed?: number;
}

type TurnRows = { start?: ConversationRow; comments: Comment[]; answer?: ConversationRow };

// Visible messages and tool receipts share a sequence number. A message is a
// boundary between tool groups, including when an entire group arrives at once.
export function turnActivities(
  messages: readonly ConversationRow[],
  timelines: ReadonlyMap<number, ToolTimeline>,
  counts: ReadonlyMap<number, ToolCount[]>,
  current: ActiveTool | null,
  runningTurn?: number,
  thinking?: ReadonlyMap<number, ThinkingTimeline>,
  liveThinkingTurn?: number,
): Map<number, TurnActivity> {
  const byTurn = new Map<number, TurnRows>();
  const steered = new Map<number, ConversationRow>();
  for (const row of messages) {
    if (row.role === 'approval' || row.meta?.kind || typeof row.content !== 'string') continue;
    let turn = byTurn.get(row.turn_id);
    if (!turn) byTurn.set(row.turn_id, turn = { comments: [] });
    if (row.role === 'user') {
      turn.start = row;
      if (row.meta?.steer_from) steered.set(row.meta.steer_from, row);
    }
    else if (row.phase === 'commentary' && !row.ticket_id)
      turn.comments.push({ kind: 'comment', id: row.id, text: row.content });
    else if (row.phase === 'final' || (row.ticket_id && row.turn_id !== runningTurn)) turn.answer = row;
  }
  if (liveThinkingTurn !== undefined && !byTurn.has(liveThinkingTurn)) byTurn.set(liveThinkingTurn, { comments: [] });

  const result = new Map<number, TurnActivity>();
  for (const [turnId, turn] of byTurn) {
    const timeline = timelines.get(turnId);
    const steps = timeline?.steps ?? [];
    const active = current?.turn_id === turnId ? current : undefined;
    // Older workspaces only return cumulative tool counts. Never manufacture
    // an order or repeat those counts alongside a chronological projection.
    const fallback = !timeline ? counts.get(turnId) : undefined;
    const record = thinking?.get(turnId);
    const thoughts: Thought[] = (record?.items ?? []).filter(item => item.text.trim()).map(item => ({
      kind: 'thought', id: item.id, text: item.text,
    }));
    const thinkingOmitted = record?.omitted ?? 0;
    const hasThinking = turnId === liveThinkingTurn || !!(thoughts.length || thinkingOmitted);
    if (!(turn.comments.length || steps.length || fallback?.length || active || timeline?.omitted || hasThinking)) continue;

    const parts: TurnActivity['parts'] = [];
    let next = 0, boundary = 0;
    function toolsBefore(end: number) {
      const from = next;
      while (next < steps.length && steps[next].id < end) ++next;
      const last = end === Infinity;
      if (next === from && !(last && (active || fallback?.length))) return;
      parts.push({ kind: 'tools', id: 'after-' + boundary, steps: steps.slice(from, next),
        current: last ? active : undefined, counts: last ? fallback : undefined });
    }
    // When a single dispatch produced both, the thought precedes the comment.
    const narrative = [...thoughts, ...turn.comments].sort((a, b) => a.id - b.id);
    for (const part of narrative) {
      toolsBefore(part.id);
      parts.push(part);
      boundary = part.id;
    }
    toolsBefore(Infinity);

    const omitted = timeline?.omitted ?? 0;
    const total = fallback ? fallback.reduce((n, x) => n + x.failed + x.succeeded, 0) : steps.length + omitted;
    const failed = fallback ? fallback.reduce((n, x) => n + x.failed, 0)
      : timeline?.failed ?? steps.filter(x => x.status === 'failed').length;
    const end = turn.answer ?? steered.get(turnId);
    const answered = !active && !!end && end.id >= Math.max(boundary, steps.at(-1)?.id ?? 0);
    const elapsed = answered && turn.start && end
      ? Math.round((Date.parse(end.created_at) - Date.parse(turn.start.created_at)) / 1000) : undefined;
    result.set(turnId, { turnId, parts, total, failed, omitted, hasThinking, thinkingOmitted, answered,
      elapsed: elapsed && elapsed > 0 && Number.isFinite(elapsed) ? elapsed : undefined });
  }
  return result;
}

export function elapsedLabel(seconds: number): string {
  if (seconds < 60) return seconds + ' 秒';
  const minutes = Math.floor(seconds / 60);
  if (minutes >= 60) return Math.floor(minutes / 60) + ' 小时' + (minutes % 60 ? ' ' + minutes % 60 + ' 分' : '');
  return minutes + ' 分' + (seconds % 60 ? ' ' + seconds % 60 + ' 秒' : '');
}

const terminalNames: Record<string, string> = {
  start: '启动终端', ssh: '建立 SSH 会话', read: '读取终端输出', write: '向终端输入', list: '查看终端会话', close: '关闭终端',
};
const names: Record<string, string> = {
  list_projects: '查看工程', list_files: '浏览目录', read_file: '读取文件', search_files: '搜索文件',
  search_web: '搜索网页', read_web_page: '读取网页',
  list_tickets: '查看工单列表', read_ticket: '查看工单', probe_environment: '检查执行环境',
  read_environment_method: '查看连接方法',
  workspace: '查看工作区', 'workspace:consult': '向规划器咨询工单进展',
  'workspace:list_targets': '查看执行环境', 'workspace:ticket_history': '查看工单历史',
  'workspace:list_skills': '查看技能', 'workspace:list_mounts': '查看资料来源',
  'workspace:memory_versions': '查看记忆版本', 'workspace:list_questions': '查看待答问题',
  delegate: '委托编排器处理', assign_work: '安排委托', read_work: '查看委托进展',
  request_plan: '咨询工单进展', finish: '汇总本次工作',
  run_command: '执行命令', terminal: '操作终端', save_file: '写入文件', save_contract: '更新工程规则',
  list_knowledge: '查看资料库', search_materials: '检索参考资料', knowledge_search: '搜索资料库',
  read_knowledge: '阅读资料', search_official_docs: '检索昇腾资料', read_official_doc: '阅读原文',
  list_official_docs: '查看已保存原文', check_sdk_declaration: '核对接口声明', analyze_profile: '分析性能报告',
  compare_outputs: '对比算子输出',
};
export const label = (name: string) => Object.hasOwn(names, name) ? names[name] : '执行操作';
export function action(name: string, target?: string) {
  if (name === 'read_file' && target) return '读取 ' + target;
  if (name === 'save_file' && target) return '写入 ' + target;
  if (name === 'run_command' && target) return '运行 ' + target;
  if (name === 'read_web_page' && target) return '读取 ' + target;
  if (name === 'search_web' && target) return '搜索网页 · ' + target + ' 条结果';
  if (name === 'terminal' && target && Object.hasOwn(terminalNames, target)) return terminalNames[target];
  return label(name);
}

// Fold only adjacent identical actions, so errors, file changes and text
// between commands remain in their original positions.
export function compactSteps(steps: ToolStep[]) {
  const result: Array<ToolStep & { count: number }> = [];
  for (const step of steps) {
    const tail = result.at(-1);
    if (tail && tail.name === step.name && tail.status === step.status && tail.target === step.target)
      ++tail.count;
    else result.push({ ...step, count: 1 });
  }
  return result;
}

export function processCaption(activity: TurnActivity, live?: boolean) {
  const { total, failed, hasThinking, parts } = activity;
  const tail = parts.at(-1);
  if (tail?.kind === 'tools' && tail.current)
    return '正在' + action(tail.current.name, tail.current.target);
  if (live) return '正在思考';
  if (failed) return (hasThinking ? '思考过程 · ' : '') + '共 ' + total + ' 项操作，' + failed + ' 项未成功';
  if (!hasThinking) return total ? '已完成 ' + total + ' 项操作' : '查看处理过程';
  if (!total) return '思考过程';
  const steps = parts.flatMap(p => p.kind === 'tools' ? p.steps : []);
  const names = new Set(steps.map(step => step.name));
  if (total === steps.length && names.size === 1)
    return '思考过程 · ' + (total === 1 ? action(steps[0].name, steps[0].target) : label(steps[0].name) + ' ' + total + ' 次');
  return '思考过程 · ' + total + ' 项操作';
}
