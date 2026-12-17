<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { Connection } from '../../api/workspace';
import { renderReply } from './replyMarkdown';
import ReplyCopy from './ReplyCopy.vue';
import ReplyFilePreview from './ReplyFilePreview.vue';

const props = defineProps<{ text: string; streaming?: boolean; hideCopy?: boolean; messageId?: number;
  connection?: Connection }>();
const file = ref<string>();
const canOpenFile = computed(() => props.connection && props.messageId !== undefined &&
  Number.isSafeInteger(props.messageId) && props.messageId > 0);
const content = computed(() => renderReply(props.text, props.streaming,
  canOpenFile.value ? href => { file.value = href; } : undefined, canOpenFile.value ? props.connection : undefined));
const Body = () => content.value;
watch([() => props.connection, () => props.messageId], () => { file.value = undefined; });
</script>

<template>
  <div class="web-reply">
    <div class="web-prose"><Body /></div>
    <div v-if="!streaming && !hideCopy" class="web-copy"><ReplyCopy :text="text" label="复制回复" compact /></div>
    <ReplyFilePreview v-if="file && messageId && connection" :href="file" :message-id="messageId"
      :connection="connection" @close="file = undefined" />
  </div>
</template>

<style scoped>
.web-prose :deep(:is(.reply-file-link, .reply-delivery-link)) {
  appearance: none; display: inline; padding: 0; border: 0; background: none; color: inherit;
  font: inherit; text-align: inherit; text-decoration: underline; text-underline-offset: .22em;
  text-decoration-color: var(--muted); user-select: text; cursor: pointer;
}
.web-prose :deep(:is(.reply-file-link, .reply-delivery-link):hover) { color: var(--error); text-decoration-color: currentColor; }
</style>
