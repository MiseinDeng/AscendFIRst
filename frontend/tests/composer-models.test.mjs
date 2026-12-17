import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { effectScope, nextTick, reactive } = require('vue');
const ts = require('typescript');
const chatSource = new URL('../src/features/chat/', import.meta.url);

function load(name, { imports = {}, storage } = {}) {
  const { outputText } = ts.transpileModule(readFileSync(new URL(name, chatSource), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const exports = {};
  new Function('require', 'exports', 'sessionStorage', outputText)(
    path => path in imports ? imports[path] : require(path), exports, storage);
  return exports;
}

const workspace = id => ({ id, name: id, origin: '', token: 'private-workspace-token' });
const catalog = [
  { id: 'default', model: 'default-model', default: true },
  { id: 'alternate', model: 'alternate-model' },
  { id: 'specialist', model: 'specialist-model' },
];
const effortCatalog = catalog.map(item => item.id === 'alternate'
  ? { ...item, reasoning_efforts: ['low', 'high', 'max'], reasoning_effort: 'high' } : item);

function memoryStorage() {
  const values = new Map();
  return {
    values, getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key),
  };
}

function composer(t, useComposerModels, connection, models = catalog, settings = {}) {
  const scope = effectScope();
  const props = reactive({ connection, catalog: models, ...settings });
  const model = scope.run(() => useComposerModels(props));
  t.after(() => scope.stop());
  return { props, model };
}

test('a legacy workspace keeps optional role choices across a reload', async t => {
  const storage = memoryStorage();
  const loadComposer = () => load('composerModels.ts', { storage }).useComposerModels;
  const { model } = composer(t, loadComposer(), workspace('first'));
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.roleModels.value, {});
  await model.selectRole('planner', 'specialist');
  await model.selectRole('coder', 'default');
  await model.select('alternate');
  assert.equal(model.active.value.id, 'alternate');
  assert.deepEqual(model.roleModels.value, { planner: 'specialist', coder: 'default' });
  assert.deepEqual(model.submission.value, { model_id: 'alternate',
    role_models: { planner: 'specialist', coder: 'default' }, model_efforts: {} });
  assert.deepEqual([...storage.values.values()].map(value => JSON.parse(value)), [
    { planner: 'specialist', coder: 'default', main: 'alternate' },
  ]);

  const reloaded = composer(t, loadComposer(), workspace('first')).model;
  assert.equal(reloaded.active.value.id, 'alternate');
  assert.deepEqual(reloaded.roleModels.value, { planner: 'specialist', coder: 'default' });
  await reloaded.selectRole('planner', '');
  await reloaded.selectRole('coder', '');
  assert.deepEqual(reloaded.roleModels.value, {});
  await assert.rejects(reloaded.selectRole('main', ''), /模型已不可用/);
  await assert.rejects(reloaded.selectRole('coder', 'missing'), /模型已不可用/);
});

test('a connected Codex executor is selectable only for server-managed planning and coding', async t => {
  const { useComposerModels } = load('composerModels.ts', { storage: memoryStorage() });
  const codex = { id: 'codex-cli', executor: 'codex-cli', protocol: 'codex-cli', roles: ['planner', 'coder'],
    name: 'Codex CLI', model: 'gpt-6.2-sol' };
  const saves = [];
  const { props, model } = composer(t, useComposerModels, workspace('codex'), catalog, {
    modelSelection: {},
    saveModelSelection(role, id, effort) {
      saves.push({ role, id, effort });
      const role_models = { ...props.modelSelection.role_models };
      if (id) role_models[role] = id;
      else delete role_models[role];
      props.modelSelection = { role_models };
    },
  });
  await assert.rejects(model.selectRole('planner', codex.id), /模型已不可用/);
  props.catalog = [...catalog, codex];
  assert.deepEqual(model.roleModels.value, {});
  await assert.rejects(model.select(codex.id), /模型已不可用/);
  await assert.rejects(model.selectRole('planner', codex.id, 'high'), /不支持这个推理强度/);
  await model.selectRole('planner', codex.id);
  await model.selectRole('coder', 'specialist');
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.roleModels.value, { planner: codex.id, coder: 'specialist' });
  props.catalog = catalog;
  assert.deepEqual(model.roleModels.value, { coder: 'specialist' });
  props.modelSelection = { role_models: { coder: 'specialist' } };
  props.catalog = [...catalog, codex];
  assert.deepEqual(model.roleModels.value, { coder: 'specialist' });
  assert.deepEqual(saves, [
    { role: 'planner', id: codex.id, effort: undefined },
    { role: 'coder', id: 'specialist', effort: undefined },
  ]);
});

