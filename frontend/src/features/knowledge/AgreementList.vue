<script setup lang="ts">
import { computed } from 'vue';
import { agreementApplies, agreementScope, agreementSource, agreementsInScope, type MemoryCard, type MemoryScopeOption } from './knowledge';

const props = defineProps<{
  cards: MemoryCard[]; projects: MemoryScopeOption[]; targets: MemoryScopeOption[];
  projectId: string; selectedId?: string; busy?: boolean; contextError?: string;
}>();
const emit = defineEmits<{ select: [id: string]; scope: [event: Event] }>();
const visible = computed(() => agreementsInScope(props.cards, props.projectId));
</script>

<template>
  <section class="management-card agreement-list">
    <h3>长期约定</h3>
    <p class="management-muted">明确的长期要求可直接告诉主对话，记录后可在这里修改或撤销。</p>
    <label class="agreement-scope">查看范围
      <select :value="projectId" :disabled="busy" @change="emit('scope', $event)">
        <option value="">工作区通用</option>
        <option v-if="projectId && !projects.some(item => item.id === projectId)" :value="projectId">当前工程</option>
        <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option>
      </select>
    </label>
    <p v-if="contextError" class="management-muted" role="status">{{ contextError }}</p>
    <ul v-if="visible.length" class="management-list">
      <li v-for="card in visible" :key="card.id" class="agreement">
        <button type="button" class="text-button" :disabled="busy" :aria-expanded="selectedId === card.id"
          @click="emit('select', card.id)">{{ card.title }}</button>
        <p class="management-meta">
          <span>{{ agreementScope(card.scope, projects) }}</span>
          <span v-if="card.preference">{{ agreementApplies(card.preference, targets) }}</span>
          <span>{{ agreementSource(card) }}</span>
          <strong v-if="card.state === 'disabled'">已撤销</strong>
        </p>
        <p class="agreement-text">{{ card.body }}</p>
      </li>
    </ul>
    <p v-else-if="!busy" class="management-muted">此范围尚无长期约定。</p>
  </section>
</template>

<style scoped>
.agreement-scope { display: grid; gap: 3px; width: min(100%, 22rem); font-size: 13px; }
.agreement { display: grid; gap: 3px; min-width: 0; padding-block: 7px; border-top: 1px solid var(--line); }
.agreement > button { justify-self: start; text-align: left; }
.agreement-text { white-space: pre-wrap; }
</style>
