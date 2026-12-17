import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const requireFrontend = createRequire(import.meta.url);
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { renderToString } = requireFrontend('@vue/server-renderer');
const { createSSRApp } = requireFrontend('vue');
const ts = requireFrontend('typescript');
const root = new URL('../src/', import.meta.url);

function load(source, imports = {}) {
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const module = { exports: {} };
  new Function('require', 'exports', outputText)(name => name in imports ? imports[name] : requireFrontend(name), module.exports);
  return module.exports;
}

function render(file, props, imports) {
  const { descriptor, errors } = parse(readFileSync(new URL(file, root), 'utf8'), { filename: file });
  assert.deepEqual(errors, []);
  const component = compileScript(descriptor, { id: file, inlineTemplate: true }).content;
  return renderToString(createSSRApp(load(component, { './turnActivity': activityHelpers, ...imports }).default, props));
}

const activityHelpers = load(readFileSync(new URL('features/chat/turnActivity.ts', root), 'utf8'));

test('a command already running on a released scheduler slot is live, with no approval implied', () => {
  const { taskTone, webTaskListStatus, workState } = load(
    readFileSync(new URL('features/chat/activity.ts', root), 'utf8'), {
      '../../api/ids': { isWorkspaceId: () => false },
      '../../api/workspace': {}, '../../platform/desktop': {}, './approval': {},
    });
  const task = { status: 'queued', ticket_briefing: { wait_reason: 'work_command' } };
  assert.equal(webTaskListStatus(task), '命令执行中');
  assert.equal(workState(task), 'running');
  assert.equal(taskTone(task), 'live');
  task.ticket_briefing.wait_reason = 'work_approval';
  assert.equal(workState(task), 'waiting');
  assert.equal(webTaskListStatus(task), '等待工单审批');
  task.ticket_briefing.wait_reason = 'model_unavailable';
  assert.match(webTaskListStatus(task), /模型/);
  assert.equal(workState(task), 'waiting');
});

const item = { id: 'opaque-work-id', role: 'planner', status: 'waiting', brief: '复核评测范围', summary: '等待独立校验结果',
  read_only: true, created_at: '', updated_at: '' };
const ticketWork = 'features/evidence/TicketWork.vue';
const { applyWorkActivity, workActivityFeed } = load(readFileSync(new URL('features/evidence/workActivity.ts', root), 'utf8'), {
  '../../api/ids': load(readFileSync(new URL('api/ids.ts', root), 'utf8')),
});

test('ticket work shows active, queued and waiting counts plus the authorized work summaries', async () => {
  const markup = await render('features/evidence/TicketWork.vue', {
    items: [item, { ...item, id: 'other-opaque-id', role: 'coder', status: 'finished', read_only: false,
      brief: '核对评测脚本', summary: '<script>按同一组输入校验</script>' }],
    counts: { running: 2, queued: 1, waiting: 1, total: 20 },
  });
  assert.match(markup, /^<details\b/);
  assert.doesNotMatch(markup, /<details\b[^>]*\bopen\b/);
  assert.match(markup, /2 项进行中 · 1 项排队 · 1 项等待/);
  assert.match(markup, /规划器 · 等待中/);
  assert.match(markup, /只读/);
  assert.match(markup, /等待独立校验结果/);
  assert.match(markup, /编排器 · 已完成/);
  assert.match(markup, /结论<\/span> &lt;script&gt;按同一组输入校验/);
  assert.match(markup, /显示最近 2 项，共 20 项/);
  assert.doesNotMatch(markup, /<script>|opaque-work-id|other-opaque-id/);
  assert.ok(markup.indexOf('规划器 · 等待中') < markup.indexOf('编排器 · 已完成'));
});

test('older tickets without work metadata render no disclosure', async () => {
  const file = 'features/evidence/TicketWork.vue';
  assert.doesNotMatch(await render(file, {}), /委托进展/);
  const markup = await render(file, { items: [{ ...item, brief: ' 复核评测范围 ', summary: '复核评测范围' }] });
  assert.match(markup, /1 项等待/);
  assert.equal(markup.match(/复核评测范围/g)?.length, 1);
});

