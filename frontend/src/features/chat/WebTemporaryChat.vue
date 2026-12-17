<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, toRef, useId, watch } from 'vue';
import type { Connection } from '../../api/workspace';
import WebIcon from '../../app/WebIcon.vue';
import { effortLabel } from '../models/models';
import { sameWorkspace } from '../settings/unsaved';
import ComposerAction from './ComposerAction.vue';
import { messageEnter } from './composerKeys';
import ReplyText from './ReplyText.vue';
import { useSideChats, type SideMessage } from './side-chat';

const props = defineProps<{
  connection: Connection; visible: boolean; projectId: string; projectName: string;
  modelId?: string; modelName?: string; reasoningEffort?: string; effectiveEffort?: string;
  workspaceModel?: boolean; disabled?: boolean;
}>();
const emit = defineEmits<{ collapse: []; close: []; draft: [text: string] }>();
const connection = toRef(props, 'connection');
const openedModel = { modelId: props.modelId, modelName: props.modelName, reasoningEffort: props.reasoningEffort,
  effectiveEffort: props.effectiveEffort };
const currentModel = computed(() => props.workspaceModel ? props : openedModel);
const selection = computed(() => {
  const { modelId, reasoningEffort } = currentModel.value;
  return modelId ? { modelId, reasoningEffort } : undefined;
});
const projectId = props.projectId;
const model = computed(() => {
  const { modelName, modelId, reasoningEffort, effectiveEffort } = currentModel.value;
  const effort = reasoningEffort ?? effectiveEffort;
  return modelId ? [modelName || modelId, effort && effortLabel(effort)].filter(Boolean).join(' · ')
    : '主对话模型暂不可用';
});
const { active, creating, error, create, clear, heartbeat, send, reconcile } = useSideChats(connection);
const closeButton = ref<HTMLButtonElement>();
const feed = ref<HTMLElement>();
const input = ref<HTMLTextAreaElement>();
const title = useId();
const summary = useId();
const ended = ref('');
const lastMessages = ref<SideMessage[]>([]);
const lastDraft = ref('');
const following = ref(true);
const messages = computed(() => active.value?.messages ?? lastMessages.value);
const draft = computed({
  get: () => active.value?.draft ?? lastDraft.value,
  set: text => { if (active.value) active.value.draft = text; },
});
const canSend = computed(() => !props.disabled && !!selection.value && !!active.value && !active.value.busy && !active.value.unconfirmed
  && !!draft.value.trim());
let checking: Connection | undefined;
let cleanupConnection = connection.value;
let closing = false;
let suspended = false;
let keepAlive: ReturnType<typeof setInterval> | undefined;

function dismiss() {
  if (closing) return;
  closing = true;
  emit('close');
}
function moveDraft(text: string) {
  if (closing) return;
  emit('draft', text);
}
function start() {
  if (!closing && !active.value && !ended.value && selection.value)
    void create(projectId, props.workspaceModel ? undefined : selection.value);
}
function scrollLatest() {
  if (!feed.value) return;
  feed.value.scrollTop = feed.value.scrollHeight;
  following.value = true;
}
function trackScroll() {
  const stream = feed.value;
  if (stream?.clientHeight) following.value = stream.scrollHeight - stream.clientHeight - stream.scrollTop < 36;
}
function resize() {
  const field = input.value;
  if (!field || !props.visible || globalThis.CSS?.supports('field-sizing', 'content')) return;
  const top = field.scrollTop;
  field.style.height = 'auto';
  field.style.height = `${field.scrollHeight}px`;
  field.scrollTop = top;
}
function submit() {
  if (!canSend.value || closing || !selection.value) return;
  following.value = true;
  void send();
  input.value?.focus({ preventScroll: true });
}

async function checkSession() {
  const current = connection.value;
  if (closing || suspended || checking === current || !active.value) return;
  checking = current;
  try {
    await heartbeat();
    if (current === connection.value && active.value?.unconfirmed) await reconcile();
  } finally { if (checking === current) checking = undefined; }
}
function pageHidden(event: PageTransitionEvent) {
  suspended = true;
  if (!event.persisted) clear(cleanupConnection);
}
function pageShown() {
  suspended = false;
  void checkSession();
}
function visibleAgain() { if (!document.hidden) void checkSession(); }

