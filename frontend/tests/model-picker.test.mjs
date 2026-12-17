import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { createRenderer, h, markRaw, nextTick, reactive } = require('vue');
const ts = require('typescript');
const file = new URL('../src/features/chat/WebModelPicker.vue', import.meta.url);
const { descriptor } = parse(readFileSync(file, 'utf8'), { filename: file.pathname });
const { outputText } = ts.transpileModule(compileScript(descriptor, {
  id: 'model-picker-test', inlineTemplate: true,
}).content, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
function loadModule(path) {
  const module = {};
  const { outputText: source } = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  new Function('require', 'exports', source)(require, module);
  return module;
}
const modelModule = loadModule('../src/features/models/models.ts');
const composerModule = loadModule('../src/features/chat/composerModels.ts');

function fixture(t, load = async () => {}, modelOptions, settings = {}) {
  const document = { activeElement: undefined, addEventListener() {}, removeEventListener() {} };
  class Element {
    constructor(tag, text = '') {
      this.tag = tag;
      this.text = text;
      this.children = [];
      this.props = {};
      markRaw(this);
    }
    focus() {
      document.activeElement = this;
      this.props.onFocus?.();
    }
    scrollIntoView() {}
    querySelectorAll(selector) {
      const buttons = this.children.filter(item => item.tag === 'button' && !item.props.disabled);
      if (selector === 'button:enabled') return buttons;
      assert.equal(selector, 'button[tabindex="0"]:enabled');
      return buttons.filter(item => item.props.tabindex === 0);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  }
  function remove(node) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1);
    node.parent = undefined;
  }
  const renderer = createRenderer({
    createElement: tag => new Element(tag),
    createText: text => new Element('#text', text),
    createComment: text => new Element('#comment', text),
    setText: (node, text) => { node.text = text; },
    setElementText: (node, text) => { node.text = text; node.children = []; },
    patchProp: (node, key, _old, value) => { node.props[key] = value; },
    parentNode: node => node.parent,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1],
    remove,
    insert(node, parent, anchor) {
      remove(node);
      node.parent = parent;
      parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node);
    },
  });
  const imports = {
    '../../api/workspace': { messageFor: error => error.message },
    '../../app/WebIcon.vue': { default: { render: () => null } },
    '../models/models': modelModule,
    './composerModels': composerModule,
  };
  const exports = {};
  new Function('require', 'exports', 'document', outputText)(name => imports[name] ?? require(name), exports, document);
  const options = reactive(modelOptions ?? [
    { id: 'main', label: '默认模型', title: '默认模型' },
    { id: 'unavailable', label: '暂不可用', title: '暂不可用', disabled: true },
    { id: 'planner', label: '工作模型', title: '工作模型' },
  ]);
  const roleModels = reactive({});
  const modelEfforts = reactive({});
  const selections = [];
  const { managed, mainOverride, persist } = settings;
  const props = reactive({
    load, options, active: options.find(option => option.id === mainOverride) ?? options[0],
    roleModels, modelEfforts, disabled: false, managed, mainOverride, workspaceDefault: options[0],
    async select(role, id, effort) {
      selections.push({ role, id, effort });
      if (persist) await persist(role, id, effort);
      if (role === 'main' && managed) {
        props.mainOverride = id || undefined;
        props.active = options.find(option => option.id === id) ?? options[0];
      } else if (role !== 'main') {
        if (id) roleModels[role] = id;
        else delete roleModels[role];
      }
      if (effort) modelEfforts[role] = effort;
      else delete modelEfforts[role];
    },
  });
  const app = renderer.createApp({ render: () => h(exports.default, { ...props }) });
  const root = new Element('root');
  app.mount(root);
  t.after(() => app.unmount());
  function find(node, predicate) {
    if (predicate(node)) return node;
    return node.children.map(child => find(child, predicate)).find(Boolean);
  }
  function text(node) {
    return (node.tag === '#comment' ? '' : node.text) + node.children.map(text).join('');
  }
  async function key(key, target = document.activeElement) {
    let stopped = false;
    const event = { key, preventDefault() {}, stopPropagation() { stopped = true; } };
    for (let node = target; node && !stopped; node = node.parent) {
      if (node.props.onKeydown) [node.props.onKeydown].flat().forEach(handler => handler(event));
    }
    await flush();
  }
  const byLabel = name => find(root, node => node.props['aria-label'] === name);
  return {
    key, text, document, roleModels, selections, options, byLabel,
    trigger: byLabel('选择模型'),
    byId: id => find(root, node => node.props.id === id),
    async click(node = document.activeElement) {
      assert.equal(node.tag, 'button');
      assert.ok(!node.props.disabled);
      node.props.onClick({ detail: 0 });
      await flush();
    },
  };
}

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

