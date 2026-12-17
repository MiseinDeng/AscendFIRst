<script setup lang="ts">
import { computed, ref, useTemplateRef, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, type Connection, WorkspaceError } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import SourceDiff from '../evidence/SourceDiff.vue';
import { saveDownload, sha256Pattern } from '../evidence/download';
import type { Approval } from './approval';
import type { FileEdit } from './chat';
import { revealInFeed } from './revealInFeed';

type FilePreview = FileEdit & { diff: string; digest: string; pending: boolean };
type SavedFile = { id: string; turn_id: number; filename: string; content: string; sha256: string };
const props = defineProps<{ connection?: Connection; edit?: FileEdit; proposal?: Approval }>();
const id = computed(() => props.proposal?.id ?? props.edit?.id);
const preview = ref<FilePreview>();
const info = computed(() => props.edit ?? preview.value);
const caption = computed(() => {
  if (!info.value) return '查看改动';
  const kind = info.value.kind;
  if (kind === 'unchanged') return props.proposal ? '内容相同' : '已恢复原内容';
  return (props.proposal ? '将' : '已') + (kind === 'created' ? '新增' : '修改');
});
const open = ref(false);
const error = ref('');
const downloading = ref(false);
const downloadError = ref('');
const ready = computed(() => !!props.proposal || open.value);
const line = useTemplateRef<HTMLElement>('line');
watch([preview, error], () => {
  if (!ready.value || (!preview.value && !error.value)) return;
  revealInFeed(props.proposal ? line.value?.closest<HTMLElement>('.approval-card[open]') : line.value);
}, { flush: 'post' });
watch([() => props.connection, id, ready, () => props.proposal?.digest], async ([c, key, show], _, invalidate) => {
  preview.value = undefined;
  error.value = '';
  if (!show || !c || !isWorkspaceId(key)) return;
  let current = true;
  invalidate(() => { current = false; });
  try {
    const result = await request<FilePreview>('/approvals/' + key + '/file-change', c);
    if (!current) return;
    if (result.id !== key || !!props.proposal !== result.pending ||
        (props.proposal && result.digest !== props.proposal.digest) ||
        (props.edit && props.edit.turn_id !== result.turn_id)) throw new Error('改动记录已变化。');
    preview.value = result;
  } catch (e) {
    if (current) error.value = e instanceof WorkspaceError && e.status === 404
      ? props.proposal ? '这次写入没有可用的差异预览，可展开操作参数核对。' : '这次写入没有可用的文本差异。'
      : messageFor(e);
  }
}, { immediate: true });

async function download() {
  const c = props.connection, edit = props.edit;
  if (!c || !edit || !isWorkspaceId(edit.id) || !edit.sha256 || !sha256Pattern.test(edit.sha256) || downloading.value) return;
  downloading.value = true;
  downloadError.value = '';
  try {
    const saved = await request<SavedFile>('/approvals/' + edit.id + '/saved-file', c);
    if (saved.id !== edit.id || saved.turn_id !== edit.turn_id || saved.sha256 !== edit.sha256 ||
        saved.filename !== edit.path || /[/\\\u0000-\u001f]/.test(saved.filename) || typeof saved.content !== 'string')
      throw new Error('文件与本次记录不一致，未下载。');
    const bytes = new TextEncoder().encode(saved.content);
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
    const hash = Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
    if (hash !== edit.sha256) throw new Error('文件校验失败，未下载。');
    if (c === props.connection && edit.id === id.value)
      saveDownload({ blob: new Blob([bytes], { type: 'application/octet-stream' }), filename: saved.filename });
  } catch (e) {
    downloadError.value = messageFor(e);
  } finally { downloading.value = false; }
}
</script>

<template>
  <div ref="line" class="chat-file-change" :class="{ proposed: !!proposal }">
    <div v-if="info" class="file-line">
      <component :is="proposal ? 'span' : 'button'" class="file-summary" :type="proposal ? undefined : 'button'"
        :aria-expanded="proposal ? undefined : open" @click="!proposal && (open = !open)">
        <WebIcon v-if="!proposal" name="edit" />
        <span>{{ caption }}</span>
        <strong :title="preview?.path || info.path">{{ info.path }}</strong>
        <span v-if="info.added" class="added" :aria-label="'新增 ' + info.added + ' 行'">+{{ info.added }}</span>
        <span v-if="info.removed" class="removed" :aria-label="'删除 ' + info.removed + ' 行'">−{{ info.removed }}</span>
        <WebIcon v-if="!proposal" :name="open ? 'down' : 'right'" />
      </component>
      <button v-if="edit?.sha256" type="button" class="file-download" :disabled="!connection || downloading"
        :aria-label="'下载 ' + edit.path" title="下载本次保存的版本" @click="download">
        <WebIcon name="download" />{{ downloading ? '校验中' : '下载' }}
      </button>
    </div>
    <p v-if="downloadError" class="error" role="alert">{{ downloadError }}</p>
    <template v-if="ready">
      <p v-if="error" role="status">{{ error }}</p>
      <p v-else-if="!preview" role="status">正在核对文件…</p>
      <SourceDiff v-else-if="preview.diff" :lines="preview.diff.replace(/\n$/, '').split('\n')" :path="preview.path" />
      <p v-else-if="preview.kind !== 'unchanged'">{{ preview.kind === 'created' ? '空文件' : '仅换行格式有变化' }}</p>
    </template>
  </div>
</template>

<style scoped>
.chat-file-change { min-width: 0; font-size: .9rem; }
.file-line, .file-summary, .file-download { display: flex; align-items: center; gap: .48rem; min-width: 0; }
.file-line { border-block: 1px solid var(--line); padding: .2rem 0; justify-content: space-between; }
.chat-file-change + .chat-file-change .file-line { border-top: none; }
.file-summary, .file-download { min-height: 2.15rem; padding: .26rem .42rem; white-space: nowrap;
  color: var(--control); background: transparent; font: inherit; font-variant-numeric: tabular-nums;
  border: 0; border-radius: .56rem; }
.file-summary strong { color: var(--ink); font-weight: 530; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.file-download { gap: .34rem; flex: none; font-size: .84rem; }
.file-line svg { flex: none; width: 1rem; height: 1rem; }
.file-summary > svg { color: var(--muted); }
.file-summary > svg:last-child { width: .8rem; }
.file-line button:enabled { cursor: pointer; }
.file-line button:enabled:is(:hover,:focus-visible) { color: var(--ink); background: var(--wash); }
.file-line button:disabled { opacity: .6; }
.added { color: light-dark(#13784e, #71d7a5); }
.removed { color: var(--accent); }
.proposed { margin-block: .5rem; }
.proposed .file-line { border: none; padding: 0; }
.proposed .file-summary { padding-inline: 0; }
.proposed :deep(.source-diff) { max-height: clamp(7rem, 100dvh - 34rem, 21rem); }
.chat-file-change p { color: var(--muted); margin: .4rem 0; }
.chat-file-change p.error { color: var(--error); }
</style>
