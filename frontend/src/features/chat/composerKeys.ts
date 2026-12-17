/** Physical line breaks matter here. Wrapping a long line is purely visual. */
export function messageEnter(event: KeyboardEvent, send: () => void) {
  if (event.isComposing || event.keyCode === 229 || event.altKey) return;
  const field = event.currentTarget as HTMLTextAreaElement;
  if (event.ctrlKey || event.metaKey) {
    // Ctrl+Enter has no native insertion in Chromium. Replace the selection
    // and notify v-model just as a normal textarea line break would.
    event.preventDefault();
    if (event.repeat || field.readOnly || field.disabled) return;
    field.setRangeText('\n', field.selectionStart, field.selectionEnd, 'end');
    field.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertLineBreak' }));
    if (field.selectionEnd === field.value.length) field.scrollTop = field.scrollHeight;
    return;
  }
  if (event.shiftKey || field.value.includes('\n')) return;
  event.preventDefault();
  if (!event.repeat) send();
}
