<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId } from 'vue';
import { request, type Connection } from '../../api/workspace';

interface FilePreview { path: string; line: number; start_line: number; total_lines: number; content: string }

const props = defineProps<{ connection: Connection; messageId: number; href: string }>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement>();
const source = ref<HTMLElement>();
const preview = ref<FilePreview>();
const failed = ref(false);
const title = useId();
const abort = new AbortController();
const lines = computed(() => {
  const file = preview.value;
  return file ? file.content.split(/\r?\n/).slice(0, file.total_lines - file.start_line + 1) : [];
});

onMounted(async () => {
  const panel = dialog.value;
  if (!panel) return;
  panel.showModal();
  try {
    const file = await request<FilePreview>('/chat/file', props.connection,
      { message_id: props.messageId, href: props.href }, { signal: abort.signal });
    if (abort.signal.aborted || !panel.open) return;
    if (typeof file?.content !== 'string') throw new Error('Invalid file preview');
    preview.value = file;
    await nextTick();
    const reading = source.value;
    const selected = reading?.querySelector<HTMLElement>('[aria-current="location"]');
    if (reading && selected) {
      reading.scrollTop = selected.offsetTop - Math.max(0, (reading.clientHeight - selected.offsetHeight) / 2);
    }
  } catch {
    if (!abort.signal.aborted && panel.open) failed.value = true;
  }
});

onBeforeUnmount(() => {
  abort.abort();
  if (dialog.value?.open) dialog.value.close();
});
</script>

<template>
  <dialog ref="dialog" class="reply-file-preview" :aria-labelledby="title" @close="emit('close')">
    <header>
      <div>
        <h2 :id="title">{{ preview?.path ?? '文件预览' }}</h2>
        <small v-if="preview">第 {{ preview.line }} 行</small>
      </div>
      <form method="dialog"><button type="submit" autofocus>关闭</button></form>
    </header>
    <div v-if="preview" ref="source" class="reply-file-source" role="region" tabindex="0" aria-label="文件内容">
      <div v-for="(text, index) in lines" :key="preview.start_line + index" class="reply-file-line"
        :aria-current="preview.start_line + index === preview.line ? 'location' : undefined">
        <span class="reply-file-number" aria-hidden="true">{{ preview.start_line + index }}</span>
        <code>{{ text || ' ' }}</code>
      </div>
    </div>
    <p v-else-if="failed" role="alert">无法读取此文件。</p>
    <p v-else role="status">正在读取…</p>
  </dialog>
</template>

<style scoped>
.reply-file-preview {
  inset: 0; margin: auto; width: min(48rem, calc(100% - 2rem)); max-width: none;
  padding: 0; border: 1px solid var(--line); border-radius: var(--dialog-radius);
  background: var(--surface); color: var(--ink); box-shadow: 0 18px 55px #0002;
}
.reply-file-preview::backdrop { background: #1118; }
header {
  display: flex; justify-content: space-between; align-items: start; gap: 1rem;
  padding: .68rem 1rem; border-bottom: 1px solid var(--line); background: var(--subtle);
}
header div { min-width: 0; }
h2 { margin: 0; overflow-wrap: anywhere; font-size: .97rem; font-weight: 600; }
small, p { color: var(--muted); }
p { margin: 0; padding: .9rem 1rem; }
header button {
  border: 0; border-radius: var(--pill); padding: .25rem .82rem;
  background: var(--wash); color: inherit; font: inherit; font-size: .83rem; white-space: nowrap;
}
header button:hover { background: var(--line); }
.reply-file-source {
  position: relative; min-width: 0; max-height: min(65dvh, 35rem); overflow: auto;
  overscroll-behavior: contain; scrollbar-width: thin; padding-block: .35rem;
}
.reply-file-line {
  display: flex; min-width: 0; gap: .8rem; padding: 0 .85rem;
  font: .84rem/1.6 "Cascadia Mono", Consolas, monospace;
}
.reply-file-line[aria-current] { background: var(--wash); box-shadow: inset .16rem 0 var(--accent); }
.reply-file-number { flex: 0 0 4ch; text-align: end; color: var(--muted); user-select: none; }
code { min-width: 0; font: inherit; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
