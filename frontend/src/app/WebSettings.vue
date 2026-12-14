<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../api/workspace';
import type { TaskTarget } from '../features/chat/activity';
import type { Preferences } from '../features/settings/preferences';
import SettingsPanel from '../features/settings/SettingsPanel.vue';
import { confirmDiscard, type SettingsEditor } from '../features/settings/unsaved';
import ModelsPanel from '../features/models/ModelsPanel.vue';
import SkillsPanel from '../features/skills/SkillsPanel.vue';
import KnowledgePanel from '../features/knowledge/KnowledgePanel.vue';
import WorkspaceOverview from '../features/workspace-menu/WorkspaceOverview.vue';
import WebIcon from './WebIcon.vue';

const props = defineProps<{
  connection?: Connection; preferences: Preferences; preferenceError: string; inFlight: boolean;
  settingsRevision: number; materialRevision: number; workspaceRevision: number; projectId?: string;
}>();
const emit = defineEmits<{
  preference: [value: Partial<Preferences>]; projects: []; settings: []; reset: [connection: Connection];
  open: [target: TaskTarget]; refresh: [];
}>();
const pages = {
  general: ['常规', 'sun'], models: ['模型', 'chip'], projects: ['工程与执行', 'folder'],
  policy: ['权限与额度', 'shield'], knowledge: ['资料与记忆', 'book'], skills: ['技能', 'spark'],
  advanced: ['高级与诊断', 'chart'],
} as const;
type Page = keyof typeof pages;
const themes = { system: '跟随系统', light: '浅色', dark: '深色' };
const density = { comfortable: '舒适', compact: '紧凑' };
const modal = ref<HTMLDialogElement>();
const page = ref<Page>('general');
const confirmation = ref<'reset' | 'delete'>();
const busy = ref(false);
const error = ref('');
const editor = ref<SettingsEditor>();
const showing = ref(false);
const content = ref<HTMLElement>();
const canReset = computed(() => props.connection && !busy.value && !props.inFlight);

function open(at: Page = 'general') {
  if (showing.value) {
    switchPage(at);
    return;
  }
  page.value = at;
  showing.value = true;
  modal.value?.showModal();
  void nextTick(() => modal.value?.querySelector<HTMLButtonElement>('nav [aria-current]')?.focus());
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
function switchPage(next: Page) {
  if (next === page.value || !mayLeave()) return;
  clear();
  page.value = next;
  if (content.value) content.value.scrollTop = 0;
}
function changed() {
  emit('settings');
}
function openWork(id: string, anchor?: string) {
  if (!mayLeave()) return;
  modal.value?.close();
  emit('open', { id, anchor });
}
async function reset() {
  const current = props.connection;
  if (!current || !canReset.value || !confirmation.value) return;
  busy.value = true;
  error.value = '';
  try {
    if (confirmation.value === 'delete') await request('/chat/history', current, { confirm: true }, { method: 'DELETE' });
    else await request('/chat/reset', current, {});
    if (current !== props.connection) return;
    modal.value?.close();
    emit('reset', current);
  } catch (e) { error.value = messageFor(e); }
  finally { busy.value = false; }
}
watch(() => props.connection, () => { confirmation.value = undefined; });
defineExpose({ open });
</script>

<template>
  <dialog class="web-preferences" ref="modal" aria-labelledby="web-settings-title" @cancel.prevent="close"
    @close="showing = false; clear()">
    <div class="web-settings-inner" v-if="showing">
      <header class="web-bar"><h2 id="web-settings-title">工作区设置</h2>
        <button type="button" class="web-action" aria-label="关闭设置" @click="close"><WebIcon name="close" /></button>
      </header>
      <div class="web-settings-grid">
        <nav aria-label="设置类别">
          <button v-for="([label, icon], key) in pages" :key="key" type="button"
            :aria-current="page === key ? 'page' : undefined" class="web-action" @click="switchPage(key)">
            <WebIcon :name="icon" />{{ label }}
          </button>
        </nav>
        <section ref="content" :aria-label="pages[page][0]">
          <h3>{{ pages[page][0] }}</h3>
          <div v-if="page === 'general'" class="management">
            <section class="management-card">
              <h4>外观</h4>
              <div class="management-actions"><button class="secondary" type="button"
                v-for="(label, theme) in themes" :key="theme" :aria-pressed="preferences.theme === theme"
                @click="emit('preference', { theme })">{{ label }}</button></div>
            </section>
            <section class="management-card">
              <h4>消息间距</h4>
              <div class="management-actions"><button class="secondary" type="button"
                v-for="(label, reading) in density" :key="reading" :aria-pressed="preferences.reading === reading"
                @click="emit('preference', { reading })">{{ label }}</button></div>
            </section>
            <section class="management-card">
              <h4>历史与数据</h4>
              <p class="management-muted">已经受理的工单会保留。旧委托中待批准的操作可能失效。</p>
              <div v-if="!confirmation" class="management-actions">
                <button class="secondary" :disabled="!canReset" @click="confirmation = 'reset'">开始新的主聊</button>
                <button class="text-button" :disabled="!canReset" @click="confirmation = 'delete'">删除主聊历史</button>
              </div>
              <div v-else class="management-stack">
                <p v-if="confirmation === 'reset'">将重置主聊上下文并清空本页草稿。原始消息仍保存在工作区。</p>
                <p v-else class="error">将永久删除主聊历史并清空本页草稿，无法撤销。</p>
                <div class="management-actions">
                  <button class="send" :disabled="!canReset" @click="reset">{{ confirmation === 'reset' ? '确认开始' : '永久删除' }}</button>
                  <button class="secondary" :disabled="busy" @click="clear">取消</button>
                </div>
              </div>
              <small v-if="inFlight">主聊处理完成后即可操作。</small>
            </section>
          </div>
          <p v-else-if="!connection" role="status">工作台尚未连接。</p>
          <ModelsPanel v-else-if="page === 'models'" ref="editor" web :connection="connection" @updated="changed" />
          <WorkspaceOverview v-else-if="page === 'projects'" ref="editor" web :connection="connection" :environment-revision="settingsRevision"
            :workspace-revision="workspaceRevision"
            @projects-changed="emit('projects')" @ticket="id => { emit('refresh'); openWork(id); }" />
          <KnowledgePanel v-else-if="page === 'knowledge'" ref="editor" web :connection="connection"
            :revision="workspaceRevision + materialRevision" :project-id="projectId" @open-task="openWork" />
          <SkillsPanel v-else-if="page === 'skills'" ref="editor" web :connection="connection" :revision="workspaceRevision" />
          <template v-else>
            <section v-if="page === 'advanced'" class="management">
              <dl class="management-facts"><dt>当前工作区</dt><dd>{{ connection.name }}</dd>
                <dt>连接</dt><dd>本机工作台 · 已连接</dd></dl>
            </section>
            <SettingsPanel ref="editor" :key="page" :web-page="page" :connection="connection" error="" @updated="changed" />
          </template>
          <p v-if="error || preferenceError" class="error" role="alert">{{ error || preferenceError }}</p>
        </section>
      </div>
    </div>
  </dialog>
</template>
