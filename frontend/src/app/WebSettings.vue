<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../api/workspace';
import type { TaskTarget } from '../features/chat/activity';
import type { Preferences } from '../features/settings/preferences';
import SettingsPanel from '../features/settings/SettingsPanel.vue';
import { confirmDiscard, sameWorkspace, type SettingsEditor } from '../features/settings/unsaved';
import WebProviders from '../features/models/WebProviders.vue';
import SkillsPanel from '../features/skills/SkillsPanel.vue';
import KnowledgePanel from '../features/knowledge/KnowledgePanel.vue';
import WorkspaceOverview from '../features/workspace-menu/WorkspaceOverview.vue';
import type { RegisteredProject } from '../features/intake/intake';
import WebIcon from './WebIcon.vue';

const props = defineProps<{
  connection?: Connection; preferences: Preferences; preferenceError: string; inFlight: boolean;
  settingsRevision: number; materialRevision: number; workspaceRevision: number; projectId?: string;
  canUseProject?: boolean;
}>();
const emit = defineEmits<{
  preference: [value: Partial<Preferences>]; projects: []; settings: []; reset: [connection: Connection, kind: 'reset' | 'delete'];
  open: [target: TaskTarget]; refresh: []; useProject: [project: RegisteredProject];
}>();
const pages = {
  general: ['常规', 'sun'], models: ['模型', 'chip'], projects: ['工程与执行', 'folder'],
  policy: ['权限与额度', 'shield'], knowledge: ['资料与记忆', 'book'], skills: ['技能', 'spark'],
  advanced: ['高级与诊断', 'chart'],
} as const;
type Page = keyof typeof pages;
type HistoryAction = 'reset' | 'delete';
const themes = { system: ['跟随系统', 'screen'], light: ['浅色', 'sun'], dark: ['深色', 'moon'] } as const;
const density = { comfortable: ['舒适', '消息间留出更多空间'], compact: ['紧凑', '一屏显示更多消息'] } as const;
const modal = ref<HTMLDialogElement>();
const page = ref<Page>('general');
const confirmation = ref<HistoryAction>();
const historyTitle = ref<HTMLElement>();
const resetButton = ref<HTMLButtonElement>();
const deleteButton = ref<HTMLButtonElement>();
const cancelButton = ref<HTMLButtonElement>();
const busy = ref(false);
const error = ref('');
const editor = ref<SettingsEditor>();
const showing = ref(false);
const fromProjectPicker = ref(false);
const content = ref<HTMLElement>();
const canReset = computed(() => props.connection && !busy.value && !props.inFlight);
const registerAndUse = computed(() => fromProjectPicker.value && !!props.canUseProject && page.value === 'projects');
let previousFocus: HTMLElement | undefined;

