import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { createRenderer, markRaw, nextTick } = require('vue');
const ts = require('typescript');
const folder = new URL('../src/features/chat/', import.meta.url);

function script(file) {
  const source = readFileSync(new URL(file, folder), 'utf8');
  const { descriptor } = parse(source, { filename: file });
  return ts.transpileModule(compileScript(descriptor, { id: file, inlineTemplate: true }).content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}
const pickerScript = script('WebPolicyPicker.vue');
const confirmScript = script('WebPolicyConfirm.vue');

class WorkspaceError extends Error {
  constructor(status) { super('Fixture conflict'); this.status = status; }
}

function fixture(t, respond) {
  const document = { activeElement: undefined, addEventListener() {}, removeEventListener() {} };
  class Element {
    constructor(tag, text = '') {
      Object.assign(this, { tag, text, children: [], props: {} });
      markRaw(this);
    }
    focus() { document.activeElement = this; }
    showModal() { this.open = true; this.opener = document.activeElement; }
    close() { this.open = false; this.opener?.focus(); }
    contains(node) { return this === node || this.children.some(child => child.contains(node)); }
    querySelector(selector) {
      const mode = /^button\[data-policy-mode="(.+)"\]$/.exec(selector)?.[1];
      return find(this, item => item.tag === 'button' && item.props['data-policy-mode'] === mode);
    }
  }
  function remove(node) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1);
    node.parent = undefined;
  }
  const renderer = createRenderer({
    createElement: tag => new Element(tag),
    createText: value => new Element('#text', value),
    createComment: value => new Element('#comment', value),
    setText: (node, value) => { node.text = value; },
    setElementText: (node, value) => { node.text = value; node.children = []; },
    patchProp: (node, key, _old, value) => { node.props[key] = value; },
    insert(node, parent, anchor) {
      remove(node);
      node.parent = parent;
      parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node);
    },
    remove,
    parentNode: node => node.parent,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1],
  });
  const requests = [];
  const events = [];
  const imports = {
    '../../api/workspace': {
      WorkspaceError, messageFor: error => error.message,
      request(path, _connection, body, options) {
        assert.equal(path, '/settings/approval');
        requests.push([options?.method ?? 'GET', body]);
        return respond(body);
      },
    },
    '../../app/WebIcon.vue': { default: { render: () => null } },
  };
  function load(output) {
    const exports = {};
    new Function('require', 'exports', 'document', 'Node', output)(
      name => imports[name] ?? require(name), exports, document, Element);
    return exports;
  }
  imports['./WebPolicyConfirm.vue'] = load(confirmScript);
  const root = new Element('root');
  const app = renderer.createApp(load(pickerScript).default, {
    connection: { id: 'fixture' }, mode: '逐项确认', disabled: false,
    onUpdated: () => events.push('updated'), onSelected: () => events.push('selected'),
    onBusy: value => events.push(value),
  });
  app.mount(root);
  t.after(() => app.unmount());
  function find(node, condition) {
    if (condition(node)) return node;
    return node.children.map(child => find(child, condition)).find(Boolean);
  }
  function text(node) {
    return (node.tag === '#comment' ? '' : node.text) + node.children.map(text).join('');
  }
  function click(button) {
    button.focus();
    button.props.onClick();
  }
  return {
    click, requests, events, document, text,
    trigger: find(root, node => node.props['aria-controls'] === 'web-policy-list'),
    button: label => find(root, node => node.tag === 'button' && !node.props['aria-controls'] && text(node) === label),
    dialog: () => find(root, node => node.tag === 'dialog'),
  };
}

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

test('a fresh popup closes on the current choice and requires browser confirmation to elevate', async t => {
  let finish;
  const { click, requests, events, document, text, trigger, button, dialog } = fixture(t, body => body
    ? new Promise(resolve => { finish = resolve; }) : { mode: 'project_turbo', version: 4 });
  click(trigger);
  await flush();
  assert.equal(trigger.props['aria-label'], '权限 · 工程内自动');
  assert.equal(document.activeElement, button('工程内自动'));
  click(button('工程内自动'));
  await flush();
  assert.equal(trigger.props['aria-expanded'], false);
  assert.deepEqual(requests, [['GET', undefined]]);

  click(trigger);
  await flush();
  click(button('全范围自动'));
  await flush();
  assert.equal(dialog().open, true);
  assert.equal(text(document.activeElement), '取消');
  assert.ok(requests.every(([method]) => method === 'GET'));
  dialog().props.onCancel({ preventDefault() {} });
  await flush();
  assert.equal(dialog(), undefined);
  assert.equal(document.activeElement, button('全范围自动'));
  assert.equal(trigger.props['aria-expanded'], true);

  click(button('全范围自动'));
  await flush();
  const confirm = button('开启全范围自动');
  click(confirm);
  confirm.props.onClick();
  assert.deepEqual(requests.filter(([method]) => method === 'PUT'),
    [['PUT', { mode: 'unrestricted_turbo', expected_version: 4 }]]);
  finish({ mode: 'unrestricted_turbo', version: 5 });
  await flush();
  assert.equal(trigger.props['aria-expanded'], false);
  assert.deepEqual(events, [true, 'updated', 'selected', false]);
});

test('downgrade saves directly and conflicts require an explicit reload without another write', async t => {
  let version = 6;
  const { click, requests, events, trigger, button, dialog } = fixture(t, async body => {
    if (body) { version = 7; throw new WorkspaceError(409); }
    return { mode: 'unrestricted_turbo', version };
  });
  click(trigger);
  await flush();
  click(button('逐项确认'));
  await flush();
  assert.equal(dialog(), undefined);
  assert.deepEqual(requests, [['GET', undefined], ['PUT', { mode: 'confirm', expected_version: 6 }]]);
  assert.deepEqual(events, [true, false]);
  click(button('重新读取'));
  await flush();
  assert.deepEqual(requests.at(-1), ['GET', undefined]);
  assert.equal(button('全范围自动').props['aria-pressed'], true);
});
