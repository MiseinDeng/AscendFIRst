import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { effectScope, nextTick, ref, shallowRef } = require('vue');
const ts = require('typescript');
const ids = { isWorkspaceId: id => typeof id === 'string' && /^[0-9a-f]{32}$/.test(id) };
const originalStream = 'a'.repeat(32);
const nextStream = 'b'.repeat(32);
const thinkingStream = 'c'.repeat(32);

function load(path, imports, globals = {}) {
  const source = readFileSync(new URL(path, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', ...Object.keys(globals), outputText)(
    name => imports[name] ?? require(name), exports, ...Object.values(globals));
  return exports;
}

const { turnActivities } = load('../src/features/chat/turnActivity.ts', {});
const batcher = load('../src/vendor/streamDeltaBatcher.ts', {});
const deliveryDownload = load('../src/features/evidence/download.ts', { '../../api/ids': ids });
const deliveryButton = {};

function loadReplyDelivery(request = () => assert.fail('Unexpected ticket lookup'), downloadDelivery = () => assert.fail('Unexpected download')) {
  return load('../src/features/chat/replyDelivery.ts', {
    '../../api/workspace': { request },
    '../evidence/download': { ...deliveryDownload, downloadDelivery },
  });
}

function loadReplyMarkdown() {
  return load('../src/features/chat/replyMarkdown.ts', {
    'markdown-it': { default: require('markdown-it') }, temml: {}, './ReplyCode.vue': { default: {} },
    './ReplyDeliveryLink.vue': { default: deliveryButton }, './replyDelivery': loadReplyDelivery(),
  });
}

function fixture(t, native = false, withThinking = false) {
  const attempts = [];
  const requests = [];
  const timers = new Map();
  let timerId = 0;
  const { useMainTurn } = load('../src/features/chat/useMainTurn.ts', {
    '../../api/ids': ids,
    '../../vendor/streamDeltaBatcher': batcher,
    '../../api/workspace': {
      messageFor: error => error.message,
      readChatStream(connection, id, signal, append) {
        return new Promise((resolve, reject) => attempts.push({ connection, id, signal, append, resolve, reject }));
      },
      async request(path, _connection, body) {
        requests.push([path, body]);
        return { turn_id: body.turn_id, stopping: true };
      },
    },
    '../../platform/desktop': { desktop: { available: native } },
    './turnActivity': { turnActivities },
  }, {
    window: { setTimeout(fn, delay) { const id = ++timerId; timers.set(id, { fn, delay }); return id; } },
    clearTimeout: id => { timers.delete(id); },
  });
  const connection = shallowRef({ id: 'test', origin: 'http://fixture', token: 'fixture' });
  const activeTurn = ref({ id: 1, status: 'running', epoch: 0, stream_id: originalStream, stream_phase: 'final',
    ...(withThinking ? { thinking_stream_id: thinkingStream } : {}) });
  const chat = {
    activeTurn, rows: ref([]), latest: ref(null), epoch: ref(0), inFlight: ref(true), queue: ref([]),
    traces: ref(new Map()),
    timelines: ref(new Map()), toolRuns: ref(new Map()), activeTool: ref(null), thinking: ref(new Map()),
  };
  const scope = effectScope();
  const turn = scope.run(() => useMainTurn(chat, connection, ref(false), () => {}, error => assert.fail(error)));
  t.after(() => scope.stop());
  function fireTimer() {
    assert.equal(timers.size, 1);
    const [id, timer] = timers.entries().next().value;
    timers.delete(id);
    timer.fn();
    return timer.delay;
  }
  return { ...turn, connection, chat, activeTurn, attempts, requests, timers, fireTimer };
}

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

test('Web does not insert a status row between tool calls or while waiting for the first chunk', t => {
  const { status, chat, activeTurn } = fixture(t);
  assert.equal(status.value, '');
  chat.activeTool.value = { turn_id: 1 };
  assert.equal(status.value, '');
  chat.activeTool.value = null;
  assert.equal(status.value, '');
  activeTurn.value.waiting_ticket_id = 'b'.repeat(32);
  assert.equal(status.value, '正在等待工单结果');
  activeTurn.value.stopping = true;
  assert.equal(status.value, '正在停止本轮');
  activeTurn.value = null;
  chat.latest.value = { id: 1, status: 'failed' };
  chat.inFlight.value = false;
  assert.equal(status.value, '本轮处理失败');
  chat.latest.value.status = 'interrupted';
  assert.equal(status.value, '本轮已中断');
  chat.traces.value.set(1, { turn_id: 1, groups: [], stopped: true });
  assert.equal(status.value, '', 'Interrupted trace already carries its own status');
});

test('partial closing fences do not add a temporary code line or change the saved source', () => {
  const { renderReply } = loadReplyMarkdown();
  for (const fence of ['~~~', '```', '````']) {
    const prefix = fence + 'toml\ntimeout = 60\n';
    const source = (tail, streaming = true) => renderReply(prefix + tail, streaming)[0].props.source;
    for (let n = 0; n <= fence.length; ++n) assert.equal(source(fence.slice(0, n)), 'timeout = 60');
    assert.equal(source('  ' + fence.slice(0, 2)), 'timeout = 60');
    assert.equal(source(fence[0] + 'x'), 'timeout = 60\n' + fence[0] + 'x');
    assert.equal(source(fence[0] + '\n'), 'timeout = 60\n' + fence[0]);
    assert.equal(source(fence[0], false), 'timeout = 60\n' + fence[0]);
  }
});

test('committed Markdown file references preserve their original target for a click', () => {
  const { renderReply } = loadReplyMarkdown();
  const clicks = [];
  const content = '[接口说明](DEPLOY.md#L177) [示例](<C:/Project Name/README.md:42>) [项目主页](https://example.test/docs)';
  const rendered = renderReply(content, false, href => clicks.push(href));
  assert.deepEqual(clicks, []);
  const children = rendered[0].children.flat(Infinity);
  const links = children.filter(node => node.type === 'button');
  assert.deepEqual(links.map(link => link.children[0]), ['接口说明', '示例']);
  assert.ok(links.every(link => !link.props.href && link.props['aria-haspopup'] === 'dialog'));
  for (const link of links) link.props.onClick({ detail: 0 });
  assert.deepEqual(clicks, ['DEPLOY.md#L177', 'C:/Project%20Name/README.md:42']);
  const website = children.find(node => node.type === 'a');
  assert.equal(website.props.href, 'https://example.test/docs');
  assert.equal(website.props.rel, 'noopener noreferrer');

  assert.ok(!renderReply(content, true, href => clicks.push(href))[0].children.flat(Infinity).some(node => node.type === 'button'));
  assert.ok(!renderReply(content)[0].children.flat(Infinity).some(node => node.type === 'button'));
});

test('unsafe schemes, credentials and network paths create no file or web navigation', () => {
  const { renderReply } = loadReplyMarkdown();
  for (const href of ['file:///C:/secret.md#L5', 'javascript%3Asecret.md', '//server/secret.md', '/%2fserver/secret.md',
    '%5c%5cserver/secret.md', 'https://user:token@example.test/secret.md', 'user%40host/secret.md',
    'data:text/html,secret.md', 'unknown:/secret.md']) {
    const [line] = renderReply(`[引用](${href})`, false, () => assert.fail(href));
    assert.ok(!line.children.flat(Infinity).some(node => node.type === 'button' || node.type === 'a'), href);
  }
});

test('only exact delivery paths become controls in committed Markdown', () => {
  const { renderReply } = loadReplyMarkdown();
  const connection = { id: 'test', origin: 'http://fixture', token: 'fixture' };
  const href = `/api/tickets/${originalStream}/deliveries/${nextStream}`;
  const controls = nodes => nodes.flat(Infinity).flatMap(node => [
    ...(node?.type === deliveryButton ? [node] : []),
    ...(Array.isArray(node?.children) ? controls(node.children) : []),
  ]);
  const text = `交付：${href}。\n\n\`${href}\`与[冻结版](${href})。`;
  const found = controls(renderReply(text, false, undefined, connection));
  assert.equal(found.length, 3);
  assert.deepEqual(found.map(node => node.props.href), [href, href, href]);
  assert.equal(new Set(found.map(node => node.key)).size, 3);
  assert.deepEqual(controls(renderReply(text, true, undefined, connection)), []);
  assert.deepEqual(controls(renderReply(text)), []);
  assert.deepEqual(controls(renderReply(`\`\`\`text\n${href}\n\`\`\``, false, undefined, connection)), []);
  assert.deepEqual(controls(renderReply(`[\`${href}\`](https://example.test)`, false, undefined, connection)), []);
  for (const wrong of [`${href}?`, `${href}?download=1`, `${href}#L2`, `${href}/extra`, `${href}%20`, `${href}0`,
    `https://example.test${href}`, `/other${href}`, `//example.test${href}`, `x:${href}`]) {
    assert.deepEqual(controls(renderReply(`${wrong}\n\n\`${wrong}\` [目标](${wrong})`, false, undefined, connection)), [], wrong);
  }
  const [line] = renderReply(`[外部](https://example.test${href}) [工程文件](/README.md#L2) [伪造](${href}#L2)`,
    false, () => {}, connection);
  assert.equal(line.children.flat(Infinity).find(node => node.type === 'a').props.href, `https://example.test${href}`);
  assert.deepEqual(line.children.flat(Infinity).filter(node => node.type === 'button').map(node => node.children[0]), ['工程文件']);
});

test('reply download resolves the exact frozen version and fails closed on a mismatched server record', async () => {
  const connection = { id: 'test', origin: 'http://fixture', token: 'fixture' };
  const signal = new AbortController().signal;
  const digest = 'd'.repeat(64);
  const href = `/api/tickets/${originalStream}/deliveries/${nextStream}`;
  const wanted = { id: nextStream, ticket_id: originalStream, digest };
  const another = { ...wanted, id: thinkingStream };
  const requests = [];
  const downloads = [];
  let state = { id: originalStream, deliveries: [another, wanted] };
  const { downloadReplyDelivery } = loadReplyDelivery(async (...args) => {
    requests.push(args);
    return state;
  }, async (...args) => { downloads.push(args); });
  await assert.rejects(downloadReplyDelivery(connection, `${href}?`, signal), /交付链接无效/);
  assert.deepEqual(requests, []);
  await downloadReplyDelivery(connection, href, signal);
  assert.deepEqual(requests, [[`/tickets/${originalStream}`, connection, undefined, { signal }]]);
  assert.deepEqual(downloads, [[connection, deliveryDownload.ticketDeliveryReference(originalStream, nextStream, digest)]]);
  for (const wrong of [{ id: thinkingStream, deliveries: [wanted] }, { id: originalStream, deliveries: [another] },
    { id: originalStream, deliveries: [{ ...wanted, ticket_id: thinkingStream }] },
    { id: originalStream, deliveries: [{ ...wanted, digest: 'incorrect' }] }]) {
    state = wrong;
    await assert.rejects(downloadReplyDelivery(connection, href, signal), /无法核对该工单的交付版本/);
  }
  assert.equal(downloads.length, 1);
});

test('a dropped Web preview keeps visible text and replaces it without duplicating the replayed prefix', async t => {
  const { preview, attempts, requests, timers, fireTimer } = fixture(t);
  const first = attempts[0];
  first.append('原始片段');
  assert.equal(preview.value, '原始片段');
  first.reject(new TypeError('Connection reset'));
  await flush();
  assert.equal(preview.value, '原始片段');
  assert.equal(fireTimer(), 250);

  const replay = attempts[1];
  assert.equal(replay.id, originalStream);
  assert.equal(replay.connection, first.connection);
  replay.append('原始');
  assert.equal(preview.value, '原始片段');
  replay.append('片段');
  assert.equal(timers.size, 0);
  replay.append('和续文');
  assert.equal(fireTimer(), 32);
  assert.equal(preview.value, '原始片段和续文');
  replay.resolve();
  await flush();
  assert.equal(timers.size, 0);
  assert.deepEqual(requests, []);
});

test('Web retries 503 with backoff and cancels on stream changes, connection changes and stop', async t => {
  const { activeTurn, connection, preview, attempts, requests, timers, fireTimer, stopTurn } = fixture(t);
  attempts[0].resolve('retry');
  await flush();
  assert.equal(fireTimer(), 250);
  attempts[1].resolve('retry');
  await flush();
  assert.equal(fireTimer(), 500);
  attempts[2].resolve('retry');
  await flush();
  assert.equal(timers.size, 1);

  activeTurn.value = { ...activeTurn.value, id: 2, stream_id: nextStream };
  await nextTick();
  assert.equal(attempts[2].signal.aborted, true);
  assert.equal(timers.size, 0);
  assert.equal(attempts[3].id, nextStream);
  attempts[3].append('第二轮');
  assert.equal(preview.value, '第二轮');

  connection.value = { ...connection.value, token: 'replacement' };
  await nextTick();
  assert.equal(attempts[3].signal.aborted, true);
  assert.equal(preview.value, '');
  assert.equal(attempts[4].connection, connection.value);
  attempts[4].append('第二轮');
  await stopTurn();
  attempts[4].reject(new Error('Closed'));
  await flush();
  assert.equal(attempts[4].signal.aborted, true);
  assert.equal(preview.value, '');
  assert.equal(timers.size, 0);
  assert.deepEqual(requests, [['/chat/stop', { turn_id: 2 }]]);
});

test('a dropped desktop preview keeps the existing no-retry behavior', async t => {
  const { preview, attempts, timers } = fixture(t, true);
  attempts[0].append('原始片段');
  attempts[0].reject(new TypeError('Connection reset'));
  await flush();
  assert.equal(preview.value, '');
  assert.equal(timers.size, 0);
});

test('Web thinking retries independently, replaces its replay prefix and retires when saved', async t => {
  const { activeTurn, chat, preview, thinking, thinkingTurn, processes, attempts, fireTimer } = fixture(t, false, true);
  const [answer, thought] = attempts;
  assert.deepEqual(attempts.map(attempt => attempt.id), [originalStream, thinkingStream]);
  assert.equal(thinkingTurn.value, 1);
  assert.equal(processes.value.get(1).hasThinking, true);
  thought.append('正在核对');
  answer.append('最终文字');
  assert.equal(thinking.value, '正在核对');
  assert.equal(preview.value, '最终文字');
  thought.reject(new Error('Connection reset'));
  await flush();
  assert.equal(fireTimer(), 250);
  const resumed = attempts.at(-1);
  assert.equal(resumed.id, thinkingStream);
  resumed.append('正在');
  resumed.append('核对');
  resumed.append('信息');
  assert.equal(fireTimer(), 60);
  assert.equal(thinking.value, '正在核对信息');

  chat.rows.value = [{ id: 2, turn_id: 1, role: 'assistant', phase: 'final', content: '最终文字' }];
  chat.thinking.value.set(1, { turn_id: 1, items: [{ id: 2, text: '正在核对信息' }] });
  activeTurn.value = null;
  await nextTick();
  assert.equal(resumed.signal.aborted, true);
  assert.equal(thinking.value, '');
  assert.deepEqual(processes.value.get(1).parts, [{ kind: 'thought', id: 2, text: '正在核对信息' }]);
  assert.equal(processes.value.get(1).answered, true);
});

test('Web discards a replaced or stopped thought stream and desktop never reads it', async t => {
  const { activeTurn, attempts, stopTurn, thinking, thinkingTurn } = fixture(t, false, true);
  const first = attempts[1];
  first.append('旧片段');
  activeTurn.value = { ...activeTurn.value, thinking_stream_id: nextStream };
  await nextTick();
  assert.equal(first.signal.aborted, true);
  assert.equal(thinking.value, '');
  const current = attempts.at(-1);
  assert.equal(current.id, nextStream);
  current.append('新片段');
  first.append('迟到片段');
  assert.equal(thinking.value, '新片段');
  await stopTurn();
  assert.equal(current.signal.aborted, true);
  assert.equal(thinkingTurn.value, undefined);
  assert.equal(thinking.value, '');

  const desktop = fixture(t, true, true);
  assert.deepEqual(desktop.attempts.map(attempt => attempt.id), [originalStream]);
  assert.equal(desktop.thinkingTurn.value, undefined);
});

test('thinking snapshots replay in dispatch order even when a tool call had no commentary', () => {
  const rows = [
    { id: 1, turn_id: 1, role: 'user', content: '问题' },
    { id: 5, turn_id: 1, role: 'assistant', phase: 'commentary', content: '查阅来源' },
    { id: 7, turn_id: 1, role: 'assistant', phase: 'final', content: '答复' },
    { id: 8, turn_id: 2, role: 'user', content: '另一个问题' },
  ];
  const steps = [
    { id: 3, name: 'read_file', status: 'succeeded' },
    { id: 6, name: 'search_web', status: 'succeeded' },
  ];
  const items = [
    { id: 2, text: '<script>文字原样保留</script>' },
    { id: 5, text: '先检查公开来源' },
    { id: 7, text: '可以完成答复' },
  ];
  const processes = turnActivities(rows, new Map([[1, { steps }]]), new Map(), null, undefined,
    new Map([[1, { items, omitted: 1 }], [2, { items: [{ id: 9, text: ' ' }] }]]));
  const { parts, answered, thinkingOmitted } = processes.get(1);
  assert.deepEqual(parts.map(part => part.kind === 'tools' ? part.steps[0].id : [part.kind, part.id]), [
    ['thought', 2], 3, ['thought', 5], ['comment', 5], 6, ['thought', 7],
  ]);
  assert.equal(parts[0].text, items[0].text);
  assert.equal(answered, true);
  assert.equal(thinkingOmitted, 1);
  assert.equal(processes.has(2), false);
  const { webFeed } = load('../src/features/chat/webFeed.ts', {
    '../../api/ids': ids, './approval': { isWorkApproval: () => false },
  });
  assert.deepEqual(webFeed(rows, [], new Map(), turn => processes.has(turn)).map(row => row.id), [1, 'tools-1', 7, 8]);
  const live = turnActivities([], new Map(), new Map(), null, 3, undefined, 3);
  assert.deepEqual(webFeed([], [], new Map(), turn => live.has(turn), 3, 3).map(row => row.id), ['tools-3', 'preview-3']);
});

test('only the main Web page requests and replays thinking, retaining newer overlapping snapshots', async () => {
  const paths = [];
  const latest = { turn_id: 1, items: [{ id: 2, text: '第一段' }, { id: 4, text: '最新一段' }] };
  const page = (id, thinking, has_more = false) => ({ epoch: 1, has_more, turn: null, thinking,
    messages: [{ id, turn_id: 1, role: 'assistant', content: '公开答复' }] });
  const pages = [page(4, [latest], true), page(2, [{ ...latest, items: latest.items.slice(0, 1) }]), page(4, [latest])];
  const { useChat } = load('../src/features/chat/chat.ts', {
    '../../api/ids': ids, '../../api/workspace': { async request(path) { paths.push(path); return pages.shift(); } },
  });
  const connection = { id: 'fixture' };
  const web = useChat(true, true, true);
  await web.load(connection);
  assert.deepEqual(web.thinking.value.get(1), latest);
  await web.older(connection);
  assert.deepEqual(web.thinking.value.get(1), latest);
  assert.deepEqual(web.ordered.value.map(row => row.text), ['公开答复', '公开答复']);
  web.clear();
  assert.equal(web.thinking.value.size, 0);

  const desktop = useChat(true);
  await desktop.load(connection);
  assert.equal(desktop.thinking.value.size, 0);
  assert.deepEqual(paths, [
    '/chat/messages?limit=50&activity=1&thinking=1',
    '/chat/messages?before=4&limit=50&activity=1&thinking=1',
    '/chat/messages?limit=50&activity=1',
  ]);
});

test('sparse thinking snapshots keep known items and older pages fill gaps without rewinding text', async () => {
  const paths = [];
  const thought = (id, text) => ({ id, text });
  const first = thought(3, 'already displayed');
  const redacted = thought(3, '[redacted]');
  const earlier = thought(1, 'previously omitted');
  const newer = thought(6, 'retained after stopping');
  const snapshot = (items, omitted) => ({ turn_id: 1, items, omitted });
  const page = (messages, items, omitted, has_more = false) => ({ epoch: 1, has_more, turn: null,
    messages, thinking: [snapshot(items, omitted)] });
  const pages = [
    page([{ id: 5, turn_id: 1, role: 'assistant', content: 'Reply' }], [first], 1, true),
    page([], [], 2),
    page([], [redacted, newer], 1),
    page([{ id: 2, turn_id: 1, role: 'user', content: 'Question' }], [earlier, first], 0),
  ];
  const { useChat } = load('../src/features/chat/chat.ts', {
    '../../api/ids': ids, '../../api/workspace': { async request(path) { paths.push(path); return pages.shift(); } },
  });
  const connection = { id: 'fixture' };
  const web = useChat(true, true, true);
  await web.load(connection);
  await web.changes(connection);
  assert.deepEqual(web.thinking.value.get(1), snapshot([first], 1));
  await web.changes(connection);
  assert.deepEqual(web.thinking.value.get(1), snapshot([redacted, newer], 1));
  await web.older(connection);
  assert.deepEqual(web.thinking.value.get(1), snapshot([earlier, redacted, newer], 0));
  assert.deepEqual(paths.slice(1), [
    '/chat/messages?after=5&limit=100&activity=1&thinking=1',
    '/chat/messages?after=5&limit=100&activity=1&thinking=1',
    '/chat/messages?before=5&limit=50&activity=1&thinking=1',
  ]);
});

test('the preview reader marks 503 as retryable and leaves 404 and a normal end terminal', async () => {
  const responses = [
    new Response(null, { status: 503 }),
    new Response(null, { status: 404 }),
    new Response('完整回复', { headers: { 'Content-Type': 'text/plain' } }),
  ];
  const { readChatStream } = load('../src/api/workspace.ts', {
    '../platform/desktop': { desktop: {} }, './ids': ids,
  }, { fetch: async () => responses.shift() });
  const connection = { origin: 'http://fixture', token: 'fixture' };
  const signal = new AbortController().signal;
  const chunks = [];
  const read = () => readChatStream(connection, originalStream, signal, chunk => chunks.push(chunk));
  assert.equal(await read(), 'retry');
  assert.equal(await read(), undefined);
  assert.equal(await read(), undefined);
  assert.deepEqual(chunks, ['完整回复']);
});