test('model picker separates role navigation from enabled model choices and restores focus on Escape', async t => {
  const { key, text, document, roleModels, trigger, byId } = fixture(t);
  const focused = () => text(document.activeElement);

  await key('ArrowDown', trigger);
  assert.equal(focused(), '默认模型');
  await key('ArrowDown');
  assert.equal(focused(), '工作模型');
  assert.equal(document.activeElement.props.tabindex, 0);
  await key('ArrowDown');
  assert.equal(focused(), '工作模型');
  await key('Home');
  assert.equal(focused(), '默认模型');
  await key('ArrowUp');
  assert.equal(document.activeElement, byId('model-role-main'));
  await key('End');
  assert.equal(document.activeElement, byId('model-role-coder'));
  await key('ArrowUp');
  assert.equal(document.activeElement, byId('model-role-planner'));
  await key('ArrowRight');
  assert.equal(focused(), '工作区默认默认模型');
  assert.equal(document.activeElement.props['aria-pressed'], true);
  await key('End');
  document.activeElement.props.onClick();
  await flush();
  assert.equal(roleModels.planner, 'planner');
  assert.equal(document.activeElement, byId('model-role-planner'));
  assert.equal(focused(), '规划器工作模型');
  await key('ArrowRight');
  assert.equal(document.activeElement.props['aria-pressed'], true);
  await key('Escape');
  assert.equal(document.activeElement, byId('model-role-planner'));
  assert.equal(byId('model-choices'), undefined);
  await key('Escape');
  assert.equal(document.activeElement, trigger);
  assert.equal(byId('web-model-list'), undefined);
});

test('a catalog refresh leaves focus on the new role if the user switches during loading', async t => {
  let resolve;
  const pending = new Promise(done => { resolve = done; });
  const { key, document, trigger, byId } = fixture(t, () => pending);

  await key('ArrowDown', trigger);
  assert.equal(document.activeElement, byId('model-role-main'));
  await key('ArrowDown');
  assert.equal(document.activeElement, byId('model-role-planner'));
  resolve();
  await flush();
  assert.equal(document.activeElement, byId('model-role-planner'));
  assert.equal(byId('model-choices'), undefined);
  await key('ArrowRight');
  assert.equal(byId('model-choices').props['aria-labelledby'], 'model-role-planner');
});

test('picking a shared model commits each role with its own strength and can clear one role at a time', async t => {
  const { key, click, text, document, trigger, byLabel, byId, selections } = fixture(t, undefined, [
    { id: 'shared', label: '共享模型', title: '共享模型', efforts: ['low', 'high', 'max'], defaultEffort: 'high' },
  ]);
  const focused = () => text(document.activeElement);

  await key('ArrowDown', byLabel('选择推理强度'));
  assert.equal(focused(), '高默认');
  assert.equal(document.activeElement.props['aria-pressed'], true);
  await key('ArrowDown');
  assert.equal(focused(), '最高');
  await click();
  assert.equal(byId('web-model-list'), undefined);

  await click(trigger);
  await click(byId('model-role-planner'));
  assert.equal(focused(), '工作区默认共享模型');
  await key('ArrowDown');
  assert.equal(focused(), '共享模型');
  await key('ArrowRight');
  await key('ArrowUp');
  assert.equal(focused(), '低');
  await click();
  assert.equal(document.activeElement, byId('model-role-planner'));
  assert.match(document.activeElement.props['aria-description'], /共享模型，低/);

  await click(byId('model-role-coder'));
  await key('ArrowDown');
  await key('ArrowRight');
  await key('End');
  assert.equal(focused(), '最高');
  await click();
  assert.match(document.activeElement.props['aria-description'], /共享模型，最高/);
  assert.deepEqual(selections, [
    { role: 'main', id: 'shared', effort: 'max' },
    { role: 'planner', id: 'shared', effort: 'low' },
    { role: 'coder', id: 'shared', effort: 'max' },
  ]);

  await click(byId('model-role-planner'));
  await key('Home');
  await click();
  assert.deepEqual(selections.at(-1), { role: 'planner', id: '', effort: undefined });
  assert.match(byId('model-role-planner').props['aria-description'], /^共享模型，高，/);
  assert.match(byId('model-role-coder').props['aria-description'], /共享模型，最高/);
});

test('managed picker shows each role defaults independently and reports a refused save', async t => {
  const { key, click, text, document, trigger, byId, selections } = fixture(t, undefined, [
    { id: 'default', label: '全局模型', title: '全局模型', defaultEffort: 'low' },
    { id: 'alternate', label: '主对话模型', title: '主对话模型', defaultEffort: 'high' },
  ], { managed: true, mainOverride: 'alternate', async persist(role) {
    if (role === 'planner') throw new Error('服务端拒绝保存');
  } });
  await click(trigger);
  assert.match(byId('model-role-main').props['aria-description'], /^主对话模型，高，/);
  assert.match(byId('model-role-planner').props['aria-description'], /^全局模型，低，/);
  assert.match(byId('model-role-coder').props['aria-description'], /^全局模型，低，/);
  await click(byId('model-role-planner'));
  assert.equal(text(document.activeElement), '工作区默认全局模型');
  assert.equal(document.activeElement.props['aria-pressed'], true);
  await key('End');
  await click();
  assert.match(text(byId('model-choices')), /服务端拒绝保存/);
  assert.match(byId('model-role-planner').props['aria-description'], /^全局模型，低，/);
  await click(byId('model-role-main'));
  await key('Home');
  await click();
  assert.deepEqual(selections.at(-1), { role: 'main', id: '', effort: undefined });
  assert.equal(text(trigger), '全局模型');
});

