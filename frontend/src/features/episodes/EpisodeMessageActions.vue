<script setup lang="ts">
import { computed, ref } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { visibleMessageText, type Message, type Target } from '../chat/chat';
import DecisionActions from './DecisionActions.vue';
import { canFold, entityReference, episodeStatus, foldedEpisodeId, messageDecisionId,
  type ComposerCitation, type Decision, type Episode, type EpisodeChange, type FoldSelection } from './episodes';
import './episodes.css';

const props = defineProps<{
  message: Message; main: boolean; episodes: Episode[]; fold?: FoldSelection; connection?: Connection;
  disabled?: boolean; target?: Target; foldedStart?: boolean;
}>();
const emit = defineEmits<{
  open: [episode: Episode, trigger?: HTMLElement]; changed: [change: EpisodeChange]; selectFold: [id: number];
  cite: [item: ComposerCitation];
}>();
const dialog = ref<HTMLDialogElement>();
const createTrigger = ref<HTMLButtonElement>();
const busy = ref(false);
const error = ref('');
const title = ref('');
const foldedId = computed(() => foldedEpisodeId(props.message));
const anchored = computed(() => props.main ? props.episodes.filter(episode => episode.anchor_message_id === props.message.id ||
  (props.foldedStart && episode.id === foldedId.value)) : []);
const missingFold = computed(() => {
  const id = foldedId.value;
  return props.main && props.foldedStart && id && !props.episodes.some(episode => episode.id === id) ? id : undefined;
});
const decision = computed<Decision | undefined>(() => {
  const card = props.message.card ?? props.message.metadata?.card;
  const id = messageDecisionId(props.message);
  if (!id || !card?.title || !card.decision || !card.revision || !card.status) return;
  return {
    id, revision: card.revision, status: card.status, episode_id: null, topic_id: props.message.topic_id,
    card_message_id: props.message.id, supersedes_id: null, title: card.title, decision: card.decision,
    entity_refs: card.entity_refs ?? [], steer_planner: card.steer_planner ?? false,
  };
});

function showCreate() {
  title.value = visibleMessageText(props.message).trim().split('\n', 1)[0]?.slice(0, 48) || '深入讨论';
  error.value = '';
  dialog.value?.showModal();
}

async function create() {
  const connection = props.connection;
  const name = title.value.trim();
  if (!connection || !name || busy.value || props.disabled) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await request<{ episode: Episode }>('/chat/episodes', connection, {
      title: name, anchor_message_id: props.message.id,
      ...(props.target ? { entity_refs: [entityReference(props.target)] } : {}),
    });
    dialog.value?.close();
    emit('changed', result);
    emit('open', result.episode, createTrigger.value);
  } catch (cause) { error.value = messageFor(cause); }
  finally { busy.value = false; }
}

async function openFold(id: string, event: MouseEvent) {
  const connection = props.connection;
  const trigger = event.currentTarget as HTMLElement;
  if (!connection || busy.value || props.disabled) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await request<{ episode: Episode }>(`/chat/episodes?episode_id=${encodeURIComponent(id)}`, connection);
    emit('changed', result);
    emit('open', result.episode, trigger);
  } catch (cause) { error.value = messageFor(cause); }
  finally { busy.value = false; }
}
</script>

<template>
  <div v-if="anchored.length || missingFold" class="episode-markers">
    <button v-for="item in anchored" :key="item.id" type="button" class="episode-marker secondary"
      :data-episode-focus="item.id" :disabled="disabled" @click="emit('open', item, $event.currentTarget as HTMLElement)">
      <strong>{{ item.title }}</strong><span>{{ episodeStatus[item.status] }} · {{ item.message_count }} 条消息</span>
    </button>
    <button v-if="missingFold" type="button" class="episode-marker secondary" :data-episode-focus="missingFold"
      :disabled="disabled || busy" @click="openFold(missingFold, $event)">打开已折叠的深入讨论</button>
    <p v-if="missingFold && error" class="error" role="alert">{{ error }}</p>
  </div>
  <DecisionActions v-if="decision" :decision="decision" :connection="connection" :disabled="disabled"
    @changed="emit('changed', $event)" @cite="emit('cite', $event)" />
  <details v-if="main && canFold(message)" class="episode-message-actions">
    <summary>消息操作</summary>
    <div class="episode-actions">
      <button ref="createTrigger" type="button" class="text-button" :data-episode-focus="`create-${message.id}`"
        :disabled="disabled" @click="showCreate">从这里深入讨论</button>
      <button type="button" class="text-button" :disabled="disabled" @click="emit('selectFold', message.id)">
        {{ fold && fold.end === undefined ? '选为折叠终点' : '选为折叠起点' }}
      </button>
    </div>
    <dialog ref="dialog" aria-label="新建深入讨论" @cancel="busy && $event.preventDefault()">
      <form class="episode-form" @submit.prevent="create">
        <h2>从这条消息深入讨论</h2>
        <label>讨论标题 <input v-model="title" required maxlength="120" :disabled="busy"></label>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="episode-actions">
          <button type="button" class="secondary" :disabled="busy" @click="dialog?.close()">取消</button>
          <button type="submit" class="send" :disabled="disabled || busy || !title.trim()">打开深入讨论</button>
        </div>
      </form>
    </dialog>
  </details>
</template>
