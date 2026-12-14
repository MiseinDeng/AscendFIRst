<script setup lang="ts">
import { computed, reactive, watch } from 'vue';
import type { AcceptanceEdit, AcceptancePolicy, AcceptanceThreshold } from './proposals';

const props = defineProps<{
  policy: AcceptancePolicy;
  metric?: string;
  unit?: 'us' | 'ms' | null;
  direction?: 'min' | 'max';
  explicitUnresolved?: string[];
  disabled?: boolean;
}>();
const emit = defineEmits<{ edit: [value: AcceptanceEdit] }>();

interface ThresholdFields {
  improvement: string;
  improvementUnit: '%' | 'x';
  maximum: string;
  unit: 'us' | 'ms' | null;
  exclusive: boolean;
  scope: 'default' | 'aggregate' | 'case';
}

function fields(value: AcceptanceThreshold = {}): ThresholdFields {
  return {
    improvement: String(value.min_improvement_percent ?? ''),
    improvementUnit: '%',
    maximum: String(value.max_metric ?? ''),
    unit: props.unit ?? null,
    exclusive: value.max_metric_exclusive ?? false,
    scope: value.max_metric_per_case == null ? 'default' : value.max_metric_per_case ? 'case' : 'aggregate',
  };
}

const form = reactive({
  mode: props.policy.mode ?? 'research',
  regression: String(props.policy.max_regression_percent ?? ''),
  allCases: props.policy.all_cases ?? false,
  requiredCases: props.policy.required_cases?.join('\n') ?? '',
  focusCases: props.policy.focus_cases?.join('\n') ?? '',
  unresolved: props.explicitUnresolved?.join('\n') ?? '',
  primary: fields(props.policy),
  alternatives: (props.policy.any_of ?? []).map(fields),
});
const originalForm = JSON.stringify(form);
const groups = computed(() => [form.primary, ...form.alternatives]);
const canUseMultiplier = computed(() => props.direction === 'min' || props.direction === 'max');

function addAlternative() {
  if (form.alternatives.length === 0) form.alternatives.push(fields());
  form.alternatives.push(fields());
}

function optionalNumber(input: string, label: string, min: number, max: number): number | undefined {
  const value = input.trim();
  if (!value) return;
  const number = Number(value);
  if (!/^(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value) || !Number.isFinite(number) || number < min || number > max) {
    throw new Error(`${label}的范围是 ${min} 至 ${max}。`);
  }
  return number;
}

function makeThreshold(group: ThresholdFields, previous?: AcceptanceThreshold): AcceptanceThreshold {
  const multiplier = group.improvementUnit === 'x';
  const number = optionalNumber(group.improvement, '最低改善', multiplier ? 1 : 0,
    multiplier && props.direction === 'min' ? Number.MAX_VALUE : multiplier ? 2 : 100);
  const limit = optionalNumber(group.maximum, '指标上限', 0, Number.MAX_VALUE);
  const result: AcceptanceThreshold = {};
  if (number !== undefined) {
    result.min_improvement_percent = multiplier
      ? 100 * (props.direction === 'min' ? 1 - 1 / number : number - 1)
      : number;
  }
  if (limit !== undefined) {
    const inMetricUnit = group.unit === props.unit || !group.unit || !props.unit
      ? limit : group.unit === 'ms' ? limit * 1000 : limit / 1000;
    if (inMetricUnit > 1e15) throw new Error('指标上限超出了可用范围。');
    result.max_metric = inMetricUnit;
    if (group.exclusive || previous?.max_metric_exclusive !== undefined) result.max_metric_exclusive = group.exclusive;
    if (group.scope !== 'default') result.max_metric_per_case = group.scope === 'case';
  }
  return result;
}

function lines(input: string): string[] {
  return input.split('\n').map(line => line.trim()).filter(Boolean);
}

function caseNames(input: string, label: string): string[] {
  const names = lines(input);
  if (names.length > 256 || names.some(name => name.length > 120) || names.length !== new Set(names).size) {
    throw new Error(`${label}需要填写不同的用例名，每行一个，每个最多 120 字符，共最多 256 个。`);
  }
  return names;
}

const edit = computed<AcceptanceEdit>(() => {
  if (JSON.stringify(form) === originalForm) return {};
  try {
    const primary = makeThreshold(form.primary, props.policy);
    const alternatives = form.alternatives.map((group, index) => {
      const threshold = makeThreshold(group, props.policy.any_of?.[index]);
      if (Object.keys(threshold).length === 0) throw new Error(`请为择一条件 ${index + 1} 填写改善要求或指标上限。`);
      return threshold;
    });
    if (alternatives.length === 1) throw new Error('择一验收需要至少两组条件。');
    const regression = optionalNumber(form.regression, '最大回退', 0, 100);
    const quantitative = Object.keys(primary).length > 0 || alternatives.length > 0;
    if (form.mode === 'verification' && (quantitative || regression !== undefined)) {
      throw new Error('请清空性能门槛后选择仅验证。');
    }
    const focus = caseNames(form.focusCases, '重点用例');
    if (focus.length && !quantitative) throw new Error('请为重点用例设置改善要求或指标上限。');
    const policy = {
      ...props.policy,
      ...primary,
      mode: form.mode,
      all_cases: form.allCases,
      focus_cases: focus,
      required_cases: caseNames(form.requiredCases, '必测用例'),
    };
    if (primary.min_improvement_percent === undefined) delete policy.min_improvement_percent;
    if (primary.max_metric === undefined) delete policy.max_metric;
    if (primary.max_metric_exclusive === undefined) delete policy.max_metric_exclusive;
    if (primary.max_metric_per_case === undefined) delete policy.max_metric_per_case;
    const unresolved = lines(form.unresolved);
    if (unresolved.length > 32 || unresolved.some(line => line.length > 1000)) {
      throw new Error('待明确条件每行最多 1000 字符，共最多 32 项。');
    }
    if (unresolved.length) policy.unresolved = unresolved;
    else delete policy.unresolved;
    if (regression === undefined) delete policy.max_regression_percent;
    else policy.max_regression_percent = regression;
    if (alternatives.length) policy.any_of = alternatives;
    else delete policy.any_of;
    return { policy };
  } catch (error) {
    return { error: error instanceof Error ? error.message : '请核对验收条件。' };
  }
});
watch(edit, value => emit('edit', value));
</script>

