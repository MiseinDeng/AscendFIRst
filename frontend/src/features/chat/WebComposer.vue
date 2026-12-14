<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { messageFor, type Connection } from '../../api/workspace';
import type { ConversationRow, useChat } from './chat';
import { defaultWorkspaceLabel, defaultWorkspaceTitle, webRecordedScope } from './webScope';
import type { RegisteredProject } from '../intake/intake';
import MaterialAttachment from '../intake/MaterialAttachment.vue';
import WebIcon from '../../app/WebIcon.vue';

const props = defineProps<{
  chat: ReturnType<typeof useChat>; connection?: Connection; disabled: boolean; projectId: string;
  projects: RegisteredProject[]; projectError: string; mode: string; noModel: boolean;
}>();
const emit = defineEmits<{
  project: [id: string]; manage: []; models: []; refresh: []; sync: []; sent: [];
}>();
const drafts = ref(new Map<string, string>());
const versions = new Map<string, number>();
const errors = ref(new Map<string, string>());
const epoch = props.chat.epoch;
const draft = computed({
  get: () => drafts.value.get(props.projectId) ?? '',
  set: (v: string) => {
    const key = props.projectId;
    drafts.value.set(key, v);
    versions.set(key, (versions.get(key) ?? 0) + 1);
    errors.value.delete(key);
  },
});
const current = computed(() => props.projects.find(p => !p.archived && p.id === props.projectId));
const label = computed(() => !props.projectId ? defaultWorkspaceLabel : current.value?.name || '工程不可用');
const defaultTitle = computed(() => defaultWorkspaceTitle(props.connection?.session?.default_workspace));
const invalid = computed(() => !!props.projectId && (!current.value || !!props.projectError));
const picker = ref<HTMLElement>();
const button = ref<HTMLButtonElement>();
const search = ref<HTMLInputElement>();
const input = ref<HTMLTextAreaElement>();
const attach = ref<InstanceType<typeof MaterialAttachment>>();
const query = ref('');
const choosing = ref(false);
const pending = ref(false);
const using = ref<{ text: string; origin: string }>();
const all = computed(() => props.projects.filter(p => !p.archived));
const available = computed(() => all.value.filter(p =>
  [p.name, p.root].join(' ').toLowerCase().includes(query.value.trim().toLowerCase())));
const canSend = computed(() => !pending.value && !props.disabled && !invalid.value && !!props.connection
  && !props.noModel && !!draft.value.trim() && !using.value);
const error = computed(() => errors.value.get(props.projectId));
function clearDrafts() {
  drafts.value.clear();
  errors.value.clear();
  versions.clear();
  using.value = undefined;
  choosing.value = false;
}
watch(epoch, clearDrafts, { flush: 'sync' });
function focus() { void nextTick(() => input.value?.focus({ preventScroll: true })); }
function append(text: string) {
  draft.value = draft.value ? draft.value + '\n\n' + text : text;
  using.value = undefined;
  focus();
}
function reuse(row: ConversationRow) {
  if (row.role !== 'user' || typeof row.content !== 'string') return;
  const origin = webRecordedScope(row, id => props.projects.find(p => p.id === id)?.name || id);
  using.value = { text: row.content, origin: origin?.label ?? '原工作范围未知' };
  choosing.value = false;
}
function togglePicker() {
  choosing.value = !choosing.value;
  if (choosing.value) {
    query.value = '';
    emit('refresh');
    void nextTick(() => search.value?.focus({ preventScroll: true }));
  }
}
function select(id: string) {
  emit('project', id);
  choosing.value = false;
  focus();
}
function escape() {
  if (choosing.value) { choosing.value = false; button.value?.focus(); return true; }
  if (using.value) { using.value = undefined; focus(); return true; }
  return false;
}
function outside(e: Event) {
  if (choosing.value && e.target instanceof Node && !picker.value?.contains(e.target)) choosing.value = false;
}
async function send() {
  const c = props.connection;
  if (!canSend.value || !c) return;
  const id = props.projectId, message = draft.value, before = epoch.value, version = versions.get(id);
  pending.value = true;
  errors.value.delete(id);
  try {
    await props.chat.send(c, { message, project_id: id || null });
    if (c.id !== props.connection?.id || before !== epoch.value) return;
    if (versions.get(id) === version) drafts.value.delete(id);
    emit('sync');
    emit('sent');
  } catch (e) {
    if (c.id !== props.connection?.id || before !== epoch.value) return;
    emit('sync');
    if (versions.get(id) === version) errors.value.set(id, messageFor(e));
    if (id) emit('refresh');
  } finally { pending.value = false; }
}
function onEnter(e: KeyboardEvent) {
  if (e.isComposing || e.keyCode === 229 || e.shiftKey || e.ctrlKey || e.metaKey || e.altKey) return;
  e.preventDefault();
  void send();
}
function resize() {
  const field = input.value;
  if (!field) return;
  field.style.height = 'auto';
  field.style.height = field.scrollHeight + 'px';
}
let widthObserver: ResizeObserver | undefined;
onMounted(() => {
  document.addEventListener('pointerdown', outside);
  document.addEventListener('focusin', outside);
  widthObserver = new ResizeObserver(resize);
  if (input.value?.parentElement) widthObserver.observe(input.value.parentElement);
});
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
  widthObserver?.disconnect();
});
watch(draft, resize, { flush: 'post' });
defineExpose({ escape, reuse, focus, clearDrafts, drop: (event: DragEvent) => attach.value?.handleBrowserDrop(event) });
</script>

