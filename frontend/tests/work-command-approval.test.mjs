import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { h } = require('vue');
const { renderToString } = require('vue/server-renderer');
const ts = require('typescript');

function load(path, imports = {}) {
  const url = new URL('../src/' + path, import.meta.url);
  const source = readFileSync(url, 'utf8');
  const script = path.endsWith('.vue') ? compileScript(parse(source, { filename: url.pathname }).descriptor, {
    id: path, inlineTemplate: true,
  }).content : source;
  const { outputText } = ts.transpileModule(script, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(name => imports[name] ?? require(name), exports);
  return exports;
}

const ids = load('api/ids.ts');
const ticket = load('features/evidence/ticket.ts');
const approval = load('features/chat/approval.ts', {
  '../../api/ids': ids, '../evidence/ticket': ticket, './webScope': load('features/chat/webScope.ts'),
});
const receipt = load('features/chat/WebReceipt.vue', {
  '../../api/ids': ids, './approval': approval, './activity': { taskLink: () => '' },
});
const empty = { __esModule: true, default: () => null };
const { default: ProposalCard } = load('features/chat/ProposalCard.vue', {
  '../../api/ids': ids, '../evidence/ticket': ticket, './approval': approval, './WebReceipt.vue': receipt,
  '../../app/WebIcon.vue': empty, './ChatFileChange.vue': empty, './revealInFeed': {},
  '../../api/workspace': { request: () => assert.fail('Rendering must not make a request') },
});

const command = {
  id: 'a'.repeat(32), digest: 'd'.repeat(64), kind: 'run_command', status: 'pending',
  arguments: {
    command: 'python verify.py --device 0', timeout: 15.5, workspace: 'fresh',
    work: { ticket_id: 'b'.repeat(32), work_id: 'c'.repeat(32) },
  },
};
const ssh = { type: 'ssh', target_id: 'registered-ssh', name: '验证设备', launcher: false };
const environmentCommand = { ...command, execution_target: ssh, subject: '在工单绑定环境中执行命令 · 需要确认设备状态' };
const render = item => renderToString(h(ProposalCard, { web: true, expanded: true, approval: item }));

test('work command approval exposes the configured environment and the scope of its permissions', async () => {
  const html = await render(environmentCommand);

  assert.match(html, /在工单环境中运行命令/);
  assert.match(html, /执行环境<\/dt><dd>SSH · 验证设备<\/dd>/);
  assert.match(html, /申请理由<\/dt><dd>需要确认设备状态<\/dd>/);
  assert.doesNotMatch(html, /在工单绑定环境中执行命令/);
  assert.match(html, /目标环境账户的权限/);
  assert.match(html, /读写工作目录之外的文件、使用设备或访问网络/);
  assert.match(html, /SSH 会将委托草稿的临时副本传到目标机/);
  assert.match(html, /运行时限<\/dt><dd>15\.5 秒<\/dd>/);
  assert.match(html, /<code>python verify\.py --device 0<\/code>/);
  assert.doesNotMatch(html, /运行工作台的电脑上执行|沙箱|环境启动器/);
});

test('launcher approvals show the environment ID when unnamed and explain launcher permissions', async () => {
  const html = await render({ ...command, execution_target: {
    type: 'custom', target_id: 'registered-launcher', launcher: true,
  } });

  assert.match(html, /执行环境<\/dt><dd>自定义执行器 · registered-launcher<\/dd>/);
  assert.match(html, /启动方式<\/dt><dd>环境启动器<\/dd>/);
  assert.match(html, /实际权限还取决于启动器配置/);
  assert.match(html, /可能直接在运行工作台的电脑上执行/);
  assert.doesNotMatch(html, /沙箱|隔离/);
});

test('unnamed inline targets hide placeholder IDs and empty reasons', async () => {
  const html = await render({ ...environmentCommand, subject: '在工单绑定环境中执行命令',
    execution_target: { type: 'local', target_id: 'local', launcher: true } });
  assert.match(html, /执行环境<\/dt><dd>本地设备<\/dd>/);
  assert.match(html, /可能直接在运行工作台的电脑上执行/);
  assert.doesNotMatch(html, / · local|申请理由/);

  const inline = await render({ ...environmentCommand, execution_target: { type: 'custom', target_id: 'ticket', launcher: true } });
  assert.match(inline, /执行环境<\/dt><dd>自定义执行器<\/dd>/);
  assert.doesNotMatch(inline, / · ticket/);
});

test('work command receipts retain the environment and accept a receipt-only location', async () => {
  const completed = { ...command, subject: environmentCommand.subject, status: 'succeeded',
    receipt: { execution_location: 'ticket_environment', exit_code: 0 } };
  const local = { type: 'local', target_id: 'local-device', name: '测试设备', launcher: false };
  assert.match(await render({ ...completed, execution_target: local }), /执行环境<\/dt><dd>本地设备 · 测试设备<\/dd>/);

  const html = await render(completed);
  assert.match(html, /执行环境<\/dt><dd>工单绑定环境<\/dd>/);
  assert.match(html, /申请理由<\/dt><dd>需要确认设备状态<\/dd>/);
  assert.match(html, /退出码<\/dt><dd>0<\/dd>/);
  assert.doesNotMatch(html, /委托草稿副本/);
});

test('work commands with unknown cleanup require job verification even after cancellation', async () => {
  const html = await render({ ...environmentCommand, status: 'unknown',
    receipt: { cancelled: true, cleanup: { status: 'unknown' } } });
  assert.match(html, />清理状态未知<\/span>/);
  assert.match(html, /操作员可核对目标环境的作业与清理情况，确认后再重试/);
  assert.doesNotMatch(html, /已中止|已取消|已执行/);
});

test('released cleanup shows the operator finding without converting unknown execution to success', async () => {
  const labels = { completed: '作业已完成', failed: '作业失败', cancelled: '作业已取消', not_submitted: '作业未提交' };
  for (const [terminal_status, label] of Object.entries(labels)) {
    const html = await render({ ...environmentCommand, status: 'unknown',
      receipt: { timed_out: true, cleanup: { status: 'released', terminal_status } } });
    assert.ok(html.includes('>人工核实 · ' + label + '</span>'));
    assert.match(html, /工作台已允许再次使用该资源。工作台当时未能确认命令执行结果/);
    assert.doesNotMatch(html, /已执行|运行超时|执行成功/);
  }
});

test('existing work and ordinary command approvals retain their local execution descriptions', async () => {
  const work = await render(command);
  assert.match(work, /执行位置<\/dt><dd>本机<\/dd>/);
  assert.match(work, /委托草稿副本/);
  assert.match(work, /本机账户权限/);

  const ordinary = await render({ ...command, arguments: { command: 'echo local', workspace: 'fresh' } });
  assert.match(ordinary, /执行位置<\/dt><dd>本机<\/dd>/);
  assert.match(ordinary, /全新工程副本/);
});
