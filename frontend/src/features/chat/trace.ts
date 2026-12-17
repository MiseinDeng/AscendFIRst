import type { ActiveTool, TraceGroup, TraceItem, TurnTrace } from './chat';
import { action, label, type Comment } from './turnActivity';

export type TraceBlock = { kind: 'tools'; group: TraceGroup; live: boolean } | Comment;

// A spoken update ends the preceding group. The starting message, unlike
// the list of tools, stays stable as the next operation starts or finishes.
export function traceBlocks(trace: TurnTrace | undefined, comments: Comment[], live: boolean): TraceBlock[] {
  const blocks: TraceBlock[] = [];
  const groups = trace?.groups ?? [];
  let index = 0;
  for (const comment of comments) {
    while (index < groups.length && groups[index].after < comment.id) {
      blocks.push({ kind: 'tools', group: groups[index++], live: false });
    }
    blocks.push(comment);
  }
  while (index < groups.length) {
    const group = groups[index++];
    blocks.push({ kind: 'tools', group, live: live && index === groups.length && !group.through });
  }
  const last = blocks.at(-1);
  if (live && !(last?.kind === 'tools' && last.live)) {
    blocks.push({ kind: 'tools', live: true,
      group: { after: comments.at(-1)?.id ?? 0, last_id: 0, steps: [], thoughts: 0 } });
  }
  return blocks;
}

export function traceIcon(name?: string) {
  if (name === 'run_command' || name === 'terminal') return 'terminal';
  if (name === 'save_file' || name === 'save_contract') return 'edit';
  if (name === 'search_web' || name === 'read_web_page') return 'globe';
  if (name === 'list_files' || name === 'list_projects') return 'folder';
  if (name?.startsWith('search_') || name === 'knowledge_search') return 'find';
  if (name?.startsWith('read_')) return 'doc';
  return 'activity';
}

export function traceCaption(group: TraceGroup, current?: ActiveTool, thinking = false, approved: string[] = []) {
  if (current) return '正在' + action(current.name, current.target);
  if (thinking || !group.last_id) return '正在思考';
  if (!group.steps.length) return '思考过程';
  const completed = group.steps.filter(step => step.succeeded);
  if (!completed.length && !approved.length) return '尝试' + action(group.steps.at(-1)!.name, group.steps.at(-1)!.target);
  if (completed.length === 1 && !approved.length) {
    const { name, target } = completed[0];
    if (name === 'search_web') return '已搜索网页';
    return '已' + action(name, target);
  }
  // Keep the line about the work. Individual attempts remain in the transcript.
  const verbs = completed.map(({ name, target }) => {
    if (name === 'run_command') return target && /\.(?:py|[mc]?js)$/.test(target) ? '运行 ' + target : '运行命令';
    if (name === 'save_file') return '编辑文件';
    return label(name);
  });
  const actions = [...new Set([...verbs, ...approved])];
  const visible = actions.length > 3 ? [actions[0], ...actions.slice(-2)] : actions;
  return '已' + visible.slice(0, -1).join('、') + (visible.length > 1 ? '并' : '') + visible.at(-1);
}

export function mergeTrace(earlier: TraceItem[], later: TraceItem[]) {
  if (!earlier.length) return later;
  if (!later.length) return earlier;
  if (earlier[earlier.length - 1].id < later[0].id) return [...earlier, ...later];
  const byId = new Map(earlier.map(item => [item.id, item]));
  for (const item of later) byId.set(item.id, item);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}