<template>
  <div class="web-entry web-lane">
    <div v-if="using" class="web-reuse">
      <small>复用文字 · {{ using.origin }} → {{ label }}</small>
      <p>{{ using.text }}</p>
      <button class="secondary" type="button" @click="append(using.text)">{{ draft ? '追加到草稿' : '放入草稿' }}</button>
      <button class="text-button" type="button" @click="escape">取消</button>
    </div>
    <div v-if="noModel" class="web-note">还没有默认模型
      <button type="button" class="web-quiet web-configure" @click="emit('models')">配置模型<WebIcon name="right" /></button>
    </div>
    <div v-if="invalid" class="web-note" role="alert">{{ projectError || '当前工程已失效，请重新选择工程或切回默认工作区。' }}
      <button v-if="projectError" class="text-button" type="button" @click="emit('refresh')">重新读取</button>
    </div>
    <p v-if="error" role="alert" class="web-note error">{{ error }}</p>
    <div class="web-input">
      <textarea v-model="draft" ref="input" aria-label="消息" rows="1" placeholder="和 AscendFIRst 一起工作"
        @keydown.enter="onEnter"></textarea>
      <div class="web-tools">
        <MaterialAttachment ref="attach" :draft="draft" :context-key="[connection?.id, epoch, projectId].join('/')"
          @excerpt="append" />
        <div ref="picker" class="web-picker">
          <button type="button" class="web-action" ref="button" :aria-expanded="choosing" aria-controls="web-projects"
            :title="projectId ? current?.root || '选择工程' : defaultTitle" @click="togglePicker"><WebIcon name="folder" />
            <span>{{ label }}</span><WebIcon name="down" />
          </button>
          <section v-if="choosing" id="web-projects" aria-label="选择工程">
            <label class="web-search"><WebIcon name="find" /><input type="search" ref="search" v-model="query"
              aria-label="搜索工程" placeholder="搜索已登记的工程" /></label>
            <button type="button" :aria-pressed="!projectId" :title="defaultTitle" @click="select('')">{{ defaultWorkspaceLabel }}
              <WebIcon v-if="!projectId" name="ok" /></button>
            <p class="web-note" v-if="projectError">{{ projectError }}
              <button class="text-button" type="button" @click="emit('refresh')">重新读取</button>
            </p>
            <template v-else>
              <button type="button" v-for="p in available" :key="p.id" :title="p.root"
                :aria-pressed="p.id === projectId" @click="select(p.id)">
                <span>{{ p.name }}<small v-if="all.some(other => other.id !== p.id && other.name === p.name)">{{ p.root }}</small></span>
                <WebIcon v-if="p.id === projectId" name="ok" />
              </button>
              <p class="web-note" v-if="!available.length">{{ query ? '没有匹配的工程' : '还没有登记工程' }}</p>
            </template>
            <button class="web-manage" type="button" @click="choosing = false; emit('manage')">
              工程与执行 <WebIcon name="right" />
            </button>
          </section>
        </div>
        <span class="web-policy" :title="mode"><WebIcon name="shield" />{{ mode }}</span>
        <button class="web-send" type="button" aria-label="发送" :disabled="!canSend" @click="send">
          <span v-if="pending" class="pulse"></span><WebIcon v-else name="up" />
        </button>
      </div>
    </div>
  </div>
</template>
