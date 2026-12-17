export const settingsPath = '/models';
export const protocols = { openai_compatible: 'OpenAI 兼容', anthropic: 'Anthropic Messages' } as const;
export const modelEffortLimit = 16;
const effortNames = { none: '关', minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '超高', max: '最高' } as const;
const openAIEfforts = Object.keys(effortNames);
const anthropicEfforts = ['low', 'medium', 'high', 'xhigh', 'max'];

export function effortLabel(value: string): string {
  return Object.hasOwn(effortNames, value) ? effortNames[value as keyof typeof effortNames] : value;
}

export function effortPresets(protocol?: keyof typeof protocols): readonly string[] {
  return protocol === 'anthropic' ? anthropicEfforts : openAIEfforts;
}

export function isReasoningEffort(value: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9._:-]{0,39}$/.test(value);
}

export function normalizeEfforts(options?: readonly string[], legacyDefault?: string | null): string[] {
  return [...new Set(options ?? (legacyDefault ? [legacyDefault] : []))];
}

export interface ModelProfile {
  id: string;
  model: string;
  protocol: keyof typeof protocols;
  base_url: string;
  name?: string;
  api_key_env?: string;
  api_key_configured?: boolean;
  timeout_seconds?: number;
  context_window?: number;
  max_tokens?: number;
  thinking_mode?: string;
  thinking_budget?: number;
  reasoning_efforts?: string[];
  reasoning_effort?: string | null;
  streaming?: boolean;
  default?: boolean;
}
