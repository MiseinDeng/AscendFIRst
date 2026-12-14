export const settingsPath = '/models';
export const protocols = { openai_compatible: 'OpenAI 兼容', anthropic: 'Anthropic Messages' } as const;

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
  reasoning_effort?: string;
  streaming?: boolean;
  default?: boolean;
}
