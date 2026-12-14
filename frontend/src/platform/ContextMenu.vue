<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { messageFor } from '../api/workspace';
import type { TaskTarget } from '../features/chat/activity';
import type { Preferences } from '../features/settings/preferences';
import { contextActions, type ContextAction } from './context-menu';
import './context-menu.css';

const props = defineProps<Pick<Preferences, 'theme' | 'backdrop'>>();
const emit = defineEmits<{
  reference: [text: string];
  task: [target: TaskTarget];
  appearance: [];
  theme: [theme: Preferences['theme']];
  backdrop: [material: Preferences['backdrop']];
  error: [message: string];
}>();

const groups = shallowRef<ContextAction[][]>([]);
const menu = ref<HTMLElement>();
const host = shallowRef<Element | string>('body');
const position = ref({ x: 8, y: 8 });
let opener: HTMLElement | undefined;

function close(restoreFocus = true) {
  if (!groups.value.length) return;
  if (menu.value?.matches(':popover-open')) menu.value.hidePopover();
  groups.value = [];
  if (restoreFocus && opener?.isConnected) opener.focus({ preventScroll: true });
  opener = undefined;
}

function entries() {
  return [...(menu.value?.querySelectorAll<HTMLButtonElement>('button') ?? [])];
}

function open(target: Element, x: number, y: number) {
  const actions = contextActions(target, {
    preferences: props,
    reference: text => emit('reference', text),
    task: task => emit('task', task),
    appearance: () => emit('appearance'),
    theme: theme => emit('theme', theme),
    backdrop: backdrop => emit('backdrop', backdrop),
  });
  if (!actions.length) return false;
  close();
  const trigger = target.closest<HTMLElement>('input, textarea, button, a, [tabindex]');
  opener = trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : undefined);
  host.value = target.closest('dialog[open]') ?? 'body';
  groups.value = actions;
  void nextTick(() => {
    const popup = menu.value;
    if (!popup || groups.value !== actions) return;
    popup.showPopover?.();
    const { width, height } = popup.getBoundingClientRect();
    const inset = 8;
    position.value = {
      x: Math.max(inset, Math.min(x, document.documentElement.clientWidth - width - inset)),
      y: Math.max(inset, Math.min(y, document.documentElement.clientHeight - height - inset)),
    };
    (entries().find(entry => entry.getAttribute('aria-disabled') !== 'true') ?? entries()[0])?.focus({ preventScroll: true });
  });
  return true;
}

async function activate(action: ContextAction) {
  if (action.disabled) return;
  close();
  try { await action.run(); }
  catch (error) { emit('error', messageFor(error)); }
}

function context(event: MouseEvent) {
  if (!(event.target instanceof Element)) return;
  if (menu.value?.contains(event.target) || open(event.target, event.clientX, event.clientY)) event.preventDefault();
}

function pointer(event: PointerEvent) {
  if (event.target instanceof Node && !menu.value?.contains(event.target)) close(false);
}

function keydown(event: KeyboardEvent) {
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  if ((event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) && event.target instanceof Element) {
    const { left, bottom } = event.target.getBoundingClientRect();
    if (open(event.target, left + 6, bottom + 6)) {
      event.preventDefault();
      event.stopPropagation();
    }
    return;
  }
  if (!groups.value.length) return;
  if (event.key === 'Tab') { close(); return; }
  if (event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    close();
    return;
  }
  const buttons = entries();
  if (!buttons.length) return;
  const current = buttons.findIndex(button => button === document.activeElement);
  let next: number;
  switch (event.key) {
    case 'ArrowDown': next = (current + 1) % buttons.length; break;
    case 'ArrowUp': next = current <= 0 ? buttons.length - 1 : current - 1; break;
    case 'Home': next = 0; break;
    case 'End': next = buttons.length - 1; break;
    default: return;
  }
  event.preventDefault();
  buttons[next]?.focus();
}

const blur = () => close(false);
const resize = () => close();
onMounted(() => {
  document.addEventListener('contextmenu', context);
  document.addEventListener('pointerdown', pointer, true);
  document.addEventListener('keydown', keydown, true);
  window.addEventListener('blur', blur);
  window.addEventListener('resize', resize);
});
onBeforeUnmount(() => {
  close(false);
  document.removeEventListener('contextmenu', context);
  document.removeEventListener('pointerdown', pointer, true);
  document.removeEventListener('keydown', keydown, true);
  window.removeEventListener('blur', blur);
  window.removeEventListener('resize', resize);
});
</script>

<template>
  <Teleport :to="host">
    <div v-if="groups.length" ref="menu" popover="manual" class="context-menu" role="menu" aria-label="快捷菜单"
      :data-context-x="position.x" :data-context-y="position.y">
      <div v-for="(group, index) in groups" :key="index" role="group">
        <button v-for="action in group" :key="action.label" type="button" tabindex="-1"
          :role="action.checked === undefined ? 'menuitem' : 'menuitemradio'" :aria-checked="action.checked"
          :aria-disabled="action.disabled || undefined" :aria-keyshortcuts="action.shortcut?.replace('Ctrl', 'Control')"
          @click.stop="activate(action)">
          <span>{{ action.label }}</span>
          <span v-if="action.checked" aria-hidden="true">✓</span>
          <kbd v-if="action.shortcut" aria-hidden="true">{{ action.shortcut }}</kbd>
        </button>
      </div>
    </div>
  </Teleport>
</template>
