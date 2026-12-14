<script setup lang="ts">
import './wallpaper.css';

defineProps<{ url: string }>();
</script>

<template>
  <img v-if="url" class="workspace-wallpaper" :src="url" alt="" aria-hidden="true" draggable="false" />
</template>