test('an ordinary provider model may use the Codex integration identifier as its own ID', async t => {
  const { useComposerModels } = load('composerModels.ts', { storage: memoryStorage() });
  const { model } = composer(t, useComposerModels, workspace('ordinary-codex-id'), [
    ...catalog, { id: 'codex-cli', protocol: 'openai_compatible', model: 'provider-model' },
  ]);
  await model.select('codex-cli');
  assert.equal(model.active.value.label, 'provider-model');
});

test('managed choices supersede the browser cache and apply only confirmed server updates', async t => {
  const storage = memoryStorage();
  storage.setItem('ascendfirst.composer-models.v1.first', JSON.stringify({ main: 'specialist', coder: 'alternate' }));
  const { useComposerModels } = load('composerModels.ts', { storage });
  const models = effortCatalog.map(item => item.id === 'default'
    ? { ...item, reasoning_efforts: ['low', 'high'], reasoning_effort: 'low' } : item);
  const { props, model } = composer(t, useComposerModels, workspace('first'), models, {
    modelSelection: { role_models: { planner: 'alternate' }, model_efforts: { planner: 'max' } },
  });
  const saves = [];
  props.saveModelSelection = async (role, id, effort) => {
    saves.push({ role, id, effort });
    if (role === 'coder') throw new Error('保存失败');
    props.modelSelection = { ...props.modelSelection, model_id: id ?? undefined,
      model_efforts: { ...props.modelSelection.model_efforts, main: effort } };
  };
  assert.equal(model.managed.value, true);
  assert.equal(model.active.value.id, 'default');
  assert.equal(model.workspaceDefault.value.defaultEffort, 'low');
  assert.deepEqual(model.roleModels.value, { planner: 'alternate' });
  assert.deepEqual(model.modelEfforts.value, { planner: 'max' });

  await model.selectRole('main', 'alternate', 'high');
  assert.equal(model.active.value.id, 'alternate');
  assert.equal(model.workspaceDefault.value.id, 'default');
  assert.deepEqual(model.modelEfforts.value, { main: 'high', planner: 'max' });
  assert.deepEqual(model.submission.value, {});
  await assert.rejects(model.selectRole('coder', 'alternate', 'low'), /保存失败/);
  assert.deepEqual(model.roleModels.value, { planner: 'alternate' });
  assert.deepEqual(model.modelEfforts.value, { main: 'high', planner: 'max' });
  await model.selectRole('main', '');
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.modelEfforts.value, { planner: 'max' });
  assert.deepEqual(saves, [
    { role: 'main', id: 'alternate', effort: 'high' },
    { role: 'coder', id: 'alternate', effort: 'low' },
    { role: 'main', id: null, effort: undefined },
  ]);
  assert.deepEqual(JSON.parse([...storage.values.values()][0]), { main: 'specialist', coder: 'alternate' });
});

test('server selections loaded from the session survive a transient catalog refresh', async t => {
  const { useComposerModels } = load('composerModels.ts');
  const connection = { ...workspace('first'), session: {
    model_selection: { model_id: 'specialist', role_models: { coder: 'alternate' }, model_efforts: { coder: 'max' } },
  } };
  const { props, model } = composer(t, useComposerModels, connection, effortCatalog);
  assert.equal(model.active.value.id, 'specialist');
  props.catalog = undefined;
  await nextTick();
  assert.equal(model.active.value, undefined);
  props.catalog = effortCatalog;
  await nextTick();
  assert.equal(model.active.value.id, 'specialist');
  assert.deepEqual(model.modelEfforts.value, { coder: 'max' });
  props.modelSelection = {};
  await nextTick();
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.roleModels.value, {});
  assert.deepEqual(model.modelEfforts.value, {});
});

test('one model can have a different saved strength for each role', async t => {
  const storage = memoryStorage();
  const loadComposer = () => load('composerModels.ts', { storage }).useComposerModels;
  const connection = workspace('first');
  const { model } = composer(t, loadComposer(), connection, effortCatalog);
  await model.selectRole('main', 'alternate', 'high');
  await model.selectRole('planner', 'alternate', 'low');
  await model.selectRole('coder', 'alternate', 'max');
  const efforts = { main: 'high', planner: 'low', coder: 'max' };
  assert.deepEqual(model.modelEfforts.value, efforts);
  assert.deepEqual([...storage.values.values()].map(value => JSON.parse(value)), [
    { main: 'alternate', planner: 'alternate', coder: 'alternate', efforts },
  ]);

  const restored = composer(t, loadComposer(), connection, effortCatalog).model;
  assert.equal(restored.active.value.id, 'alternate');
  assert.deepEqual(restored.roleModels.value, { planner: 'alternate', coder: 'alternate' });
  assert.deepEqual(restored.modelEfforts.value, efforts);
  await restored.selectRole('planner', 'alternate');
  await restored.selectRole('coder', '');
  assert.deepEqual(restored.roleModels.value, { planner: 'alternate' });
  assert.deepEqual(restored.modelEfforts.value, { main: 'high' });
});

