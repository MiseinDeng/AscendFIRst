<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { effortLabel, effortPresets, isReasoningEffort, modelEffortLimit, normalizeEfforts, type protocols } from './models';

const props = defineProps<{
  options?: readonly string[];
  defaultEffort?: string | null;
  protocol?: keyof typeof protocols;
  disabled?: boolean;
}>();
const emit = defineEmits<{
  'update:options': [values: string[]];
  'update:defaultEffort': [value: string | null];
}>();
const dropdown = ref<HTMLDetailsElement>();
const summary = ref<HTMLElement>();
const menu = ref<HTMLElement>();
const customInput = ref<HTMLInputElement>();
let bounds: ResizeObserver | undefined;
const custom = ref('');
const error = ref('');
const choices = computed(() => normalizeEfforts(props.options, props.defaultEffort));
const presets = computed(() => effortPresets(props.protocol));
const extras = computed(() => choices.value.filter(value => !presets.value.includes(value)));
const heading = computed(() => choices.value.join(', '));
const selectedDefault = computed(() => choices.value.find(value => value === props.defaultEffort) ?? '');
const atLimit = computed(() => choices.value.length >= modelEffortLimit);

function formatted(value: string) {
  const label = effortLabel(value);
  return label === value ? value : `${label} · ${value}`;
}
function setOptions(values: string[]) {
  emit('update:options', values);
  if (props.defaultEffort && !values.includes(props.defaultEffort)) emit('update:defaultEffort', null);
  error.value = '';
}
function select(value: string) {
  if (props.disabled) return;
  if (choices.value.includes(value)) setOptions(choices.value.filter(item => item !== value));
  else if (!atLimit.value) setOptions([...choices.value, value]);
}
function remove(value: string) {
  if (props.disabled) return;
  select(value);
  customInput.value?.focus({ preventScroll: true });
}
function add() {
  if (props.disabled || !custom.value) return;
  const value = custom.value;
  if (choices.value.includes(value)) { error.value = '此档位已存在。'; return; }
  if (!isReasoningEffort(value)) { error.value = '以字母或数字开头，可用 . _ : -，最多 40 个字符。'; return; }
  if (atLimit.value) { error.value = `最多选择 ${modelEffortLimit} 项。`; return; }
  setOptions([...choices.value, value]);
  custom.value = '';
}
function addOnEnter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  event.stopPropagation();
  if (!event.repeat) add();
}
function outside(event: Event) {
  const root = dropdown.value;
  // In a modal, pressing label text focuses the dialog before the checkbox receives its click.
  if (event.type === 'focusin' && event.target === root?.closest('dialog')) return;
  if (event.target instanceof Node && !root?.contains(event.target)) close();
}
function close() {
  bounds?.disconnect();
  if (dropdown.value?.open) dropdown.value.open = false;
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
}
function placeMenu() {
  const root = dropdown.value;
  const panel = menu.value;
  const section = root?.closest('.web-settings-grid > section');
  if (!root?.open || !panel || !section) return;
  const frame = section.getBoundingClientRect();
  const box = root.getBoundingClientRect();
  const above = box.top - frame.top - 12;
  const below = frame.bottom - box.bottom - 12;
  const up = below < panel.scrollHeight + 2 && above > below;
  panel.classList.toggle('above', up);
  panel.style.setProperty('--effort-space', Math.max(80, Math.floor(up ? above : below)) + 'px');
}
function toggled() {
  if (dropdown.value?.open && !props.disabled) {
    const section = dropdown.value.closest('.web-settings-grid > section');
    placeMenu();
    bounds ??= new ResizeObserver(placeMenu);
    if (section) bounds.observe(section);
    bounds.observe(dropdown.value);
    document.addEventListener('pointerdown', outside);
    document.addEventListener('focusin', outside);
  } else close();
}
function escape(event: KeyboardEvent) {
  if (!dropdown.value?.open) return;
  event.preventDefault();
  event.stopPropagation();
  close();
  summary.value?.focus({ preventScroll: true });
}
watch(() => props.protocol, () => { custom.value = error.value = ''; close(); });
watch(() => props.disabled, disabled => { if (disabled) close(); });
onBeforeUnmount(close);
</script>

