import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { createRenderer, h, markRaw, nextTick, reactive, ref } = require('vue');
const ts = require('typescript');
const source = new URL('../src/features/chat/', import.meta.url);
const sideId = 'a'.repeat(32);
const path = '/side-chats/' + sideId;
const owner = 'workspace-page-client';
const connection = { id: 'workspace', origin: 'http://localhost', token: 'first', eventEpoch: 'original' };

function load(file, imports = {}, globals = {}) {
  const input = readFileSync(new URL(file, source), 'utf8');
  const code = file.endsWith('.vue') ? compileScript(parse(input, { filename: file }).descriptor, { id: file }).content : input;
  const { outputText } = ts.transpileModule(code, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  const evaluate = new Function('require', 'exports', ...Object.keys(globals), outputText);
  evaluate(name => imports[name] ?? require(name), exports, ...Object.values(globals));
  return exports;
}

class WorkspaceError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status; }
}
function transport(respond) {
  const calls = [];
  const client = {
    pageClientId: owner, WorkspaceError, messageFor: error => error.message,
    async request(url, connection, body, options) {
      const method = options?.method ?? (body === undefined ? 'GET' : 'POST');
      assert.equal(options?.headers['X-Client-ID'], owner);
      calls.push({ url, method, connection, body, options });
      return respond(url, method, body, connection);
    },
  };
  const side = load('side-chat.ts', { '../../api/ids': load('../../api/ids.ts'), '../../api/workspace': client });
  return { side, calls };
}

function listenable() {
  const listeners = new Map();
  return {
    listeners,
    addEventListener(name, fn) { listeners.set(name, fn); },
    removeEventListener(name, fn) { if (listeners.get(name) === fn) listeners.delete(name); },
    fire(name, event) { return listeners.get(name)?.(event); },
  };
}

function panel(t, respond, modelProps = {}) {
  const { side, calls } = transport(respond);
  const window = listenable();
  const document = { ...listenable(), hidden: false };
  const timers = new Map();
  const events = [];
  const focusable = () => markRaw({ focus() { document.activeElement = this; } });
  const closing = focusable();
  const input = Object.assign(focusable(), { style: {}, scrollHeight: 42, scrollTop: 0 });
  const keys = load('composerKeys.ts', {}, { InputEvent: class { constructor(type) { this.type = type; } } });
  const component = load('WebTemporaryChat.vue', {
    './side-chat': side, './composerKeys': keys, '../models/models': load('../models/models.ts'),
    '../settings/unsaved': load('../settings/unsaved.ts'), '../../app/WebIcon.vue': {}, './ComposerAction.vue': {}, './ReplyText.vue': {},
  }, {
    window, document,
    setInterval(callback, delay) { const id = Symbol(); timers.set(id, { callback, delay }); return id; },
    clearInterval(id) { timers.delete(id); },
  }).default;
  const props = reactive({ connection, visible: true, projectId: 'project', projectName: 'Project',
    modelId: 'model-a', modelName: 'Model A', reasoningEffort: 'high', ...modelProps });
  const aside = { ...component, render(_context, _cache, _props, state) {
    state.closeButton = closing;
    state.input = input;
    return null;
  } };
  const renderer = createRenderer({ createComment: () => ({}), insert(node, parent) { node.parent = parent; },
    remove() {}, parentNode: node => node.parent, nextSibling: () => null });
  const app = renderer.createApp({ render: () => h(aside, {
    ...props, onClose: () => events.push(['close']), onDraft: text => events.push(['draft', text]),
  }) });
  const mounted = app.mount({});
  let unmounted = false;
  function unmount() { if (!unmounted) { unmounted = true; app.unmount(); } }
  t.after(unmount);
  return { state: mounted.$.subTree.component.setupState, props, input, events, calls, document, window, timers, unmount };
}

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

