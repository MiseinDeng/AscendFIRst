<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue';

const tip = ref<HTMLElement>();
const text = ref('');
const keys = ref('');
let target: HTMLElement | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;

function hide() {
  clearTimeout(timer);
  target = undefined;
  text.value = '';
}
function eligible(item: HTMLElement) {
  return item.isConnected && !item.matches(':disabled, [aria-expanded="true"]') &&
    !document.querySelector('dialog[open], .web-choice-menu, #web-projects, .queue-viewport.moving');
}
async function reveal(item: HTMLElement) {
  if (item !== target || !eligible(item)) return;
  text.value = item.dataset.hint || '';
  const key = item.getAttribute('aria-keyshortcuts')?.split(' ')[0].replace('Escape', 'Esc') ?? '';
  keys.value = /Mac/.test(navigator.platform)
    ? key.replace('Control+', '⌘').replace('Shift+', '⇧') : key.replace('Control+', 'Ctrl+');
  await nextTick();
  const el = tip.value;
  if (!el || item !== target) return;
  const box = item.getBoundingClientRect();
  const above = box.top - el.offsetHeight - 5;
  const left = (box.left + box.right - el.offsetWidth) / 2;
  el.style.left = Math.max(8, Math.min(innerWidth - el.offsetWidth - 8, left)) + 'px';
  el.style.top = (above >= 8 ? above : box.bottom + 5) + 'px';
}
function enter(event: PointerEvent | FocusEvent) {
  const item = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-hint]') : null;
  if (item === target) return;
  hide();
  if (!item || !eligible(item) || ('pointerType' in event ? event.pointerType !== 'mouse' || event.buttons : !item.matches(':focus-visible'))) return;
  target = item;
  timer = setTimeout(() => void reveal(item), 460);
}
function leave(event: PointerEvent | FocusEvent) {
  if (target && !(event.relatedTarget instanceof Node && target.contains(event.relatedTarget))) hide();
}
const events = ['pointerdown', 'keydown', 'scroll'] as const;
onMounted(() => {
  document.addEventListener('pointerover', enter);
  document.addEventListener('focusin', enter);
  document.addEventListener('pointerout', leave);
  document.addEventListener('focusout', leave);
  for (const type of events) document.addEventListener(type, hide, true);
  window.addEventListener('resize', hide);
  window.addEventListener('blur', hide);
});
onBeforeUnmount(() => {
  hide();
  document.removeEventListener('pointerover', enter);
  document.removeEventListener('focusin', enter);
  document.removeEventListener('pointerout', leave);
  document.removeEventListener('focusout', leave);
  for (const type of events) document.removeEventListener(type, hide, true);
  window.removeEventListener('resize', hide);
  window.removeEventListener('blur', hide);
});
</script>

<template>
  <Teleport to="body">
    <div v-if="text" class="web-hint" ref="tip" aria-hidden="true">
      <span>{{ text }}</span><kbd v-if="keys">{{ keys }}</kbd>
    </div>
  </Teleport>
</template>

<style scoped>
.web-hint {
  position: fixed; z-index: 20; display: flex; align-items: center; gap: .56rem;
  max-width: calc(100vw - 1rem); padding: .32rem .74rem; font-size: .83rem; line-height: 1.45;
  color: var(--paper); background: var(--ink); border-radius: 1.15rem; box-shadow: 0 4px 16px #0002;
  pointer-events: none; user-select: none;
}
.web-hint kbd {
  font: inherit; font-size: .8rem; white-space: nowrap; padding: 0 .38rem; margin-inline-end: -.36rem;
  background: color-mix(in srgb, var(--paper) 20%, transparent); border-radius: var(--pill);
}
@media (prefers-reduced-motion: no-preference) {
  .web-hint { animation: show-hint .12s ease-out; }
  @keyframes show-hint { from { transform: translateY(2px); opacity: 0; } }
}
</style>
