import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { parse, compileScript } = require('@vue/compiler-sfc');
const { createRenderer, h, nextTick, ref } = require('vue');
const ts = require('typescript');
const file = new URL('../src/features/workspace-menu/EnvironmentRegistry.vue', import.meta.url);

function node(tag, value = '') { return { tag, value, children: [], props: {} }; }
function remove(child) {
  if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1);
  child.parent = undefined;
}
const renderer = createRenderer({
  createElement: node, createText: value => node('#text', value), createComment: value => node('#comment', value),
  setText: (child, value) => { child.value = value; }, setElementText: (child, value) => { child.value = value; child.children = []; },
  parentNode: child => child.parent, nextSibling: child => child.parent?.children[child.parent.children.indexOf(child) + 1],
  patchProp: (child, name, _, value) => { child.props[name] = value; }, remove,
  insert(child, parent, before) {
    remove(child);
    parent.children.splice(before ? parent.children.indexOf(before) : parent.children.length, 0, child);
    child.parent = parent;
  },
});
function text(child) { return (child.tag === '#comment' ? '' : child.value) + child.children.map(text).join(''); }
function find(child, predicate) {
  if (predicate(child)) return child;
  for (const item of child.children) {
    const match = find(item, predicate);
    if (match) return match;
  }
}
async function flush() { await new Promise(resolve => setImmediate(resolve)); await nextTick(); }

test('automatically saved environments appear on refresh with details and probes still on demand', async () => {
  const target = { id: 'lab', name: '共享实验室', type: 'ssh', active: true, connection: 'stale',
    observed_at: '2026-12-16T00:10:00Z', capabilities: ['Python 3', 'CANN 9'], occupancy: 'cleanup_unknown' };
  const method = 'Use the recorded private connection method.';
  const calls = [];
  let targets = [];
  const api = { messageFor: error => error.message, async request(path, _connection, _body, options) {
    calls.push([path, options?.method ?? (_body === undefined ? 'GET' : 'POST')]);
    if (path === '/environments') return { targets };
    if (path === '/environments/lab') return { target, configuration: { type: 'ssh', host: 'private-alias' },
      method: { method, version: 1 } };
    if (path === '/environments/lab/refresh') {
      Object.assign(target, { connection: 'responded', inspection_code: 'interpreter_unavailable', capabilities: [] });
      return { connection: target.connection, target };
    }
    assert.fail(`Unexpected request: ${path}`);
  } };
  const { descriptor, errors } = parse(readFileSync(file, 'utf8'), { filename: file.pathname });
  assert.deepEqual(errors, []);
  const script = compileScript(descriptor, { id: 'environment-registry-test', inlineTemplate: true }).content;
  const { outputText } = ts.transpileModule(script, { compilerOptions: { module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022 } });
  const exports = {};
  const use = name => name === '../../api/workspace' ? api : name === '../settings/unsaved'
    ? { sameWorkspace: (current, previous) => current === previous } : require(name);
  new Function('require', 'exports', outputText)(use, exports);
  const root = node('root');
  const connection = { id: 'test', origin: '', name: 'Fixture' };
  const revision = ref(0);
  const app = renderer.createApp({ render: () => h(exports.default, { connection, revision: revision.value,
    confirmForget: () => false }) });
  app.mount(root);
  await flush();
  assert.deepEqual(calls, [['/environments', 'GET']]);
  assert.match(text(root), /所有工程复用.*每张工单可以单独选择环境/);
  assert.doesNotMatch(text(root), /共享实验室/);
  targets = [target];
  revision.value++;
  await flush();
  assert.deepEqual(calls, [['/environments', 'GET'], ['/environments', 'GET']]);
  assert.match(text(root), /共享实验室.*已过期.*Python 3、CANN 9.*等待核对收尾/);
  assert.doesNotMatch(text(root), /private-alias|private connection method/);
  find(root, child => child.tag === 'button' && text(child).includes('共享实验室')).props.onClick();
  await flush();
  assert.equal(calls.at(-1)[0], '/environments/lab');
  assert.match(text(root), /private-alias/);
  assert.doesNotMatch(text(root), /private connection method/);
  const disclosure = find(root, child => child.tag === 'details' && text(child).includes('查看复用方法'));
  disclosure.props.onToggle({ currentTarget: { open: true } });
  await flush();
  assert.match(text(root), /private connection method/);
  find(root, child => child.tag === 'button' && text(child) === '核对环境').props.onClick();
  await flush();
  assert.deepEqual(calls.filter(call => call[1] === 'POST'), [['/environments/lab/refresh', 'POST']]);
  assert.match(text(root), /SSH 已响应.*Python/);
  assert.doesNotMatch(text(root), /自定义启动步骤/);
  app.unmount();
});
