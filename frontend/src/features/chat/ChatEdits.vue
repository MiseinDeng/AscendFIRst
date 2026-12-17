<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { isWorkspaceId } from '../../api/ids';
import { messageFor, request, type Connection } from '../../api/workspace';
import type { FileEdit } from './chat';
import ChatFileChange from './ChatFileChange.vue';

const props = defineProps<{ connection?: Connection; edits?: FileEdit[]; ticketId?: string }>();
const archived = ref<FileEdit[]>([]);
const failure = ref('');
const changes = computed(() => props.edits ?? archived.value);
watch([() => props.connection, () => props.ticketId], async ([c, id], _, invalidate) => {
  archived.value = [];
  failure.value = '';
  if (!c || !isWorkspaceId(id)) return;
  let current = true;
  invalidate(() => { current = false; });
  try {
    const page = await request<{ file_edits: FileEdit[] }>('/tickets/' + id + '/chat-changes', c);
    if (current) archived.value = page.file_edits;
  } catch (e) {
    if (current) failure.value = messageFor(e);
  }
}, { immediate: true });
</script>

<template>
  <div v-if="changes.length || failure" class="chat-edits">
    <h3 v-if="ticketId">纳入授权快照的主对话改动</h3>
    <p v-if="failure" class="muted">无法读取建单前的改动。{{ failure }}</p>
    <component :is="changes.length > 1 ? 'details' : 'div'">
      <summary v-if="changes.length > 1"><WebIcon name="edit" />{{ changes.length }} 处文件写入<WebIcon name="right" /></summary>
      <ChatFileChange v-for="edit in changes" :key="edit.id" :edit="edit" :connection="connection" />
    </component>
  </div>
</template>

<style scoped>
.chat-edits { min-width: 0; }
.chat-edits h3 { margin: 0 0 .6rem; }
.chat-edits:has(h3) { margin-bottom: 1.4rem; }
summary { display: flex; align-items: center; gap: .45rem; cursor: pointer; font-size: .9rem;
  min-height: 2.2rem; color: var(--control); list-style: none; }
summary::-webkit-details-marker { display: none; }
summary svg { width: 1rem; height: 1rem; color: var(--muted); }
details[open] > summary svg:last-child { transform: rotate(90deg); }
</style>
