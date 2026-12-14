import { taskId, taskLink, taskTarget, type TaskTarget } from '../features/chat/activity';
import type { Preferences } from '../features/settings/preferences';
import { desktop, localPath } from './desktop';

type TextField = HTMLTextAreaElement | HTMLInputElement;

export interface ContextAction {
  label: string;
  run: () => void | Promise<void>;
  shortcut?: string;
  disabled?: boolean;
  checked?: boolean;
}

interface ContextCallbacks {
  preferences: Pick<Preferences, 'theme' | 'backdrop'>;
  reference: (text: string) => void;
  task: (target: TaskTarget) => void;
  appearance: () => void;
  theme: (theme: Preferences['theme']) => void;
  backdrop: (material: Preferences['backdrop']) => void;
}

function edit(command: string, value?: string): boolean {
  return document.execCommand(command, false, value);
}

export async function copy(text: string, origin: Element) {
  try { await navigator.clipboard.writeText(text); return; }
  catch { /* The focused browser can also copy through its editing command. */ }
  const field = document.createElement('textarea');
  field.className = 'context-clipboard';
  field.tabIndex = -1;
  field.readOnly = true;
  field.value = text;
  const focused = document.activeElement;
  (origin.closest('dialog[open]') ?? document.body).append(field);
  field.select();
  try {
    if (!edit('copy')) throw new Error('无法访问剪贴板，请选中文字后按 Ctrl+C。');
  } finally {
    field.remove();
    if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
  }
}

async function paste(field: TextField) {
  let text: string;
  try { text = await navigator.clipboard.readText(); }
  catch {
    if (document.activeElement === field && edit('paste')) return;
    throw new Error('无法读取剪贴板，请在输入框内按 Ctrl+V。');
  }
  const { selectionStart: start, selectionEnd: end, maxLength, value } = field;
  if (!text || document.activeElement !== field || field.disabled || field.readOnly || start === null || end === null) return;
  const insert = maxLength < 0 ? text : text.slice(0, Math.max(0, maxLength - value.length + end - start));
  if (!insert || edit('insertText', insert)) return;
  field.setRangeText(insert, start, end, 'end');
  field.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste', data: insert }));
}

function editActions(field: TextField): ContextAction[] {
  const disabled = field.disabled || field.readOnly;
  const selected = field.value.slice(field.selectionStart ?? 0, field.selectionEnd ?? 0);
  const focused = (run: () => void | Promise<void>) => () => {
    field.focus({ preventScroll: true });
    return run();
  };
  const command = (name: string) => focused(() => { edit(name); });
  return [
    { label: '撤销', shortcut: 'Ctrl+Z', disabled, run: command('undo') },
    { label: '重做', shortcut: 'Ctrl+Y', disabled, run: command('redo') },
    { label: '剪切', shortcut: 'Ctrl+X', disabled: disabled || !selected, run: focused(async () => {
      const { selectionStart, selectionEnd, value } = field;
      if (edit('cut')) return;
      await copy(selected, field);
      if (value !== field.value || document.activeElement !== field || field.disabled || field.readOnly ||
          field.selectionStart !== selectionStart || field.selectionEnd !== selectionEnd) return;
      field.setRangeText('', selectionStart ?? 0, selectionEnd ?? 0, 'end');
      field.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteByCut' }));
    }) },
    { label: '复制', shortcut: 'Ctrl+C', disabled: field.disabled || !selected, run: () => copy(selected, field) },
    { label: '粘贴', shortcut: 'Ctrl+V', disabled, run: focused(() => paste(field)) },
    { label: '全选', shortcut: 'Ctrl+A', disabled: field.disabled || !field.value, run: focused(() => field.select()) },
  ];
}

function selectionActions(surface: Element, target: Element, callbacks: ContextCallbacks): ContextAction[] {
  const selection = window.getSelection();
  const hasSelection = selection && !selection.isCollapsed && (selection.containsNode(surface, true) ||
    surface.contains(selection.anchorNode) || surface.contains(selection.focusNode));
  if (!hasSelection && target.closest('button, a, input, textarea')) return [];
  const block = target.closest('p, pre, code, dt, dd, td, th, li, h1, h2, h3, h4');
  const fallback = block && surface.contains(block) ? block : surface.querySelector(':scope > p');
  const text = hasSelection ? selection.toString() : (fallback?.textContent ?? (surface.childElementCount ? '' : surface.textContent));
  if (!text?.trim()) return [];
  return [
    { label: '复制', shortcut: 'Ctrl+C', run: () => copy(text, surface) },
    { label: '引用到对话', run: () => callbacks.reference(text) },
  ];
}

const themes = { system: '跟随系统', light: '浅色', dark: '深色' } satisfies Record<Preferences['theme'], string>;
const materials = { mica: 'Mica', acrylic: 'Acrylic', solid: 'Solid' } satisfies Record<Preferences['backdrop'], string>;

export function contextActions(target: Element, callbacks: ContextCallbacks): ContextAction[][] {
  const field = target.closest('[data-context-edit]');
  if (field instanceof HTMLTextAreaElement || (field instanceof HTMLInputElement &&
      ['text', 'search', 'url', 'tel'].includes(field.type))) return [editActions(field)];

  const groups: ContextAction[][] = [];
  const selection = target.closest('[data-context-selection]');
  if (selection) groups.push(selectionActions(selection, target, callbacks));

  const task = target.closest<HTMLElement>('[data-context-task]');
  const id = task?.dataset.contextTask;
  if (taskId(id)) {
    const link = taskLink(id, task?.dataset.contextAnchor, task?.dataset.contextTab);
    const destination = taskTarget(link.split('#')[1] ?? '');
    if (destination) {
      const actions: ContextAction[] = [
        { label: '打开工单', run: () => callbacks.task(destination) },
        { label: '复制任务 ID', run: () => copy(id, target) },
        { label: '复制工单链接', run: () => copy(new URL(link, location.href).href, target) },
      ];
      if (desktop.available) actions.push({ label: '打开任务目录', run: () => desktop.invoke('desktop_open_path', { taskId: id }) });
      groups.push(actions);
    }
  }

  const pathElement = target.closest<HTMLElement>('[data-context-path]');
  const path = pathElement?.dataset.contextPath;
  if (path && path.length <= 4096 && !/[\u0000-\u001f]/.test(path)) {
    const owner = pathElement?.dataset.contextPathTask;
    const actions: ContextAction[] = [{ label: '复制路径', run: () => copy(path, target) }];
    if (desktop.available && (localPath(path) || taskId(owner))) {
      actions.push({ label: '在资源管理器中打开', run: () => desktop.invoke('desktop_open_path',
        localPath(path) ? { path } : { path, taskId: owner }) });
    }
    groups.push(actions);
  }

  if (target.closest('[data-context-appearance]')) {
    groups.push([{ label: '工作区设置', run: callbacks.appearance }]);
    groups.push((Object.keys(themes) as Preferences['theme'][]).map(theme => ({
      label: themes[theme], checked: callbacks.preferences.theme === theme, run: () => callbacks.theme(theme),
    })));
    if (desktop.available) groups.push((Object.keys(materials) as Preferences['backdrop'][]).map(backdrop => ({
      label: materials[backdrop], checked: callbacks.preferences.backdrop === backdrop, run: () => callbacks.backdrop(backdrop),
    })));
  }
  return groups.filter(group => group.length);
}
