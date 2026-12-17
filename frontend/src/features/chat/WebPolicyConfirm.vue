<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue';
import WebIcon from '../../app/WebIcon.vue';

const props = defineProps<{ mode: 'project_turbo' | 'unrestricted_turbo' }>();
const emit = defineEmits<{ confirm: []; cancel: [] }>();
const dialog = ref<HTMLDialogElement>();
const cancel = ref<HTMLButtonElement>();
const title = useId();
const summary = useId();
const unrestricted = computed(() => props.mode === 'unrestricted_turbo');
const capabilities = computed(() => unrestricted.value ? [
  ['folder', '文件访问', '可修改当前账号有权访问的文件，范围可超出已登记工程。'],
  ['terminal', '命令执行', '可自动运行命令，包括受授权的后台研发操作。'],
  ['globe', '执行环境', '命令可使用执行环境已有的文件和网络权限。'],
] as const : [
  ['folder', '工程文件', '可在已授权工程内写新文件，并按额度创建工单。'],
  ['terminal', '副本执行', '可在当前工程的副本运行命令。覆盖原件或超出范围仍需审批。'],
] as const);

onMounted(() => {
  dialog.value?.showModal();
  cancel.value?.focus({ preventScroll: true });
});
onBeforeUnmount(() => dialog.value?.close());
</script>

<template>
  <dialog ref="dialog" class="web-policy-confirm" :aria-labelledby="title" :aria-describedby="summary"
    @cancel.prevent="emit('cancel')">
    <h2 :id="title"><WebIcon name="warning" />{{ unrestricted ? '要开启全范围自动吗？' : '要开启工程内自动吗？' }}</h2>
    <p :id="summary">
      {{ unrestricted ? '助手可在工作台权限内自动操作。现有预算和执行环境授权继续生效。'
        : '助手可在当前工程的授权范围内自动处理部分操作。' }}
    </p>
    <ul>
      <li v-for="[icon, label, detail] in capabilities" :key="icon">
        <WebIcon :name="icon" />
        <div><strong>{{ label }}</strong><small>{{ detail }}</small></div>
      </li>
    </ul>
    <p class="policy-risk">
      {{ unrestricted ? '操作可能影响工程外的文件和数据。' : '在副本运行的命令仍拥有当前执行账号的权限。' }}
    </p>
    <footer>
      <button ref="cancel" type="button" autofocus @click="emit('cancel')">取消</button>
      <button type="button" class="policy-confirm-action" @click="emit('confirm')">
        <WebIcon name="warning" />{{ unrestricted ? '开启全范围自动' : '开启工程内自动' }}
      </button>
    </footer>
  </dialog>
</template>

<style scoped>
.web-policy-confirm {
  inset: 0;
  margin: auto;
  width: min(37rem, calc(100% - 2rem));
  max-width: none;
  max-height: calc(100% - 2rem);
  padding: clamp(1rem, 3.6vw, 1.65rem);
  border: 1px solid var(--line);
  border-radius: var(--dialog-radius);
  background: var(--surface);
  color: var(--ink);
  box-shadow: 0 18px 55px #0002;
  font-size: .9rem;
}
.web-policy-confirm h2 { display: flex; align-items: center; gap: .55rem; margin: 0 0 .6rem; font-size: 1.13rem; }
.web-policy-confirm h2 svg { color: var(--error); }
.web-policy-confirm p { margin: 0; color: var(--muted); }
.web-policy-confirm ul {
  margin: 1rem 0 .75rem;
  padding: 0 .9rem;
  list-style: none;
  background: var(--subtle);
  border-radius: var(--panel-radius);
}
.web-policy-confirm li { display: flex; align-items: flex-start; gap: .65rem; padding-block: .63rem; }
.web-policy-confirm li + li { border-top: 1px solid var(--line); }
.web-policy-confirm li svg { margin-top: .13rem; color: var(--muted); }
.web-policy-confirm li strong { font-weight: 630; }
.web-policy-confirm li small { display: block; margin-top: .13rem; font-size: .81rem; color: var(--muted); }
.web-policy-confirm p.policy-risk { color: var(--error); font-size: .85rem; }
.web-policy-confirm footer { display: flex; flex-wrap: wrap; justify-content: end; gap: .5rem; margin-top: 1.15rem; }
.web-policy-confirm footer button {
  display: inline-flex;
  align-items: center;
  gap: .35rem;
  padding: .4rem .98rem;
  border: 0;
  border-radius: var(--pill);
  background: var(--wash);
  color: var(--ink);
  font: inherit;
  font-size: .84rem;
}
.web-policy-confirm footer button:hover { background: var(--line); }
.web-policy-confirm footer .policy-confirm-action {
  background: color-mix(in srgb, var(--error) 9%, var(--surface));
  color: var(--error);
  font-weight: 610;
}
.web-policy-confirm footer .policy-confirm-action:hover { background: color-mix(in srgb, var(--error) 15%, var(--surface)); }
</style>