watch(connection, (current, previous) => {
  if (!sameWorkspace(current, previous)) {
    clear(previous);
    dismiss();
  } else if (previous.eventEpoch && current.eventEpoch && previous.eventEpoch !== current.eventEpoch) {
    ended.value = '工作台已重启，临时对话已结束。';
    clear(previous);
  } else {
    cleanupConnection = current;
    void checkSession();
  }
});
watch(active, (current, previous) => {
  if (current && !previous) {
    resize();
    if (props.visible && (document.activeElement === closeButton.value || document.activeElement === document.body))
      input.value?.focus({ preventScroll: true });
  } else if (!current && previous && !closing) {
    ended.value ||= error.value || '临时对话已结束。';
    lastMessages.value = previous.messages;
    lastDraft.value = previous.draft;
  }
}, { flush: 'post' });
watch(draft, resize, { flush: 'post' });
watch(() => props.visible, shown => {
  if (!shown) return;
  resize();
  if (following.value) scrollLatest();
  (input.value ?? closeButton.value)?.focus({ preventScroll: true });
  void checkSession();
}, { flush: 'post' });
watch(() => [messages.value.length, active.value?.busy], () => {
  if (props.visible && following.value) scrollLatest();
}, { flush: 'post' });

onMounted(() => {
  if (props.visible) closeButton.value?.focus({ preventScroll: true });
  start();
  keepAlive = setInterval(checkSession, 30_000);
  window.addEventListener('online', checkSession);
  window.addEventListener('pagehide', pageHidden);
  window.addEventListener('pageshow', pageShown);
  window.addEventListener('resize', resize);
  document.addEventListener('visibilitychange', visibleAgain);
});
onBeforeUnmount(() => {
  closing = true;
  clearInterval(keepAlive);
  window.removeEventListener('online', checkSession);
  window.removeEventListener('pagehide', pageHidden);
  window.removeEventListener('pageshow', pageShown);
  window.removeEventListener('resize', resize);
  document.removeEventListener('visibilitychange', visibleAgain);
  clear(cleanupConnection);
});
</script>

<template>
  <aside v-show="visible" id="web-temporary" class="web-panel temporary-chat" :aria-labelledby="title" :aria-describedby="summary">
    <header class="web-bar temporary-head">
      <div class="temporary-title">
        <h2 :id="title">临时对话</h2>
        <small :title="projectName"><WebIcon name="folder" />{{ projectName }}</small>
      </div>
      <div class="temporary-controls">
        <button type="button" class="web-action web-collapse" aria-label="收起临时对话" data-hint="收起临时对话" aria-keyshortcuts="Escape"
          @click="emit('collapse')"><WebIcon name="right" /></button>
        <button ref="closeButton" type="button" class="web-action" aria-label="关闭临时对话" data-hint="关闭并清除临时对话"
          @click="dismiss"><WebIcon name="close" /></button>
      </div>
    </header>
    <div ref="feed" class="temporary-feed" role="log" tabindex="0" aria-label="临时对话消息" @scroll.passive="trackScroll">
      <article v-for="(message, index) in messages" :key="index" class="temporary-message"
        :class="'temporary-' + message.role" :aria-label="message.role === 'user' ? '你的消息' : '助手回复'">
        <p v-if="message.role === 'user'">{{ message.content }}</p>
        <template v-else>
          <ReplyText :text="message.content" hide-copy />
          <button type="button" class="web-quiet temporary-transfer" @click="moveDraft(message.content)">
            <WebIcon name="back" />放入主对话草稿
          </button>
        </template>
      </article>
      <div v-if="!messages.length" class="temporary-empty">
        <p v-if="creating" role="status">正在打开临时对话…</p>
        <p v-else-if="ended" role="status">{{ ended }}</p>
        <p v-else-if="!selection" role="status">请先为主对话选择一个可用的模型。</p>
        <template v-else-if="error">
          <p class="error" role="alert">{{ error }}</p>
          <button type="button" class="secondary" @click="start">重试</button>
        </template>
        <p v-else>在这里单独提问，回复可以放入主对话草稿。</p>
      </div>
    </div>

    <footer class="temporary-footer">
      <button v-if="!following" type="button" class="text-button temporary-latest" @click="scrollLatest">回到最新<WebIcon name="down" /></button>
      <p v-if="ended && messages.length" class="web-note" role="status">{{ ended }}</p>
      <p v-else-if="active?.unconfirmed" class="web-note" role="status">
        {{ active.busy ? '正在核对发送结果…' : '发送结果待核对，草稿仍保留。' }}
        <button v-if="!active.busy" type="button" class="text-button" @click="reconcile">重新核对</button>
      </p>
      <p v-else-if="active?.error" class="web-note error" role="alert">{{ active.error }}</p>
      <p v-else-if="active?.notice" class="web-note" role="status">{{ active.notice }}</p>
      <p :id="summary" class="temporary-description">只读对话，关闭后清除</p>
      <form v-if="active || lastDraft" class="temporary-compose" @submit.prevent="submit">
        <div class="web-input">
          <textarea ref="input" v-model="draft" rows="1" aria-label="临时对话消息" placeholder="在临时对话中提问…"
            :readonly="!active" @keydown.enter="messageEnter($event, submit)"></textarea>
          <div v-if="active" class="temporary-actions">
            <small :title="model">{{ model }}</small>
            <ComposerAction :text="draft" :can-send="canSend" :sending="active.busy" @send="submit" />
          </div>
        </div>
      </form>
    </footer>
  </aside>
