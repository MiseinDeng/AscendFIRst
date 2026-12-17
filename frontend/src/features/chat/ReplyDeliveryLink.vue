<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { messageFor, type Connection } from '../../api/workspace';
import { downloadReplyDelivery } from './replyDelivery';

const props = defineProps<{ connection: Connection; href: string }>();
const busy = ref(false);
const error = ref('');
const abort = new AbortController();
onBeforeUnmount(() => abort.abort());

async function download(event: MouseEvent) {
  if (busy.value) return;
  const selection = event.detail ? window.getSelection() : null;
  if (selection?.type === 'Range' && selection.containsNode(event.currentTarget as Node, true)) return;
  busy.value = true;
  error.value = '';
  try { await downloadReplyDelivery(props.connection, props.href, abort.signal); }
  catch (cause) { if (!abort.signal.aborted) error.value = messageFor(cause); }
  finally { busy.value = false; }
}
</script>

<template>
  <button class="reply-delivery-link" type="button" :disabled="busy" @click="download">
    {{ busy ? '正在核对交付…' : '下载并校验 ZIP' }}
  </button><span v-if="error" class="reply-delivery-error" role="alert">{{ error }}</span>
</template>

<style scoped>
.reply-delivery-error { margin-inline-start: .45em; font-size: .88em; color: var(--error); }
</style>
