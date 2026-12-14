<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import type { Target } from '../chat/chat';
import DecisionHistory from './DecisionHistory.vue';
import { entityReference, episodePath, episodeStatus, requestKey, workItemDraft,
  type ComposerCitation, type Episode, type EpisodeChange, type FoldSelection } from './episodes';
import './episodes.css';

const props = defineProps<{
  connection?: Connection; episode?: Episode; fold?: FoldSelection; disabled?: boolean; target?: Target;
}>();
const emit = defineEmits<{
  close: []; changed: [change: EpisodeChange]; clearFold: [];
  workItem: [text: string, target?: Target]; cite: [item: ComposerCitation];
}>();
const foldDialog = ref<HTMLDialogElement>();
const foldTitle = ref('');
const foldBusy = ref(false);
const foldError = ref('');
const busy = ref(false);
const error = ref('');
const editDraft = ref(false);
const title = ref('');
const text = ref('');
let publishAttempt: { fingerprint: string; key: string } | undefined;
const draft = computed(() => props.episode?.draft);
const dirty = computed(() => title.value.trim() !== draft.value?.title || text.value.trim() !== draft.value?.decision);
const stale = computed(() => !!draft.value && (draft.value.revision !== props.episode?.revision ||
  draft.value.covered_through_message_id !== props.episode?.last_message_id));

function restoreDraft() {
  title.value = draft.value?.title ?? props.episode?.title ?? '';
  text.value = draft.value?.decision ?? '';
}

watch(() => props.episode?.id, () => {
  editDraft.value = false;
  error.value = '';
  restoreDraft();
});

function showFold() {
  foldTitle.value = '';
  foldError.value = '';
  foldDialog.value?.showModal();
}

async function foldSelected() {
  const connection = props.connection;
  const range = props.fold;
  const name = foldTitle.value.trim();
  if (!connection || !range?.eligible || !name || foldBusy.value || props.disabled) return;
  const from = Math.min(range.start, range.end ?? range.start);
  const through = Math.max(range.start, range.end ?? range.start);
  foldBusy.value = true;
  foldError.value = '';
  try {
    const result = await request<EpisodeChange>('/chat/episodes/fold', connection, {
      title: name, first_message_id: from, last_message_id: through,
      ...(props.target ? { entity_refs: [entityReference(props.target)] } : {}),
    });
    foldDialog.value?.close();
    emit('changed', result);
    emit('clearFold');
  } catch (cause) { foldError.value = messageFor(cause); }
  finally { foldBusy.value = false; }
}

async function write(operation: 'draft' | 'publish' | 'archive' | 'reopen', includeText = false) {
  const episode = props.episode;
  const connection = props.connection;
  if (!connection || !episode || busy.value || props.disabled) return;
  let payload: Record<string, unknown> = { revision: episode.revision };
  if (operation === 'draft') {
    // Publication and work-item changes each require their own explicit action.
    payload = { ...payload, steer_planner: false, ...(includeText ? { title: title.value.trim(), decision: text.value.trim() } : {}) };
  }
  if (operation === 'publish') {
    if (!draft.value || !text.value.trim() || dirty.value || stale.value) return;
    payload.draft_id = draft.value.id;
    payload.covered_through_message_id = draft.value.covered_through_message_id;
    const fingerprint = JSON.stringify([episode.id, payload]);
    if (publishAttempt?.fingerprint !== fingerprint) publishAttempt = { fingerprint, key: requestKey() };
    payload.request_key = publishAttempt.key;
  }
  busy.value = true;
  error.value = '';
  try {
    const result = await request<EpisodeChange>(episodePath(episode.id, operation), connection, payload);
    if (props.episode?.id !== episode.id || props.connection?.id !== connection.id) return;
    emit('changed', result);
    if (operation === 'draft' && result.episode?.draft) {
      title.value = result.episode.draft.title;
      text.value = result.episode.draft.decision;
      editDraft.value = true;
    } else editDraft.value = false;
  } catch (cause) {
    error.value = messageFor(cause);
    if (cause instanceof WorkspaceError && cause.status === 409) emit('changed', {});
  } finally { busy.value = false; }
}

function openDraft() {
  if (!draft.value) void write('draft');
  else {
    restoreDraft();
    editDraft.value = true;
  }
}