test('only the exact built-in initial and review briefs get localized', async () => {
  const markup = await render('features/evidence/TicketWork.vue', { items: [
    { ...item, kind: 'initial', brief: 'Assess the objective and decide how to proceed.' },
    { ...item, id: 'review', kind: 'review', brief: 'Review the new evidence against the current objective.' },
    { ...item, id: 'user', kind: 'initial', brief: 'Keep the user’s original validation script.', summary: '' },
    { ...item, id: 'delegated', kind: 'delegation', brief: 'Implement and verify the approved request.', summary: '' },
  ] });
  assert.match(markup, /分析目标并确定后续方案/);
  assert.match(markup, /对照目标复核新证据/);
  assert.match(markup, /Keep the user’s original validation script/);
  assert.match(markup, /Implement and verify the approved request/);
  assert.doesNotMatch(markup, /Assess the objective and decide/);
});

test('live ticket work shows concurrent assignments with their own actions and escapes their text', async () => {
  const markup = await render(ticketWork, {
    live: true,
    items: [
      { ...item, id: 'code', role: 'coder', status: 'running', brief: '计算数值误差', summary: '',
        activity: { text: '校验 <script> & "A/B"' } },
      { ...item, id: 'plan', status: 'running', brief: '检查 <基线>', summary: '初版结果 A & B',
        activity: { text: '正在查看版本记录' } },
    ],
    counts: { running: 2, planning: 1, implementing: 1, queued: 0, waiting: 0, total: 2 },
  });
  const summaries = [...markup.matchAll(/<summary>([\s\S]*?)<\/summary>/g)].map(match => match[1]);
  assert.equal(summaries.length, 2);
  assert.match(markup, /aria-label="进行中 · 规划器 1 · 编排器 1"/);
  assert.match(summaries[0], /规划器.*class="action">正在查看版本记录/);
  assert.match(summaries[1], /编排器.*class="action">校验 &lt;script&gt; &amp; &quot;A\/B&quot;/);
  assert.doesNotMatch(summaries.join(''), /初版结果|检查 &lt;基线&gt;|计算数值误差/);
  assert.match(markup, /<span>委托<\/span>检查 &lt;基线&gt;/);
  assert.match(markup, /<span>委托<\/span>计算数值误差/);
  assert.match(markup, /<span>上次反馈<\/span>初版结果 A &amp; B/);
  assert.doesNotMatch(markup, /<details\b[^>]*\bopen\b|<script>|<基线>/);
});

test('live ticket work keeps the task description separate when no action is known', async () => {
  const markup = await render(ticketWork, { live: true, items: [
    { ...item, status: 'running', brief: '寻找完整输入', summary: '上一轮读取输出', activity: { text: '   ' } },
    { ...item, id: 'without-brief', role: 'coder', status: 'running', brief: '', summary: '较早的反馈' },
  ] });
  const summaries = [...markup.matchAll(/<summary>([\s\S]*?)<\/summary>/g)].map(match => match[1]);
  assert.equal(summaries.length, 2);
  assert.match(summaries[0], /class="assignment-brief">寻找完整输入<\/span>/);
  assert.doesNotMatch(summaries[0], /class="action"/);
  assert.match(summaries[1], /class="action">进行中<\/span>/);
  assert.doesNotMatch(summaries.join(''), /上一轮读取输出|较早的反馈/);
  assert.match(markup, /<span>上次反馈<\/span>上一轮读取输出/);
});

test('live ticket work keeps queued and completed assignments out of running activity', async () => {
  const items = [
    { ...item, status: 'queued', brief: '等待核对源码', summary: '', activity: { text: '过期的排队项动作' } },
    { ...item, id: 'closed', status: 'finished', brief: '已经完成核对', summary: '文本结论',
      activity: { text: '已结束的运行项动作' } },
  ];
  const live = await render(ticketWork, { live: true, items });
  assert.match(live, /<summary>1 项排队<\/summary>/);
  assert.match(live, /规划器 · 已排队.*等待核对源码/);
  assert.doesNotMatch(live, /class="live-assignments"|class="working"|已经完成核对|文本结论|项动作/);
  const history = await render(ticketWork, { items });
  assert.match(history, /规划器 · 已完成/);
  assert.match(history, /<span>结论<\/span> 文本结论/);
  assert.doesNotMatch(history, /class="live-assignments"|项动作/);
});

