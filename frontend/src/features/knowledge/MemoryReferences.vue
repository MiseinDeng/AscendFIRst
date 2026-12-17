<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { agreementScope, memoryReferencePath, type MemoryIndex, type MemoryScopeOption, type RepositoryRule } from './knowledge';

const props = defineProps<{
  connection: Connection; projectId: string; projects: MemoryScopeOption[]; revision?: number; busy?: boolean;
}>();
const emit = defineEmits<{ select: [id: string] }>();
type View = 'index' | 'project-rules';

const index = ref<MemoryIndex>();
const rules = ref<RepositoryRule[]>();
const indexDetail = ref<HTMLDetailsElement>();
const rulesDetail = ref<HTMLDetailsElement>();
const error = reactive<Record<View, string>>({ index: '', 'project-rules': '' });
const pending = reactive<Record<View, boolean>>({ index: false, 'project-rules': false });
const active = new Map<View, AbortController>();

async function read(view: View, cursor?: string) {
  if (view === 'project-rules' && !props.projectId) return;
  active.get(view)?.abort();
  const controller = new AbortController();
  active.set(view, controller);
  const { signal } = controller;
  const path = memoryReferencePath(view, props.projectId, cursor);
  pending[view] = true;
  error[view] = '';
  try {
    if (view === 'project-rules') {
      const page = await request<{ rules: RepositoryRule[] }>(path, props.connection, undefined, { signal });
      signal.throwIfAborted();
      rules.value = page.rules;
    } else {
      let page = await request<MemoryIndex>(path, props.connection, undefined, { signal });
      signal.throwIfAborted();
      if (cursor && index.value?.revision === page.revision) {
        page.entries = [...index.value.entries, ...page.entries];
      } else if (cursor) {
        page = await request<MemoryIndex>(memoryReferencePath(view, props.projectId), props.connection, undefined, { signal });
        signal.throwIfAborted();
      }
      index.value = page;
    }
  } catch (cause) {
    if (!signal.aborted) error[view] = messageFor(cause);
  } finally {
    if (active.get(view) === controller) {
      active.delete(view);
      pending[view] = false;
    }
  }
}

function open(view: View, event: Event) {
  const element = event.currentTarget;
  if (!(element instanceof HTMLDetailsElement) || !element.open || pending[view]) return;
  if (view === 'index' ? !index.value : !rules.value) void read(view);
}

function reset() {
  for (const [view, controller] of active) {
    controller.abort();
    pending[view] = false;
  }
  active.clear();
  index.value = rules.value = undefined;
  error.index = error['project-rules'] = '';
}

function reload() {
  reset();
  if (indexDetail.value?.open) void read('index');
  if (rulesDetail.value?.open) void read('project-rules');
}

watch([() => props.connection, () => props.projectId, () => props.revision], reload);
onBeforeUnmount(reset);
</script>

<template>
  <details ref="rulesDetail" class="management-details" @toggle="open('project-rules', $event)">
    <summary>仓库规则（只读）</summary>
    <p v-if="!projectId" class="management-muted">选择工程后查看仓库规则。</p>
    <p v-else-if="pending['project-rules']" role="status">正在读取仓库规则…</p>
    <div v-else-if="error['project-rules']" class="management-actions">
      <p class="error" role="alert">{{ error['project-rules'] }}</p>
      <button type="button" class="text-button" @click="read('project-rules')">重试</button>
    </div>
    <p v-else-if="rules && !rules.length" class="management-muted">工程根目录没有可读的 AGENTS.md。</p>
    <ul v-else-if="rules" class="management-list">
      <li v-for="rule in rules" :key="rule.path" class="management-stack">
        <p><code>{{ rule.path }}</code> <small>版本 {{ rule.version.slice(0, 12) }}</small></p>
        <pre>{{ rule.body }}</pre>
      </li>
    </ul>
  </details>

  <details ref="indexDetail" class="management-details" @toggle="open('index', $event)">
    <summary>私有记忆索引（只读）</summary>
    <p v-if="pending.index" role="status">正在读取私有索引…</p>
    <div v-if="error.index" class="management-actions">
      <p class="error" role="alert">{{ error.index }}</p>
      <button type="button" class="text-button" @click="read('index')">重试</button>
    </div>
    <template v-if="index">
      <p class="management-muted"><code>{{ index.path }}</code> 由工作台根据有效记忆生成</p>
      <p v-if="!index.entries.length" class="management-muted">此范围暂无有效记忆。</p>
      <ul v-else class="management-list">
        <li v-for="entry in index.entries" :key="entry.id">
          <button class="text-button" type="button" :disabled="busy" @click="emit('select', entry.id)">{{ entry.title }}</button>
          <span class="management-muted"> · {{ agreementScope(entry.scope, projects) }} · v{{ entry.version }}</span>
        </li>
      </ul>
      <button v-if="index.next_reference" type="button" class="text-button" :disabled="pending.index"
        @click="read('index', index.next_reference)">继续读取</button>
    </template>
  </details>
</template>
