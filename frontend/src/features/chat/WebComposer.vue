<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { messageFor, type Connection, type SessionResponse, type WorkspaceModelSelection } from '../../api/workspace';
import WebModelPicker from './WebModelPicker.vue';
import WebPolicyPicker from './WebPolicyPicker.vue';
import WebDecisions from './WebDecisions.vue';
import type { Task } from './activity';
import { useComposerModels, type SaveModelSelection } from './composerModels';
import type { ConversationRow, QueuedMessage, useChat } from './chat';
import ChatQueue from './ChatQueue.vue';
import ComposerAction from './ComposerAction.vue';
import { messageEnter } from './composerKeys';
import { defaultWorkspaceLabel, defaultWorkspaceTitle, webRecordedScope } from './webScope';
import type { RegisteredProject } from '../intake/intake';
import MaterialAttachment from '../intake/MaterialAttachment.vue';
import WebIcon from '../../app/WebIcon.vue';

const props = defineProps<{
  chat: ReturnType<typeof useChat>; connection?: Connection; disabled: boolean; projectId: string;
  projects: RegisteredProject[]; projectError: string; mode: string; noModel: boolean;
  catalog?: SessionResponse['models']; catalogError: string; refreshModels: () => Promise<void>;
  modelSelection?: WorkspaceModelSelection; saveModelSelection?: SaveModelSelection;
  empty: boolean; stopping: boolean;
  decisionsRevision: number; taskRevision: number; tasks: Map<string, Task>;
}>();
const emit = defineEmits<{
  project: [id: string]; manage: []; models: []; refresh: []; retrySettings: []; sync: []; sent: []; stop: [];
}>();
const drafts = ref(new Map<string, string>());
const versions = new Map<string, number>();
const draftPositions = new Map<string, {
  start: number; end: number; direction: HTMLTextAreaElement['selectionDirection']; scrollTop: number;
}>();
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
const reuseButton = ref<HTMLButtonElement>();
const attach = ref<InstanceType<typeof MaterialAttachment>>();
const decisions = ref<InstanceType<typeof WebDecisions>>();
const query = ref('');
const choosing = ref(false);
const pending = ref(false);
const model = useComposerModels(props);
const modelPicker = ref<InstanceType<typeof WebModelPicker>>();
const switchingModel = ref(false);
const switchingPolicy = ref(false);
const switching = computed(() => switchingModel.value || switchingPolicy.value);
const using = ref<{ text: string; origin: string }>();
let reuseTrigger: HTMLElement | undefined;
const all = computed(() => props.projects.filter(p => !p.archived));
const available = computed(() => all.value.filter(p =>
  [p.name, p.root].join(' ').toLowerCase().includes(query.value.trim().toLowerCase())));
const showDefault = computed(() => defaultWorkspaceLabel.includes(query.value.trim()));
const missingModel = computed(() => !!props.catalogError || !model.active.value);
const canSend = computed(() => !pending.value && !props.disabled && !invalid.value && !!props.connection
  && !missingModel.value && !switching.value && !!draft.value.trim() && !using.value);
