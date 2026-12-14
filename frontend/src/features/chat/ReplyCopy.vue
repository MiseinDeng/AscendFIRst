<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { copy } from '../../platform/context-menu';

const props = defineProps<{ text: string; label: string; compact?: boolean }>();
const status = ref('');
const manual = ref<HTMLTextAreaElement>();
let timer: number | undefined;

async function copySource(event: MouseEvent) {
  window.clearTimeout(timer);
  try {
    await copy(props.text, event.currentTarget as HTMLButtonElement);
    status.value = '已复制';
    timer = window.setTimeout(() => { status.value = ''; }, 2000);
  } catch {
    // Clipboard access may be denied on plain HTTP. Keep the source selectable.
    status.value = '已选中原文，请手动复制';
    await nextTick();
    manual.value?.focus({ preventScroll: true });
    manual.value?.select();
  }
}

onBeforeUnmount(() => window.clearTimeout(timer));
</script>

<template>
  <span class="web-reply-copy">
    <button class="web-quiet" type="button" :aria-label="label" :title="label" @click="copySource">
      <WebIcon :name="status === '已复制' ? 'ok' : 'copy'" /><span v-if="!compact && !status">{{ label }}</span>
      <span role="status">{{ status }}</span>
    </button>
    <textarea v-if="status && status !== '已复制'" class="web-copy-source" tabindex="-1" readonly aria-label="待复制原文" ref="manual"
      :value="text" @blur="status = ''"></textarea>
  </span>
</template>
