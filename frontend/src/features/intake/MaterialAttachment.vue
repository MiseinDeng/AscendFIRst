<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue';
import { isFileDrag } from './intake';
import WebIcon from '../../app/WebIcon.vue';

const props = defineProps<{ draft: string; contextKey: string }>();
const emit = defineEmits<{ excerpt: [text: string] }>();
const picker = ref<HTMLInputElement>();
const dialog = ref<HTMLDialogElement>();
const trigger = ref<HTMLButtonElement>();
const titleId = useId();
const file = ref<{ name: string; text: string }>();
const reading = ref(false);
const error = ref('');
let readId = 0;
let pickerContext = '';
const excerpt = computed(() => file.value ? `${file.value.name}\n${file.value.text}` : '');
const total = computed(() => props.draft.length + (props.draft ? 2 : 0) + excerpt.value.length);
const draftLimit = 8000;
const fileLimit = 128000;

function close() {
  readId++;
  file.value = undefined;
  reading.value = false;
  error.value = '';
  if (dialog.value?.open) {
    dialog.value.close();
    trigger.value?.focus();
  }
}

function pick() {
  if (picker.value) {
    pickerContext = props.contextKey;
    picker.value.value = '';
    picker.value.click();
  }
}

function openPreview() {
  file.value = undefined;
  reading.value = false;
  error.value = '';
  if (!dialog.value?.open) dialog.value?.showModal();
  return ++readId;
}

async function preview(candidate: File) {
  const id = openPreview();
  if (candidate.size > fileLimit) {
    error.value = '文本文件最多 128,000 字节。';
    return;
  }
  reading.value = true;
  try {
    const bytes = await candidate.arrayBuffer();
    if (id !== readId) return;
    const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    if (!text.trim() || text.includes('\0')) {
      error.value = '请选择非空的文本文件。';
      return;
    }
    file.value = { name: candidate.name, text };
  } catch {
    if (id === readId) error.value = '无法读取此文件，请选择 UTF-8 文本。';
  } finally {
    if (id === readId) reading.value = false;
  }
}

function select(event: Event) {
  const candidate = (event.target as HTMLInputElement).files?.[0];
  if (candidate && pickerContext === props.contextKey) void preview(candidate);
}

function handleBrowserDrop(event: DragEvent) {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  event.stopPropagation();
  const transfer = event.dataTransfer;
  const candidate = transfer?.files[0];
  if (candidate && transfer?.files.length === 1 && !transfer.items?.[0]?.webkitGetAsEntry?.()?.isDirectory) {
    void preview(candidate);
  } else {
    openPreview();
    error.value = '请拖入一个文本文件。';
  }
}

function confirm() {
  if (!file.value || total.value > draftLimit) return;
  emit('excerpt', excerpt.value);
  close();
}

watch(() => props.contextKey, close, { flush: 'sync' });
onBeforeUnmount(() => { readId++; });
defineExpose({ handleBrowserDrop });
</script>

<template>
  <button ref="trigger" class="icon-button material-attachment-button" type="button" aria-label="附加文本文件"
    title="附加文本文件，也可以直接拖入" aria-haspopup="dialog" @click="pick"><WebIcon name="add" /></button>
  <input ref="picker" type="file" hidden @change="select">
  <dialog ref="dialog" class="material-preview-dialog" :aria-labelledby="titleId" @cancel.prevent="close">
    <div class="panel-head">
      <h2 :id="titleId">文本材料预览</h2>
      <button class="icon-button" type="button" aria-label="关闭材料预览" autofocus @click="close"><WebIcon name="close" /></button>
    </div>
    <p v-if="reading" role="status">正在读取文件…</p>
    <template v-if="file">
      <p class="material-preview-name"><strong>{{ file.name }}</strong></p>
      <p class="material-preview-count">材料 {{ excerpt.length.toLocaleString() }} 字符 · 加入后 {{ total.toLocaleString() }} / 8,000 字符</p>
      <pre class="material-preview-text" tabindex="0" aria-label="文件内容">{{ file.text }}</pre>
      <p v-if="total > draftLimit" class="error" role="alert">对话与材料合计最多 8,000 字符。</p>
    </template>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <div class="material-preview-actions">
      <button class="text-button" type="button" @click="close">取消</button>
      <button class="send" type="button" :disabled="!file || total > draftLimit" @click="confirm">加入草稿</button>
    </div>
  </dialog>
</template>

<style scoped>
.material-preview-dialog { width: min(570px, calc(100% - 28px)); }
.material-preview-dialog .material-preview-name { margin-bottom: 4px; overflow-wrap: anywhere; }
.material-preview-dialog .material-preview-count { margin-top: 0; color: var(--muted); }
.material-preview-text {
  max-height: min(45vh, 400px);
  padding: 12px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--wash);
  border: 1px solid var(--line);
  border-radius: 7px;
}
.material-preview-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }

[data-shell="web"] .material-preview-dialog {
  width: min(35rem, calc(100% - 1.5rem));
  max-height: min(44rem, calc(100dvh - 1.5rem));
  padding: .85rem 1rem 1rem;
  border-radius: var(--panel-radius);
  box-shadow: var(--shadow);
}
[data-shell="web"] .material-preview-dialog .panel-head {
  gap: .65rem;
  padding-bottom: .48rem;
  border-bottom: 1px solid var(--line);
}
[data-shell="web"] .material-preview-dialog h2 { font-size: 1rem; line-height: 1.42; }
[data-shell="web"] .material-preview-dialog .icon-button {
  display: grid;
  place-items: center;
  flex: none;
  width: 2rem;
  height: 2rem;
  padding: 0;
  border-radius: var(--control-radius);
  color: var(--control);
  font-size: .94rem;
}
[data-shell="web"] .material-preview-dialog .icon-button:hover { background: var(--subtle); }
[data-shell="web"] .material-preview-dialog .material-preview-name { margin-top: .72rem; }
[data-shell="web"] .material-preview-dialog .material-preview-count { font-size: .82rem; }
[data-shell="web"] .material-preview-text {
  margin-block: .62rem;
  padding: .58rem .65rem;
  border-radius: var(--control-radius);
  background: var(--subtle);
  font-size: .8rem;
  line-height: 1.58;
}
[data-shell="web"] .material-preview-text:focus-visible { outline: 1px solid var(--control); outline-offset: -1px; }
[data-shell="web"] .material-preview-actions { flex-wrap: wrap; gap: .45rem; margin-top: .68rem; }
</style>
