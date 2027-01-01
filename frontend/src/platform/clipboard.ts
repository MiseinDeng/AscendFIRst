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
    if (!document.execCommand('copy')) throw new Error('无法访问剪贴板，请选中文字后按 Ctrl+C。');
  } finally {
    field.remove();
    if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
  }
}
