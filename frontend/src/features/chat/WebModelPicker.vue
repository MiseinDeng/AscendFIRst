<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue';
import { messageFor } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import { effortLabel } from '../models/models';
import { supportsModelRole, type ModelEfforts, type ModelOption, type ModelRole, type RoleModels } from './composerModels';

const props = defineProps<{
  active: ModelOption;
  options: ModelOption[];
  disabled: boolean;
  load: () => Promise<void>;
  roleModels: RoleModels;
  modelEfforts?: ModelEfforts;
  workspaceDefault?: ModelOption;
  mainOverride?: string;
  managed?: boolean;
  select: (role: ModelRole, id: string, effort?: string) => Promise<void>;
}>();
const emit = defineEmits<{ busy: [value: boolean]; selected: []; manage: [] }>();
const root = ref<HTMLElement>();
const trigger = ref<HTMLButtonElement>();
const effortTrigger = ref<HTMLButtonElement>();
const menu = ref<HTMLElement>();
const roleList = ref<HTMLElement>();
const optionList = ref<HTMLElement>();
const open = ref(false);
const loading = ref(false);
const saving = ref(false);
const error = ref('');
const singlePane = ref(false);
const expanded = ref(false);
const quickEffort = ref(false);
const choosingEffort = ref<string>();
const focusedChoice = ref<string>();
let focusOnLoad = false;
let previousTop = 0;
let returnTo: HTMLElement | undefined;
let pendingLevel: string | undefined;
let serial = 0;
let hoverTimer: ReturnType<typeof setTimeout> | undefined;
let size: ResizeObserver | undefined;

const roles = [
  { role: 'main', label: '主对话', help: '同时用于临时对话' },
  { role: 'planner', label: '规划器', help: '用于工单规划和咨询' },
  { role: 'coder', label: '编排器', help: '用于编排和执行工作' },
] as const;
const assignments = computed(() => roles.map(entry => {
  const current = entry.role === 'main' ? props.active
    : props.options.find(option => option.id === props.roleModels[entry.role] && supportsModelRole(option, entry.role))
      ?? props.workspaceDefault;
  const level = props.modelEfforts?.[entry.role] || current?.defaultEffort;
  return { ...entry, current: current?.label ?? '工作区默认', strength: level ? effortLabel(level) : '' };
}));
const index = ref(0);
const role = computed(() => roles[index.value].role);
const selected = computed(() => role.value === 'main'
  ? (props.managed ? props.mainOverride ?? '' : props.active.id) : props.roleModels[role.value] ?? '');
const models = computed<ModelOption[]>(() => {
  const available = props.options.filter(item => supportsModelRole(item, role.value));
  if (role.value === 'main' && !props.managed) return available;
  const label = props.workspaceDefault?.label;
  return [{ id: '', label: '工作区默认', title: '工作区默认', detail: label, qualifier: label }, ...available];
});
const target = computed(() => models.value.find(item => item.id === choosingEffort.value));
const defaultLevel = computed(() => {
  const model = target.value;
  return model?.defaultEffort && model.efforts?.includes(model.defaultEffort) ? model.defaultEffort : '';
});
const choices = computed<ModelOption[]>(() => {
  const option = target.value;
  if (!option) return models.value;
  const levels = (option.efforts ?? []).map(id => ({
    id, label: effortLabel(id), title: effortLabel(id), detail: id,
    qualifier: id === defaultLevel.value ? '默认' : undefined,
  }));
  // A configured default is the same choice as the corresponding level.
  // A provider without a specified level still needs a way to omit it.
  return defaultLevel.value ? levels : [
    { id: '', label: '默认', title: '默认', detail: '由服务端决定' }, ...levels,
  ];
});
const currentId = computed(() => {
  if (!target.value) return selected.value;
  const explicit = target.value.id === selected.value && props.modelEfforts?.[role.value];
  return explicit || defaultLevel.value;
});
const choiceTabStop = computed(() => {
  const available = choices.value.filter(item => !item.disabled);
  return available.find(item => item.id === focusedChoice.value)?.id
    ?? available.find(item => item.id === currentId.value)?.id
    ?? available[0]?.id;
});
const description = computed(() => assignments.value.map(item =>
  [item.label, item.current, item.strength].filter(Boolean).join(' · ')).join('\n'));