<template>
  <details ref="dropdown" class="web-efforts" @toggle="toggled" @keydown.esc="escape">
    <summary ref="summary" :aria-label="heading ? '推理强度 · ' + heading : '推理强度'"
      :aria-disabled="disabled || undefined" @click="disabled && $event.preventDefault()">
      <span :class="{ 'effort-placeholder': !heading }" :title="heading || undefined">{{ heading || '未设置' }}</span><WebIcon name="down" />
    </summary>
    <div ref="menu" class="effort-controls" role="group" aria-label="可用推理强度">
      <div class="effort-caption">可用档位<span>可多选</span></div>
      <div class="effort-presets">
        <label v-for="value in presets" :key="value" class="management-check">
          <input type="checkbox" :checked="choices.includes(value)" :disabled="disabled || (atLimit && !choices.includes(value))"
            @change="select(value)">
          <span>{{ formatted(value) }}</span>
          <WebIcon name="ok" />
        </label>
      </div>
      <div v-if="extras.length" class="custom-efforts">
        <div v-for="value in extras" :key="value">
          <span :title="value">{{ value }}</span>
          <button type="button" class="text-button" :aria-label="'移除 ' + value" @click="remove(value)">
            <WebIcon name="close" />
          </button>
        </div>
      </div>
      <div class="effort-add">
        <input ref="customInput" v-model="custom" type="text" aria-label="自定义档位" maxlength="40" placeholder="自定义档位"
          autocomplete="off" spellcheck="false" @input="error = ''" @keydown.enter="addOnEnter">
        <button type="button" class="secondary" :disabled="!custom" @click="add">添加</button>
      </div>
      <p v-if="error" class="effort-error" role="alert">{{ error }}</p>
      <p v-else-if="atLimit" class="effort-limit">最多选择 {{ modelEffortLimit }} 项</p>
      <label class="effort-default">
        默认档位
        <select :value="selectedDefault" :disabled="!choices.length" @change="emit('update:defaultEffort', ($event.target as HTMLSelectElement).value || null)">
          <option value="">服务端默认</option>
          <option v-for="value in choices" :key="value" :value="value">{{ formatted(value) }}</option>
        </select>
      </label>
    </div>
  </details>
</template>

<style scoped>
.web-efforts { position: relative; min-width: 0; }
.web-efforts summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .32rem;
  min-height: 2.05rem;
  padding: .3rem .55rem;
  border: 1px solid var(--line);
  border-radius: var(--control-radius);
  background: var(--surface);
  font-size: .84rem;
  cursor: pointer;
  list-style: none;
}
.web-efforts summary > svg { width: .94rem; height: .94rem; flex: none; color: var(--muted); }
.web-efforts summary > .effort-placeholder { color: var(--quiet); }
.web-efforts summary:hover, .web-efforts[open] summary { border-color: color-mix(in srgb, var(--muted) 42%, var(--line)); }
.web-efforts summary::-webkit-details-marker { display: none; }
.web-efforts summary > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.web-efforts summary[aria-disabled="true"] { opacity: .56; cursor: default; }
.web-efforts[open] summary svg { transform: rotate(180deg); }
.web-efforts .effort-controls {
  position: absolute; inset-inline-end: 0; top: calc(100% + .32rem); z-index: 5;
  width: min(19rem, 100cqi - 2.25rem); max-height: var(--effort-space, 18rem);
  display: grid; gap: .45rem; padding: .55rem; overflow: auto; overscroll-behavior: contain;
  border: 1px solid var(--line); border-radius: var(--panel-radius); background: var(--surface); box-shadow: var(--shadow);
  scrollbar-width: thin;
}
.web-efforts .effort-controls.above { top: auto; bottom: calc(100% + .32rem); }
.effort-caption { display: flex; justify-content: space-between; padding-inline: .32rem; color: var(--muted); font-size: .8rem; }
.effort-presets { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 7rem), 1fr)); gap: .06rem .2rem; }
.web-efforts .effort-presets .management-check {
  position: relative; display: flex; align-items: center; justify-content: flex-start; gap: .4rem;
  padding: .23rem .36rem; min-width: 0; min-height: 1.87rem; font-size: .84rem; white-space: nowrap;
  border-radius: var(--control-radius); cursor: pointer; color: var(--control);
}
.effort-presets label:hover, .effort-presets label:focus-within { background: var(--wash); }
.effort-presets label:has(input:disabled) { opacity: .52; cursor: default; }
.effort-presets input { position: absolute; inset-inline-start: .34rem; width: 1rem; height: 1rem; margin: 0; opacity: 0; cursor: inherit; }
.effort-presets svg { order: -1; flex: none; visibility: hidden; width: .94rem; height: .94rem; color: var(--ink); }
.effort-presets input:checked ~ svg { visibility: visible; }
.effort-presets input:checked + span { color: var(--ink); font-weight: 450; }
.effort-presets label:has(input:focus-visible) { outline: 1px solid var(--muted); outline-offset: -1px; }
.custom-efforts { display: grid; gap: .15rem; }
.custom-efforts > div { display: flex; align-items: center; justify-content: space-between; gap: .25rem; }
.custom-efforts span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.custom-efforts button { min-height: 1.5rem; padding: .1rem .3rem; }
.effort-add { display: flex; gap: .35rem; align-items: center; }
.effort-add button { flex: none; padding-inline: .52rem; }
.effort-error { color: var(--error); font-size: .8rem; }
.effort-limit { color: var(--muted); font-size: .8rem; }
.effort-default { display: grid; grid-template-columns: max-content minmax(0, 1fr); align-items: center; gap: .66rem; padding: .5rem .1rem .04rem .32rem; border-top: 1px solid var(--line); font-size: .84rem; }
.effort-add input { flex: 1; }
@media (prefers-reduced-motion: no-preference) {
  .web-efforts[open] .effort-controls { animation: effort-appear .12s ease-out; }
  @keyframes effort-appear { from { opacity: 0; } }
}
</style>
