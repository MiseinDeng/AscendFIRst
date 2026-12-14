import type { Connection } from '../../api/workspace';

export interface SettingsEditor {
  hasUnsavedChanges: () => boolean;
  isSaving?: () => boolean;
}

export function sameWorkspace(current?: Connection, previous?: Connection) {
  return !!current && !!previous && current.id === previous.id && current.origin === previous.origin;
}

export function confirmDiscard(dirty: boolean) {
  return !dirty || window.confirm('离开此页将放弃尚未保存的输入，继续吗？');
}