</template>

<style scoped>
.temporary-chat {
  --edge: clamp(1rem, 1.75vw, 1.8rem);
  grid-template-rows: auto minmax(0, 1fr) auto;
  min-height: 0; font-size: .93rem;
}
.temporary-chat > .temporary-head { gap: .45rem; padding-inline: var(--edge) calc(var(--edge) - .42rem); }
.temporary-title, .temporary-controls { display: flex; align-items: center; }
.temporary-title { min-width: 0; gap: .82rem; }
.temporary-title h2, .temporary-controls { flex: none; }
.temporary-chat small {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: .81rem; color: var(--muted);
}
.temporary-title small svg { margin-right: .32rem; }
.temporary-feed {
  display: flex; flex-direction: column; gap: 1.25rem; min-width: 0; min-height: 0;
  padding: .94rem var(--edge) 1.4rem; overflow: auto; overscroll-behavior: contain;
}
.temporary-feed:focus-visible { outline: 1px solid var(--line); outline-offset: -2px; }
.temporary-feed p { margin: 0; }
.temporary-empty { display: flex; flex-direction: column; align-items: start; gap: .5rem; color: var(--muted); font-size: .86rem; }
.temporary-message { min-width: 0; overflow-wrap: anywhere; }
.temporary-user {
  align-self: flex-end; max-width: 89%; padding: .56rem .98rem; border-radius: 1.32rem;
  background: var(--wash); white-space: pre-wrap;
}
.temporary-chat .temporary-transfer {
  margin-block-start: .24rem; margin-inline-start: -.4rem; padding-inline: .4rem .55rem;
  gap: .26rem; color: var(--muted); font-size: .8rem;
}
.temporary-chat .temporary-transfer:hover { color: var(--ink); }
@media (hover: hover) {
  .temporary-assistant:not(:last-child):not(:hover, :focus-within) .temporary-transfer { opacity: 0; }
}
.temporary-footer { display: grid; gap: .42rem; min-width: 0; padding: .45rem var(--edge) clamp(1rem, 3.2vh, 2rem); }
.temporary-footer > p { margin: 0 .12rem; overflow-wrap: anywhere; }
.temporary-description { color: var(--quiet); font-size: .76rem; text-align: center; }
.temporary-latest { display: inline-flex; align-items: center; gap: .26rem; justify-self: center; }
.temporary-compose { min-width: 0; }
.temporary-compose .web-input { padding: .68rem .56rem .44rem; border-radius: 1.36rem; }
.temporary-compose textarea { min-height: 2.36rem; max-height: max(2.36rem, min(10rem, 23dvh)); }
.temporary-actions { display: flex; align-items: center; justify-content: space-between; gap: .5rem; padding-inline-start: .4rem; }
@media (max-width: 740px) { .temporary-footer { padding-bottom: .92rem; } }
@media (max-height: 540px) { .temporary-footer { padding-bottom: .45rem; } }
</style>
