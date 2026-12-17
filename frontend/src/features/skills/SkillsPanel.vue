<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import { isWorkspaceId } from '../../api/ids';
import { request, messageFor, type Connection } from '../../api/workspace';
import { isAbsolutePath, listProjects, type RegisteredProject } from '../intake/intake';
import { skillsPath, type SkillPackage } from './skills';
import '../models/management.css';

const props = defineProps<{ connection: Connection; web?: boolean; revision?: number; initialProject?: string }>();
const projects = ref<RegisteredProject[]>([]);
const projectId = ref('');
const skills = ref<SkillPackage[]>([]);
const operatorSkillIds = ref(new Set<string>());
const path = ref('');
const preview = ref<{ id: string; content: string; total_lines?: number }>();
const status = ref('');
const saving = ref(false);
const error = ref('');
const notice = ref('');
const loaded = ref(false);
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
  error.value = notice.value = '';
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
  const result = await request<{ skills: SkillPackage[]; operator_skills?: SkillPackage[] }>(
    skillsPath + projectQuery(), props.connection, undefined, { signal });
  signal.throwIfAborted();
  const operatorSkills = result.operator_skills ?? [];
  operatorSkillIds.value = new Set(operatorSkills.map(skill => skill.id));
  skills.value = [...operatorSkills, ...result.skills.filter(skill => !operatorSkillIds.value.has(skill.id))];
  loaded.value = true;
}

async function loadProjects(signal: AbortSignal) {
  const registered = await listProjects(props.connection, signal);
  signal.throwIfAborted();
  projects.value = registered.projects.filter(item => !props.web || !item.archived && isWorkspaceId(item.id));
  if (projectId.value && !projects.value.some(item => item.id === projectId.value && !item.archived)) {
    projectId.value = '';
    preview.value = undefined;
  }
}

function refreshWhenIdle() {
  if (!refreshNeeded || status.value) return;
  refreshNeeded = false;
  void update('正在更新 Skills…', async signal => {
    await loadProjects(signal);
    await load(signal);
    if (preview.value && !skills.value.some(item => item.id === preview.value?.id && item.enabled)) preview.value = undefined;
  });
}
watch(() => props.revision, () => { refreshNeeded = true; refreshWhenIdle(); });
watch(status, refreshWhenIdle);

watch(() => props.connection, () => {
  refreshNeeded = false;
  loaded.value = false;
  skills.value = [];
  projects.value = [];
  projectId.value = props.web && isWorkspaceId(props.initialProject) ? props.initialProject : '';
  preview.value = undefined;
  reload();
}, { immediate: true });
onBeforeUnmount(() => active?.abort());

function reload() {
  void update('正在读取技能…', async signal => {
    await loadProjects(signal);
    await load(signal);
  });
}

function changeProject() {
  preview.value = undefined;
  if (props.web) {
    loaded.value = false;
    skills.value = [];
  }
  void update('正在读取技能…', load);
}

function add() {
  if (!isAbsolutePath(path.value)) { error.value = '请输入 SKILL.md 或技能目录的绝对路径。'; return; }
  void update('正在登记 Skill…', async signal => {
    await request(skillsPath, props.connection, { path: path.value.trim() }, { signal });
    path.value = '';
    await load(signal);
    notice.value = '技能已登记到工作区。';
  }, true);
}

function change(skill: SkillPackage, operation: 'toggle' | 'delete') {
  if (props.web && operation === 'delete' && !window.confirm(`从工作区移除“${skill.name || 'SKILL.md'}”？原始文件会保留。`)) return;
  void update(operation === 'toggle' ? '正在调整启用状态…' : '正在移除 Skill…', async signal => {
    const itemPath = skillsPath + '/' + encodeURIComponent(skill.id);
    if (operation === 'toggle') await request(itemPath + '/toggle' + projectQuery(), props.connection, { enabled: !skill.enabled }, { signal });
    else await request(itemPath + projectQuery(), props.connection, undefined, { method: 'DELETE', signal });
    if (preview.value?.id === skill.id) preview.value = undefined;
    await load(signal);
    notice.value = operation === 'delete' ? '技能已移除。' : skill.enabled ? '技能已停用。' : '技能已启用。';
  }, true);
}

function read(skill: SkillPackage) {
  if (preview.value?.id === skill.id) {
    preview.value = undefined;
    return;
  }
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
    <form v-if="!web" class="management-card" @submit.prevent="add">
      <h3>登记 Skill</h3>
      <label class="management-stack">SKILL.md 或技能目录绝对路径<input v-model="path" :disabled="web && saving" required></label>
      <div class="management-actions"><button class="secondary" :disabled="!!status">登记</button></div>
    </form>
    <div class="management-section-head">
      <label class="management-stack">可用范围
        <select v-model="projectId" :disabled="!!status" @change="changeProject">
          <option value="">工作区</option><option v-for="item in projects" :key="item.id" :value="item.id">{{ item.name }}</option>
        </select>
      </label>
    </div>
    <p v-if="status || notice" role="status">{{ status || notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <div v-if="web && !loaded && error" class="management-actions">
      <button type="button" class="secondary" :disabled="!!status" @click="reload">重新读取技能</button>
    </div>
    <p v-if="!skills.length && loaded && !status" class="management-empty">当前范围没有可用的技能。</p>
    <ul v-if="skills.length" class="management-list">
      <li v-for="skill in skills" :key="skill.id" class="management-card">
        <div class="management-meta">
          <strong>{{ skill.name || 'SKILL.md' }}</strong>
          <span v-if="operatorSkillIds.has(skill.id)">内置</span>
          <span>{{ skill.enabled ? '已启用' : '已停用' }}</span>
        </div>
        <p v-if="skill.description">{{ skill.description }}</p>
        <code>{{ operatorSkillIds.has(skill.id) ? skill.virtual_path : skill.path }}</code>
        <small v-if="skill.resolved_revision">固定修订 {{ skill.resolved_revision }}</small>
        <div class="management-actions">
          <button class="secondary" type="button" :disabled="!!status" @click="change(skill, 'toggle')">{{ skill.enabled ? '停用' : '启用' }}</button>
          <button v-if="skill.enabled" class="text-button" type="button" :disabled="!!status" :aria-expanded="preview?.id === skill.id"
            @click="read(skill)">{{ preview?.id === skill.id ? '收起原文' : '查看原文' }}</button>
          <button v-if="!operatorSkillIds.has(skill.id)" class="text-button management-danger" type="button"
            :disabled="!!status" @click="change(skill, 'delete')">移除技能</button>
        </div>
        <pre v-if="preview?.id === skill.id">{{ preview.content }}</pre>
      </li>
    </ul>
    <form v-if="web" class="management-card" @submit.prevent="add">
      <h3>登记技能</h3>
      <label class="management-stack">工作台上的 SKILL.md 或技能目录<input v-model="path" :disabled="saving"
        spellcheck="false" autocomplete="off" placeholder="输入绝对路径" required></label>
      <div class="management-actions"><button class="secondary" :disabled="!!status">登记到工作区</button></div>
    </form>
  </div>
</template>