test('live ticket work handles absent metadata and totals without fabricating listed assignments', async () => {
  const absent = await render(ticketWork, { live: true });
  assert.doesNotMatch(absent, /委托活动|进行中|排队/);
  const totals = await render(ticketWork, { live: true, counts: { running: 3, queued: 1, waiting: 0, total: 4 } });
  assert.match(totals, /3 项进行中/);
  assert.match(totals, /1 项排队/);
  assert.doesNotMatch(totals, /class="live-assignments"|class="working"/);
});

const ticketId = '1'.repeat(32);
const anotherTicket = '2'.repeat(32);
const plannerId = '3'.repeat(32);
const coderId = '4'.repeat(32);
const queuedId = '5'.repeat(32);
const currentSince = '2026-12-17T06:00:06Z';

test('the activity feed validates events and stops sending updates to a detached subscriber', () => {
  const feed = workActivityFeed();
  const event = { id: 2, type: 'work.activity', ticket_id: ticketId,
    payload: { work_id: plannerId, role: 'planner', active: true, text: '  正在查看文件  ', since: currentSince } };
  feed.accept({ ...event, id: 1 });
  const received = [];
  const leave = feed.subscribe(update => received.push(update));
  for (const rejected of [
    { ...event, type: 'chat.updated' }, { ...event, ticket_id: 'bad-id' },
    ...[{ work_id: 'bad-id' }, { role: 'another-role' }, { active: 'true' }, { text: '  ' }]
      .map(fields => ({ ...event, payload: { ...event.payload, ...fields } })),
  ]) feed.accept(rejected);
  assert.deepEqual(received, []);
  feed.accept(event);
  assert.deepEqual(received, [{ ticket: ticketId, id: plannerId, role: 'planner',
    activity: { text: '正在查看文件', since: currentSince } }]);

  const replacement = [];
  const leaveReplacement = feed.subscribe(update => replacement.push(update));
  leave();
  assert.deepEqual(replacement, []);
  const ended = { id: 3, type: 'work.activity', ticket_id: ticketId,
    payload: { work_id: plannerId, role: 'planner', active: false } };
  feed.accept(ended);
  assert.equal(received.length, 1);
  assert.deepEqual(replacement, [{ ticket: ticketId, id: plannerId, role: 'planner', activity: undefined }]);
  leaveReplacement();
  feed.accept({ ...ended, id: 4 });
  assert.equal(replacement.length, 1);
});

test('activity updates change only known running work, ignore older timestamps and clear on exit', () => {
  const planner = { ...item, id: plannerId, status: 'running', activity: { text: '正在检查运行环境' } };
  const coder = { ...item, id: coderId, role: 'coder', status: 'running', activity: { text: '正在运行命令' } };
  const queued = { ...item, id: queuedId, status: 'queued' };
  const ticket = { id: ticketId, status: 'running', work_items: [planner, coder, queued],
    work_counts: { running: 2, queued: 1, waiting: 0, total: 3 } };
  const before = structuredClone(ticket);
  const update = { ticket: ticketId, id: plannerId, role: 'planner',
    activity: { text: '正在核对基线', since: currentSince } };
  for (const fields of [{ ticket: anotherTicket }, { id: '6'.repeat(32) }, { id: coderId }, { id: queuedId }]) {
    assert.equal(applyWorkActivity(ticket, { ...update, ...fields }), false);
  }
  assert.equal(applyWorkActivity({ ...ticket, status: 'completed' }, update), false);
  assert.equal(applyWorkActivity({ id: ticketId, status: 'running' }, update), false);
  assert.equal(applyWorkActivity(undefined, update), false);
  assert.deepEqual(ticket, before);

  assert.equal(applyWorkActivity(ticket, update), true);
  const stale = { ...update, activity: { text: '旧动作', since: '2026-12-17T06:00:04Z' } };
  assert.equal(applyWorkActivity(ticket, stale), true);
  assert.deepEqual(ticket, { ...before, work_items: [
    { ...before.work_items[0], activity: update.activity }, ...before.work_items.slice(1),
  ] });
  assert.equal(applyWorkActivity(ticket, { ...update, activity: undefined, timestamp: '2026-12-17T06:00:05Z' }), true);
  assert.equal(planner.activity.text, '正在核对基线');
  assert.equal(applyWorkActivity(ticket, { ...update, activity: undefined }), true);
  assert.equal(planner.activity, undefined);
  planner.status = 'finished';
  assert.equal(applyWorkActivity(ticket, update), false);
  assert.equal(planner.activity, undefined);
  assert.deepEqual(coder, before.work_items[1]);
  assert.deepEqual(ticket.work_counts, before.work_counts);
});

