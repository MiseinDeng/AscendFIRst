<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import { request, messageFor, type Connection } from '../../api/workspace';
import { isAbsolutePath, listProjects, type RegisteredProject } from '../intake/intake';
import { skillsPath, type SkillPackage } from './skills';
import '../models/management.css';

const props = defineProps<{ connection: Connection; web?: boolean; revision?: number }>();
const projects = ref<RegisteredProject[]>([]);
const projectId = ref('');
const skills = ref<SkillPackage[]>([]);
const path = ref('');
const preview = ref<{ id: string; content: string; total_lines?: number }>();
const status = ref('');
const saving = ref(false);
const error = ref('');
let active: AbortController | undefined;
let refreshNeeded = false;

function projectQuery() {
  return projectId.value ? '?project_id=' + encodeURIComponent(projectId.value) : '';
}

async function update(label: string, operation: (signal: AbortSignal) => Promise<void>, writing = false) {
  active?.abort();
  const controller = active = new AbortController();
  status.value = label;
  saving.value = writing;
  error.value = '';
  try { await operation(controller.signal); }
  catch (cause) { if (!controller.signal.aborted) error.value = messageFor(cause); }
  finally {
    if (active === controller) {
      status.value = '';
      saving.value = false;
    }
  }
}

async function load(signal: AbortSignal) {
  const result = await request<{ skills: SkillPackage[] }>(skillsPath + projectQuery(), props.connection, undefined, { signal });
  signal.throwIfAborted();
  skills.value = result.skills;
}

function refreshWhenIdle() {
  if (!refreshNeeded || status.value) return;
  refreshNeeded = false;
  void update('正在更新 Skills…', async signal => {
    const registered = await listProjects(props.connection, signal);
    signal.throwIfAborted();
    projects.value = registered.projects;
    if (projectId.value && !projects.value.some(item => item.id === projectId.value && !item.archived)) {
      projectId.value = '';
      preview.value = undefined;
    }
    await load(signal);
    if (preview.value && !skills.value.some(item => item.id === preview.value?.id && item.enabled)) preview.value = undefined;
  });
}
watch(() => props.revision, () => { refreshNeeded = true; refreshWhenIdle(); });
watch(status, refreshWhenIdle);

watch(() => props.connection, () => {
  refreshNeeded = false;
  skills.value = [];
  projects.value = [];
  projectId.value = '';
  preview.value = undefined;
  void update('正在读取 Skills…', async signal => {
    projects.value = (await listProjects(props.connection, signal)).projects;
    await load(signal);
  });
}, { immediate: true });
onBeforeUnmount(() => active?.abort());

function changeProject() {
  preview.value = undefined;
  void update('正在读取工程 Skills…', load);
}

function add() {
  if (!isAbsolutePath(path.value)) { error.value = '请输入 SKILL.md 或技能目录的绝对路径。'; return; }
  void update('正在登记 Skill…', async signal => {
    await request(skillsPath, props.connection, { path: path.value.trim() }, { signal });
    path.value = '';
    await load(signal);
  }, true);
}

function change(skill: SkillPackage, operation: 'toggle' | 'delete') {
  void update(operation === 'toggle' ? '正在调整启用状态…' : '正在移除 Skill…', async signal => {
    const itemPath = skillsPath + '/' + encodeURIComponent(skill.id);
    if (operation === 'toggle') await request(itemPath + '/toggle' + projectQuery(), props.connection, { enabled: !skill.enabled }, { signal });
    else await request(itemPath + projectQuery(), props.connection, undefined, { method: 'DELETE', signal });
    if (preview.value?.id === skill.id) preview.value = undefined;
    await load(signal);
  }, true);
}

function read(skill: SkillPackage) {
  const query = new URLSearchParams({ path: skill.virtual_path });
  if (projectId.value) query.set('project_id', projectId.value);
  void update('正在读取 SKILL.md…', async signal => {
    const result = await request<{ content: string; total_lines?: number }>('/knowledge/read?' + query, props.connection, undefined, { signal });
    signal.throwIfAborted();
    preview.value = { ...result, id: skill.id };
  });
}
defineExpose({ hasUnsavedChanges: () => !!path.value, isSaving: () => saving.value });
</script>

<template>
  <div class="management">
    <form class="management-card" @submit.prevent="add">
      <h3>登记 Skill</h3>
      <label class="management-stack">SKILL.md 或技能目录绝对路径<input v-model="path" :disabled="web && saving" required></label>
      <div class="management-actions"><button class="secondary" :disabled="!!status">登记</button></div>
    </form>
    <label class="management-stack">可用范围
      <select v-model="projectId" :disabled="!!status" @change="changeProject">
        <option value="">工作台</option><option v-for="item in projects" :key="item.id" :value="item.id">{{ item.name }}</option>
      </select>
    </label>
    <p v-if="status" role="status">{{ status }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-if="!skills.length && !status" class="management-muted">当前范围没有登记的 Skill。</p>
    <ul v-else class="management-list">
      <li v-for="skill in skills" :key="skill.id" class="management-card">
        <div class="management-meta"><strong>{{ skill.name || 'SKILL.md' }}</strong><span>{{ skill.enabled ? '已启用' : '已停用' }}</span></div>
        <p v-if="skill.description">{{ skill.description }}</p>
        <code>{{ skill.path }}</code>
        <small v-if="skill.resolved_revision">固定修订 {{ skill.resolved_revision }}</small>
        <div class="management-actions">
          <button class="secondary" type="button" :disabled="!!status" @click="change(skill, 'toggle')">{{ skill.enabled ? '停用' : '启用' }}</button>
          <button v-if="skill.enabled" class="text-button" type="button" :disabled="!!status" @click="read(skill)">查看原文</button>
          <button class="text-button" type="button" :disabled="!!status" @click="change(skill, 'delete')">移除挂载</button>
        </div>
        <pre v-if="preview?.id === skill.id">{{ preview.content }}</pre>
      </li>
    </ul>
  </div>
</template>