function open(at: Page = 'general', viaProjectPicker = false) {
  if (showing.value) {
    if (switchPage(at)) fromProjectPicker.value = at === 'projects' && viaProjectPicker;
    return;
  }
  if (!modal.value) return;
  previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
  page.value = at;
  fromProjectPicker.value = at === 'projects' && viaProjectPicker;
  showing.value = true;
  modal.value.showModal();
  void nextTick(() => {
    if (at === 'projects' && viaProjectPicker && fromProjectPicker.value) {
      const path = modal.value?.querySelector<HTMLInputElement>('[data-project-registration-path]');
      if (path) { path.focus(); return; }
    }
    const picker = modal.value?.querySelector<HTMLSelectElement>('.web-settings-page-picker select');
    const trigger = picker?.getClientRects().length ? picker : modal.value?.querySelector<HTMLButtonElement>('nav [aria-current]');
    trigger?.focus();
  });
}
function clear() {
  confirmation.value = undefined;
  error.value = '';
}
function mayLeave() {
  return !busy.value && !editor.value?.isSaving?.() && confirmDiscard(!!editor.value?.hasUnsavedChanges());
}
function close() {
  if (mayLeave()) modal.value?.close();
}
function askHistory(action: HistoryAction) {
  if (!canReset.value) return;
  confirmation.value = action;
  error.value = '';
  void nextTick(() => cancelButton.value?.focus());
}
function cancelHistory() {
  const action = confirmation.value;
  if (!action || busy.value) return;
  clear();
  void nextTick(() => {
    const trigger = action === 'reset' ? resetButton.value : deleteButton.value;
    if (trigger && !trigger.disabled) trigger.focus();
    else historyTitle.value?.focus();
  });
}
function cancelDialog() {
  if (confirmation.value) cancelHistory();
  else close();
}
function preventRepeatEscape(event: KeyboardEvent) {
  if (event.repeat) event.preventDefault();
}
function closed() {
  showing.value = false;
  fromProjectPicker.value = false;
  clear();
  if (document.activeElement === document.body && previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
  previousFocus = undefined;
}
function switchPage(next: Page) {
  if (next === page.value) return true;
  if (!mayLeave()) return false;
  clear();
  fromProjectPicker.value = false;
  page.value = next;
  if (content.value) content.value.scrollTop = 0;
  void nextTick(() => modal.value?.querySelector<HTMLElement>('nav [aria-current]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' }));
  return true;
}
function moveCategoryFocus(event: KeyboardEvent) {
  const items = [...(event.currentTarget as HTMLElement).querySelectorAll<HTMLButtonElement>('button')];
  const current = items.findIndex(item => item === event.target);
  if (event.key === 'Home') items[0]?.focus();
  else if (event.key === 'End') items.at(-1)?.focus();
  else items[current + (event.key === 'ArrowUp' ? -1 : 1)]?.focus();
}
function selectPage(event: Event) {
  const select = event.currentTarget as HTMLSelectElement;
  if (Object.hasOwn(pages, select.value)) switchPage(select.value as Page);
  select.value = page.value;
}
function changed() {
  emit('settings');
}
function openWork(id: string, anchor?: string) {
  if (!mayLeave()) return;
  modal.value?.close();
  emit('open', { id, anchor });
}
function useProject(project: RegisteredProject) {
  if (!showing.value || !registerAndUse.value || project.archived || !mayLeave()) return;
  modal.value?.close();
  emit('useProject', project);
}
async function reset() {
  const current = props.connection;
  const kind = confirmation.value;
  if (!current || !canReset.value || !kind) return;
  busy.value = true;
  error.value = '';
  try {
    if (kind === 'delete') await request('/chat/history', current, { confirm: true }, { method: 'DELETE' });
    else await request('/chat/reset', current, {});
    if (current !== props.connection) return;
    modal.value?.close();
    emit('reset', current, kind);
  } catch (e) { error.value = messageFor(e); }
  finally { busy.value = false; }
}
watch(() => props.connection, (current, previous) => {
  confirmation.value = undefined;
  if (!sameWorkspace(current, previous)) fromProjectPicker.value = false;
});
defineExpose({ open });
</script>

