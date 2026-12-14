<script setup lang="ts">
import { ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import type { Target } from '../chat/chat';
import { decisionCitation, decisionStatus, requestKey, workItemDraft,
  type ComposerCitation, type Decision, type EpisodeChange } from './episodes';

const props = defineProps<{ decision: Decision; connection?: Connection; disabled?: boolean; offerWorkItems?: boolean }>();
const emit = defineEmits<{
  changed: [change: EpisodeChange]; cite: [item: ComposerCitation]; workItem: [text: string, target?: Target];
}>();
const editor = ref<HTMLDialogElement>();
const busy = ref(false);
const error = ref('');
const title = ref('');
const text = ref('');
const confirmation = ref(false);
const editing = ref<'update' | 'retract'>('update');
let base: Decision | undefined;
let attempt: { fingerprint: string; key: string } | undefined;
const limited = () => Boolean(base?.steer_planner && !base.entity_refs.length);

function open(operation: 'update' | 'retract') {
  base = props.decision;
  editing.value = operation;
  title.value = base.title;
  text.value = base.decision;
  confirmation.value = false;
  error.value = '';
  editor.value?.showModal();
}

async function write() {
  const current = base;
  const connection = props.connection;
  const action = editing.value;
  if (!connection || !current || busy.value || props.disabled) return;
  if (action === 'update' && (!title.value.trim() || !text.value.trim() || (limited() && !confirmation.value))) return;
  const body = { revision: current.revision, ...(action === 'update' ? {
    title: title.value.trim(), decision: text.value.trim(),
    ...(limited() ? { confirm_global_scope: confirmation.value } : {}),
  } : {}) };
  const fingerprint = JSON.stringify([current.id, action, body]);
  if (attempt?.fingerprint !== fingerprint) attempt = { fingerprint, key: requestKey() };
  busy.value = true;
  error.value = '';
  try {
    const result = await request<{ decision: Decision }>(`/chat/decisions/${current.id}/${action}`, connection,
      { ...body, request_key: attempt.key });
    editor.value?.close();
    emit('changed', result);
  } catch (cause) { error.value = messageFor(cause); }
  finally { busy.value = false; }
}

function workItem(target?: Target) {
  const context = target ?? props.decision.entity_refs.find(item => item.kind === 'project');
  emit('workItem', workItemDraft(props.decision.title, props.decision.decision, context), context);
}

watch(() => props.connection?.id, () => editor.value?.close());
</script>

<template>
  <div class="decision-actions">
    <span class="episode-state">{{ decisionStatus[decision.status] }} · 第 {{ decision.revision }} 版</span>
    <div v-if="decision.status === 'active'" class="episode-actions">
      <button type="button" class="text-button" :disabled="disabled" @click="emit('cite', decisionCitation(decision))">引用决策</button>
      <button type="button" class="text-button" :disabled="disabled || !connection" @click="open('update')">更新决策</button>
      <button type="button" class="text-button" :disabled="disabled || !connection" @click="open('retract')">撤回决策</button>
      <template v-if="offerWorkItems">
        <button type="button" class="text-button" :disabled="disabled" @click="workItem()">用结论新建工单</button>
        <button v-for="target in decision.entity_refs.filter(item => item.kind !== 'project')" :key="target.id" type="button"
          class="text-button" :disabled="disabled" @click="workItem(target)">用结论修订 {{ target.title || target.id }}</button>
      </template>
    </div>
    <dialog ref="editor" :aria-label="editing === 'update' ? '更新决策' : '撤回决策'" @cancel="busy && $event.preventDefault()">
      <form class="episode-form" @submit.prevent="write">
        <template v-if="editing === 'update'">
          <h2>更新决策</h2>
          <label>决策标题 <input v-model="title" maxlength="120" required :disabled="busy"></label>
          <label>决策内容 <textarea v-model="text" rows="5" maxlength="2400" required :disabled="busy"></textarea></label>
          <label v-if="limited()" class="episode-check"><input v-model="confirmation" type="checkbox" :disabled="busy">
            确认适用于所有工单的规划</label>
        </template>
        <template v-else>
          <h2>撤回决策</h2><p>撤回《{{ decision.title }}》后，历史记录仍可查看。</p>
        </template>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="episode-actions">
          <button type="button" class="secondary" :disabled="busy" @click="editor?.close()">取消</button>
          <button type="submit" class="send" :disabled="disabled || busy || (editing === 'update' &&
            (!title.trim() || !text.trim() || (limited() && !confirmation)))">
            {{ editing === 'update' ? '保存新版本' : '确认撤回' }}
          </button>
        </div>
      </form>
    </dialog>
  </div>
</template>
