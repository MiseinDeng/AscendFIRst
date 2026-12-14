const modes: Record<string, string> = {
  local: '本地执行', remote: '远端执行', invalid_config: '配置有误',
};

const channels: Record<string, string> = {
  local: '本机', ssh_exec: 'SSH 密钥', ssh_password: 'SSH 密码', loopback_worker: '回环工作节点',
  https_proxy_worker: 'HTTPS 代理节点', jupyter_worker: 'Jupyter 工作节点', manual_bundle: '手动归档交接',
};

export function executionModeLabel(mode?: string) {
  return mode && Object.hasOwn(modes, mode) ? modes[mode] : '未知';
}

export function executionChannelLabel(channel?: string) {
  return channel && Object.hasOwn(channels, channel) ? channels[channel] : '未知';
}

export interface ExecutionEnvironmentSummary {
  transport?: string | null;
  alias?: string;
  endpoint?: string;
  remote_port?: number;
  remote_work_root?: string;
  remote_env?: string | string[];
  remote_python?: string;
  known_hosts?: string;
  device_ordinal?: number;
  visible_devices?: string | number[];
  token_env?: string;
  jupyter_token_env?: string;
  proxy_auth_env?: string;
}

export interface EnvironmentProbe {
  status: string;
  message?: string;
  summary?: {
    system?: string;
    machine?: string;
    python_version?: string;
    tools?: Record<string, boolean>;
    cann_env_present?: boolean;
    devices?: string[];
    cann_candidate_count?: number;
    python_count?: number;
  };
}

export interface ExecutionEnvironmentData {
  mode?: string | null;
  before_mode?: string;
  after_mode?: string;
  summary?: ExecutionEnvironmentSummary;
  token_env_presence?: Record<string, boolean>;
  run_probe?: boolean;
  probe?: EnvironmentProbe | null;
  next_steps?: string[];
  open_tunnel_command?: string;
  unresolved?: string[];
}
