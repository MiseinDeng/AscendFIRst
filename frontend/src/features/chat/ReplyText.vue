<script setup lang="ts">
import { computed } from 'vue';
import { renderReply } from './replyMarkdown';
import ReplyCopy from './ReplyCopy.vue';

const props = defineProps<{ text: string }>();
const content = computed(() => renderReply(props.text));
const Body = () => content.value;
</script>

<template>
  <div class="web-reply">
    <div class="web-prose"><Body /></div>
    <div class="web-copy"><ReplyCopy :text="text" label="复制回复" compact /></div>
  </div>
</template>
