// Run with: node --test tests/test_web_work_brief.mjs
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url));
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { createRenderer, createSSRApp, h, nextTick, ref, shallowRef } = requireFrontend('vue');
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
const ticket = load(readFileSync(new URL('evidence/ticket.ts', source), 'utf-8'), {});
const webScope = load(readFileSync(new URL('chat/webScope.ts', source), 'utf-8'), {});
const approval = load(readFileSync(new URL('chat/approval.ts', source), 'utf-8'), {
  './webScope': webScope, '../../api/ids': ids, '../evidence/ticket': ticket,
});
const activity = load(readFileSync(new URL('chat/activity.ts', source), 'utf-8'), {
  '../../api/ids': ids, '../../api/workspace': workspace, '../../platform/desktop': { desktop: { path: () => '/' } }, './approval': approval,
});
const { webFeed } = load(readFileSync(new URL('chat/webFeed.ts', source), 'utf-8'), { '../../api/ids': ids, './approval': approval });
const { turnActivities } = load(readFileSync(new URL('chat/turnActivity.ts', source), 'utf-8'), {});
const replyDelivery = load(readFileSync(new URL('chat/replyDelivery.ts', source), 'utf-8'), {
  '../../api/workspace': workspace,
  '../evidence/download': load(readFileSync(new URL('evidence/download.ts', source), 'utf-8'), { '../../api/ids': ids }),
});
const { renderReply } = load(readFileSync(new URL('chat/replyMarkdown.ts', source), 'utf-8'), {
  'markdown-it': { default: requireFrontend('markdown-it') }, temml: { default: requireFrontend('temml') },
  './ReplyCode.vue': { default: { props: ['source'], render() { return h('pre', this.source); } } },
  './ReplyDeliveryLink.vue': { default: { render() { return null; } } },
  './replyDelivery': replyDelivery,
});

test('only a growing paragraph previews incomplete bold and inline code', async () => {
  const html = (text, streaming = true) => renderToString(createSSRApp({ render: () => h('div', renderReply(text, streaming)) }));
  assert.match(await html('**超时是 30'), /<strong>超时是 30<\/strong>/);
  assert.match(await html('**超时是 30*'), /<strong>超时是 30<\/strong>/);
  assert.match(await html('读取 `config.p'), /<code>config.p<\/code>/);
  assert.match(await html('**超时是 30', false), /\*\*超时是 30/);
  assert.match(await html('读取 `config.p', false), /`config.p/);
  for (const text of ['x**2', 'a ** b', '\\*\\*字面星号', '`x**2`', '```txt\n**代码', '**完整**，`ok`']) {
    assert.equal(await html(text), await html(text, false));
  }
});

function chatClient(request) {
  return load(readFileSync(new URL('chat/chat.ts', source), 'utf-8'), {
    '../../api/ids': ids, '../../api/workspace': { request, WorkspaceError: class extends Error {} },
  }).useChat(true);
}

test('a comment splits adjacent tool calls, with one answer, notices and decisions outside the process', () => {
  const rows = [
    { id: 1, turn_id: 1, role: 'user', content: '查配置', created_at: '2026-12-15T18:00:00Z' },
    { id: 3, turn_id: 1, role: 'assistant', phase: 'commentary', content: '再看配置。' },
    { id: 6, turn_id: 1, role: 'assistant', phase: 'final', content: '结论。', created_at: '2026-12-15T18:01:30Z' },
    { id: 7, turn_id: 1, role: 'assistant', meta: { kind: 'notice' }, content: '后台通知' },
    { id: 8, turn_id: 1, role: 'approval', content: { id, kind: 'run_command', status: 'succeeded' } },
    { id: 9, turn_id: 2, role: 'user', content: '继续' },
  ];
  const steps = [2, 4, 5].map(seq => ({ id: seq, name: 'read_file', status: seq === 4 ? 'failed' : 'succeeded' }));
  const timelines = new Map([[1, { turn_id: 1, steps }]]);
  const counts = new Map([[1, [{ name: 'read_file', succeeded: 2, failed: 1 }]]]);
  const live = turnActivities(rows.slice(0, 2), timelines, counts, { turn_id: 1, name: 'list_files' }).get(1);
  assert.deepEqual(live.parts.map(part => part.steps?.map(s => s.id) ?? part.text), [[2], '再看配置。', [4, 5]]);
  assert.equal(live.parts[0].current, undefined);
  assert.equal(live.parts[2].current.name, 'list_files');
  assert.equal(live.answered, false);
  assert.deepEqual(webFeed(rows.slice(0, 2).concat(rows[5]), [], new Map(), t => t === 1, 1)
    .map(row => row.id), [1, 'tools-1', 'preview-1', 9]);
  const processes = turnActivities(rows, timelines, counts, null);
  const done = processes.get(1);
  assert.deepEqual([done.answered, done.total, done.failed, done.elapsed], [true, 3, 1, 90]);
  assert.deepEqual(webFeed(rows, [], new Map(), t => processes.has(t)).map(row => row.id), [1, 'tools-1', 6, id, 7, 9]);
  assert.equal(processes.has(2), false);
  const interrupted = turnActivities([...rows.slice(0, 2), { ...rows[2], meta: { kind: 'error' } }], timelines, counts, null);
  assert.equal(interrupted.get(1).answered, false);
});