test('a fresh catalog clears obsolete strengths without dropping an available model or restoring a retired strength', async t => {
  const storage = memoryStorage();
  const { useComposerModels } = load('composerModels.ts', { storage });
  const { props, model } = composer(t, useComposerModels, workspace('first'), effortCatalog);
  await model.selectRole('main', 'alternate', 'high');
  await model.selectRole('planner', 'alternate', 'low');

  props.catalog = undefined;
  await nextTick();
  assert.deepEqual(model.modelEfforts.value, {});
  assert.equal(JSON.parse([...storage.values.values()][0]).efforts.planner, 'low');
  props.catalog = effortCatalog.map(item => item.id === 'alternate'
    ? { ...item, reasoning_efforts: ['high', 'max'] } : item);
  await nextTick();
  assert.deepEqual(model.modelEfforts.value, { main: 'high' });
  assert.deepEqual(model.roleModels.value, { planner: 'alternate' });
  await assert.rejects(model.selectRole('planner', 'alternate', 'low'), /不支持这个推理强度/);
  props.catalog = effortCatalog;
  await nextTick();
  assert.deepEqual(model.modelEfforts.value, { main: 'high' });
});

test('models without configured strengths stay selectable without an explicit override', async t => {
  const { useComposerModels } = load('composerModels.ts');
  const models = [
    { ...catalog[0], protocol: 'anthropic', reasoning_effort: 'legacy' },
    { ...catalog[1], protocol: 'openai_compatible', reasoning_effort: 'legacy', reasoning_efforts: [] },
  ];
  const { model } = composer(t, useComposerModels, workspace('first'), models);
  assert.equal(model.active.value.defaultEffort, undefined);
  const alternate = model.options.value[1];
  assert.deepEqual(alternate.efforts, []);
  assert.equal(alternate.defaultEffort, 'legacy');
  await model.selectRole('main', 'alternate');
  await assert.rejects(model.selectRole('main', 'alternate', 'legacy'), /不支持这个推理强度/);
  assert.equal(model.active.value.id, 'alternate');
  assert.deepEqual(model.modelEfforts.value, {});
});

test('a missing catalog preserves stored choices until a fresh catalog confirms which models were removed', async t => {
  const storage = memoryStorage();
  const { useComposerModels } = load('composerModels.ts', { storage });
  const { props, model } = composer(t, useComposerModels, workspace('first'));
  await model.select('specialist');
  await model.selectRole('planner', 'specialist');
  await model.selectRole('coder', 'alternate');
  props.catalog = undefined;
  await nextTick();
  assert.equal(model.active.value, undefined);
  assert.deepEqual(model.roleModels.value, {});
  props.catalog = catalog;
  await nextTick();
  assert.equal(model.active.value.id, 'specialist');
  assert.deepEqual(model.roleModels.value, { planner: 'specialist', coder: 'alternate' });
  props.catalog = catalog.slice(0, 2);
  await nextTick();
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.roleModels.value, { coder: 'alternate' });
  props.catalog = catalog;
  await nextTick();
  assert.deepEqual(model.roleModels.value, { coder: 'alternate' });
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual([...storage.values.values()].map(value => JSON.parse(value)), [{ coder: 'alternate' }]);
});

test('selections are isolated by workspace even when sessionStorage is blocked', async t => {
  const unavailable = () => { throw new Error('Storage denied'); };
  const { useComposerModels } = load('composerModels.ts', { storage: {
    getItem: unavailable, setItem: unavailable, removeItem: unavailable,
  } });
  const first = workspace('first'), second = workspace('second');
  const { props, model } = composer(t, useComposerModels, first);
  await model.select('alternate');
  await model.selectRole('coder', 'specialist');
  props.connection = second;
  await nextTick();
  assert.equal(model.active.value.id, 'default');
  assert.deepEqual(model.roleModels.value, {});
  await model.selectRole('planner', 'alternate');
  props.connection = first;
  await nextTick();
  assert.equal(model.active.value.id, 'alternate');
  assert.deepEqual(model.roleModels.value, { coder: 'specialist' });
  const remounted = composer(t, useComposerModels, second).model;
  assert.deepEqual(remounted.roleModels.value, { planner: 'alternate' });
  assert.equal(remounted.active.value.id, 'default');
});

