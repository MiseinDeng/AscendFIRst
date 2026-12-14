<script setup lang="ts">
import { ref, watch } from 'vue';
import { messageFor, type Connection } from '../../api/workspace';
import type { Target } from '../chat/chat';
import DecisionActions from './DecisionActions.vue';
import { decisionList, type ComposerCitation, type Decision, type EpisodeChange } from './episodes';
import './episodes.css';

const props = defineProps<{
  connection?: Connection; episodeId?: string; disabled?: boolean; revision?: number; offerWorkItems?: boolean;
}>();
const emit = defineEmits<{
  changed: [change: EpisodeChange]; cite: [item: ComposerCitation]; workItem: [text: string, target?: Target];
}>();
const details = ref<HTMLDetailsElement>();
const records = ref<Decision[]>([]);
const loading = ref(false);
const more = ref(false);
const error = ref('');
let generation = 0;

async function load(older = false) {
  const connection = props.connection;
  if (!connection || (loading.value && older)) return;
  const current = ++generation;
  loading.value = true;
  error.value = '';
  try {
    const result = await decisionList(connection, props.episodeId, older ? records.value.at(-1)?.id : undefined);
    if (current !== generation) return;
    records.value = older ? [...records.value, ...result.decisions] : result.decisions;
    more.value = result.has_more;
  } catch (cause) { if (current === generation) error.value = messageFor(cause); }
  finally { if (current === generation) loading.value = false; }
}

function update(change: EpisodeChange) {
  if (change.decision) {
    const decision = change.decision;
    records.value = [decision, ...records.value.filter(item => item.id !== decision.id).map<Decision>(item =>
      item.id === decision.supersedes_id ? { ...item, status: 'superseded' } : item)];
  }
  emit('changed', change);
}

watch([() => props.connection?.id, () => props.episodeId], () => {
  generation++;
  loading.value = false;
  records.value = [];
  more.value = false;
  if (details.value?.open) void load();
});
watch(() => props.revision, () => { if (details.value?.open) void load(); });
</script>

<template>
  <details ref="details" class="episode-decision-history" @toggle="details?.open && load()">
    <summary>决策记录</summary>
    <p v-if="loading && !records.length" class="episode-state" role="status">正在读取决策…</p>
    <p v-else-if="!records.length && !error" class="episode-state">暂无决策。</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <ul v-if="records.length" class="episode-decision-list">
      <li v-for="decision in records" :key="decision.id">
        <strong>{{ decision.title }}</strong><p>{{ decision.decision }}</p>
        <DecisionActions :decision="decision" :connection="connection" :disabled="disabled" :offer-work-items="offerWorkItems"
          @changed="update" @cite="emit('cite', $event)" @work-item="(text, target) => emit('workItem', text, target)" />
      </li>
    </ul>
    <button v-if="more" type="button" class="text-button" :disabled="loading" @click="load(true)">更早的决策</button>
    <button v-if="error" type="button" class="text-button" :disabled="loading" @click="load()">重试</button>
  </details>
</template>
