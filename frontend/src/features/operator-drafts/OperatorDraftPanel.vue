<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { messageFor, request, type Connection } from '../../api/workspace';
import { architectures, digestPattern, draftLabels, draftPath, families, readJson, type DraftSummary, type OperatorDraft } from './spec';

const props = defineProps<{ connection?: Connection }>();
const emit = defineEmits<{ bind: [project: { id: string; title?: string }] }>();
const family = ref<keyof typeof families>('elementwise_binary');
const operation = ref('add');
const invocation = ref('direct_torch');
const chip = ref<keyof typeof architectures | ''>('');
const arch = ref('');
const reference = ref('curated_template');
const reviewer = ref('');
const custom = computed(() => family.value === 'custom_op');
const catlass = computed(() => invocation.value === 'catlass_torch');
const supplied = computed(() => custom.value || reference.value === 'user_supplied');
const drafts = ref<DraftSummary[]>([]);
const current = ref<OperatorDraft>();
const busy = ref(false);
const error = ref('');

watch(family, () => {
  operation.value = families[family.value][1];
  if (family.value !== 'matmul' && !custom.value && catlass.value) invocation.value = 'direct_torch';
});
watch(chip, value => { arch.value = value ? architectures[value] : ''; });

async function run(action: (connection: Connection) => Promise<void>) {
  if (busy.value) return;
  const connection = props.connection;
  if (!connection) { error.value = '工作台尚未连接。'; return; }
  busy.value = true;
  error.value = '';
  try { await action(connection); }
  catch (cause) { error.value = messageFor(cause); }
  finally { busy.value = false; }
}

async function refresh(connection: Connection) {
  drafts.value = (await request<{ drafts: DraftSummary[] }>('/operator-drafts', connection)).drafts;
}

function showDraft(draft: OperatorDraft) {
  if (!digestPattern.test(draft.draft_digest) || !draft.draft_id.endsWith(draft.draft_digest.toLowerCase())) {
    throw new Error('草稿编号与摘要不一致，请重新加载。');
  }
  current.value = draft;
}

function preview(event: Event) {
  const data = new FormData(event.currentTarget as HTMLFormElement);
  void run(async connection => {
    const body = {
      op_name: String(data.get('op_name')).trim(), family: family.value, operation: operation.value,
      dtypes: data.getAll('dtype'), invocation_kind: invocation.value.startsWith('aclnn') ? 'aclnn_registry' : 'direct',
      framework: invocation.value === 'aclnn_host' ? 'aclnn_host' : 'torch_npu',
      implementation_kind: catlass.value ? 'catlass' : 'ascend_c',
      target: { chip: chip.value, npu_arch: arch.value.trim(), cann_version: String(data.get('cann')).trim() },
      ...(custom.value ? {} : { workload_profile: data.get('workload') }),
      ...(supplied.value ? { reference_origin: 'user_supplied', reference_code: data.get('reference_code') } : {}),
    };
    if (!body.dtypes.length) throw new Error('请至少选择一种数据类型。');
    const extra: Record<string, unknown> = {};
    if (custom.value) {
      extra.semantics = String(data.get('semantics')).trim();
      extra.inputs = readJson(data.get('inputs'), '输入张量');
      extra.case_specs = readJson(data.get('cases'), '用例');
    }
    for (const [name, label] of [['outputs', '输出张量'], ['scalar_params', '固定标量参数'], ['tolerances', '精度容差']]) {
      const value = data.get(name);
      if (typeof value === 'string' && value.trim()) extra[name] = readJson(value, label, name !== 'tolerances');
    }
    showDraft(await request('/operator-drafts', connection, { ...body, ...extra }, { timeout: 45000 }));
    await refresh(connection);
  });
}

function load(id: string) {
  void run(async connection => { showDraft(await request(draftPath(id), connection)); });
}

function advance(action: 'confirm' | 'submit') {
  const draft = current.value;
  if (!draft || draft.status !== (action === 'confirm' ? 'reviewable' : 'confirmed')) return;
  void run(async connection => {
    const actor = reviewer.value.trim();
    if (action === 'confirm' && (!actor || !digestPattern.test(draft.draft_digest))) throw new Error('请核对草稿摘要并填写审核人。');
    const updated = await request<OperatorDraft>(`${draftPath(draft.draft_id)}/${action}`, connection,
      action === 'confirm' ? { draft_digest: draft.draft_digest, reviewer: actor } : {}, { timeout: 45000 });
    if (updated.draft_id !== draft.draft_id || updated.draft_digest !== draft.draft_digest) throw new Error('草稿身份发生变化，请重新加载。');
    showDraft(updated);
    if (action === 'submit' && updated.status === 'submitted' && updated.project) emit('bind', updated.project);
    else await refresh(connection);
  });
}

watch(() => props.connection, connection => { if (connection) void run(refresh); }, { immediate: true });
</script>