test('retry identity includes explicit role overrides and omits roles using defaults', async () => {
  const requests = [];
  const imports = {
    '../../api/ids': { isWorkspaceId: () => false },
    '../../api/workspace': {
      WorkspaceError: class extends Error {},
      async request(path, _connection, body) {
        assert.equal(path, '/chat/messages');
        requests.push(JSON.parse(JSON.stringify(body)));
        throw new TypeError('Network unavailable');
      },
    },
  };
  const { useChat } = load('chat.ts', { imports });
  const chat = useChat();
  const connection = workspace('first');
  const message = { message: 'retry the draft', project_id: null, model_id: 'default' };
  const send = input => assert.rejects(chat.send(connection, { ...message, ...input }), /Network unavailable/);
  await send({ role_models: { planner: 'alternate', coder: 'specialist' } });
  await send({ role_models: { coder: 'specialist', planner: 'alternate' } });
  assert.equal(requests[0].client_turn_id, requests[1].client_turn_id);
  assert.deepEqual(requests[1].role_models, { planner: 'alternate', coder: 'specialist' });
  await send({ role_models: { planner: 'specialist' } });
  assert.notEqual(requests[1].client_turn_id, requests[2].client_turn_id);
  await send({ role_models: {} });
  await send({});
  assert.equal(requests[3].client_turn_id, requests[4].client_turn_id);
  assert.equal('role_models' in requests[4], false);
  assert.notEqual(requests[2].client_turn_id, requests[3].client_turn_id);
});

test('queue retries bind the chosen strengths across reconnect and start a new identity after an effort or epoch change', async () => {
  const requests = [];
  let epoch = 4;
  let queue = [];
  const pending = { id: 29, status: 'queued', epoch };
  const queued = { id: pending.id, message: 'queued draft', project_id: null, can_steer: false, steering: false };
  const imports = {
    '../../api/ids': load('../../api/ids.ts'),
    '../../api/workspace': {
      WorkspaceError: class extends Error {},
      async request(path, connection, body) {
        if (!body) {
          assert.match(path, /^\/chat\/messages\?/);
          return { messages: [], epoch, has_more: false, active_turn: null,
            turn: queue.length ? pending : null, queue };
        }
        assert.equal(path, '/chat/messages');
        requests.push({ token: connection.token, body: JSON.parse(JSON.stringify(body)) });
        if (requests.length === 1) queue = [queued];
        if (requests.length === 4) return { turn_id: pending.id, status: 'queued', turn: { ...pending, epoch } };
        throw new TypeError('Response lost');
      },
    },
  };
  const { useChat } = load('chat.ts', { imports });
  const chat = useChat(false, true);
  const initial = workspace('first');
  const reconnected = { ...initial, token: 'replacement-token' };
  const draft = { message: queued.message, project_id: null, model_id: 'alternate', role_models: { planner: 'alternate' },
    model_efforts: { planner: 'low', main: 'high', coder: 'max' } };
  const send = (connection, input) => assert.rejects(chat.send(connection, input), /Response lost/);
  await chat.load(initial);
  await send(initial, draft);
  await chat.resume(reconnected);
  assert.deepEqual(chat.queue.value, [queued]);
  assert.equal(chat.inFlight.value, true);

  await send(reconnected, { ...draft, model_efforts: { main: 'high', planner: 'low' } });
  const [first, retry] = requests;
  assert.equal(retry.token, reconnected.token);
  assert.deepEqual(retry.body, first.body);
  assert.deepEqual(first.body.model_efforts, { main: 'high', planner: 'low' });

  const changed = { ...draft, model_efforts: { main: 'high', planner: 'max' } };
  await send(reconnected, changed);
  assert.notEqual(requests[2].body.client_turn_id, first.body.client_turn_id);
  assert.deepEqual(requests[2].body.model_efforts, changed.model_efforts);

  epoch++;
  queue = [];
  await chat.resume(reconnected);
  assert.equal(chat.epoch.value, epoch);
  assert.deepEqual(chat.queue.value, []);
  const receipt = await chat.send(reconnected, changed);
  assert.equal(receipt.status, 'queued');
  assert.notEqual(requests[3].body.client_turn_id, requests[2].body.client_turn_id);
  assert.equal(chat.latest.value.epoch, epoch);
});