test('the native create call still sends only its project and uses the same owner on close', async () => {
  const { side, calls } = transport(async url => url === '/side-chats' ? { id: sideId } : { closed: true });
  const native = side.useSideChats(ref(connection));
  await native.create('native-project');
  assert.deepEqual(calls[0].body, { project_id: 'native-project' });
  await native.close(sideId);
  assert.deepEqual(calls.map(call => [call.url, call.method]), [['/side-chats', 'POST'], [path, 'DELETE']]);
});

test('a legacy side session keeps its starting model and project and preserves its own draft', async t => {
  const reply = { role: 'assistant', content: 'Temporary reply.' };
  let messages = [];
  const fixture = panel(t, async (url, method, body) => {
    if (url === '/side-chats') return { id: sideId };
    if (method === 'DELETE') return { closed: true };
    if (url.endsWith('/heartbeat')) return { alive: true };
    assert.equal(url, path + '/messages');
    if (method === 'POST') { messages = [{ role: 'user', content: body.message }, reply]; return reply; }
    return { messages };
  });
  const { state, props, document, input, calls, timers, events } = fixture;
  await flush();
  assert.equal(document.activeElement, input);
  assert.deepEqual(calls[0].body, { project_id: 'project', model_id: 'model-a', reasoning_effort: 'high' });
  assert.equal([...timers.values()][0].delay, 30_000);
  props.projectId = 'changed-project';
  props.modelId = 'model-b';
  props.reasoningEffort = 'low';
  await flush();
  assert.equal(state.model, 'Model A · 高');

  const field = { value: 'two lines', selectionStart: 3, selectionEnd: 3,
    setRangeText(text, start, end) { this.value = this.value.slice(0, start) + text + this.value.slice(end); },
    dispatchEvent() { state.draft = this.value; },
  };
  state.messageEnter({ currentTarget: field, ctrlKey: true, preventDefault() {} }, state.submit);
  assert.equal(state.draft, 'two\n lines');
  state.messageEnter({ currentTarget: field, preventDefault() { assert.fail('Multiline Enter should stay local'); } }, state.submit);
  assert.equal(calls.length, 1);
  field.value = state.draft = 'One line';
  state.messageEnter({ currentTarget: field, preventDefault() {} }, state.submit);
  await flush();
  assert.deepEqual(calls[1].body, { message: 'One line' });
  assert.deepEqual(state.messages, messages);
  assert.equal(state.draft, '');

  state.draft = 'Unsaved follow-up';
  state.moveDraft(reply.content);
  assert.deepEqual(events, [['draft', reply.content]]);
  assert.equal(state.draft, 'Unsaved follow-up');
  props.visible = false;
  await flush();
  assert.equal(state.active.id, sideId);
  assert.equal(calls.filter(call => call.method === 'DELETE').length, 0);
  props.visible = true;
  await flush();
  assert.equal(document.activeElement, input);
  assert.equal(state.draft, 'Unsaved follow-up');
  assert.equal(state.messages.length, 2);
  state.dismiss();
  assert.deepEqual(events, [['draft', reply.content], ['close']]);
  fixture.unmount();
  assert.equal(timers.size, 0);
  assert.equal(fixture.window.listeners.size, 0);
  assert.deepEqual(calls.map(call => [call.url, call.method]), [
    ['/side-chats', 'POST'], [path + '/messages', 'POST'], [path + '/messages', 'GET'],
    [path + '/heartbeat', 'POST'], [path, 'DELETE'],
  ]);
  assert.equal(calls.at(-1).options.keepalive, true);
});