function focusRole() {
  const button = roleList.value?.querySelector<HTMLButtonElement>('button[tabindex="0"]:enabled');
  button?.focus({ preventScroll: true });
  return button;
}
function focusChoice(button?: HTMLButtonElement | null) {
  button?.focus({ preventScroll: true });
  button?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}
function enterChoices() {
  if (saving.value || !expanded.value) return;
  focusChoice(optionList.value?.querySelector<HTMLButtonElement>('button[tabindex="0"]:enabled'));
}

function cancelHover() { clearTimeout(hoverTimer); }
function toRoles() {
  cancelHover();
  expanded.value = false;
  choosingEffort.value = undefined;
  error.value = '';
  void nextTick(focusRole);
}
function back() {
  if (quickEffort.value) { close(true); return; }
  if (!target.value) { toRoles(); return; }
  focusedChoice.value = choosingEffort.value;
  choosingEffort.value = undefined;
  error.value = '';
  void nextTick(() => {
    if (optionList.value) optionList.value.scrollTop = previousTop;
    enterChoices();
  });
}
function showEfforts(item: ModelOption) {
  if (!item.efforts?.length || item.disabled || saving.value || loading.value) return;
  cancelHover();
  previousTop = optionList.value?.scrollTop ?? 0;
  focusedChoice.value = undefined;
  choosingEffort.value = item.id;
  void nextTick(enterChoices);
}
function showRole(next: number, keyboard = false) {
  cancelHover();
  if (saving.value || !open.value) return;
  index.value = next;
  choosingEffort.value = undefined;
  focusOnLoad = keyboard;
  focusedChoice.value = undefined;
  error.value = '';
  expanded.value = true;
  void nextTick(() => {
    if (!open.value || !expanded.value || next !== index.value) return;
    if (keyboard) enterChoices();
    else {
      const list = optionList.value;
      if (list) {
        list.scrollTop = 0;
        list.querySelector<HTMLButtonElement>('button[tabindex="0"]:enabled')?.scrollIntoView({ block: 'nearest' });
      }
    }
  });
}
function hoverRole(event: PointerEvent, next: number) {
  if (event.pointerType !== 'mouse' || singlePane.value || quickEffort.value || (expanded.value && next === index.value)) return;
  cancelHover();
  // Crossing another row on the way into the flyout must not swap its models.
  hoverTimer = setTimeout(() => showRole(next), expanded.value ? 175 : 85);
}
function moveRole(event: KeyboardEvent) {
  if (saving.value) return;
  const direction = event.key === 'ArrowUp' ? -1 : 1;
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? roles.length - 1 :
    (index.value + direction + roles.length) % roles.length;
  index.value = next;
  toRoles();
}
function moveChoice(event: KeyboardEvent) {
  if (saving.value) return;
  const items = [...(optionList.value?.querySelectorAll<HTMLButtonElement>('button:enabled') ?? [])];
  const current = items.findIndex(item => item === document.activeElement);
  if (event.key === 'Home') focusChoice(items[0]);
  else if (event.key === 'End') focusChoice(items.at(-1));
  else if (target.value && items.length) {
    const step = event.key === 'ArrowUp' ? -1 : 1;
    focusChoice(items[(current + step + items.length) % items.length]);
  } else if (event.key === 'ArrowUp' && current === 0) back();
  else focusChoice(items[current + (event.key === 'ArrowUp' ? -1 : 1)]);
}

function outside(event: Event) {
  if (event.target instanceof Node && !root.value?.contains(event.target)) close();
}
function close(restore = false) {
  cancelHover();
  size?.disconnect();
  const origin = returnTo?.isConnected ? returnTo : quickEffort.value ? effortTrigger.value : trigger.value;
  returnTo = undefined;
  pendingLevel = undefined;
  open.value = expanded.value = loading.value = quickEffort.value = false;
  choosingEffort.value = undefined;
  ++serial;
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
  if (restore) (origin ?? trigger.value)?.focus({ preventScroll: true });
}
onBeforeUnmount(() => { close(); emit('busy', false); });
function escapePicker(event: KeyboardEvent) {
  if (!open.value || event.isComposing) return;
  event.preventDefault();
  event.stopPropagation();
  if (expanded.value) back();
  else close(true);
}
function alignQuickMenu() {
  const popup = menu.value, button = effortTrigger.value;
  if (!quickEffort.value || !button || !popup || !(popup.offsetParent instanceof HTMLElement)) return;
  const parent = popup.offsetParent;
  const box = button.getBoundingClientRect();
  const center = box.left + box.width / 2 - parent.getBoundingClientRect().left - parent.clientLeft;
  const limit = parent.clientWidth - popup.offsetWidth;
  popup.style.left = Math.round(Math.max(0, Math.min(limit, center - popup.offsetWidth / 2))) + 'px';
}