test('a model without strengths is selected directly', async t => {
  const { key, click, byLabel, byId, trigger, selections } = fixture(t);
  assert.equal(byLabel('选择推理强度'), undefined);
  await key('ArrowDown', trigger);
  await key('End');
  await click();
  assert.deepEqual(selections, [{ role: 'main', id: 'planner', effort: undefined }]);
  assert.equal(byId('web-model-list'), undefined);
});

test('a role-restricted model is shown only to its roles and can be changed independently', async t => {
  const { key, click, text, byId, trigger, selections } = fixture(t, undefined, [
    { id: 'default', label: '常规模型', title: '常规模型' },
    { id: 'codex-cli', label: 'Codex CLI', title: 'Codex CLI', roles: ['planner', 'coder'] },
  ], { managed: true });
  await click(trigger);
  await click(byId('model-role-main'));
  assert.doesNotMatch(text(byId('model-choices')), /Codex CLI/);

  for (const role of ['planner', 'coder']) {
    await click(byId('model-role-' + role));
    assert.match(text(byId('model-choices')), /Codex CLI/);
    await key('End');
    await click();
    assert.match(byId('model-role-' + role).props['aria-description'], /^Codex CLI，/);
  }
  await click(byId('model-role-planner'));
  await key('Home');
  await click();
  assert.match(byId('model-role-planner').props['aria-description'], /^常规模型，/);
  assert.match(byId('model-role-coder').props['aria-description'], /^Codex CLI，/);
  assert.deepEqual(selections, [
    { role: 'planner', id: 'codex-cli', effort: undefined },
    { role: 'coder', id: 'codex-cli', effort: undefined },
    { role: 'planner', id: '', effort: undefined },
  ]);
});

test('a catalog refresh closes the quick strength menu when the options were retired', async t => {
  let resolve;
  const pending = new Promise(done => { resolve = done; });
  const { key, byLabel, byId, document, options, selections, trigger } = fixture(t, () => pending, [
    { id: 'shared', label: '共享模型', title: '共享模型', efforts: ['low'], defaultEffort: 'low' },
  ]);
  await key('ArrowDown', byLabel('选择推理强度'));
  assert.equal(byId('web-model-list').props['aria-busy'], true);
  options[0].efforts = [];
  await nextTick();
  resolve();
  await flush();
  assert.equal(byLabel('选择推理强度'), undefined);
  assert.equal(byId('web-model-list'), undefined);
  assert.equal(document.activeElement, trigger);
  assert.deepEqual(selections, []);
});

test('the quick picker opens at the effective default and traverses levels in both directions', async t => {
  const { key, click, text, document, byLabel, selections } = fixture(t, undefined, [
    { id: 'alpha', label: '模型', title: '模型', efforts: ['low', 'high', 'max'], defaultEffort: 'high' },
  ]);
  const field = byLabel('选择推理强度');
  await key('ArrowUp', field);
  const focused = () => text(document.activeElement);
  assert.equal(focused(), '高默认');
  assert.equal(text(document.activeElement.parent), '低高默认最高');
  await key('ArrowUp');
  assert.equal(focused(), '低');
  await key('ArrowUp');
  assert.equal(focused(), '最高');
  await key('ArrowDown');
  assert.equal(focused(), '低');
  await click();
  assert.equal(text(field), '低');
  await key('ArrowDown', field);
  assert.equal(focused(), '低');
  await key('ArrowDown');
  await click();
  assert.equal(text(field), '高');
  assert.deepEqual(selections, [
    { role: 'main', id: 'alpha', effort: 'low' },
    { role: 'main', id: 'alpha', effort: undefined },
  ]);
});

test('an immediate click from a cached menu waits for validation and can be cancelled', async t => {
  let complete;
  const { key, click, text, document, byLabel, selections } = fixture(t, () => new Promise(resolve => { complete = resolve; }), [
    { id: 'alpha', label: '模型', title: '模型', efforts: ['low', 'extra'] },
  ]);
  const field = byLabel('选择推理强度');
  await key('ArrowDown', field);
  assert.equal(text(document.activeElement), '默认');
  await key('End');
  await click();
  assert.deepEqual(selections, []);
  await key('Escape');
  complete();
  await flush();
  assert.deepEqual(selections, []);
  await key('ArrowDown', field);
  await key('End');
  await click();
  complete();
  await flush();
  assert.deepEqual(selections, [{ role: 'main', id: 'alpha', effort: 'extra' }]);
});