const placeholder = computed(() => {
  if (props.noModel) return '可以先写下需求，配置模型后发送';
  if (props.chat.inFlight.value) return '补充消息，发送后排队…';
  return props.empty ? '和 AscendFIRst 一起工作' : '继续对话…';
});
const error = computed(() => errors.value.get(props.projectId));
function clearDrafts() {
  drafts.value.clear();
  errors.value.clear();
  versions.clear();
  draftPositions.clear();
  using.value = undefined;
  reuseTrigger = undefined;
  choosing.value = false;
}
watch(epoch, clearDrafts, { flush: 'sync' });
function focus() { void nextTick(() => input.value?.focus({ preventScroll: true })); }
watch(() => props.projectId, (id, previousId) => {
  const field = input.value;
  if (!field) return;
  if (field.value && drafts.value.get(previousId)) {
    draftPositions.set(previousId, {
      start: field.selectionStart, end: field.selectionEnd,
      direction: field.selectionDirection, scrollTop: field.scrollTop,
    });
  }
  void nextTick(() => {
    if (props.projectId !== id) return;
    const position = draftPositions.get(id);
    const end = field.value.length;
    field.setSelectionRange(position?.start ?? end, position?.end ?? end, position?.direction ?? 'none');
    field.scrollTop = position?.scrollTop ?? field.scrollHeight;
  });
});
function append(text: string) {
  const id = props.projectId;
  const appended = draft.value ? draft.value + '\n\n' + text : text;
  draft.value = appended;
  void nextTick(() => {
    const field = input.value;
    if (!field || props.projectId !== id || draft.value !== appended) return;
    field.focus({ preventScroll: true });
    field.setSelectionRange(field.value.length, field.value.length);
    field.scrollTop = field.scrollHeight;
  });
}
function confirmReuse() {
  if (!using.value) return;
  append(using.value.text);
  using.value = undefined;
  reuseTrigger = undefined;
}
function cancelReuse() {
  using.value = undefined;
  if (reuseTrigger?.isConnected) reuseTrigger.focus({ preventScroll: true });
  else focus();
  reuseTrigger = undefined;
}
function reuse(row: ConversationRow) {
  if (row.role !== 'user' || typeof row.content !== 'string') return;
  const origin = webRecordedScope(row, id => props.projects.find(p => p.id === id)?.name || id);
  if (document.activeElement instanceof HTMLElement) reuseTrigger = document.activeElement;
  using.value = { text: row.content, origin: origin?.label ?? '原工作范围未知' };
  choosing.value = false;
  void nextTick(() => reuseButton.value?.focus({ preventScroll: true }));
}
function togglePicker() {
  choosing.value = !choosing.value;
  if (choosing.value) {
    query.value = '';
    emit('refresh');
    void nextTick(() => {
      search.value?.focus({ preventScroll: true });
      picker.value?.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: 'nearest' });
    });
  }
}
function select(id: string) {
  emit('project', id);
  choosing.value = false;
  focus();
}
function manageProjects() {
  choosing.value = false;
  button.value?.focus({ preventScroll: true });
  emit('manage');
}
function canUseRegisteredProject() {
  return !!props.connection && !props.disabled && !pending.value && !switching.value && !using.value;
}
function useRegisteredProject(id: string) {
  if (!canUseRegisteredProject()) return;
  const source = props.projectId;
  const text = drafts.value.get(source);
  if (source !== id && text && !drafts.value.get(id)) {
    drafts.value.set(id, text);
    versions.set(id, (versions.get(id) ?? 0) + 1);
    const field = input.value;
    if (field) draftPositions.set(id, { start: field.selectionStart, end: field.selectionEnd,
      direction: field.selectionDirection, scrollTop: field.scrollTop });
  }
  select(id);
}
function moveProject(e: KeyboardEvent) {
  if (e.isComposing || e.keyCode === 229 || e.altKey || e.metaKey || e.ctrlKey) return;
  if (!choosing.value) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); togglePicker(); }
    return;
  }
  if (!search.value || !picker.value) return;
  const items = [...picker.value.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')];
  if (e.key === 'Enter' && e.target === search.value && query.value.trim() && items.length === 1) {
    e.preventDefault();
    items[0].click();
  } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault();
    const manage = picker.value.querySelector<HTMLButtonElement>('.web-manage');
    const stops: HTMLElement[] = [search.value, ...items, ...(manage ? [manage] : [])];
    const index = stops.indexOf(document.activeElement as HTMLElement);
    stops[(Math.max(0, index) + (e.key === 'ArrowDown' ? 1 : -1) + stops.length) % stops.length].focus();
  }
}
function escape() {
  if (choosing.value) { choosing.value = false; button.value?.focus(); return true; }
  if (using.value) { cancelReuse(); return true; }
  if (decisions.value?.escape()) { focus(); return true; }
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
    await props.chat.send(c, { message, project_id: id || null, ...model.submission.value });
    if (c.id !== props.connection?.id || before !== epoch.value) return;
    if (versions.get(id) === version) {
      drafts.value.delete(id);
      draftPositions.delete(id);
    }
    emit('sync');
    emit('sent');
  } catch (e) {
    if (c.id !== props.connection?.id || before !== epoch.value) return;
    emit('sync');
    if (versions.get(id) === version) errors.value.set(id, messageFor(e));
    if (id) emit('refresh');
  } finally { pending.value = false; }
}
async function editQueued(item: QueuedMessage) {
  const project = item.project_id || '';
  using.value = undefined;
  reuseTrigger = undefined;
  draftPositions.delete(project);
  if (props.projectId !== project) {
    emit('project', project);
    await nextTick();
  }
  draft.value = item.message;
  await nextTick();
  const field = input.value;
  if (!field) return;
  field.focus({ preventScroll: true });
  field.setSelectionRange(field.value.length, field.value.length);
  field.scrollTop = field.scrollHeight;
}
const nativeSizing = CSS.supports('field-sizing', 'content');
function resize() {
  if (nativeSizing) return;
  const field = input.value;
  if (!field) return;
  const scrollTop = field.scrollTop;
  field.style.height = 'auto';
  field.style.height = field.scrollHeight + 'px';
  field.scrollTop = scrollTop;
}
let widthObserver: ResizeObserver | undefined;
onMounted(() => {
  document.addEventListener('pointerdown', outside);
  document.addEventListener('focusin', outside);
  if (nativeSizing) return;
  widthObserver = new ResizeObserver(resize);
  if (input.value?.parentElement) widthObserver.observe(input.value.parentElement);
});
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
  widthObserver?.disconnect();
});
watch(draft, resize, { flush: 'post' });
function temporaryModel() {
  const item = model.active.value;
  if (!item) return;
  return { modelId: item.id, modelName: item.label, reasoningEffort: model.modelEfforts.value.main,
    effectiveEffort: model.modelEfforts.value.main ?? item.defaultEffort,
    blocked: switching.value };
}
defineExpose({
  escape, reuse, focus, clearDrafts, append, canUseRegisteredProject, useRegisteredProject,
  canAutoSelectProject: () => canUseRegisteredProject() && !choosing.value && !draft.value && !input.value?.value,
  temporaryModel, canOpenTemporary: () => !invalid.value && !missingModel.value && temporaryModel()?.blocked === false,
  drop: (event: DragEvent) => attach.value?.handleBrowserDrop(event),
  canPickEffort: () => !props.disabled && !pending.value && !switching.value && !!modelPicker.value && !!model.active.value?.efforts?.length,
  pickEffort: () => modelPicker.value?.pickEffort(),
});
</script>

