import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');

function load(file, imports = {}) {
  const source = readFileSync(new URL(`../src/features/chat/${file}.ts`, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(name => imports[name] ?? require(name), exports);
  return exports;
}

const ids = { isWorkspaceId: id => typeof id === 'string' && /^[0-9a-f]{32}$/.test(id) };
const activity = load('turnActivity');
const { mergeTrace, traceBlocks, traceCaption, traceIcon } = load('trace', { './turnActivity': activity });
const approval = load('approval', { '../../api/ids': ids, './webScope': load('webScope'), '../evidence/ticket': load('../evidence/ticket') });
const { webFeed } = load('webFeed', { '../../api/ids': ids, './approval': approval });

function group(after, last, steps = [], through) {
  return { after, last_id: last, steps, thoughts: 0, ...(through === undefined ? {} : { through }) };
}

test('trace captions keep the operation and icon through completion and omit counts', () => {
  const current = { turn_id: 7, name: 'read_file', target: 'verify.py' };
  const steps = [{ name: current.name, target: current.target, succeeded: 1, failed: 13 }];
  const finished = group(0, 8, steps);
  assert.equal(traceCaption(group(0, 0), current), '正在读取 verify.py');
  assert.equal(traceCaption(finished), '已读取 verify.py');
  assert.equal(traceIcon(current.name), 'doc');
  assert.equal(traceIcon(finished.steps.at(-1).name), traceIcon(current.name));

  const tools = [steps[0], { name: 'run_command', target: 'verify.py', succeeded: 12, failed: 24 },
    { name: 'search_web', succeeded: 0, failed: 31 }];
  const compact = traceCaption(group(0, 9, tools));
  const oneEach = tools.map(step => ({ ...step, succeeded: Number(!!step.succeeded), failed: Number(!!step.failed) }));
  assert.equal(compact, traceCaption(group(0, 9, oneEach)));
  assert.doesNotMatch(compact, /(?:执行|工具)\s*\d|\d\s*[次项步]|失败|未成功/);
  const failed = traceCaption(group(0, 10, [tools.at(-1)]));
  assert.equal(failed, traceCaption(group(0, 10, [oneEach.at(-1)])));
  assert.match(failed, /^尝试/);
  assert.doesNotMatch(failed, /\d|失败|未成功/);
});

test('comment boundaries keep trace order and the live tail keeps its key when the first operation arrives', () => {
  const comments = [{ kind: 'comment', id: 11, text: '先读取配置。' },
    { kind: 'comment', id: 16, text: '接着执行验证。' }];
  const first = group(0, 9, [], 11);
  const second = group(11, 14, [], 16);
  const trace = { turn_id: 7, groups: [first, second] };
  const order = blocks => blocks.map(block => block.kind === 'comment'
    ? ['comment', block.id] : ['tools', block.group.after, block.group.last_id, block.live]);
  const waiting = traceBlocks(trace, comments, true);
  assert.deepEqual(order(waiting), [
    ['tools', 0, 9, false], ['comment', 11], ['tools', 11, 14, false], ['comment', 16], ['tools', 16, 0, true],
  ]);
  const next = { ...trace, groups: [...trace.groups, group(16, 19, [{ name: 'run_command', succeeded: 1, failed: 0 }])] };
  const running = traceBlocks(next, comments, true);
  assert.deepEqual(order(running).slice(0, -1), order(waiting).slice(0, -1));
  assert.deepEqual(order(running).at(-1), ['tools', waiting.at(-1).group.after, 19, true]);
  assert.deepEqual(order(traceBlocks(next, comments, false)).at(-1), ['tools', 16, 19, false]);
  assert.deepEqual(order(traceBlocks(undefined, [], true)), [['tools', 0, 0, true]]);
  assert.deepEqual(traceBlocks(undefined, [], false), []);
});

test('overlapping older and newer 48-item pages merge by ID in chronological order', () => {
  function items(first, page) {
    return Array.from({ length: 48 }, (_, index) => ({ kind: 'thought', id: first + index, text: page }));
  }
  const oldest = items(1, 'older');
  const initial = items(41, 'initial');
  const newest = items(81, 'latest');
  const merged = mergeTrace(mergeTrace(oldest, initial), newest);
  assert.deepEqual(merged.map(item => item.id), Array.from({ length: 128 }, (_, index) => index + 1));
  assert.equal(merged.find(item => item.id === 45).text, 'initial');
  assert.equal(merged.find(item => item.id === 84).text, 'latest');
  assert.deepEqual(mergeTrace(oldest, mergeTrace(merged, newest)), merged);
  assert.deepEqual(mergeTrace(items(1, 'before'), items(49, 'after')).map(item => item.id),
    Array.from({ length: 96 }, (_, index) => index + 1));
});

const connection = { id: 'test' };
const row = (id, turn_id, role = 'user', content = `Message ${id}`) => ({ id, turn_id, role, content });

test('settled receipts appear once in the original action group without hiding an open decision', () => {
  const workspace = (char, status) => ({ id: char.repeat(32), kind: 'workspace', status,
    workspace_op: 'register_project', digest: char.repeat(64) });
  const expired = { ...workspace('a', 'expired'), policy_changed: true };
  const done = workspace('b', 'succeeded');
  const pending = workspace('c', 'pending');
  const early = workspace('d', 'rejected');
  const steps = [{ name: 'list_projects', succeeded: 1, failed: 0 }];
  const groups = [group(0, 2, steps, 4), group(4, 7, steps)];
  const history = [row(1, 7), row(3, 7, 'approval', early), { ...row(4, 7, 'assistant'), phase: 'commentary' },
    row(5, 7, 'approval', expired), row(6, 7, 'approval', pending), row(8, 7, 'assistant'), row(9, 8),
    row(10, 7, 'approval', done)];
  const build = (rows, known) => webFeed(rows, known, new Map(), t => t === 7,
    undefined, undefined, undefined, new Map([[7, { turn_id: 7, groups }]]));
  const feed = build(history, [done, pending]);
  assert.deepEqual(feed.map(entry => entry.id), [1, 'tools-7', 8, pending.id, 9]);
  assert.deepEqual(feed[1].receipts.get(0).map(item => item.id), [3]);
  assert.deepEqual(feed[1].receipts.get(4).map(item => item.id), [5, 10]);
  assert.equal(feed[1].receipts.get(4)[1].detail, done);
  const reload = build(history, []);
  assert.equal(reload[1].receipts.get(4)[1].detail, undefined);
  assert.equal(approval.approvalTitle(reload[1].receipts.get(4)[1].record), '登记工程');
  assert.equal(approval.webApprovalState(expired), '已失效');
  assert.equal(traceCaption(groups[1], null, false, ['登记工程', '登记工程']), '已查看工程并登记工程');
  assert.equal(build(history.slice(1), []).find(item => item.id === done.id)?.role, 'operation');
  for (const status of ['pending', 'running', 'failed', 'unknown']) {
    const stillVisible = build(history, [{ ...done, status }]);
    assert.equal(stillVisible.filter(item => item.id === done.id).length, 1);
    assert.equal(stillVisible[1].receipts.get(4).length, 1);
  }
  for (const changed of [{ ...done, digest: 'd'.repeat(64) }, { ...done, kind: 'run_command', terminal_op: 'start', running: true }]) {
    assert.equal(build(history, [changed]).filter(item => item.id === done.id).length, 1);
  }
});

test('an approval without a corresponding tool group stays directly accessible', () => {
  const item = { id: '1'.repeat(32), status: 'succeeded', kind: 'run_command' };
  const history = [row(1, 7), row(3, 7, 'approval', item), row(4, 7, 'assistant')];
  const steps = [{ name: 'read_file', succeeded: 1, failed: 0 }];
  for (const groups of [[], [group(0, 2, [], 4)], [group(4, 5, steps)]]) {
    const feed = webFeed(history, [], new Map(), () => groups.length > 0, undefined, undefined, undefined,
      new Map([[7, { turn_id: 7, groups }]]));
    assert.equal(feed.at(-1).id, item.id);
  }
  const running = { ...item, terminal_op: 'start', running: true };
  const feed = webFeed([row(1, 7), row(3, 7, 'approval', running)], [], new Map(), () => true,
    undefined, undefined, undefined, new Map([[7, { turn_id: 7, groups: [group(0, 2, steps)] }]]));
  assert.equal(feed.at(-1).id, running.id);
});
const turn = { id: 7, epoch: 3, status: 'running' };
const trace = (turn_id, last) => ({ turn_id, groups: [group(0, last)] });
const editId = 'a'.repeat(32);
const savedEdit = { id: editId, turn_id: 7, path: 'verify.py', kind: 'modified' };

function chatFixture(responses) {
  const calls = [];
  const { useChat } = load('chat', { '../../api/ids': ids,
    '../../api/workspace': { WorkspaceError: class extends Error {}, async request(path) {
      calls.push(path);
      assert.ok(responses.length, `Unexpected request: ${path}`);
      return { epoch: 3, messages: [], has_more: false, turn: null, active_turn: null, ...responses.shift() };
    } },
  });
  return { chat: useChat(), calls };
}

test('compact chat uses trace=summary, keeps prior rows and prefers a current active_step', async () => {
  const exact = { turn_id: 7, name: 'read_file', target: 'verify.py' };
  const { chat, calls } = chatFixture([
    { messages: [row(12, 7), row(13, 7, 'assistant')], has_more: true, traces: [trace(7, 14)],
      turn, active_turn: turn, active_tool: { turn_id: 7, name: 'read_file' }, active_step: exact },
    { messages: [row(4, 6), row(12, 7)], traces: [trace(6, 5), trace(7, 8)], active_step: null },
    { messages: [row(16, 7, 'assistant')], traces: [trace(7, 15)], turn: { ...turn, status: 'completed' },
      active_tool: exact, active_step: null },
  ]);
  await chat.load(connection);
  assert.equal(chat.onDemand.value, true);
  assert.deepEqual(chat.activeTool.value, exact);
  await chat.older(connection);
  assert.deepEqual(chat.rows.value.map(message => message.id), [4, 12, 13]);
  assert.deepEqual(chat.traces.value.get(7), trace(7, 14));
  assert.deepEqual(chat.activeTool.value, exact);
  await chat.changes(connection);
  assert.deepEqual(chat.rows.value.map(message => message.id), [4, 12, 13, 16]);
  assert.deepEqual(chat.traces.value.get(6), trace(6, 5));
  assert.deepEqual(chat.traces.value.get(7), trace(7, 15));
  assert.equal(chat.activeTool.value, null);
  assert.deepEqual(calls, ['/chat/messages?limit=50&activity=1&thinking=1&trace=summary',
    '/chat/messages?before=12&limit=50&activity=1&thinking=1&trace=summary',
    '/chat/messages?after=13&limit=100&activity=1&thinking=1&trace=summary']);
});

test('a new epoch reloads instead of merging the prior trace, edits, and active action', async () => {
  const { chat, calls } = chatFixture([
    { messages: [row(12, 7)], traces: [trace(7, 13)], file_edits: [savedEdit], turn, active_turn: turn,
      active_step: { turn_id: 7, name: 'read_file', target: 'verify.py' }, pending_approvals: [{ id: editId, turn_id: 7 }] },
    { epoch: 4, messages: [row(30, 8)], traces: [trace(8, 31)] },
    { epoch: 4, messages: [row(28, 8)], traces: [] },
  ]);
  await chat.load(connection);
  assert.ok(chat.edits.value.has(7));
  assert.ok(chat.approvalTurns.value.has(editId));
  await chat.changes(connection);
  assert.equal(chat.epoch.value, 4);
  assert.deepEqual(chat.rows.value, [row(28, 8)]);
  assert.equal(chat.onDemand.value, true);
  assert.equal(chat.traces.value.size, 0);
  assert.equal(chat.edits.value.size, 0);
  assert.equal(chat.approvalTurns.value.size, 0);
  assert.equal(chat.activeTool.value, null);
  assert.equal(chat.activeTurn.value, null);
  assert.deepEqual(calls.slice(-2), ['/chat/messages?after=12&limit=100&activity=1&thinking=1&trace=summary',
    '/chat/messages?limit=50&activity=1&thinking=1&trace=summary']);
});

test('a combined file edit replaces receipts for its component saves only', () => {
  const earlierId = 'b'.repeat(32);
  const unrelatedId = 'c'.repeat(32);
  const pendingId = 'd'.repeat(32);
  const failedId = 'e'.repeat(32);
  const fileWrite = (id, status) => ({ id, kind: 'write_file', status, origin: 'main' });
  const first = fileWrite(earlierId, 'succeeded');
  const final = fileWrite(editId, 'succeeded');
  const unrelated = fileWrite(unrelatedId, 'succeeded');
  const pending = fileWrite(pendingId, 'pending');
  const failed = fileWrite(failedId, 'failed');
  const rows = [row(12, 7), row(13, 7, 'approval', first), row(14, 7, 'approval', final),
    row(15, 7, 'approval', unrelated), row(16, 7, 'approval', failed), row(18, 7, 'assistant')];
  const edit = { ...savedEdit, action_ids: [earlierId, editId] };
  const feed = webFeed(rows, [first, final, pending], new Map([[pendingId, 7]]), () => false,
    undefined, undefined, new Map([[7, [edit]]]));
  assert.deepEqual(feed.filter(item => item.role === 'operation').map(item => [item.id, item.content.status]), [
    [unrelatedId, 'succeeded'], [failedId, 'failed'], [pendingId, 'pending'],
  ]);
  assert.deepEqual(feed.filter(item => item.role === 'edits').map(item => item.changes), [[edit]]);
});