test('managed temporary chat follows the current main model without replacing an open session', async t => {
  const messages = [];
  let finishFirst;
  const first = new Promise(resolve => { finishFirst = resolve; });
  const fixture = panel(t, async (url, method, body) => {
    if (url === '/side-chats') return { id: sideId };
    if (method === 'DELETE') return { closed: true };
    if (method === 'GET') return { messages };
    assert.equal(url, path + '/messages');
    if (body.message === 'First question') await first;
    const reply = { role: 'assistant', content: 'Reply to ' + body.message };
    messages.push({ role: 'user', content: body.message }, reply);
    return reply;
  }, { workspaceModel: true });
  const { state, props, calls } = fixture;
  await flush();
  assert.deepEqual(calls[0].body, { project_id: 'project' });
  assert.equal(state.model, 'Model A · 高');
  state.draft = 'First question';
  state.submit();
  assert.equal(state.active.busy, true);
  props.projectId = 'changed-project';
  props.modelId = 'model-b';
  props.modelName = 'Model B';
  props.reasoningEffort = undefined;
  props.effectiveEffort = 'low';
  await flush();
  assert.equal(state.model, 'Model B · 低');
  assert.equal(state.active.id, sideId);
  assert.equal(state.active.busy, true);
  finishFirst();
  await flush();

  state.draft = 'Second question';
  props.disabled = true;
  await flush();
  assert.equal(state.model, 'Model B · 低');
  assert.equal(state.canSend, false);
  props.disabled = false;
  props.modelId = undefined;
  await flush();
  assert.equal(state.canSend, false);
  assert.equal(state.draft, 'Second question');
  props.modelId = 'model-b';
  props.reasoningEffort = 'max';
  await flush();
  assert.equal(state.model, 'Model B · 最高');
  state.submit();
  await flush();
  assert.deepEqual(calls.filter(call => call.method === 'POST').map(call => call.body), [
    { project_id: 'project' }, { message: 'First question' }, { message: 'Second question' },
  ]);
  assert.equal(state.active.id, sideId);
  assert.deepEqual(state.messages, messages);
});

test('same-workspace reconnect reconciles an unconfirmed send without resubmitting and preserves new input', async t => {
  const fixture = panel(t, async (url, method, body, current) => {
    if (url === '/side-chats') return { id: sideId };
    if (method === 'DELETE') return { closed: true };
    if (url.endsWith('/heartbeat')) return { alive: true };
    if (method === 'POST' || current.token === 'first') throw new TypeError('Response lost');
    return { messages: [{ role: 'user', content: 'Sent before reconnect' }, { role: 'assistant', content: 'Recovered' }] };
  });
  const { state, props, calls } = fixture;
  await flush();
  state.draft = 'Sent before reconnect';
  state.submit();
  await flush();
  assert.equal(state.active.unconfirmed, true);
  assert.equal(state.canSend, false);
  state.draft = 'New input during reconnect';
  props.connection = { ...connection, token: 'renewed' };
  await flush();
  assert.equal(state.active.id, sideId);
  assert.equal(state.active.unconfirmed, false);
  assert.equal(state.messages[1].content, 'Recovered');
  assert.equal(state.draft, 'New input during reconnect');
  assert.equal(calls.filter(call => call.url === path + '/messages' && call.method === 'POST').length, 1);
  assert.deepEqual(calls.filter(call => call.connection.token === 'renewed').map(call => call.url), [path + '/heartbeat', path + '/messages']);
});

test('an expired heartbeat ends the active session while keeping the draft available until close', async t => {
  const { state, window, calls } = panel(t, async url => {
    if (url === '/side-chats') return { id: sideId };
    assert.equal(url, path + '/heartbeat');
    throw new WorkspaceError(404);
  });
  await flush();
  state.draft = 'Copy after expiry';
  await window.fire('online');
  await flush();
  assert.equal(state.active, undefined);
  assert.match(state.ended, /已结束/);
  assert.equal(state.draft, 'Copy after expiry');
  assert.equal(state.canSend, false);
  assert.equal(calls.length, 2);
});

test('unmount deletes a session whose create response arrives after close', async t => {
  let release;
  const creation = new Promise(resolve => { release = resolve; });
  const fixture = panel(t, async url => url === '/side-chats' ? creation : { closed: true });
  assert.equal(fixture.state.creating, true);
  fixture.state.dismiss();
  fixture.unmount();
  release({ id: sideId });
  await flush();
  assert.deepEqual(fixture.events, [['close']]);
  assert.deepEqual(fixture.calls.map(call => [call.url, call.method]), [['/side-chats', 'POST'], [path, 'DELETE']]);
  assert.equal(fixture.calls[1].options.keepalive, true);
});
