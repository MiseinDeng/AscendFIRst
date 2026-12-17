<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import WebPolicyConfirm from './WebPolicyConfirm.vue';

const props = defineProps<{ connection?: Connection; disabled: boolean; mode: string }>();
const emit = defineEmits<{ updated: []; busy: [value: boolean]; selected: [] }>();
const modes = [
  { id: 'confirm', label: '逐项确认' },
  { id: 'project_turbo', label: '工程内自动' },
  { id: 'unrestricted_turbo', label: '全范围自动' },
] as const;
type Mode = (typeof modes)[number]['id'];
type Policy = { mode: Mode; version: number };
const root = ref<HTMLElement>();
const trigger = ref<HTMLButtonElement>();
const panel = ref<HTMLElement>();
const retryButton = ref<HTMLButtonElement>();
const open = ref(false);
const reading = shallowRef<AbortController>();
const policy = ref<Policy>();
const observed = ref<Mode>();
const proposed = ref<Exclude<Mode, 'confirm'>>();
const saving = ref(false);
const error = ref('');
const label = computed(() => modes.find(mode => mode.id === observed.value)?.label ?? props.mode);
let live = true;

function readPolicy(value: Policy) {
  if (!value || !modes.some(mode => mode.id === value.mode) ||
      !Number.isSafeInteger(value.version) || value.version < 0) throw new Error('工作台返回了无效的审批设置。');
  policy.value = { mode: value.mode, version: value.version };
  observed.value = value.mode;
}
function focusChoice(mode = policy.value?.mode) {
  if (mode) panel.value?.querySelector<HTMLButtonElement>(`button[data-policy-mode="${mode}"]`)?.focus({ preventScroll: true });
}
function outside(event: Event) {
  if (!proposed.value && !saving.value && event.target instanceof Node && !root.value?.contains(event.target)) close();
}
function close(restore = false) {
  reading.value?.abort();
  reading.value = undefined;
  open.value = false;
  policy.value = proposed.value = undefined;
  error.value = '';
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
  if (restore) trigger.value?.focus({ preventScroll: true });
}
watch(() => props.connection, () => { close(); observed.value = undefined; }, { flush: 'sync' });
watch(() => props.mode, () => { observed.value = undefined; });
onBeforeUnmount(() => {
  live = false;
  close();
  if (saving.value) emit('busy', false);
});

async function refresh() {
  const connection = props.connection;
  if (!open.value || !connection || reading.value || saving.value) return;
  panel.value?.focus({ preventScroll: true });
  const controller = reading.value = new AbortController();
  policy.value = undefined;
  error.value = '';
  try {
    const result = await request<Policy>('/settings/approval', connection, undefined, { signal: controller.signal });
    if (!controller.signal.aborted && connection === props.connection) readPolicy(result);
  } catch (cause) {
    if (!controller.signal.aborted) error.value = messageFor(cause);
  } finally {
    if (reading.value === controller) {
      reading.value = undefined;
      void nextTick(() => {
        if (!open.value || document.activeElement !== panel.value) return;
        if (policy.value) focusChoice();
        else retryButton.value?.focus({ preventScroll: true });
      });
    }
  }
}
async function toggle() {
  if (saving.value || proposed.value) return;
  if (open.value) { close(true); return; }
  if (props.disabled || !props.connection) return;
  open.value = true;
  document.addEventListener('pointerdown', outside);
  document.addEventListener('focusin', outside);
  await nextTick();
  void refresh();
}
function escape(event: KeyboardEvent) {
  if (!open.value || proposed.value) return;
  event.preventDefault();
  event.stopPropagation();
  if (!saving.value) close(true);
}
function move(event: KeyboardEvent) {
  if (saving.value || props.disabled) return;
  const options = [...(panel.value?.querySelectorAll<HTMLButtonElement>('button[data-policy-mode]') ?? [])];
  if (!options.length) return;
  const current = options.findIndex(button => button === document.activeElement);
  if (event.key === 'Home') options[0].focus();
  else if (event.key === 'End') options.at(-1)?.focus();
  else options[(current + (event.key === 'ArrowUp' ? -1 : 1) + options.length) % options.length].focus();
}