test('repeated snapshots and older pages cannot duplicate or rewind tool steps, and reset clears them', async () => {
  const tool = { id: 2, name: 'list_files', status: 'succeeded' };
  const recent = { id: 4, name: 'read_file', status: 'succeeded', target: 'check.py' };
  const timeline = steps => [{ turn_id: 1, steps }];
  const pages = [
    { messages: [{ id: 3, turn_id: 1, role: 'assistant', phase: 'commentary', content: '检查脚本' }],
      has_more: true, timeline: timeline([tool]) },
    { timeline: timeline([tool, recent]) },
    { timeline: timeline([tool, recent]) },
    { messages: [{ id: 1, turn_id: 1, role: 'user', content: '请检查' }], timeline: timeline([tool]) },
    { epoch: 2 }, { epoch: 2 },
  ];
  const chat = chatClient(async () => ({ epoch: 1, messages: [], has_more: false, turn: null, ...pages.shift() }));
  const connection = { id };
  await chat.load(connection);
  await chat.changes(connection);
  await chat.changes(connection);
  await chat.older(connection);
  assert.deepEqual(chat.rows.value.map(row => row.id), [1, 3]);
  assert.deepEqual(chat.timelines.value.get(1).steps.map(row => row.id), [2, 4]);
  await chat.changes(connection);
  assert.equal(chat.timelines.value.size, 0);
});

test('approval-only work stays out of the process, legacy counts still work, and handoff waits for the reply', async () => {
  const messages = [{ id: 1, turn_id: 1, role: 'user', content: '检查' }];
  const activity = [{ turn_id: 1, tools: [{ name: 'run_command', succeeded: 1, failed: 0 }] }];
  const pages = [{ messages, activity }, { messages: [], activity, timeline: [] }];
  const chat = chatClient(async () => ({ epoch: 1, has_more: false, turn: null, ...pages.shift() }));
  const connection = { id };
  const turns = () => turnActivities(chat.rows.value, chat.timelines.value, chat.toolRuns.value, null);
  await chat.load(connection);
  assert.equal(turns().get(1).total, 1);
  await chat.changes(connection);
  assert.equal(turns().size, 0);

  const handoff = { id: 6, turn_id: 1, role: 'assistant', ticket_id: id, content: '交给后台处理。' };
  const steps = [{ id: 5, name: 'list_files', status: 'succeeded' }];
  const trace = new Map([[1, { steps, omitted: 2, failed: 1 }]]);
  const process = active => turnActivities([...messages, handoff], trace, new Map(), null, active).get(1);
  assert.equal(process(1).answered, false);
  assert.deepEqual([process().answered, process().failed, process().total], [true, 1, 3]);
});

