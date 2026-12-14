export const families = {
  elementwise_binary: ['逐元素二元操作', 'add', 'sub', 'mul', 'fused_silu_add'],
  tailed_reduction: ['带尾块的逐行归约', 'row_sum', 'row_max', 'row_mean'],
  row_softmax: ['逐行 Softmax', 'softmax', 'log_softmax'],
  rms_norm: ['RMSNorm', 'rms_norm'],
  layer_norm: ['LayerNorm', 'layer_norm'],
  matmul: ['矩阵乘法', 'matmul', 'matmul_bias'],
  custom_op: ['自定义算子', 'custom'],
} as const;

export const architectures = { '910C': 'dav-2201', '910B': 'dav-c220', '950PR': 'dav-3510', '310P': 'ascend310p' } as const;
export const draftLabels = { reviewable: '待确认', confirmed: '已确认', submitted: '已提交' };
export interface DraftSummary {
  draft_id: string;
  draft_digest: string;
  status: keyof typeof draftLabels;
  operator_id: string;
}
export interface OperatorDraft extends DraftSummary {
  spec: { operator_id: string; implementation_kind?: string };
  contract: object;
  files: Record<string, string>;
  project?: { id: string; title?: string; status?: string };
}

export const digestPattern = /^[a-f\d]{64}$/i;
export function draftPath(id: string) {
  if (!/^draft-[a-f\d]{64}$/.test(id)) throw new Error('算子草稿编号无效。');
  return `/operator-drafts/${id}`;
}

export function readJson(value: FormDataEntryValue | null, label: string, array = true) {
  try {
    const data: unknown = JSON.parse(String(value));
    const object = (item: unknown) => item !== null && typeof item === 'object' && !Array.isArray(item);
    if (array ? Array.isArray(data) && data.every(object) : object(data)) return data;
  } catch { /* Report the field by name. */ }
  throw new Error(`${label}需要有效的 JSON ${array ? '对象数组' : '对象'}。`);
}
