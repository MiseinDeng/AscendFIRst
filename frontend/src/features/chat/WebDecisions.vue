<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import WebIcon from '../../app/WebIcon.vue';
import { messageFor, request, WorkspaceError, type Connection } from '../../api/workspace';
import { isWorkspaceId } from '../../api/ids';
import type { Task } from './activity';
import type { useChat } from './chat';
import type { ModelEfforts, RoleModels } from './composerModels';
import type { RegisteredProject } from '../intake/intake';
import { defaultWorkspaceLabel } from './webScope';

type Origin = { id: string; project_id: string | null };
interface Question extends Origin {
  question: string; options?: string[]; reason?: string; fallback?: string; ticket_id?: string;
}
const props = defineProps<{
  connection?: Connection; chat: ReturnType<typeof useChat>; revision: number; taskRevision: number;
  modelId?: string; roleModels?: RoleModels; modelEfforts?: ModelEfforts;
  disabled: boolean; noModel: boolean; projects: RegisteredProject[]; tasks: Map<string, Task>;
}>();
const emit = defineEmits<{ sync: []; sent: [] }>();
const questions = ref<Question[]>([]);
const selected = ref('');
const current = computed(() => questions.value.find(item => item.id === selected.value) ?? questions.value[0]);
const index = computed(() => questions.value.indexOf(current.value));
const scope = computed(() => {
  const id = current.value?.project_id;
  const project = id ? props.projects.find(p => p.id === id)?.name || id : defaultWorkspaceLabel;
  const ticket = current.value?.ticket_id;
  return [project, ticket && (props.tasks.get(ticket)?.title || ticket)].filter(Boolean).join(' · ');
});
const expanded = ref(false);
const replies = ref(new Map<string, string>());
const reply = computed({
  get: () => current.value ? replies.value.get(current.value.id) ?? '' : '',
  set: (value: string) => { if (current.value) replies.value.set(current.value.id, value); },
});
const error = ref('');
const loadError = ref(false);
const busy = ref(false);
const note = ref('');
let serial = 0;
let timer: number | undefined;

function schedule() {
  if (timer === undefined) timer = window.setTimeout(() => { timer = undefined; void refresh(); }, 130);
}
async function refresh() {
  const connection = props.connection, version = ++serial;
  if (!connection) return;
  try {
    const result = await request<{ questions: Question[] }>('/decisions', connection);
    if (version !== serial) return;
    loadError.value = false;
    const previous = current.value?.id;
    const existing = result.questions.find(item => item.id === previous);
    if (!existing) expanded.value = false;
    selected.value = existing?.id || '';
    questions.value = result.questions;
    for (const id of replies.value.keys()) {
      if (!result.questions.some(q => q.id === id)) replies.value.delete(id);
    }
  } catch {
    if (serial === version) loadError.value = true;
  }
}
function step(direction: number) {
  const size = questions.value.length;
  if (busy.value || !size) return;
  selected.value = questions.value[(index.value + direction + size) % size].id;
  note.value = '';
}
function escape() {
  if (!expanded.value) return false;
  expanded.value = false;
  return true;
}
defineExpose({ escape });
async function commit(item: Question) {
  const c = props.connection, epoch = props.chat.epoch.value;
  if (busy.value || !c || props.disabled || !isWorkspaceId(item.id) || item.id !== current.value?.id || !expanded.value) return;
  const isCurrent = () => c.id === props.connection?.id && (!!item.ticket_id || epoch === props.chat.epoch.value);
  const message = reply.value.trim();
  if (!message) return;
  error.value = note.value = '';
  busy.value = true;
  try {
    await props.chat.send(c, { question_id: item.id, project_id: item.project_id,
      message, model_id: props.modelId,
      ...(props.modelEfforts && Object.keys(props.modelEfforts).length ? { model_efforts: props.modelEfforts } : {}),
      ...(props.roleModels && Object.keys(props.roleModels).length ? { role_models: props.roleModels } : {}) });
    if (!isCurrent()) return;
    serial++;
    replies.value.delete(item.id);
    if (current.value?.id === item.id) expanded.value = false;
    questions.value = questions.value.filter(q => q.id !== item.id);
    emit('sent');
    if (props.noModel) note.value = '已提交回答。配置模型后，主对话才能生成答复。';
  } catch (e) {
    if (isCurrent()) {
      if (e instanceof WorkspaceError && e.status === 409) {
        note.value = '这项内容已更新或处理，请核对最新状态。';
      }
      else error.value = messageFor(e);
    }
  } finally {
    busy.value = false;
    emit('sync');
    schedule();
  }
}

