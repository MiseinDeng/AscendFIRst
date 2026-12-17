import { computed, ref, watch } from 'vue';
import type { Connection, SessionResponse, WorkspaceModelSelection } from '../../api/workspace';

const roles = ['main', 'planner', 'coder'] as const;
export type ModelRole = typeof roles[number];
export type RoleModels = Partial<Record<'planner' | 'coder', string>>;
export type ModelEfforts = Partial<Record<ModelRole, string>>;
type ModelChoices = Partial<Record<ModelRole, string>> & { efforts?: ModelEfforts };

const memory = new Map<string, ModelChoices>();
const keyFor = (workspace: string) => 'ascendfirst.composer-models.v1.' + workspace;

function readChoices(workspace: string): ModelChoices {
  const cached = memory.get(workspace);
  if (cached) return { ...cached };
  const choices: ModelChoices = {};
  try {
    const stored = JSON.parse(sessionStorage.getItem(keyFor(workspace)) ?? 'null') as ModelChoices | null;
    for (const role of roles) {
      const id = stored?.[role];
      if (typeof id !== 'string' || !id) continue;
      choices[role] = id;
      const level = stored?.efforts?.[role];
      if (typeof level === 'string' && level) (choices.efforts ??= {})[role] = level;
    }
  } catch { /* The same window can still use in-memory choices. */ }
  return choices;
}

function writeChoices(workspace: string, choices: ModelChoices) {
  memory.set(workspace, { ...choices });
  try {
    const key = keyFor(workspace);
    if (Object.keys(choices).length) sessionStorage.setItem(key, JSON.stringify(choices));
    else sessionStorage.removeItem(key);
  } catch { /* The session may disallow storage. */ }
}

export interface ModelOption {
  id: string;
  label: string;
  title: string;
  roles?: readonly ModelRole[];
  detail?: string;
  qualifier?: string;
  efforts?: string[];
  defaultEffort?: string;
  disabled?: boolean;
}

export function supportsModelRole(option: ModelOption, role: ModelRole) {
  return !option.roles || option.roles.includes(role);
}

export type SaveModelSelection = (role: ModelRole, id: string | null, effort?: string) => Promise<void>;

export function useComposerModels(props: {
  connection?: Connection;
  catalog?: SessionResponse['models'];
  modelSelection?: WorkspaceModelSelection;
  saveModelSelection?: SaveModelSelection;
}) {
  const workspace = computed(() => props.connection?.id);
  const choices = ref<ModelChoices>({});
  const storedSelection = computed(() => props.modelSelection ?? props.connection?.session?.model_selection);
  const managed = computed(() => storedSelection.value !== undefined);
  const selected = computed<ModelChoices>(() => {
    const value = storedSelection.value;
    return value ? { main: value.model_id, ...value.role_models, efforts: value.model_efforts } : choices.value;
  });
  const options = computed<ModelOption[]>(() => (props.catalog ?? []).filter(item =>
    item.executor !== 'codex-cli' || managed.value,
  ).map(item => {
    const label = item.name || item.model || item.id;
    const title = item.name && item.model && item.name !== item.model ? item.name : label;
    const detail = [item.provider_name, item.model && title !== item.model ? item.model : '', item.default ? '工作区默认' : ''];
    const duplicates = props.catalog?.filter(other => other.id !== item.id && (other.name || other.model || other.id) === label);
    let qualifier: string | undefined;
    if (duplicates?.length) {
      qualifier = item.provider_name && !duplicates.some(other => item.provider_name === other.provider_name)
        ? item.provider_name : item.id;
      detail.push(item.id);
    }
    const codex = item.executor === 'codex-cli';
    const availableRoles = codex ? item.roles?.filter(role => role !== 'main') ?? [] : item.roles;
    const efforts = codex ? [] : item.reasoning_efforts ?? [];
    const defaultEffort = !codex && (efforts.length || item.protocol !== 'anthropic')
      ? item.reasoning_effort || undefined : undefined;
    return { id: item.id, label, title, roles: availableRoles, qualifier, efforts, defaultEffort, detail: detail.filter(Boolean).join(' · ') };
  }));
  const workspaceDefault = computed(() => forRole('main', props.catalog?.find(item => item.default)?.id));
  const mainOverride = computed(() => forRole('main', selected.value.main)?.id);
  const active = computed(() => forRole('main', mainOverride.value) ?? workspaceDefault.value);

  function forRole(role: ModelRole, id?: string) {
    return id ? options.value.find(item => item.id === id && supportsModelRole(item, role)) : undefined;
  }

  const roleModels = computed<RoleModels>(() => {
    const { planner, coder } = selected.value;
    return { ...(forRole('planner', planner) ? { planner } : {}), ...(forRole('coder', coder) ? { coder } : {}) };
  });
  const modelEfforts = computed(() => {
    const valid: ModelEfforts = {};
    for (const role of roles) {
      const level = selected.value.efforts?.[role];
      const model = forRole(role, selected.value[role]);
      if (level && model?.efforts?.includes(level)) valid[role] = level;
    }
    return valid;
  });
  const submission = computed<WorkspaceModelSelection>(() => managed.value ? {} : {
    model_id: active.value?.id,
    role_models: roleModels.value,
    model_efforts: modelEfforts.value,
  });

  function update(id: string, next: ModelChoices) {
    choices.value = next;
    writeChoices(id, next);
  }

  watch(workspace, id => { choices.value = id ? readChoices(id) : {}; }, { immediate: true, flush: 'sync' });
  watch([workspace, options], ([id]) => {
    if (!id || props.catalog === undefined || managed.value) return;
    const next = { ...choices.value };
    for (const role of roles) if (!forRole(role, next[role])) delete next[role];
    const valid = modelEfforts.value;
    if (Object.keys(valid).length) next.efforts = valid;
    else delete next.efforts;
    if (JSON.stringify(next) !== JSON.stringify(choices.value)) update(id, next);
  }, { immediate: true });

  async function selectRole(role: ModelRole, id: string, effort?: string) {
    const current = workspace.value;
    if (!current) throw new Error('工作区尚未连接。');
    const option = forRole(role, id);
    if (effort && !option?.efforts?.includes(effort))
      throw new Error('该模型已不支持这个推理强度，请重新选择。');
    if ((id || role === 'main' && !managed.value) && !option)
      throw new Error('该模型已不可用。');
    if (managed.value) {
      if (!props.saveModelSelection) throw new Error('暂时无法保存工作区模型选择。');
      await props.saveModelSelection(role, id || null, effort);
      return;
    }
    const next = { ...choices.value };
    const levels = { ...next.efforts };
    if (effort) levels[role] = effort;
    else delete levels[role];
    if (Object.keys(levels).length) next.efforts = levels;
    else delete next.efforts;
    if (id) next[role] = id;
    else delete next[role];
    update(current, next);
  }

  function select(id: string) {
    return selectRole('main', id);
  }

  return { active, options, select, roleModels, modelEfforts, selectRole, managed, mainOverride, workspaceDefault, submission };
}