test('reconnect preserves loaded messages and catches up through every missed page', async () => {
  const user = { id: 1, turn_id: 1, role: 'user', content: '原问题' };
  const reply = { id: 4, turn_id: 1, role: 'assistant', content: '离线期间的回复' };
  const later = { id: 6, turn_id: 2, role: 'user', content: '继续' };
  const pendingApproval = { id, turn_id: 1 };
  const calls = [];
  const pages = [
    { messages: [user], has_more: false, epoch: 1, pending_approvals: [pendingApproval] },
    { messages: [reply], has_more: true, epoch: 1 },
    { messages: [later], has_more: false, epoch: 1 },
    { messages: [], has_more: false, epoch: 2 },
    { messages: [], has_more: false, epoch: 2 },
  ];
  const chat = chatClient(async path => {
    calls.push(path);
    return { turn: null, active_turn: null, ...pages.shift() };
  });
  const initial = { id, eventEpoch: 'old-server' };
  const resumed = { id, eventEpoch: 'new-server' };
  await chat.load(initial);
  await chat.resume(resumed);
  assert.deepEqual(chat.rows.value.map(row => row.id), [1, 4, 6]);
  assert.deepEqual([...chat.approvalTurns.value], [[id, 1]]);
  await chat.changes(resumed);
  assert.deepEqual(chat.rows.value, []);
  assert.deepEqual([...chat.approvalTurns.value], []);
  assert.deepEqual(calls, [
    '/chat/messages?limit=50&activity=1', '/chat/messages?after=1&limit=100&activity=1',
    '/chat/messages?after=4&limit=100&activity=1', '/chat/messages?after=6&limit=100&activity=1',
    '/chat/messages?limit=50&activity=1',
  ]);
});

test('an identical handoff echo is hidden without moving the chat cursor backwards', async () => {
  const calls = [];
  const receipt = { id: 1, turn_id: 8, role: 'assistant', content: '已交给后台研发。', ticket_id: id };
  const echo = { id: 2, turn_id: 8, role: 'assistant', content: receipt.content };
  const chat = chatClient(async path => {
    calls.push(path);
    const messages = calls.length === 1 ? [receipt, echo] : [
      { ...echo, id: 3, content: '后台已完成第一轮。' }, { ...echo, id: 4, turn_id: 9 },
    ];
    return { messages, has_more: false, epoch: 1, turn: null, active_turn: null };
  });
  const connection = { id };
  await chat.load(connection);
  assert.deepEqual(chat.rows.value.map(row => row.id), [1]);
  await chat.changes(connection);
  assert.match(calls[1], /after=2&/);
  assert.deepEqual(chat.rows.value.map(row => row.id), [1, 3, 4]);
});

test('a late queued submission receipt does not restore a finished turn', async () => {
  let resolveReceipt;
  const receipt = new Promise(resolve => { resolveReceipt = resolve; });
  const turn = { id: 1, epoch: 0, status: 'completed' };
  const connection = { id };
  const chat = chatClient(async (path, _, input) => input ? receipt :
    { messages: [], has_more: false, epoch: 0, turn: path.includes('after') ? turn : null });
  await chat.load(connection);
  const submitting = chat.send(connection, { message: '继续' });
  await chat.changes(connection);
  resolveReceipt({ turn_id: turn.id, status: 'queued', turn: { ...turn, status: 'queued' } });
  await submitting;
  assert.equal(chat.latest.value.status, 'completed');
  assert.equal(chat.inFlight.value, false);
});

function workspaceEventReader() {
  return load(readFileSync(new URL('../frontend/src/api/workspace.ts', import.meta.url), 'utf-8'), {
    'eventsource-parser': requireFrontend('eventsource-parser'),
    '../platform/desktop': { desktop: {} }, './ids': ids,
  }).readEventStream;
}

function eventStream(chunks, { close = true, cancel } = {}) {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(typeof chunk === 'string' ? encoder.encode(chunk) : chunk);
      if (close) controller.close();
    },
    cancel,
  }), { headers: { 'Content-Type': 'text/event-stream' } });
}

test('the event feed accepts keepalive comments, multi-line frames and incremental UTF-8 chunks', async t => {
  const readEventStream = workspaceEventReader();
  const event = { id: 9, type: 'chat.updated', payload: { reason: '问题' } };
  const first = ': connected\r';
  const bytes = new TextEncoder().encode('\n\r\nid: 7\r\nunknown: ignore\r\nretry: ignore\r\n' +
    'data: {"id":9,"type":"chat.updated",\r\ndata: "payload":{"reason":"问题"}}\r\n\r\n');
  const split = bytes.findIndex(byte => byte > 127) + 1;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, '/api/events?after=8&event_epoch=live');
    assert.equal(init.headers['X-Workspace-Token'], 'fixture');
    assert.equal(init.credentials, 'omit');
    return eventStream([first, bytes.slice(0, split), bytes.slice(split, -1), bytes.slice(-1), ': keepalive\r\n\r\n']);
  });
  const received = [];
  await readEventStream({ origin: '', token: 'fixture' }, 8, 'live', new AbortController().signal,
    data => received.push(data), () => received.push('ready'));
  assert.deepEqual(received, ['ready', event]);
});

