import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { createRenderer, h, nextTick, reactive } = require('vue');
const ts = require('typescript');
const folder = new URL('../src/features/models/', import.meta.url);

function load(file, imports = {}) {
  const source = readFileSync(new URL(file, folder), 'utf8');
  const code = file.endsWith('.vue')
    ? compileScript(parse(source, { filename: file }).descriptor, { id: file }).content : source;
  const { outputText } = ts.transpileModule(code, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', 'document', outputText)(
    name => imports[name] ?? require(name), exports, { removeEventListener() {} });
  return exports;
}

const models = load('models.ts');
const Efforts = load('WebEfforts.vue', { './models': models, '../../app/WebIcon.vue': {} }).default;

function editor(t, initial) {
  const props = reactive(initial);
  const component = { ...Efforts, render: () => null };
  const app = createRenderer({
    createComment: () => ({}),
    insert(node, parent) { node.parent = parent; },
    remove() {},
    parentNode: node => node.parent,
    nextSibling: () => null,
  }).createApp({
    render: () => h(component, {
      ...props, 'onUpdate:options': options => { props.options = options; },
      'onUpdate:defaultEffort': effort => { props.defaultEffort = effort; },
    }),
  });
  const mounted = app.mount({});
  t.after(() => app.unmount());
  return { editor: mounted.$.subTree.component.setupState, props };
}

test('effort values retain their spelling and distinguish explicit empty options from a legacy default', () => {
  assert.deepEqual(models.effortPresets('openai_compatible'), ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']);
  assert.deepEqual(models.effortPresets('anthropic'), ['low', 'medium', 'high', 'xhigh', 'max']);
  assert.equal(models.effortLabel('xhigh'), '超高');
  assert.equal(models.effortLabel('High'), 'High');
  assert.deepEqual(models.normalizeEfforts(undefined, 'Vendor.Preferred'), ['Vendor.Preferred']);
  assert.deepEqual(models.normalizeEfforts([], 'Vendor.Preferred'), []);
  assert.deepEqual(models.normalizeEfforts(['medium', 'Custom', 'medium', 'custom']), ['medium', 'Custom', 'custom']);
  assert.equal(models.isReasoningEffort('A9.fast_gain:High-2'), true);
  assert.equal(models.isReasoningEffort('b'.repeat(40)), true);
  for (const invalid of ['', 'a b', 'a\n', '-low', '超高', 'b'.repeat(41)]) assert.equal(models.isReasoningEffort(invalid), false);
});

test('custom Enter consumes the form key, preserves the original value, and removing the default clears it', async t => {
  const { editor: state, props } = editor(t, { defaultEffort: 'high', protocol: 'openai_compatible' });
  assert.deepEqual(state.choices, ['high']);
  assert.equal(state.selectedDefault, 'high');
  state.custom = 'Vendor:XHigh';
  let stopped = false;
  let prevented = false;
  state.addOnEnter({
    stopPropagation() { stopped = true; },
    preventDefault() { prevented = true; },
  });
  await nextTick();
  assert.equal(stopped, true);
  assert.equal(prevented, true);
  assert.deepEqual(props.options, ['high', 'Vendor:XHigh']);
  assert.equal(props.defaultEffort, 'high');
  state.select('high');
  await nextTick();
  assert.deepEqual(props.options, ['Vendor:XHigh']);
  assert.equal(props.defaultEffort, null);
});

test('adding a seventeenth effort is blocked without dropping any existing values', async t => {
  const options = Array.from({ length: 16 }, (_, index) => `Custom-${index}`);
  const { editor: state, props } = editor(t, { options, protocol: 'anthropic' });
  state.custom = 'Extra';
  state.add();
  await nextTick();
  assert.match(state.error, /16/);
  assert.deepEqual(props.options, options);
});