<template>
  <div class="web-entry web-lane">
    <WebDecisions ref="decisions" :connection="connection" :chat="chat" :revision="decisionsRevision"
      :task-revision="taskRevision" :projects="projects" :tasks="tasks" :disabled="disabled || switching"
      :model-id="model.submission.value.model_id" :role-models="model.submission.value.role_models"
      :model-efforts="model.submission.value.model_efforts" :no-model="noModel"
      @sync="emit('sync')" @sent="emit('sent')" />
    <div v-if="using" class="web-reuse">
      <small>复用文字 · {{ using.origin }} → {{ label }}</small>
      <p>{{ using.text }}</p>
      <button class="secondary" type="button" ref="reuseButton" @click="confirmReuse">{{ draft ? '追加到草稿' : '放入草稿' }}</button>
      <button class="text-button" type="button" @click="cancelReuse">取消</button>
    </div>
    <div v-if="catalogError" class="web-note" role="alert">未能更新模型列表。{{ catalogError }}
      <button type="button" class="text-button" @click="emit('retrySettings')">重新读取</button>
    </div>
    <div v-if="invalid" class="web-note" role="alert">{{ projectError || '当前工程已失效，请重新选择工程或切回默认工作区。' }}
      <button v-if="projectError" class="text-button" type="button" @click="emit('refresh')">重新读取</button>
    </div>
    <p v-if="error" role="alert" class="web-note error">{{ error }}</p>
    <ChatQueue :chat="chat" :connection="connection" :project-id="projectId" :disabled="disabled || pending || switching"
      @edit="editQueued" @sync="emit('sync')" @focus="focus" />
    <div class="web-input">
      <textarea v-model="draft" ref="input" aria-label="消息" rows="1" :placeholder="placeholder"
        @keydown.enter="messageEnter($event, send)"></textarea>
      <div class="web-tools">
        <MaterialAttachment ref="attach" :draft="draft" :context-key="[connection?.id, epoch, projectId].join('/')"
          @excerpt="append" />
        <WebModelPicker ref="modelPicker" v-if="!noModel && model.active.value" :active="model.active.value"
          :options="model.options.value" :role-models="model.roleModels.value" :model-efforts="model.modelEfforts.value"
          :workspace-default="model.workspaceDefault.value" :main-override="model.mainOverride.value" :managed="model.managed.value"
          :load="refreshModels" :select="model.selectRole"
          :disabled="disabled || pending || switchingPolicy" @busy="switchingModel = $event" @selected="focus" @manage="emit('models')" />
        <button v-if="noModel" type="button" class="web-action web-configure" title="还没有默认模型，前往模型设置"
          @click="emit('models')">配置模型<WebIcon name="right" /></button>
        <div ref="picker" class="web-picker" @keydown="moveProject">
          <button type="button" class="web-action" ref="button" :aria-expanded="choosing" aria-controls="web-projects"
            :aria-label="label" :title="projectId ? [label, current?.root].filter(Boolean).join(' · ') : defaultTitle"
            @click="togglePicker"><WebIcon name="folder" />
            <span>{{ label }}</span><WebIcon name="down" />
          </button>
          <section v-if="choosing" id="web-projects" aria-label="选择工程">
            <label class="web-search"><WebIcon name="find" /><input type="search" ref="search" v-model="query"
              aria-label="搜索工程" placeholder="搜索已登记的工程" /></label>
            <div class="web-project-options">
              <button v-if="showDefault" type="button" :aria-pressed="!projectId" :title="defaultTitle" @click="select('')">{{ defaultWorkspaceLabel }}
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
                <p class="web-note" v-if="!available.length && !showDefault">没有匹配的工程</p>
              </template>
            </div>
            <button class="web-manage" type="button" @click="manageProjects">
              添加或管理工程 <WebIcon name="right" />
            </button>
          </section>
        </div>
        <WebPolicyPicker :connection="connection" :mode="mode" :disabled="disabled || pending || switchingModel"
          @busy="switchingPolicy = $event" @selected="focus" @updated="emit('retrySettings')" />
        <ComposerAction v-if="!noModel || chat.activeTurn.value" :text="draft" :active="chat.activeTurn.value"
          :can-send="canSend" :sending="pending" :busy="disabled" :stopping="stopping"
          @send="focus(); send()" @stop="focus(); emit('stop')" />
      </div>
    </div>
  </div>
</template>