<template>
  <dialog class="web-preferences" ref="modal" aria-labelledby="web-settings-title"
    @keydown.esc="preventRepeatEscape" @cancel.prevent="cancelDialog" @close="closed">
    <div class="web-settings-inner" v-if="showing">
      <header class="web-bar web-settings-header">
        <div class="web-settings-title"><span><WebIcon name="gear" /></span><h2 id="web-settings-title">工作区设置</h2></div>
        <button type="button" class="web-action web-settings-close" aria-label="关闭设置" title="关闭设置（Esc）" @click="close"><WebIcon name="close" /></button>
      </header>
      <div class="web-settings-grid">
        <nav aria-label="设置类别" @keydown.up.down.home.end.exact.prevent="moveCategoryFocus">
          <button v-for="([label, icon], key) in pages" :key="key" type="button"
            :aria-current="page === key ? 'page' : undefined" class="web-action" @click="switchPage(key)">
            <WebIcon :name="icon" />{{ label }}
          </button>
        </nav>
        <div class="web-settings-page-picker">
          <select aria-label="设置类别" :value="page" @change="selectPage">
            <option v-for="([label], key) in pages" :key="key" :value="key">{{ label }}</option>
          </select>
        </div>
        <section ref="content" aria-labelledby="web-settings-page-title">
          <div v-if="page !== 'models' || !connection" class="web-settings-page-heading">
            <h3 id="web-settings-page-title">{{ pages[page][0] }}</h3>
          </div>
          <div v-if="page === 'general'" class="management">
            <section class="management-card web-appearance">
              <h4>外观</h4>
              <div class="web-setting-choice" role="group" aria-label="主题">
                <button type="button" v-for="([label, icon], theme) in themes" :key="theme"
                  :aria-pressed="preferences.theme === theme" @click="emit('preference', { theme })">
                  <WebIcon :name="icon" />{{ label }}
                  <WebIcon class="web-setting-choice-check" name="ok" />
                </button>
              </div>
              <h4>消息间距</h4>
              <div class="web-setting-choice web-setting-density" role="group" aria-label="消息间距">
                <button type="button" v-for="([label, description], reading) in density" :key="reading"
                  :aria-pressed="preferences.reading === reading" @click="emit('preference', { reading })">
                  <span :title="description">{{ label }}</span>
                  <WebIcon class="web-setting-choice-check" name="ok" />
                </button>
              </div>
            </section>
            <section class="management-card">
              <h4 id="web-settings-history" ref="historyTitle" tabindex="-1">主对话历史</h4>
              <p class="management-muted">这些操作保留已受理的工单。旧委托中待批准的操作可能失效。</p>
              <div v-if="!confirmation" class="management-actions">
                <button ref="resetButton" type="button" class="secondary" :disabled="!canReset" @click="askHistory('reset')">开始新的主对话</button>
                <button ref="deleteButton" type="button" class="text-button management-danger" :disabled="!canReset"
                  @click="askHistory('delete')">删除主对话历史</button>
              </div>
              <div v-else class="management-stack web-history-confirmation" role="group"
                aria-labelledby="web-settings-history" aria-describedby="web-settings-history-impact" :aria-busy="busy">
                <p id="web-settings-history-impact" :class="{ error: confirmation === 'delete' }">
                  {{ confirmation === 'reset' ? '将重置主对话上下文并清空本页草稿。原始消息仍保存在工作区。' : '将永久删除主对话历史并清空本页草稿，无法撤销。' }}
                </p>
                <div class="management-actions">
                  <button type="button" class="send" :disabled="!canReset && !busy" :aria-disabled="busy || undefined"
                    @click="reset">{{ busy ? '处理中…' : confirmation === 'reset' ? '确认开始' : '永久删除' }}</button>
                  <button ref="cancelButton" type="button" class="secondary" :aria-disabled="busy || undefined"
                    @click="cancelHistory">取消</button>
                </div>
              </div>
              <small v-if="inFlight">主对话处理完成后即可操作。</small>
            </section>
          </div>
          <p v-else-if="!connection" class="management-empty" role="status">连接工作台后可使用此设置。</p>
          <WebProviders v-else-if="page === 'models'" ref="editor" :connection="connection" @updated="changed" />
          <WorkspaceOverview v-else-if="page === 'projects'" ref="editor" web :connection="connection" :environment-revision="settingsRevision"
            :workspace-revision="workspaceRevision" :register-and-use="registerAndUse"
            @projects-changed="emit('projects')" @use-project="useProject" @ticket="id => { emit('refresh'); openWork(id); }" />
          <KnowledgePanel v-else-if="page === 'knowledge'" ref="editor" web :connection="connection"
            :revision="workspaceRevision + materialRevision" :project-id="projectId" @open-task="openWork" />
          <SkillsPanel v-else-if="page === 'skills'" ref="editor" web :connection="connection" :revision="workspaceRevision" :initial-project="projectId" />
          <template v-else>
            <section v-if="page === 'advanced'" class="management web-settings-connection">
              <dl class="management-facts"><dt>工作区</dt><dd>{{ connection.name }}</dd>
                <dt>工作台</dt><dd><span class="web-settings-dot"></span>已连接</dd></dl>
            </section>
            <SettingsPanel ref="editor" :key="page" :web-page="page" :connection="connection" :revision="settingsRevision" error="" @updated="changed" />
          </template>
          <p v-if="error || (page === 'general' && preferenceError)" class="error" role="alert">{{ error || preferenceError }}</p>
        </section>
      </div>
    </div>
  </dialog>
</template>

<style src="../features/settings/web-settings.css"></style>
