import type { ConversationRow } from './chat';

export const defaultWorkspaceLabel = '默认工作区';
export const previousUnboundLabel = '当时未选工程';

export function webRecordedScope(row: ConversationRow, projectName: (id: string) => string | undefined) {
  const scope = row.meta?.workspace;
  const id = scope?.active_project_id;
  if (id) return { key: 'project:' + id, label: scope.active_project_name || projectName(id) || '已选工程' };
  if (scope?.default_workspace === true) return { key: 'default', label: defaultWorkspaceLabel };
  if (id === null) return { key: 'unbound', label: previousUnboundLabel };
}

export function defaultWorkspaceTitle(path?: string) {
  return ['文件保存在默认工作区，后续对话可以继续使用。', path].filter(Boolean).join('\n');
}