function choose(mode: Mode) {
  const current = policy.value;
  if (!current || props.disabled || saving.value || proposed.value) return;
  if (current.mode === mode) { close(true); return; }
  if (mode !== 'confirm' && modes.findIndex(item => item.id === mode) > modes.findIndex(item => item.id === current.mode)) {
    proposed.value = mode;
    return;
  }
  void save(mode);
}
function dismissConfirmation() {
  const mode = proposed.value;
  proposed.value = undefined;
  void nextTick(() => { if (open.value) focusChoice(mode); });
}
function confirmMode() {
  const mode = proposed.value;
  proposed.value = undefined;
  if (mode) void save(mode);
}
async function save(mode: Mode) {
  const connection = props.connection;
  const current = policy.value;
  if (!connection || !current || props.disabled || saving.value) return;
  saving.value = true;
  emit('busy', true);
  const relevant = () => live && connection === props.connection;
  try {
    const result = await request<Policy>('/settings/approval', connection,
      { mode, expected_version: current.version }, { method: 'PUT' });
    if (!relevant()) return;
    readPolicy(result);
    const returnToComposer = !!root.value?.contains(document.activeElement);
    close();
    emit('updated');
    if (returnToComposer) emit('selected');
  } catch (cause) {
    if (!relevant()) return;
    const hadFocus = !!root.value?.contains(document.activeElement);
    policy.value = undefined;
    error.value = cause instanceof WorkspaceError && cause.status === 409
      ? '审批设置已更新，请重新读取后再选择。' : messageFor(cause);
    if (hadFocus) void nextTick(() => retryButton.value?.focus({ preventScroll: true }));
  } finally {
    saving.value = false;
    if (live) emit('busy', false);
  }
}
</script>

<template>
  <div ref="root" class="web-permission" @keydown.esc="escape">
    <button ref="trigger" type="button" class="web-policy web-action" aria-controls="web-policy-list"
      :aria-label="'权限 · ' + label" :data-hint="'权限 · ' + label" :aria-expanded="open" :disabled="!connection || (disabled && !saving)"
      :aria-disabled="saving || undefined" @click="toggle"
      @keydown.up.down.exact.prevent="open ? focusChoice() : toggle()">
      <WebIcon name="shield" /><span>{{ label }}</span><WebIcon name="down" />
    </button>
    <section v-if="open" id="web-policy-list" ref="panel" class="web-choice-menu"
      aria-label="审批权限" tabindex="-1" :aria-busy="!!reading || saving">
      <p v-if="reading" class="policy-message" role="status">正在读取审批设置…</p>
      <template v-else-if="policy">
        <div @keydown.up.down.home.end.exact.prevent="move">
          <button v-for="option in modes" :key="option.id" type="button" :data-policy-mode="option.id"
            :aria-pressed="policy.mode === option.id" :aria-disabled="disabled || saving || undefined"
            @click="choose(option.id)">
            <span>{{ option.label }}</span><WebIcon v-if="policy.mode === option.id" name="ok" />
          </button>
        </div>
        <p v-if="saving" class="policy-message" role="status">正在保存…</p>
      </template>
      <template v-else-if="error">
        <p class="policy-message error" role="alert">{{ error }}</p>
        <button ref="retryButton" type="button" @click="refresh">重新读取</button>
      </template>
    </section>
    <WebPolicyConfirm v-if="proposed" :mode="proposed" @cancel="dismissConfirmation" @confirm="confirmMode" />
  </div>
</template>

<style scoped>
#web-policy-list:focus { outline: none; }
.policy-message { margin: 0; padding: .36rem .58rem; color: var(--muted); font-size: .8rem; }
.policy-message.error { color: var(--error); }
#web-policy-list button[aria-disabled="true"] { opacity: .65; cursor: default; }
</style>
