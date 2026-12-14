// Run with: node --test tests/test_web_work_brief.mjs
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url));
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { createSSRApp } = requireFrontend('vue');
const { renderToString } = requireFrontend('@vue/server-renderer');
const ts = requireFrontend('typescript');
const source = new URL('../frontend/src/features/', import.meta.url);
const id = 'a'.repeat(32);
const otherId = 'b'.repeat(32);
const suspendedId = 'c'.repeat(32);
const archive = { id: 'd'.repeat(32), run_id: 'e'.repeat(32), digest: 'f'.repeat(64), status: 'met' };
const waiting = { id, status: 'queued', title: '首次调优', attention_count: 0,
  ticket_briefing: { wait_reason: 'no_new_evidence', last_delivery: archive } };
const blocked = { id: otherId, status: 'blocked', title: '等待可用设备', attention_count: 0 };
const pending = { id: suspendedId, status: 'paused', title: '调整验收条款', attention_count: 1 };

function load(content, imports) {
  const { outputText } = ts.transpileModule(content, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(name => {
    if (name in imports) return imports[name];
    if (name === 'vue') return requireFrontend(name);
    throw new Error('Unexpected import: ' + name);
  }, exports);
  return exports;
}

const ids = { isWorkspaceId: value => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value) };
const workspace = { request: () => assert.fail('Rendering a brief must not fetch anything.') };
const activity = load(readFileSync(new URL('chat/activity.ts', source), 'utf-8'), {
  '../../api/ids': ids, '../../api/workspace': workspace, '../../platform/desktop': { desktop: { path: () => '/' } },
});
const { webFeed } = load(readFileSync(new URL('chat/webFeed.ts', source), 'utf-8'), { '../../api/ids': ids });
const webScope = load(readFileSync(new URL('chat/webScope.ts', source), 'utf-8'), {});
const approval = load(readFileSync(new URL('chat/approval.ts', source), 'utf-8'), { './webScope': webScope });

function component(file, imports) {
  const { descriptor, errors } = parse(readFileSync(new URL(file, source), 'utf-8'), { filename: file });
  assert.deepEqual(errors, []);
  return load(compileScript(descriptor, { id: file, inlineTemplate: true }).content, imports).default;
}

function render(file, props, imports) {
  return renderToString(createSSRApp(component(file, imports), props));
}

test('a workspace request for more budget only marks its own ticket', async () => {
  const client = load(readFileSync(new URL('chat/activity.ts', source), 'utf-8'), {
    '../../api/ids': ids, '../../platform/desktop': { desktop: {} },
    '../../api/workspace': { request: async path => path === '/tickets' ? { tickets: [waiting, blocked] }
      : { approvals: [{ id: suspendedId, status: 'pending', kind: 'workspace',
          arguments: { operation: 'extend_budget', params: { ticket_id: otherId } } }] } },
  });
  const { tasks } = await client.getActivity({});
  assert.deepEqual(tasks.map(item => item.attention_count), [0, 1]);
});

test('briefs show frozen results without treating archived acceptance as current or waiting as pending', () => {
  assert.equal(activity.webTaskListStatus(waiting), '等待新证据 · 有历史交付');
  assert.equal(activity.webTaskListStatus(blocked), '已阻塞');
  assert.equal(activity.webTaskListStatus(pending), '已暂停 · 待审批');
  assert.equal(activity.webTaskListStatus({ ...waiting, status: 'delivered' }), '已交付');
  assert.equal(activity.webTaskDeliveryHint({ ...waiting, ticket_briefing: {
    last_delivery: archive, assessment_status: 'unmet',
  } }), '有交付');
});

test('the Web work list renders progress, archive availability and explicit pending approval in existing links', async () => {
  const placeholder = { default: { render: () => null } };
  const html = await render('tasks/WorkPanel.vue', {
    tasks: [waiting, blocked, pending], pending: [], loading: false, visible: true, revision: 0,
    projectNames: {}, fromList: false,
  }, {
    '../chat/activity': activity, '../chat/approval': {}, '../../app/WebIcon.vue': placeholder,
    '../evidence/EvidenceView.vue': placeholder,
  });
  assert.match(html, /等待新证据 · 有历史交付/);
  assert.match(html, /已暂停 · 待审批/);
  assert.match(html, />已阻塞<\/span>/);
  assert.doesNotMatch(html, /已达标|缺少证据/);
  assert.equal([...html.matchAll(/<a /g)].length, 3);
});

