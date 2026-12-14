export const commands = [
  { id: 'models', label: '配置模型' },
  { id: 'skills', label: '扩展 Skills' },
  { id: 'knowledge', label: '经验记忆' },
  { id: 'operator', label: '算子草稿工坊' },
  { id: 'overview', label: '工程与汇总指标' },
  { id: 'episodes', label: '深聊历史' },
  { id: 'settings', label: '工作区外观' },
  { id: 'diagnostics', label: '引擎诊断' },
  { id: 'eve', label: '切换到经典 EVE 工作台' },
] as const;

export type Command = typeof commands[number]['id'];

const localRequests: Record<string, Command> = {
  配置模型: 'models', 打开模型配置: 'models', 打开经验记忆: 'knowledge', 查看经验记忆: 'knowledge',
  查看引擎诊断: 'diagnostics', 打开引擎诊断: 'diagnostics', 打开扩展技能: 'skills',
};

export function localCommand(text: string) {
  const key = text.trim().replace(/[。！!]+$/, '');
  return Object.hasOwn(localRequests, key) ? localRequests[key] : undefined;
}
