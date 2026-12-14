<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, type Connection } from '../../api/workspace';
import DecisionHistory from './DecisionHistory.vue';
import { episodeList, episodeStatus, type ComposerCitation, type Episode, type EpisodeChange } from './episodes';

const props = defineProps<{ connection: Connection; episodes: Episode[] }>();
const emit = defineEmits<{ open: [episode: Episode, trigger?: HTMLElement]; cite: [item: ComposerCitation]; changed: [change: EpisodeChange] }>();
const pages = ref<Episode[]>([]);
const before = ref<number | null>();
const loading = ref(false);
const error = ref('');
const episodes = computed(() => [...props.episodes, ...pages.value.filter(row => !props.episodes.some(current => current.id === row.id))]);

async function load() {
  if (loading.value || before.value === null) return;
  loading.value = true;
  error.value = '';
  const connection = props.connection;
  try {
    const page = await episodeList(connection, before.value);
    if (connection !== props.connection) return;
    const next = new Map(pages.value.map(item => [item.id, item]));
    for (const item of page.episodes) next.set(item.id, item);
    pages.value = [...next.values()];
    before.value = page.next_before ?? null;
  } catch (cause) { error.value = messageFor(cause); }
  finally { loading.value = false; }
}
watch(() => props.connection, () => { pages.value = []; before.value = undefined; void load(); }, { immediate: true });
</script>

<template>
  <p v-if="error" class="error" role="alert">{{ error }}</p>
  <p v-if="!episodes.length && !loading">暂无深聊。</p>
  <ul v-else class="episode-history">
    <li v-for="episode in episodes" :key="episode.id">
      <button class="secondary" type="button" @click="emit('open', episode, $event.currentTarget as HTMLElement)">{{ episode.title }}</button>
      <span>{{ episodeStatus[episode.status] }} · {{ episode.message_count }} 条消息</span>
    </li>
  </ul>
  <button v-if="before !== null" class="text-button" type="button" :disabled="loading" @click="load">{{ loading ? '读取中…' : '加载更多深聊' }}</button>
  <DecisionHistory :connection="connection" @cite="emit('cite', $event)" @changed="emit('changed', $event)" />
</template>

<style scoped>
.episode-history { display: grid; gap: 8px; padding: 0; list-style: none; }
.episode-history li { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.episode-history span { color: var(--muted); }
</style>