test('the Web handoff has one detail link with a short result hint and no download button', async () => {
  const html = await render('chat/TicketHandoff.vue', {
    ticketId: id, messageId: 1, turnId: 2, text: '已提交后台工作', task: waiting, web: true,
  }, {
    './activity': activity, '../../api/ids': ids, '../../api/workspace': workspace,
    '../evidence/download': { sha256Pattern: /^[0-9a-f]{64}$/ }, '../evidence/ticket': { shortEvidence: value => value,
      ticketStopReason: value => value ?? '', assessmentLabels: { met: '已达标' } },
  });
  assert.match(html, /handoff-stage">等待新证据<\/span>/);
  assert.match(html, /handoff-delivery"> · 有交付<\/span>/);
  assert.equal([...html.matchAll(/<a /g)].length, 1);
  assert.doesNotMatch(html, /<button|已达标/);
});

test('a late persisted receipt appears at the end of its original turn exactly once', () => {
  const old = { id, kind: 'run_command', status: 'unknown' };
  const rows = [
    { id: 11, turn_id: 1, role: 'user', content: '旧请求' },
    { id: 12, turn_id: 1, role: 'assistant', content: '旧回复' },
    { id: 13, turn_id: 2, role: 'user', content: '你好' },
    { id: 14, turn_id: 2, role: 'assistant', content: '你好，有什么可以帮你？' },
    { id: 15, turn_id: 1, role: 'approval', content: { ...old, status: 'pending' } },
    { id: 16, turn_id: 1, role: 'approval', content: old },
  ];
  const feed = webFeed(rows, [old], new Map([[id, 2]]), turn => turn === 2);
  assert.deepEqual(feed.map(row => row.id), [11, 12, id, 13, 'tools-2', 14]);
  assert.equal(feed[2].content.status, 'unknown');
});

test('approvals stay in workspace operations until the original user message is loaded', () => {
  const recorded = { id, kind: 'run_command', status: 'unknown' };
  const pending = { id: otherId, kind: 'workspace', status: 'pending' };
  const unlinked = { id: suspendedId, kind: 'workspace', status: 'pending' };
  const rows = [
    { id: 12, turn_id: 1, role: 'assistant', content: '原回复' },
    { id: 13, turn_id: 2, role: 'user', content: '新请求' },
    { id: 14, turn_id: 2, role: 'assistant', content: '新回复' },
    { id: 15, turn_id: 1, role: 'approval', content: recorded },
  ];
  const origin = new Map([[otherId, 1]]);
  const current = webFeed(rows, [pending, unlinked], origin, () => false);
  assert.deepEqual(current.map(row => row.id), [12, 13, 14, 'workspace-operations', id, otherId, suspendedId]);

  const older = { id: 11, turn_id: 1, role: 'user', content: '原请求' };
  const paged = webFeed([older, ...rows], [pending, unlinked], origin, () => false);
  assert.deepEqual(paged.map(row => row.id), [11, 12, id, otherId, 13, 14, 'workspace-operations', suspendedId]);
});

test('only an explicit recorded default workspace changes the historical scope label', () => {
  const row = { role: 'user', meta: { workspace: { active_project_id: null } } };
  const getName = () => '工程';
  assert.deepEqual(webScope.webRecordedScope(row, getName), { key: 'unbound', label: '当时未选工程' });
  assert.equal(webScope.webRecordedScope({ role: 'user' }, getName), undefined);
  row.meta.workspace.default_workspace = true;
  assert.deepEqual(webScope.webRecordedScope(row, getName), { key: 'default', label: '默认工作区' });
  row.meta.workspace.active_project_id = id;
  assert.deepEqual(webScope.webRecordedScope(row, getName), { key: 'project:' + id, label: '工程' });
  assert.match(webScope.defaultWorkspaceTitle('D:\\Workspace\\default'), /文件保存在默认工作区.*\nD:\\Workspace\\default/);
});

test('the Web approval summary and receipt distinguish a missing temporary copy from an unknown result', async () => {
  const receipt = component('chat/WebReceipt.vue', { '../../api/ids': ids, './activity': activity, './approval': approval });
  const imports = { '../../api/ids': ids, '../../api/workspace': workspace, './approval': approval,
    './WebReceipt.vue': { default: receipt },
    '../evidence/ticket': load(readFileSync(new URL('evidence/ticket.ts', source), 'utf-8'), {}) };
  const old = { id, digest: 'a'.repeat(64), kind: 'run_command', status: 'unknown',
    subject: 'ascendfirst-scratch-scf3jr6r', arguments: { root: 'D:\\Temp\\ascendfirst-scratch-scf3jr6r', command: 'dir /b' },
    receipt: { error: 'The command copy is no longer available.' } };
  const html = await render('chat/ProposalCard.vue', { approval: old, web: true }, imports);
  const summary = html.match(/<summary[^>]*>[\s\S]*?<\/summary>/)?.[0] ?? '';
  assert.match(summary, /运行命令.*临时工作区.*命令未启动/s);
  assert.doesNotMatch(summary, /ascendfirst-scratch|执行结果未知/);
  assert.match(html, /工作目录未通过检查，命令未启动。/);
  assert.equal(approval.webApprovalState({ ...old, receipt: { error: 'Process status could not be recovered.' } }), '执行结果未知');
  assert.equal(approval.webApprovalState({ ...old, status: 'failed' }), '命令未启动');
  assert.equal(approval.webApprovalState({ ...old, status: 'failed', receipt: { started: false } }), '命令未启动');
  assert.equal(approval.webApprovalState({ ...old, status: 'failed', receipt: { error: 'Child process failed' } }), '执行失败');

  const now = { ...old, status: 'pending', default_workspace: true, arguments: { workspace: 'copy', command: 'dir /b' } };
  const pending = await render('chat/ProposalCard.vue', { approval: now, web: true }, imports);
  assert.match(pending, /命令在默认工作区运行，文件改动会保留。/);
  assert.doesNotMatch(pending, /工程副本/);

  const historical = { id, kind: 'run_command', status: 'failed', digest: old.digest,
    command_not_started: true, default_workspace: true };
  const collapsed = await render('chat/WebHistoryAction.vue', { record: historical }, {
    '../../api/ids': ids, '../../api/workspace': workspace,
    './ProposalCard.vue': { default: component('chat/ProposalCard.vue', imports) },
  });
  assert.match(collapsed, /运行命令.*默认工作区.*命令未启动/s);
});