test('main chat keeps one disclosure and displays old and new operations with readable labels', async () => {
  const file = 'features/chat/WebActivity.vue';
  const tools = ['read_file', 'workspace:consult', 'assign_work', 'read_work', 'request_plan', 'finish']
    .map(name => ({ name, succeeded: 1, failed: 0 }));
  const markup = await render(file, {
    turnId: 7, settled: true, group: { id: 'after-0', kind: 'tools', counts: tools, steps: [] },
  }, { '../../app/WebIcon.vue': { default: { render: () => null } } });
  assert.equal(markup.match(/<details\b/g)?.length, 1);
  assert.match(markup, /已完成 6 项操作/);
  for (const label of ['读取文件', '咨询工单进展', '安排委托', '查看委托进展', '汇总本次工作']) {
    assert.ok(markup.includes(label), label);
  }
  assert.doesNotMatch(markup, /assign_work|read_work|request_plan|workspace:consult/);
});

test('main chat uses one closed native disclosure for live and completed thinking', async () => {
  const file = 'features/chat/TurnProcess.vue';
  const emptyComponent = { default: { render: () => null } };
  const imports = {
    '../../app/WebIcon.vue': emptyComponent, './ReplyText.vue': emptyComponent, './WebActivity.vue': emptyComponent,
  };
  const activity = {
    turnId: 7, parts: [], total: 0, failed: 0, omitted: 0, hasThinking: true, thinkingOmitted: 0, answered: false,
  };
  const live = await render(file, { activity, thinking: '只在展开后显示', thinkingLive: true }, imports);
  const saved = await render(file, { activity: { ...activity, answered: true, elapsed: 4,
    parts: [{ kind: 'thought', id: 20, text: '只在展开后显示' }] } }, imports);
  for (const markup of [live, saved]) {
    assert.equal(markup.match(/<details\b/g)?.length, 1);
    assert.doesNotMatch(markup, /<details\b[^>]*\bopen\b|只在展开后显示/);
  }
  assert.match(live, /正在思考/);
  assert.match(saved, /思考过程.*4 秒/);
  const webSearch = await render('features/chat/WebActivity.vue', {
    turnId: 7, group: { kind: 'tools', id: 'after-0', steps: [], current: { name: 'search_web' } },
  }, { '../../app/WebIcon.vue': emptyComponent });
  assert.match(webSearch, /正在搜索网页/);
});

test('repeated commands use one detail per run while failures and tool transitions stay distinct', async () => {
  const steps = Array.from({ length: 27 }, (_, i) => ({ id: i + 1, name: 'run_command', target: 'Python',
    status: i === 21 ? 'failed' : 'succeeded' }));
  steps.push({ id: 28, name: 'terminal', target: 'read', status: 'succeeded' });
  const group = { id: 'after-3', kind: 'tools', steps };
  const markup = await render('features/chat/WebActivity.vue', { embedded: true, turnId: 2, group },
    { '../../app/WebIcon.vue': { default: { render: () => null } } });
  assert.equal(markup.match(/<li>/g)?.length, 4);
  assert.match(markup, /运行 Python.*21 次.*未成功.*5 次.*读取终端输出/);
  const { processCaption } = activityHelpers;
  const activity = { parts: [group], hasThinking: true, total: steps.length, failed: 1 };
  assert.match(processCaption(activity), /28 项操作，1 项未成功/);
  group.current = { name: 'search_web', turn_id: 2 };
  assert.equal(processCaption(activity), '正在搜索网页');
});