async function toggle(focusOptions = false, quick = false, from?: HTMLElement) {
  if (open.value) {
    if (quick === quickEffort.value) { close(true); return; }
    close();
  }
  if (saving.value || props.disabled) return;
  open.value = true;
  returnTo = from;
  quickEffort.value = quick;
  expanded.value = quick;
  focusOnLoad = false;
  if (quick) choosingEffort.value = props.active.id;
  index.value = 0;
  focusedChoice.value = undefined;
  loading.value = true;
  error.value = '';
  const call = ++serial;
  document.addEventListener('pointerdown', outside);
  document.addEventListener('focusin', outside);
  await nextTick();
  if (call !== serial) return;
  const bar = root.value?.parentElement;
  if (bar) {
    const measure = () => {
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
      singlePane.value = bar.clientWidth < 34.75 * rem;
      if (quick) alignQuickMenu();
    };
    measure();
    size = new ResizeObserver(measure);
    size.observe(bar);
    if (quick && effortTrigger.value) size.observe(effortTrigger.value);
  }
  if (quick) enterChoices();
  const openingRole = quick ? undefined : focusRole();
  try {
    await props.load();
  } catch {
    // A failed catalog read is reported next to the composer. Do not offer stale options.
    if (call === serial) close(true);
  } finally {
    if (call === serial) {
      loading.value = false;
      if (quick && (!target.value?.efforts?.length || props.active.id !== choosingEffort.value)) close(true);
      else if (quick) {
        // Show the cached choices immediately and validate early clicks
        // against the refreshed catalog, without stealing keyboard focus.
        if (pendingLevel !== undefined) {
          const level = choices.value.find(item => item.id === pendingLevel);
          pendingLevel = undefined;
          if (level) void choose(level);
          else error.value = '可用档位已更新，请重新选择。';
        }
        if (focusedChoice.value === undefined || !choices.value.some(item => item.id === focusedChoice.value)) {
          void nextTick(enterChoices);
        }
      } else if (focusOptions && !expanded.value && document.activeElement === openingRole) showRole(0, true);
      else if (expanded.value && (singlePane.value || focusOnLoad)) void nextTick(enterChoices);
    }
  }
}
async function choose(item: ModelOption) {
  if (saving.value || props.disabled || item.disabled) return;
  if (loading.value) {
    if (quickEffort.value) pendingLevel = item.id;
    return;
  }
  if (item.efforts?.length) { showEfforts(item); return; }
  const targetRole = role.value;
  const id = target.value?.id ?? item.id;
  const level = target.value && item.id !== defaultLevel.value ? item.id || undefined : undefined;
  saving.value = true;
  emit('busy', true);
  error.value = '';
  try {
    const implicitDefault = quickEffort.value && !selected.value && id === props.active.id && !level;
    if (!implicitDefault && (id !== selected.value || level !== props.modelEfforts?.[targetRole]))
      await props.select(targetRole, id, level);
    if (!open.value) return;
    if (targetRole === 'main') { close(); emit('selected'); }
    else toRoles();
  } catch (e) {
    error.value = messageFor(e);
  } finally {
    saving.value = false;
    emit('busy', false);
  }
}
function manage() {
  if (saving.value) return;
  close(true);
  emit('manage');
}
defineExpose({ pickEffort: () => toggle(true, true, document.activeElement instanceof HTMLElement ? document.activeElement : undefined) });
</script>