<template>
  <fieldset class="acceptance-editor" :disabled="disabled">
    <legend>验收条件</legend>
    <p v-if="metric" class="acceptance-hint">评估指标 · <code>{{ metric }}</code></p>
    <label>
      验收模式
      <select v-model="form.mode" name="acceptance_mode">
        <option value="research">研究交付</option>
        <option value="performance">性能达标</option>
        <option value="verification">仅验证</option>
      </select>
    </label>
    <label class="acceptance-check">
      <input v-model="form.allCases" name="all_cases" type="checkbox">
      逐例验收全部用例
    </label>
    <div class="case-fields">
      <label>
        重点用例（每行一个）
        <textarea v-model="form.focusCases" name="focus_cases" rows="2"></textarea>
      </label>
      <label>
        必测用例（每行一个）
        <textarea v-model="form.requiredCases" name="required_cases" rows="2"></textarea>
      </label>
    </div>
    <label>
      最大回退（%）
      <input v-model="form.regression" name="max_regression_percent" inputmode="decimal">
    </label>
    <p v-if="form.alternatives.length" class="acceptance-hint">
      下列择一条件须满足至少一组，通用验收条件同时生效。
    </p>
    <fieldset v-for="(group, index) in groups" :key="index" class="threshold-fields">
      <legend>{{ index === 0 ? '通用验收条件' : `择一条件 ${index}` }}</legend>
      <div class="threshold-row">
        <label>
          最低改善{{ canUseMultiplier ? '' : '（%）' }}
          <input v-model="group.improvement" :name="`improvement_${index}`" inputmode="decimal">
        </label>
        <label v-if="canUseMultiplier">
          改善单位
          <select v-model="group.improvementUnit" :name="`improvement_unit_${index}`">
            <option value="%">%</option>
            <option value="x">倍</option>
          </select>
        </label>
      </div>
      <div class="threshold-row">
        <label>
          {{ unit ? '延迟上限' : '指标上限' }}
          <input v-model="group.maximum" :name="`max_metric_${index}`" inputmode="decimal">
        </label>
        <label v-if="unit">
          延迟单位
          <select v-model="group.unit" :name="`metric_unit_${index}`">
            <option value="us">微秒（µs）</option>
            <option value="ms">毫秒（ms）</option>
          </select>
        </label>
      </div>
      <template v-if="group.maximum.trim()">
        <label>
          上限应用范围
          <select v-model="group.scope" :name="`metric_scope_${index}`">
            <option value="default">沿用逐例验收设置</option>
            <option value="aggregate">整体</option>
            <option value="case">逐例</option>
          </select>
        </label>
        <label class="acceptance-check">
          <input v-model="group.exclusive" :name="`metric_exclusive_${index}`" type="checkbox">
          必须严格低于上限
        </label>
      </template>
      <button v-if="index > 0" class="text-button" type="button" @click="form.alternatives.splice(index - 1, 1)">
        移除此条件
      </button>
    </fieldset>
    <button v-if="form.alternatives.length < 16" class="text-button" type="button" @click="addAlternative">
      {{ form.alternatives.length ? '再加一组' : '添加择一条件' }}
    </button>
    <label v-if="explicitUnresolved?.length">
      尚需明确的条件（每行一项，处理后可移除）
      <textarea v-model="form.unresolved" name="unresolved" rows="2"></textarea>
    </label>
    <p v-if="edit.error" class="error" role="status">{{ edit.error }}</p>
  </fieldset>
</template>

<style scoped>
.acceptance-editor, .threshold-fields {
  display: grid;
  min-width: 0;
  gap: 6px;
  margin: 4px 0 0;
  padding: 6px 8px;
  border: 1px solid var(--line);
  border-radius: 5px;
}
legend { padding-inline: 4px; }
label { display: grid; gap: 2px; }
.acceptance-check { display: flex; align-items: baseline; gap: 5px; }
input:not([type='checkbox']), textarea, select {
  width: 100%;
  min-width: 0;
  padding: 3px 6px;
  border: 1px solid var(--line);
  border-radius: 5px;
  font: inherit;
  color: var(--ink);
  background: var(--paper);
}
textarea { resize: vertical; }
input[type='checkbox'] { accent-color: var(--accent); }
.case-fields, .threshold-row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.threshold-row { grid-template-columns: minmax(0, 1fr) minmax(8em, auto); }
.acceptance-hint { color: var(--muted); }
button { justify-self: start; }
</style>
