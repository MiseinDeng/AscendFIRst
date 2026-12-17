<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { messageFor, type Connection } from '../../api/workspace';
import { readVersion, type VersionEntry, type VersionFiles, type VersionText } from './versions';
import SourceDiff from './SourceDiff.vue';

// The parent keys this panel by both immutable IDs, including an absent reference.
const props = defineProps<{ connection: Connection; ticketId: string; versionId: string; compareTo?: string }>();
const labels = { added: '新增', removed: '删除', modified: '修改' };
const files = ref<VersionEntry[]>([]);
const next = ref<number | null>(0);
const busy = ref(false);
const error = ref('');
const controller = new AbortController();
const query = { version_id: props.versionId, compare_to: props.compareTo };
interface Content { text: string; next?: number | null; busy?: boolean; binary?: boolean; error?: string }
const contents = reactive(new Map<string, Content>());
const rows = computed(() => files.value.map(file => ({ file, item: contents.get(file.path) })));

async function readFiles() {
  if (next.value === null || busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    const page = await readVersion<VersionFiles>(props.connection, props.ticketId,
      { ...query, offset: next.value }, controller.signal);
    if (page.version_id !== props.versionId) throw new Error('返回的版本与选择不符。');
    files.value.push(...page.files);
    next.value = page.next_offset;
  } catch (e) {
    if (!controller.signal.aborted) error.value = messageFor(e);
  } finally {
    busy.value = false;
  }
}

async function readFile(path: string) {
  const item = contents.get(path) ?? { text: '', next: 0 };
  if (item.busy || item.next == null) return;
  contents.set(path, { ...item, busy: true, error: '' });
  try {
    const page = await readVersion<VersionText>(props.connection, props.ticketId,
      { ...query, path, offset: item.next }, controller.signal);
    if (page.version_id !== props.versionId || page.path !== path) throw new Error('返回的文件与选择不符。');
    contents.set(path, { text: item.text + (page.content ?? ''), binary: page.binary, next: page.next_offset });
  } catch (e) {
    if (!controller.signal.aborted) contents.set(path, { ...item, error: messageFor(e) });
  }
}

function toggle(event: Event, path: string) {
  if ((event.currentTarget as HTMLDetailsElement).open && !contents.has(path)) void readFile(path);
}
onMounted(readFiles);
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <div class="version-files">
    <p v-if="!files.length && next === null" class="quiet">
      {{ compareTo ? '两个版本的可编辑文件相同。' : '这个版本没有可编辑文件。' }}
    </p>
    <details v-for="{ file, item } in rows" :key="file.path" class="changed-file" @toggle="toggle($event, file.path)">
      <summary><WebIcon name="doc" /><code>{{ file.path }}</code>
        <span v-if="file.change">{{ labels[file.change] }}</span>
        <WebIcon name="right" />
      </summary>
      <template v-if="item">
          <p v-if="item.binary" class="quiet">二进制文件，无法预览文本。</p>
          <template v-else-if="item.text">
            <SourceDiff v-if="compareTo" :lines="item.text.replace(/\n$/, '').split('\n')" :path="file.path" />
            <pre v-else tabindex="0">{{ item.text }}</pre>
          </template>
          <p v-else-if="!item.busy && !item.error" class="quiet">{{ compareTo ? '没有文本差异。' : '文件为空。' }}</p>
          <p v-if="item.error" role="alert">{{ item.error }}</p>
          <button v-if="item.next != null" type="button" class="text-button" :disabled="item.busy" @click="readFile(file.path)">
            {{ item.busy ? '读取中…' : item.error ? '重新读取' : '继续读取' }}
          </button>
      </template>
    </details>
    <p v-if="error" role="alert">{{ error }}</p>
    <button v-if="next !== null" type="button" class="text-button" :disabled="busy" @click="readFiles">
      {{ busy ? '正在读取文件…' : error ? '重新读取' : '更多文件' }}
    </button>
  </div>
</template>

<style scoped>
.version-files { min-width: 0; }
.quiet, summary span, summary svg { color: var(--muted); font-size: .82rem; }
p { margin: .5rem 0; }
.changed-file { border-block-start: 1px solid var(--line); min-width: 0; }
.changed-file[open] { padding-block-end: .6rem; }
summary { display: flex; gap: .55rem; list-style: none; cursor: pointer; padding: .75rem 0; align-items: center; }
summary::-webkit-details-marker { display: none; }
summary svg { width: 1rem; height: 1rem; flex-shrink: 0; }
summary svg:last-child { margin-inline-start: auto; width: .87rem; }
summary span + svg:last-child { margin-inline-start: 0; }
.changed-file[open] > summary svg:last-child { transform: rotate(90deg); }
summary code { font-size: .84rem; overflow-wrap: anywhere; }
summary span { margin-inline-start: auto; flex-shrink: 0; }
summary:hover span { color: var(--ink); }
pre { max-height: min(25rem, 45dvh); overflow: auto; scrollbar-width: thin; padding: .75rem .85rem;
  background: var(--subtle); border-radius: .65rem; font-size: .82rem; line-height: 1.6; margin: 0; }
.changed-file :deep(.source-diff) { margin-top: 0; }
</style>