<template>
  <div class="web-model" ref="root" @keydown.esc="escapePicker" :class="{ 'with-effort': active.efforts?.length }">
    <button type="button" class="web-action web-model-trigger" aria-label="选择模型" ref="trigger"
      :aria-expanded="open && !quickEffort" :aria-controls="open && !quickEffort ? 'web-model-list' : undefined"
      :data-hint="'选择模型 · ' + active.label" :aria-description="description"
      :disabled="disabled" :aria-disabled="saving && !open ? true : undefined"
      @click="toggle()" @keydown.up.down.exact.prevent="open && !quickEffort ? showRole(index, true) : toggle(true)">
      <span>{{ active.label }}</span><WebIcon class="model-compact-icon" name="chip" />
      <span v-if="saving" class="pulse" aria-hidden="true"></span>
      <WebIcon v-else-if="!active.efforts?.length" name="down" />
    </button>
    <button v-if="active.efforts?.length" type="button" class="web-action effort-trigger" ref="effortTrigger"
      aria-label="选择推理强度" data-hint="选择推理强度" aria-keyshortcuts="Control+Shift+M Meta+Shift+M"
      :aria-description="active.label + '，' + (assignments[0].strength || '默认')" :disabled="disabled"
      :aria-expanded="open && quickEffort" :aria-controls="quickEffort ? 'web-model-list' : undefined"
      @click="toggle(false, true)" @keydown.up.down.exact.prevent="quickEffort ? enterChoices() : toggle(false, true)">
      <span>{{ assignments[0].strength || '默认' }}</span><WebIcon name="down" />
    </button>
    <section v-if="open" ref="menu" id="web-model-list" class="web-choice-menu" :aria-label="quickEffort ? '推理强度' : '切换模型'"
      :aria-busy="loading || saving" :class="{ 'one-pane': quickEffort || singlePane, 'quick-effort': quickEffort, expanded }">
      <div class="model-roles" ref="roleList" role="group" aria-label="模型用途"
        @keydown.up.down.home.end.exact.prevent="moveRole" @keydown.right.exact.prevent="showRole(index, true)">
        <button v-for="(entry, i) in assignments" :key="entry.role" type="button"
          :id="'model-role-' + entry.role" :aria-label="entry.label"
          :aria-description="[entry.current, entry.strength, entry.help].filter(Boolean).join('，')"
          :title="[entry.current, entry.strength, entry.help].filter(Boolean).join(' · ')" :tabindex="index === i ? 0 : -1"
          :aria-controls="expanded && i === index ? 'model-choices' : undefined"
          :aria-expanded="expanded && i === index" :aria-disabled="saving || undefined"
          @pointerenter="hoverRole($event, i)" @pointerleave="cancelHover"
          @click="showRole(i, $event.detail === 0 || singlePane)">
          <span>{{ entry.label }}</span><span class="assigned-model">{{ entry.current }}</span>
          <span v-if="entry.strength" class="role-strength">{{ entry.strength }}</span><WebIcon name="right" />
        </button>
      </div>
      <div v-if="expanded" id="model-choices" class="web-choice-menu" role="group"
        :aria-labelledby="target ? 'effort-heading' : 'model-role-' + role"
        @pointerenter="cancelHover" @keydown.left.exact.prevent="back">
        <p v-if="quickEffort" id="effort-heading" class="quick-title">推理强度</p>
        <button v-else-if="singlePane || target" type="button" class="model-back" @click="back">
          <WebIcon name="left" /><span :id="target ? 'effort-heading' : undefined">{{ target?.label || roles[index].label }}</span>
        </button>
        <p v-if="loading && !quickEffort" class="web-note" role="status">正在读取模型…</p>
        <div v-else :key="target ? 'efforts' : 'models'" ref="optionList" class="model-options"
          @keydown.up.down.home.end.exact.prevent="moveChoice">
          <button v-for="item in choices" :key="item.id" class="model-choice" type="button"
            :title="target ? undefined : [item.title, item.detail].filter(Boolean).join(' · ')" :aria-description="item.detail"
            :aria-pressed="currentId === item.id" :aria-disabled="saving || undefined"
            :tabindex="choiceTabStop === item.id ? 0 : -1"
            :disabled="disabled || item.disabled" @focus="focusedChoice = item.id" @click="choose(item)"
            @keydown.right.exact.prevent="showEfforts(item)">
            <span class="model-name">{{ item.title }}</span><small v-if="item.qualifier">{{ item.qualifier }}</small>
            <small v-if="item.efforts?.length && currentId === item.id" class="choice-strength">{{ assignments[index].strength || '默认' }}</small>
            <WebIcon v-if="currentId === item.id" name="ok" />
            <WebIcon v-else-if="item.efforts?.length" name="right" />
          </button>
        </div>
        <p v-if="error" class="web-note error" role="alert">{{ error }}</p>
      </div>
      <button type="button" class="web-manage" :aria-disabled="saving || undefined" @click="manage">
        管理模型<WebIcon name="gear" />
      </button>
    </section>
    <p v-else-if="error" class="web-model-error web-note error" role="alert">{{ error }}</p>
  </div>