function workItem(target?: Target) {
  if (!text.value.trim()) return;
  const context = target ?? props.episode?.entity_refs.find(item => item.kind === 'project');
  emit('workItem', workItemDraft(title.value, text.value, context), context);
}
</script>

<template>
  <section v-if="episode" class="episode-toolbar" aria-label="深入讨论">
    <div class="episode-toolbar-head">
      <button type="button" class="text-button" data-episode-back @click="emit('close')">← 返回主对话</button>
      <span class="episode-state">{{ episodeStatus[episode.status] }}</span>
    </div>
    <h1>{{ episode.title }}</h1>
    <div class="episode-actions">
      <button v-if="episode.status === 'active' && !editDraft" type="button" class="secondary" :disabled="disabled || busy"
        @click="openDraft">{{ episode.has_draft ? '打开结论草稿' : '生成结论草稿' }}</button>
      <button v-if="episode.status === 'active'" type="button" class="text-button" :disabled="disabled || busy"
        @click="write('archive')">归档讨论</button>
      <button v-else type="button" class="secondary" :disabled="disabled || busy" @click="write('reopen')">重新打开讨论</button>
      <button v-if="episode.message_count" type="button" class="text-button" :disabled="disabled"
        @click="emit('cite', {label: `深入讨论 · ${episode.title}`, reference: {kind: 'episode', episode_id: episode.id}})">引用讨论</button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="busy" class="episode-state" role="status">正在处理…</p>
    <form v-if="editDraft && episode.status === 'active'" class="episode-form episode-draft" @submit.prevent="write('draft', true)">
      <label>结论标题 <input v-model="title" required maxlength="120" :disabled="busy"></label>
      <label>结论内容 <textarea v-model="text" rows="4" maxlength="2400" required :disabled="busy"></textarea></label>
      <p v-if="stale" class="episode-state" role="status">讨论有新消息，核对内容后重新保存草稿。</p>
      <div class="episode-actions">
        <button type="submit" class="secondary" :disabled="disabled || busy || !title.trim() || !text.trim() || (!dirty && !stale)">保存结论草稿</button>
        <button type="button" class="send" :disabled="disabled || busy || dirty || stale || !title.trim() || !text.trim()"
          @click="write('publish')">发布结论到主对话</button>
      </div>
      <div class="episode-actions episode-workitems">
        <button type="button" class="text-button" :disabled="disabled || busy || !text.trim()" @click="workItem()">用结论新建工单</button>
        <button v-for="item in episode.entity_refs.filter(item => item.kind !== 'project')" :key="item.id" type="button"
          class="text-button" :disabled="disabled || busy || !text.trim()" @click="workItem(item)">用结论修订 {{ item.title || item.id }}</button>
      </div>
    </form>
    <DecisionHistory :connection="connection" :episode-id="episode.id" :revision="episode.revision" :disabled="disabled"
      offer-work-items @changed="emit('changed', $event)" @cite="emit('cite', $event)"
      @work-item="(value, target) => emit('workItem', value, target)" />
  </section>
  <section v-else-if="fold" class="episode-toolbar episode-fold" aria-label="折叠消息">
    <p role="status">
      {{ fold.end === undefined ? '已选起点，可在另一条消息上选择终点。' : `已选连续的 ${fold.count} 条消息。` }}
      <template v-if="!fold.eligible">折叠范围须为 1 至 50 条可折叠的已完成消息。</template>
    </p>
    <div class="episode-actions">
      <button type="button" class="secondary" :disabled="disabled || !fold.eligible" @click="showFold">折叠选中消息</button>
      <button type="button" class="text-button" @click="emit('clearFold')">取消选择</button>
    </div>
    <dialog ref="foldDialog" aria-label="折叠选中消息" @cancel="foldBusy && $event.preventDefault()">
      <form class="episode-form" @submit.prevent="foldSelected">
        <h2>将 {{ fold.count }} 条消息折叠为深入讨论</h2>
        <label>讨论标题 <input v-model="foldTitle" maxlength="120" required :disabled="foldBusy"></label>
        <p v-if="foldError" class="error" role="alert">{{ foldError }}</p>
        <div class="episode-actions">
          <button type="button" class="secondary" :disabled="foldBusy" @click="foldDialog?.close()">取消</button>
          <button type="submit" class="send" :disabled="disabled || foldBusy || !foldTitle.trim() || !fold.eligible">确认折叠</button>
        </div>
      </form>
    </dialog>
  </section>
</template>
