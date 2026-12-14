<script setup lang="ts">
import { ref } from 'vue';
import { desktop } from '../../platform/desktop';
import { wallpaperAccept, type Wallpaper } from '../../platform/wallpaper';

const props = defineProps<{ wallpaper: Wallpaper }>();
const input = ref<HTMLInputElement>();

function pick() {
  if (desktop.available) void props.wallpaper.pickNative();
  else input.value?.click();
}

function upload(event: Event) {
  const field = event.target as HTMLInputElement;
  const file = field.files?.[0];
  field.value = '';
  if (file) void props.wallpaper.upload(file);
}
</script>

<template>
  <section class="wallpaper-settings" aria-label="工作区壁纸">
    <p>工作区壁纸</p>
    <div class="wallpaper-actions">
      <button type="button" class="secondary" :disabled="wallpaper.busy.value || !wallpaper.available.value" @click="pick">
        选择背景图片
      </button>
      <button v-if="wallpaper.hasWallpaper.value" type="button" class="text-button"
        :disabled="wallpaper.busy.value || !wallpaper.available.value" @click="wallpaper.clear()">恢复默认背景</button>
      <input v-if="!desktop.available" ref="input" type="file" :accept="wallpaperAccept" hidden @change="upload" />
    </div>
    <p v-if="wallpaper.busy.value" class="muted" role="status">正在处理壁纸…</p>
    <p v-if="wallpaper.error.value" class="error" role="alert">{{ wallpaper.error.value }}</p>
  </section>
</template>