</template>

<style scoped>
.web-model { display: flex; align-items: center; }
.web-model-trigger { min-width: 0; }
.model-compact-icon { display: none; }
.web-model.with-effort { gap: .06rem; }
.web-model.with-effort .web-model-trigger { padding-inline: .54rem .36rem; }
.web-model .effort-trigger {
  gap: .24rem; padding-inline: .42rem .48rem; max-width: 48%; flex-shrink: 0;
  color: var(--error); font-size: .85rem; white-space: nowrap;
}
.effort-trigger span, .role-strength, .model-back span {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.role-strength { color: var(--muted); font-size: .82rem; max-width: 24%; flex-shrink: 0; margin-left: -.2rem; }
#web-model-list { overflow: visible; max-height: none; }
#web-model-list.quick-effort { width: min(10.25rem, 100%); }
.quick-effort .model-choice { gap: .4rem; }
.quick-effort .model-choice small { font-size: .77rem; color: var(--quiet); }
.quick-effort #model-choices { animation: none; }
.web-model .quick-title {
  display: flex; align-items: center; height: 1.8rem; margin: 0;
  padding: 0 .58rem; color: var(--muted); font-size: .83rem;
}
.model-roles button > span:first-child { flex-shrink: 0; }
.model-roles button, .model-options button { white-space: nowrap; }
.model-roles .assigned-model, .model-name, .model-choice small {
  min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.model-roles .assigned-model { color: var(--muted); margin-left: auto; }
.model-roles button .web-icon, .web-model .web-manage svg { width: 1em; color: var(--quiet); }
.model-roles button[aria-expanded=true] { color: var(--ink); background: var(--wash); }
#model-choices {
  display: flex; flex-direction: column; min-height: 0;
  position: absolute; left: calc(100% + .2rem); bottom: -.05rem; width: 15.5rem;
  max-height: none; overflow: visible;
}
#web-model-list:not(.one-pane):has(#model-role-main[aria-expanded=true])
  #model-choices:not(:has(.model-choice:nth-child(4))) { top: -.05rem; bottom: auto; }
#web-model-list:not(.one-pane):has(#model-role-planner[aria-expanded=true])
  #model-choices:not(:has(.model-choice:nth-child(3))) { top: var(--menu-row); bottom: auto; }
#model-choices::before { content: ""; position: absolute; right: 100%; width: .5rem; inset-block: 0; }
.model-options {
  --limit: min(calc(8 * var(--menu-row)), 44dvh - 3rem);
  max-height: var(--limit);
  max-height: max(var(--menu-row), round(down, var(--limit), var(--menu-row)));
  min-height: 0; overflow: auto; overscroll-behavior: contain; scrollbar-width: thin;
}
.model-options button { height: var(--menu-row); min-height: 0; }
.model-choice small { max-width: 43%; color: var(--muted); font-size: .8rem; }
.model-choice .web-icon { margin-left: auto; color: var(--quiet); }
.model-choice .choice-strength { flex-shrink: 0; max-width: 24%; }
.web-model .web-note { margin: 0; padding: .35rem .6rem; }
.web-model .model-back { color: var(--muted); }
#web-model-list.one-pane.expanded > :not(#model-choices) { display: none; }
.one-pane #model-choices {
  width: 100%; position: relative; inset: auto; box-shadow: none; border: 0; padding: 0;
  background: none; backdrop-filter: none;
}
.one-pane #model-choices::before { display: none; }
@media (prefers-reduced-motion: no-preference) {
  #model-choices { animation: reveal-options .13s ease-out; }
  @keyframes reveal-options { from { opacity: .3; transform: translateX(-3px); } }
}
</style>