watch([() => props.connection, props.chat.epoch], ([connection, epoch], [previous, previousEpoch]) => {
  if (connection?.id !== previous?.id) {
    expanded.value = false;
    questions.value = [];
    selected.value = note.value = error.value = '';
    replies.value.clear();
    loadError.value = false;
  } else if (epoch !== previousEpoch) {
    // Ticket questions can outlive main chat.
    const old = questions.value.filter(item => !item.ticket_id);
    if (old.some(item => item.id === current.value?.id)) expanded.value = false;
    for (const item of old) replies.value.delete(item.id);
    questions.value = questions.value.filter(item => item.ticket_id);
  }
  void refresh();
}, { immediate: true });
watch(() => props.revision, schedule);
watch(() => props.taskRevision, () => { if (questions.value.some(q => q.ticket_id)) schedule(); });
watch(() => props.projects, () => { if (questions.value.some(q => q.project_id)) schedule(); });
watch([expanded, () => current.value?.id], () => { error.value = ''; });
onMounted(() => window.addEventListener('focus', schedule));
onBeforeUnmount(() => {
  serial++;
  window.clearTimeout(timer);
  window.removeEventListener('focus', schedule);
});
</script>

<template>
  <div v-if="current || note || loadError" class="decisions">
    <div v-if="loadError" class="decision-bar" role="alert">
      暂时无法核对待回复事项。<button type="button" class="web-quiet" @click="refresh">重试</button>
    </div>
    <div v-if="note" class="decision-bar" role="status">{{ note }}
      <button class="web-quiet" type="button" aria-label="关闭结果提示" @click="note = ''"><WebIcon name="close" /></button>
    </div>
    <div v-if="current" class="decision-bar">
      <button class="web-quiet decision-summary" type="button" :aria-expanded="expanded"
        aria-controls="decision-body" @click="expanded = !expanded; note = ''">
        <strong>待回复</strong>
        <span v-if="!expanded">{{ current.question }}</span>
        <WebIcon :name="expanded ? 'down' : 'right'" />
      </button>
      <template v-if="questions.length > 1">
        <button class="web-quiet" type="button" :disabled="busy" aria-label="上一项" @click="step(-1)"><WebIcon name="back" /></button>
        <small>{{ index + 1 }} / {{ questions.length }}</small>
        <button class="web-quiet" type="button" :disabled="busy" aria-label="下一项" @click="step(1)"><WebIcon name="right" /></button>
      </template>
    </div>
    <div v-if="expanded && current" id="decision-body" :key="current.id">
      <small>{{ scope }}</small>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p>{{ current.question }}</p>
      <small v-if="current.reason">{{ current.reason }}</small>
      <small v-if="current.fallback">暂未回复时，{{ current.fallback }}</small>
      <div class="choices" v-if="current.options?.length">
        <button type="button" class="secondary" v-for="option in current.options" :key="option"
          :aria-pressed="option === reply" :disabled="busy" @click="reply = option">{{ option }}</button>
      </div>
      <div class="decision-answer">
        <textarea v-model="reply" rows="1" :disabled="busy" aria-label="回复这条问题" placeholder="也可以直接写下你的回答" />
        <button type="button" class="primary" :disabled="busy || disabled || !reply.trim()"
          @click="commit(current)">回复</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.decisions { margin-bottom: .45rem; font-size: .88rem; line-height: 1.55; color: var(--ink); }
.decision-bar, .choices, .decision-answer { display: flex; align-items: center; gap: .4rem; }
.decision-bar { color: var(--muted); }
.decision-bar small { flex: none; }
.decision-summary { justify-content: flex-start; min-width: 0; flex: 1; text-align: start; }
.decision-summary strong { flex: none; color: var(--accent); font-weight: 550; }
.decision-summary span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.decision-summary svg { margin-inline-start: auto; }
#decision-body { display: grid; gap: .58rem; max-height: min(36dvh, 23rem); padding: .6rem; overflow-y: auto; overscroll-behavior: contain;
  border-left: 2px solid var(--line); grid-template-columns: minmax(0,1fr); }
#decision-body small { color: var(--muted); font-size: .83rem; }
.choices { flex-wrap: wrap; }
.choices button { white-space: normal; min-height: 2.25rem; }
.choices button[aria-pressed="true"] { background: var(--brand-wash); color: var(--accent); border-color: var(--accent); }
.decision-answer textarea { flex: 1; min-width: 0; padding: .5rem; border-radius: var(--control-radius); resize: vertical; max-height: 6rem; }
.decision-answer button { flex: none; }
@media (max-height: 540px) { #decision-body { max-height: 29dvh; } }
</style>