<template>
  <div class="operator-workshop" :aria-busy="busy">
    <label v-if="drafts.length">已保存草稿
      <select :value="current?.draft_id ?? ''" :disabled="busy" @change="load(($event.target as HTMLSelectElement).value)">
        <option value="" disabled>选择草稿</option>
        <option v-for="item in drafts" :key="item.draft_id" :value="item.draft_id">{{ item.operator_id }} · {{ draftLabels[item.status] }}</option>
      </select>
    </label>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <section v-if="current" :key="current.draft_id" class="draft-preview" aria-label="草稿预览">
      <h3>{{ current.spec.operator_id }} · {{ draftLabels[current.status] }}</h3>
      <p>草稿 SHA-256 <code>{{ current.draft_digest }}</code></p>
      <details><summary>查看算子契约</summary><pre>{{ JSON.stringify(current.contract, null, 2) }}</pre></details>
      <details><summary>查看生成文件（{{ Object.keys(current.files).length }}）</summary>
        <details v-for="(text, path) in current.files" :key="path"><summary>{{ path }}</summary><pre>{{ text }}</pre></details>
      </details>
      <div class="panel-actions">
        <template v-if="current.status === 'reviewable'">
          <label>审核人 <input v-model="reviewer" maxlength="120" autocomplete="off"></label>
          <button type="button" class="secondary" :disabled="busy || !reviewer.trim()" @click="advance('confirm')">确认草稿</button>
        </template>
        <button v-else-if="current.status === 'confirmed'" type="button" class="secondary" :disabled="busy" @click="advance('submit')">提交并绑定工程</button>
        <button v-else-if="current.project" type="button" class="secondary" :disabled="busy" @click="emit('bind', current.project)">绑定已登记工程</button>
      </div>
    </section>
    <details :open="!current">
      <summary>新建算子规格</summary>
      <form @submit.prevent="preview">
        <fieldset :disabled="busy" class="draft-fields">
          <label>算子名称 <input name="op_name" required pattern="[A-Za-z_][A-Za-z0-9_\-]{0,62}" autocomplete="off"></label>
          <label>算子族 <select v-model="family"><option v-for="(items, key) in families" :key="key" :value="key">{{ items[0] }}</option></select></label>
          <label v-if="!custom">运算 <select v-model="operation"><option v-for="item in families[family].slice(1)" :key="item">{{ item }}</option></select></label>
          <label>调用形态 <select v-model="invocation">
            <option value="direct_torch">Ascend C 直调（Torch NPU）</option>
            <option value="catlass_torch" :disabled="!custom && family !== 'matmul'">CATLASS 直调（Torch NPU）</option>
            <option value="aclnn_torch">ACLNN 注册（Torch NPU）</option><option value="aclnn_host">ACLNN 注册（Host 离线计划）</option>
          </select></label>
          <fieldset class="draft-wide draft-dtypes"><legend>数据类型</legend>
            <label v-for="dtype in ['fp32', 'fp16', 'bf16']" :key="dtype"><input type="checkbox" name="dtype" :value="dtype" :checked="dtype === 'fp32'"> {{ dtype }}</label>
          </fieldset>
          <label>目标芯片 <select v-model="chip" required><option value="" disabled>选择芯片</option><option v-for="(_, name) in architectures" :key="name">{{ name }}</option></select></label>
          <label>NPU 架构 <input v-model="arch" required spellcheck="false"></label>
          <label>CANN 版本 <input name="cann" required spellcheck="false"></label>
          <label v-if="!custom">负载方案 <select name="workload"><option value="standard">标准</option><option value="benchmark">基准测试</option></select></label>
          <label v-if="!custom">参考实现 <select v-model="reference"><option value="curated_template">内置公式</option><option value="user_supplied">自定义 reference.py</option></select></label>
          <label v-if="supplied" class="draft-wide">reference.py <textarea name="reference_code" required spellcheck="false" rows="4"></textarea></label>
          <template v-if="custom">
            <label class="draft-wide">算子语义 <textarea name="semantics" required rows="2"></textarea></label>
            <label class="draft-wide">输入张量（JSON） <textarea name="inputs" required rows="2" placeholder='[{"name":"x","rank":2}]'></textarea></label>
            <label class="draft-wide">用例（JSON） <textarea name="cases" required rows="2" placeholder='[{"input_shapes":[[2,3]],"output_shape":[2,3],"dtype":"fp32","seed":7}]'></textarea></label>
            <details class="draft-wide"><summary>输出张量、标量与容差</summary>
              <label>输出张量（JSON） <textarea name="outputs" rows="2"></textarea></label>
              <label>固定标量参数（JSON） <textarea name="scalar_params" rows="2"></textarea></label>
              <label>精度容差（JSON） <textarea name="tolerances" rows="2"></textarea></label>
            </details>
          </template>
          <div class="draft-wide panel-actions"><button class="secondary" type="submit">生成草稿预览</button></div>
        </fieldset>
      </form>
    </details>
  </div>
</template>

<style scoped>
.operator-workshop, .draft-preview { display: grid; gap: 12px; }
.operator-workshop label { display: grid; gap: 3px; }
.draft-preview { padding: 12px; border: 1px solid var(--line); border-radius: 10px; }
.draft-preview h3, .draft-preview p { margin: 0; }
.draft-preview code { overflow-wrap: anywhere; }
.draft-fields { border: 0; padding: 10px 0; display: grid; gap: 12px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.draft-wide { grid-column: 1 / -1; }
.draft-dtypes { display: flex; flex-wrap: wrap; gap: 14px; border: 1px solid var(--line); }
.draft-dtypes label { display: flex; align-items: center; }
.operator-workshop :is(input:not([type="checkbox"]), textarea, select) { max-width: 100%; min-width: 0; padding: 5px; background: var(--surface); color: var(--ink); border: 1px solid var(--line); border-radius: 6px; font: inherit; }
</style>
