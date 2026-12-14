<script setup lang="ts">
import ReplyCopy from './ReplyCopy.vue';
import { highlight } from './highlight';

const props = defineProps<{ source: string; language: string }>();
const Source = () => highlight(props.language, props.source);
</script>

<template>
  <div class="web-code">
    <div class="web-code-title">
      <span>{{ language || '代码' }}</span>
      <ReplyCopy :text="source" label="复制代码" />
    </div>
    <pre tabindex="0" :aria-label="language || '代码'"><code><Source /></code></pre>
  </div>
</template>