test('invalid workspace JSON or event shape terminates the feed before a later event', async t => {
  let body;
  t.mock.method(globalThis, 'fetch', async () => eventStream([body]));
  const readEventStream = workspaceEventReader();
  for (const data of ['{broken', '{"id":8,"type":"invalid","payload":[]}']) {
    body = `data: ${data}\n\ndata: {"id":9,"type":"chat.updated","payload":{}}\n\n`;
    await assert.rejects(readEventStream({ origin: '', token: 'fixture' }, 7, 'live', new AbortController().signal,
      () => assert.fail('Received an event after an invalid frame')), /JSON|无效事件/);
  }
});

test('the event feed bounds both incomplete buffers and oversized complete events', async t => {
  let body;
  let cancelled = 0;
  t.mock.method(globalThis, 'fetch', async () => eventStream([body], { close: false, cancel: () => cancelled++ }));
  const readEventStream = workspaceEventReader();
  const large = 'a'.repeat(1024 * 1024);
  for (const frame of ['data: ' + large, `data: {"id":9,"type":"chat.updated","payload":{"reason":"${large}"}}\n\n`]) {
    body = frame;
    await assert.rejects(readEventStream({ origin: '', token: 'fixture' }, 8, 'live', new AbortController().signal,
      () => assert.fail('Received an oversized event')), /大小限制/);
  }
  assert.equal(cancelled, 2);
});

test('aborting while handling an event cancels the reader and skips pending frames', async t => {
  const event = 'data: {"id":9,"type":"chat.updated","payload":{}}\n\n';
  const control = new AbortController();
  let cancelled = false;
  t.mock.method(globalThis, 'fetch', async () => eventStream([event + event], {
    close: false, cancel: () => { cancelled = true; },
  }));
  const received = [];
  await workspaceEventReader()({ origin: '', token: 'fixture' }, 8, 'live', control.signal, data => {
    received.push(data.id);
    control.abort();
  });
  assert.deepEqual(received, [9]);
  assert.equal(cancelled, true);
});

function component(file, imports) {
  const { descriptor, errors } = parse(readFileSync(new URL(file, source), 'utf-8'), { filename: file });
  assert.deepEqual(errors, []);
  return load(compileScript(descriptor, { id: file, inlineTemplate: true }).content, imports).default;
}

function render(file, props, imports) {
  return renderToString(createSSRApp(component(file, imports), props));
}

test('a work question keeps the draft on reconnect and accepts a reply without a chat model', async t => {
  const file = 'chat/WebDecisions.vue';
  const { descriptor } = parse(readFileSync(new URL(file, source), 'utf-8'), { filename: file });
  const question = { id: otherId, project_id: id, ticket_id: suspendedId, question: '保留哪个版本？' };
  const replies = [];
  const chat = { epoch: ref(0), send: async (_, body) => replies.push(body) };
  const view = load(compileScript(descriptor, { id: file }).content, {
    '../../app/WebIcon.vue': {}, '../../api/ids': ids, './webScope': webScope,
    '../../api/workspace': { request: async () => ({ questions: [question], methods: [] }) },
  }).default;
  view.render = () => null;
  const win = globalThis.window;
  globalThis.window = { setTimeout, clearTimeout, addEventListener() {}, removeEventListener() {} };
  const connection = shallowRef({ id, token: 'old' });
  const active = ref();
  const root = {};
  const app = createRenderer({ createComment: () => ({}), insert() {}, remove() {},
    parentNode: () => root, nextSibling: () => null }).createApp({
    render: () => h(view, { ref: active, connection: connection.value, chat, revision: 0,
      taskRevision: 0, projects: [], tasks: new Map(), disabled: false, noModel: true }),
  });
  app.mount(root);
  t.after(() => { app.unmount(); globalThis.window = win; });
  await nextTick();
  const state = active.value.$.setupState;
  state.expanded = true;
  state.reply = '保留第二版';
  connection.value = { id, token: 'new' };
  chat.epoch.value++;
  await nextTick();
  await nextTick();
  assert.equal(state.expanded, true);
  assert.equal(state.reply, '保留第二版');
  assert.equal(state.current.id, otherId);
  await state.commit(state.current);
  assert.deepEqual(replies, [{ question_id: otherId, project_id: id, message: '保留第二版', model_id: undefined }]);
  assert.match(state.note, /已提交回答/);
});

