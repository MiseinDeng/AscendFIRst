<script setup lang="ts">
import { computed } from 'vue';
import { shortEvidence, ticketLabel, type RunDiagnostic } from './ticket';

const props = defineProps<{ diagnostic: RunDiagnostic }>();
const emit = defineEmits<{ artifact: [key: string] }>();
const location = computed(() => {
  const problem = props.diagnostic;
  return [problem.failed_side === 'reference' ? '参考版本' : problem.failed_side === 'candidate' ? '候选版本' : '',
    problem.stage && `阶段 ${problem.stage}`, typeof problem.exit_code === 'number' && `退出码 ${problem.exit_code}`,
    problem.preparation && '依赖准备'].filter(Boolean).join(' · ');
});
const error = computed(() => shortEvidence(props.diagnostic.error));
const nextStep = computed(() => {
  const problem = props.diagnostic;
  if (problem.code === 'cleanup_unknown') return '目标资源保持隔离。等待同一资源确认清理后，再继续评测。';
  if (problem.preparation) return '先核对失败的依赖和来源。更改解释器、包清单或来源需要重新审批。';
  if (problem.failed_side === 'reference') return '先核对参考版本的失败证据，再考虑修改候选版本。';
  return shortEvidence(problem.next_step);
});
// The server's general-purpose instruction is addressed to the agent. Keep it
// verbatim in the disclosure and use a short instruction for the Web reader.
const webNextStep = computed(() => nextStep.value.startsWith('Inspect the failed stage with read_run ')
  ? '核对失败阶段的输出。修改评测配置前需重新确认授权。' : nextStep.value);
const hasDetails = computed(() => props.diagnostic.error.trim() !== error.value
  || props.diagnostic.next_step.trim() !== nextStep.value || !!props.diagnostic.preparation || !!props.diagnostic.artifacts?.length
  || !!props.diagnostic.report_excerpt);
</script>

<template>
  <section class="run-diagnostic" aria-label="评测诊断">
    <slot name="summary">
      <p><strong>{{ ticketLabel(diagnostic.code) }}</strong><span v-if="location"> · {{ location }}</span></p>
      <p v-if="error && error !== diagnostic.code">原因 {{ error }}</p>
    </slot>
    <p v-if="nextStep">下一步 {{ $slots.summary ? webNextStep : nextStep }}</p>
    <details v-if="hasDetails || $slots.summary">
      <summary>{{ $slots.summary ? '查看完整诊断' : '查看诊断详情' }}</summary>
      <p v-if="$slots.summary && location">{{ location }}</p>
      <template v-if="diagnostic.preparation">
        <p v-if="diagnostic.preparation.step || diagnostic.preparation.category">
          依赖准备 <code>{{ [diagnostic.preparation.step, diagnostic.preparation.category].filter(Boolean).join(' · ') }}</code>
        </p>
        <p v-if="diagnostic.preparation.packages?.length">安装包 <code>{{ diagnostic.preparation.packages.join('、') }}</code></p>
        <ul v-if="diagnostic.preparation.attempts?.length">
          <li v-for="(attempt, index) in diagnostic.preparation.attempts" :key="index">
            <code>{{ [attempt.source, attempt.step, attempt.category, attempt.status].filter(Boolean).join(' · ') }}</code>
          </li>
        </ul>
      </template>
      <template v-if="diagnostic.artifacts?.length">
        <p>相关工件</p>
        <ul><li v-for="artifact in diagnostic.artifacts" :key="artifact">
          <button class="artifact-link" type="button" @click="emit('artifact', artifact)"><code>{{ artifact }}</code></button>
        </li></ul>
      </template>
      <template v-if="diagnostic.report_excerpt"><p>阶段报告摘录</p><pre>{{ diagnostic.report_excerpt }}</pre></template>
      <pre v-if="$slots.summary ? diagnostic.error : diagnostic.error.trim() !== error">{{ diagnostic.error }}</pre>
      <p v-if="diagnostic.next_step.trim() !== ($slots.summary ? webNextStep : nextStep)">原始处理提示 {{ diagnostic.next_step }}</p>
    </details>
  </section>
</template>

<style scoped>
.run-diagnostic { min-width: 0; overflow-wrap: anywhere; display: grid; gap: 4px; padding: 8px; margin: 5px 0; background: var(--wash); border-radius: 6px; }
.run-diagnostic p, .run-diagnostic ul { margin: 0; }
.run-diagnostic ul { padding-inline-start: 17px; }
.run-diagnostic details p, .run-diagnostic details ul { margin-top: 4px; }
.run-diagnostic summary { cursor: pointer; }
.artifact-link { padding: 0; border: 0; background: transparent; color: var(--accent); text-decoration: underline;
  text-align: start; overflow-wrap: anywhere; }
.run-diagnostic pre { max-height: 12rem; margin: 4px 0; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