test('a workspace request for more budget only marks its own ticket', async () => {
  const client = load(readFileSync(new URL('chat/activity.ts', source), 'utf-8'), {
    '../../api/ids': ids, '../../platform/desktop': { desktop: {} }, './approval': approval,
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

test('ticket search renders progress, archive availability and explicit pending approval in existing links', async () => {
  const placeholder = { default: { render: () => null } };
  const html = await render('tasks/TicketSearch.vue', {
    tasks: [waiting, blocked, pending], pending: [], loading: false,
    projectNames: {},
  }, {
    '../chat/activity': activity, '../chat/approval': approval, '../chat/ProposalCard.vue': placeholder, '../../app/WebIcon.vue': placeholder,
    '../evidence/ticket': ticket,
  });
  assert.match(html, /等待新证据 · 有历史交付/);
  assert.match(html, /已暂停 · 待审批/);
  assert.match(html, />已阻塞<\/span>/);
  assert.doesNotMatch(html, /已达标|缺少证据/);
  assert.equal([...html.matchAll(/<a /g)].length, 3);
});

test('ticket search shows only actual live roles, usage and current proof without fetching any ticket', async () => {
  const placeholder = { default: { render: () => null } };
  const live = { ...waiting, status: 'running', summary: '上一轮的结论', attempt_no: 2, ticket_briefing: {
    current_phase: 'work', work_counts: { running: 3, queued: 1, waiting: 0, total: 5, planning: 1, implementing: 2 },
    budget: { max_evals: 12 }, consumed: { evals: 3, physical_runs: 8 },
  } };
  const done = { ...blocked, status: 'delivered', summary: '已保留验证记录', ticket_briefing: { assessment_status: 'unmet' } };
  const html = await render('tasks/TicketSearch.vue', {
    tasks: [live, done], pending: [], loading: false, projectNames: {},
  }, {
    '../chat/activity': activity, '../chat/approval': approval, '../chat/ProposalCard.vue': placeholder,
    '../../app/WebIcon.vue': placeholder, '../evidence/ticket': ticket,
  });
  assert.match(html, /运行中 · 规划器 1 项 · 编排器 2 项/);
  assert.match(html, /第 2 轮 · 1 项委托排队/);
  assert.match(html, /<meter [^>]*max="12" value="3"/);
  assert.equal([...html.matchAll(/<meter /g)].length, 1);
  assert.match(html, /未达标/);
  assert.match(html, /已保留验证记录/);
  assert.doesNotMatch(html, /上一轮的结论|已达标|25%/);
});

const background = {
  id: '1'.repeat(32), digest: '2'.repeat(64), kind: 'run_command', status: 'pending',
  origin: 'work:' + '3'.repeat(32),
  arguments: { command: 'python check.py', workspace: 'fresh', work: { ticket_id: id, work_id: '3'.repeat(32), input_cut: 8 } },
};

test('search keeps unassigned work approvals actionable, and filters by full project, goal and ID', async () => {
  const icon = { default: { render: () => null } };
  const proposal = { default: { props: ['approval'], render() {
    return h('details', { 'data-approval-disclosure': '' }, [h('summary', this.approval.id)]);
  } } };
  const unassigned = { ...background, id: '9'.repeat(32), arguments: { command: 'echo test' } };
  const task = { ...waiting, project_id: suspendedId, goal: '精度与吞吐量对照' };
  const search = query => render('tasks/TicketSearch.vue', {
    tasks: [task, blocked], pending: [unassigned, background], loading: false, projectNames: { [suspendedId]: '分块策略' },
    restore: { query, href: '', ticketId: id, offset: 0, scrollTop: 0 },
  }, { '../chat/activity': activity, '../chat/approval': approval, '../chat/ProposalCard.vue': proposal,
    '../../app/WebIcon.vue': icon, '../evidence/ticket': ticket });
  const alone = await search(unassigned.id);
  assert.match(alone, new RegExp('<summary>' + unassigned.id + '</summary>'));
  assert.doesNotMatch(alone, /class="web-work-item/);
  for (const text of ['精度与吞吐量', id, '分块策略']) {
    const html = await search(text);
    assert.match(html, /首次调优/);
    assert.doesNotMatch(html, /等待可用设备|data-approval-disclosure/);
  }
  const owned = await search('分块策略');
  assert.match(owned, new RegExp('anchor=approval-' + background.id));
});

test('background approvals are counted on their owning ticket and link to their actionable card outside chat', async () => {
  const client = load(readFileSync(new URL('chat/activity.ts', source), 'utf-8'), {
    '../../api/ids': ids, '../../platform/desktop': { desktop: {} }, './approval': approval,
    '../../api/workspace': { request: async path => path === '/tickets'
      ? { tickets: [{ ...waiting, ticket_briefing: { wait_reason: 'work_approval' } }, blocked] }
      : { approvals: [background] } },
  });
  const snapshot = await client.getActivity({});
  assert.deepEqual(snapshot.tasks.map(item => item.attention_count), [1, 0]);
  assert.equal(activity.webTaskListStatus(snapshot.tasks[0]), '等待工单审批');
  const main = { id: otherId, kind: 'run_command', status: 'pending' };
  assert.deepEqual(webFeed([], [background, main], new Map(), () => false).map(item => item.id),
    ['workspace-operations', main.id]);
  const oldReceipt = { id: 4, turn_id: 2, role: 'approval', content: { ...background, status: 'succeeded' } };
  assert.deepEqual(webFeed([oldReceipt], [], new Map(), () => false), []);
  const placeholder = { default: { render: () => null } };
  const html = await render('tasks/TicketSearch.vue', { tasks: snapshot.tasks, pending: [background],
    loading: false, projectNames: {} }, {
    '../chat/activity': activity, '../chat/approval': approval, '../chat/ProposalCard.vue': placeholder,
    '../../app/WebIcon.vue': placeholder, '../evidence/ticket': ticket,
  });
  assert.match(html, new RegExp('task=' + id + '&amp;tab=overview&amp;anchor=approval-' + background.id));
});

test('a pure scheduling slice leaves a work approval available, newer input and a cancelled assignment do not', () => {
  const task = { id, status: 'queued', attempt_no: 5, cycles: [{ attempt_no: 5, cut: 8 }] };
  assert.equal(approval.workApprovalBlocked(background, task, false), '');
  assert.match(approval.workApprovalBlocked(background, { ...task, inputs: [{ seq: 9 }] }, false), /指令已更新/);
  assert.match(approval.workApprovalBlocked(background, { ...task, work_items: [
    { id: background.arguments.work.work_id, status: 'cancelled' },
  ] }, false), /原委托已结束/);
  assert.match(approval.workApprovalBlocked(background, task, true), /授权已到期/);
  assert.equal(approval.webApprovalState({ ...background, status: 'succeeded',
    arguments: { ...background.arguments, terminal_op: 'start' }, receipt: { running: true } }), '终端已启动');
});

const approvalPreviews = { '../../app/WebIcon.vue': { default: { render() { return null; } } },
  './ChatFileChange.vue': { default: { render() { return null; } } },
  './revealInFeed': { revealInFeed() {} } };

function mountApproval(t, request, item = background) {
  const props = { approval: item, connection: { id, origin: '/' }, web: true };
  const imports = { ...approvalPreviews, '../../api/ids': ids, './approval': approval, './WebReceipt.vue': {},
    '../../api/workspace': { request, WorkspaceError: class extends Error {}, messageFor: cause => cause.message },
    '../evidence/ticket': load(readFileSync(new URL('evidence/ticket.ts', source), 'utf-8'), {}) };
  const file = 'chat/ProposalCard.vue';
  const { descriptor } = parse(readFileSync(new URL(file, source), 'utf-8'), { filename: file });
  const card = load(compileScript(descriptor, { id: file }).content, imports).default;
  card.render = () => null;
  const app = createRenderer({ createComment: () => ({}), insert() {}, remove() {} }).createApp(card, props);
  t.after(() => app.unmount());
  return app.mount({}).$.setupState;
}

test('approving a work command sends its exact digest without resuming the main chat', async t => {
  const sent = [];
  const vm = mountApproval(t, async (path, _, body) => {
    sent.push([path, body]);
    return { approval: { ...background, status: 'succeeded' } };
  });
  await vm.decide('approve');
  assert.deepEqual(sent, [['/approvals/' + background.id + '/approve', { expected_digest: background.digest }]]);
});

test('an unconfirmed work decision can be read back without sending the approval again', async t => {
  const sent = [];
  const vm = mountApproval(t, async (path, _, body) => {
    sent.push([path, body]);
    if (sent.length <= 2) throw new Error('connection interrupted');
    return { ...background, status: 'running' };
  });
  await vm.decide('approve');
  assert.equal(vm.needsReadback, true);
  await vm.decide('approve');
  assert.equal(sent.length, 2);
  await vm.recheck();
  assert.equal(vm.needsReadback, false);
  assert.deepEqual(sent, [
    ['/approvals/' + background.id + '/approve', { expected_digest: background.digest }],
    ['/approvals/' + background.id, undefined], ['/approvals/' + background.id, undefined],
  ]);
});

test('an uncertain main-chat decision requires a readback before another submission', async t => {
  const item = { id, digest: background.digest, kind: 'run_command', status: 'pending', origin: 'main' };
  const sent = [];
  const vm = mountApproval(t, async (path, _, body) => {
    sent.push([path, body]);
    if (sent.length < 3) throw new Error('connection interrupted');
    return { ...item, status: 'succeeded' };
  }, item);
  await vm.decide('approve');
  assert.equal(vm.needsReadback, true);
  await vm.decide('approve');
  await vm.recheck();
  assert.equal(vm.needsReadback, false);
  assert.deepEqual(sent, [
    [`/approvals/${id}/approve`, { expected_digest: item.digest, continue_turn: true }],
    [`/approvals/${id}`, undefined], [`/approvals/${id}`, undefined],
  ]);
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

test('the Web handoff describes the project without echoing a long original prompt', async () => {
  const prompt = '现在请把当前工程按现有的验证规则做一次正式独立验收，交付带源码、日志和验证证据的 ZIP。';
  const props = { ticketId: id, messageId: 1, turnId: 2, text: prompt, prompt,
    projectName: '边缘计算工程', task: { ...waiting, title: prompt }, web: true };
  const imports = { './activity': activity, '../../api/ids': ids, '../../api/workspace': workspace,
    '../evidence/download': { sha256Pattern: /^[0-9a-f]{64}$/ }, '../evidence/ticket': ticket };
  const html = await render('chat/TicketHandoff.vue', props, imports);
  assert.match(html, /<strong class="handoff-title">边缘计算工程<\/strong>/);
  assert.match(html, /等待新证据/);
  assert.doesNotMatch(html, /现在请把当前工程按现有的验证规则/);
  const short = '保留交付记录';
  const shortHtml = await render('chat/TicketHandoff.vue', { ...props, prompt: short, text: short,
    task: { ...waiting, title: short } }, imports);
  assert.match(shortHtml, /<strong class="handoff-title">保留交付记录<\/strong>/);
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
  const imports = { ...approvalPreviews, '../../api/ids': ids, '../../api/workspace': workspace, './approval': approval,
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

test('an invalidated proposal explains a policy change once and preserves the raw evidence', async () => {
  const record = { id, kind: 'workspace', status: 'expired', digest: 'b'.repeat(64),
    params: { operation: 'register_project', params: { name: 'demo' } },
    receipt: { error: 'Approval policy changed' } };
  const html = await render('chat/WebReceipt.vue', { approval: record, argumentsText: '{}',
    receiptText: JSON.stringify(record.receipt) }, { '../../api/ids': ids, './activity': activity, './approval': approval });
  assert.equal(approval.webApprovalState(record), '已失效');
  assert.equal(approval.webApprovalState({ ...record, receipt: {} }), '已过期');
  assert.match(html, /审批设置已更改，原申请失效，操作未执行。/);
  assert.doesNotMatch(html.split('<details')[0], /Approval policy changed/);
  assert.match(html, /执行回执.*Approval policy changed/s);
});
