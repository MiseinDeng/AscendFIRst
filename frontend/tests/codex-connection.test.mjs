import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const { compileScript, parse } = require('@vue/compiler-sfc');
const { createRenderer, h, nextTick } = require('vue');
const ts = require('typescript');
const file = new URL('../src/features/models/CodexConnection.vue', import.meta.url);
const { descriptor } = parse(readFileSync(file, 'utf8'), { filename: file.pathname });
const { outputText } = ts.transpileModule(compileScript(descriptor, {
  id: 'codex-connection-test', inlineTemplate: true,
}).content, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });

function node(tag, text = '') { return { tag, text, children: [], props: {} }; }
function remove(child) {
  if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1);
  child.parent = undefined;
}
const renderer = createRenderer({
  createElement: tag => node(tag),
  createText: text => node('#text', text),
  createComment: text => node('#comment', text),
  setText: (child, text) => { child.text = text; },
  setElementText: (child, text) => { child.text = text; child.children = []; },
  patchProp: (child, key, _old, value) => { child.props[key] = value; },
  parentNode: child => child.parent,
  nextSibling: child => child.parent?.children[child.parent.children.indexOf(child) + 1],
  remove,
  insert(child, parent, anchor) {
    remove(child);
    child.parent = parent;
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, child);
  },
});

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

function status(value, fields = {}) {
  return { status: value, enabled: value === 'ready', mode: 'isolated', model: 'gpt-6.2-sol', effort: 'high', ...fields };
}

function fixture(t, replies) {
  const timers = new Map();
  const requests = [];
  let timerId = 0;
  let updates = 0;
  const connection = { id: 'workspace', token: 'fake', origin: '', name: '' };
  const api = {
    messageFor: cause => cause.message,
    async request(path, activeConnection, body, { signal }) {
      const reply = replies.shift();
      assert.ok(reply, `unexpected request to ${path}`);
      assert.equal(path, reply[0]);
      assert.equal(activeConnection.token, connection.token);
      assert.deepEqual(body, path === '/codex' ? undefined : reply[2] ?? {});
      requests.push({ path, body, signal });
      if (reply[1] instanceof Error) throw reply[1];
      return reply[1];
    },
  };
  const source = {};
  new Function('require', 'exports', 'setTimeout', 'clearTimeout', outputText)(
    name => name === '../../api/workspace' ? api : require(name),
    source,
    fn => { timers.set(++timerId, fn); return timerId; },
    id => timers.delete(id),
  );
  const app = renderer.createApp({ render: () => h(source.default, { connection, onUpdated: () => updates++ }) });
  const root = node('root');
  app.mount(root);
  let mounted = true;
  function unmount() {
    if (mounted) app.unmount();
    mounted = false;
  }
  t.after(unmount);
  function find(child, match) {
    if (match(child)) return child;
    return child.children.map(item => find(item, match)).find(Boolean);
  }
  function text(child) {
    return child.tag === '#comment' ? '' : child.text + child.children.map(text).join('');
  }
  return {
    unmount, requests, timers, updates: () => updates,
    text: () => text(root),
    status: () => text(find(root, item => item.props.role === 'status')),
    link: () => find(root, item => item.tag === 'a')?.props,
    mode: () => find(root, item => item.tag === 'input' && item.props.checked)?.props.value,
    async selectMode(mode) {
      const input = find(root, item => item.tag === 'input' && item.props.value === mode);
      assert.ok(input, `missing sign-in mode: ${mode}`);
      input.props.onChange();
      await flush();
    },
    async action(label) {
      const button = find(root, item => item.tag === 'button' && text(item).trim() === label);
      assert.ok(button, `missing action: ${label}`);
      assert.ok(!button.props.disabled);
      button.props.onClick();
      await flush();
    },
    async poll() {
      assert.equal(timers.size, 1);
      const [id, read] = timers.entries().next().value;
      timers.delete(id);
      read();
      await flush();
    },
  };
}

test('the settings flow waits for confirmed login, opens a safe link explicitly and refreshes on disconnect', async t => {
  const loginUrl = 'https://auth.example.test/authorize?state=test';
  const app = fixture(t, [
    ['/codex', status('disconnected')],
    ['/codex/connect', status('login_required', { message: 'Sign in to ChatGPT for this profile.' }), { mode: 'isolated' }],
    ['/codex/login', status('pending', { login_url: loginUrl })],
    ['/codex', status('pending')],
    ['/codex/cancel', status('login_required')],
    ['/codex/login', status('pending', { login_url: loginUrl })],
    ['/codex', status('checking')],
    ['/codex', status('ready')],
    ['/codex/disconnect', status('disconnected')],
  ]);
  await flush();
  assert.equal(app.status(), '未连接');
  assert.match(app.text(), /接入后，规划器和编排器可分别选用 Codex CLI/);
  assert.match(app.text(), /工单和临时协助内容将交给所选账号的 Codex 处理/);
  assert.match(app.text(), /主对话和临时对话仍使用普通模型/);
  assert.match(app.text(), /Codex 自带的终端在隔离目录中运行，不能直接联网/);
  assert.match(app.text(), /正式评测沿用工作台授权/);
  assert.match(app.text(), /工单环境命令按工作台的审批设置和目标权限执行/);
  assert.match(app.text(), /SSH 会临时传输委托草稿/);
  assert.match(app.text(), /本地和自定义启动器可能直接在运行工作台的电脑上执行，需单独批准/);
  assert.equal(app.link(), undefined);
  await app.action('连接');
  assert.match(app.text(), /独立 Codex CLI 会话登录 ChatGPT/);
  assert.doesNotMatch(app.text(), /Sign in to ChatGPT/);
  await app.action('登录 ChatGPT');
  assert.equal(app.status(), '等待登录');
  assert.equal(app.link().href, loginUrl);
  assert.equal(app.link().target, '_blank');
  assert.match(app.link().rel, /noopener/);
  assert.match(app.link().rel, /noreferrer/);
  await app.poll();
  assert.equal(app.link().href, loginUrl);
  assert.equal(app.updates(), 0);
  await app.action('取消登录');
  assert.equal(app.status(), '需要登录');
  assert.equal(app.link(), undefined);
  assert.equal(app.timers.size, 0);
  await app.action('登录 ChatGPT');
  await app.poll();
  assert.equal(app.status(), '正在检查连接…');
  assert.equal(app.link(), undefined);
  assert.equal(app.updates(), 0);
  await app.poll();
  assert.equal(app.status(), '已连接 · 独立登录');
  assert.match(app.text(), /规划器和编排器可分别选用 Codex CLI（gpt-6\.2-sol）/);
  assert.match(app.text(), /工单和临时协助内容将交给所选账号的 Codex 处理/);
  assert.match(app.text(), /主对话和临时对话仍使用普通模型/);
  assert.equal(app.link(), undefined);
  assert.equal(app.timers.size, 0);
  assert.equal(app.updates(), 1);
  await app.action('断开连接');
  assert.equal(app.status(), '未连接');
  assert.equal(app.updates(), 2);
});

test('connection checks continue with reads after a transport error and can be cancelled', async t => {
  let finishRead;
  const reading = new Promise(resolve => { finishRead = resolve; });
  const app = fixture(t, [
    ['/codex', status('disconnected')],
    ['/codex/connect', status('checking'), { mode: 'isolated' }],
    ['/codex', new Error('代理暂时不可用')],
    ['/codex', reading],
    ['/codex/cancel', status('disconnected')],
  ]);
  await flush();
  await app.action('连接');
  await app.poll();
  assert.equal(app.status(), '正在检查连接…');
  await app.poll();
  const check = app.requests.at(-1);
  await app.action('取消检查');
  assert.equal(check.signal.aborted, true);
  finishRead(status('ready'));
  await flush();
  assert.equal(app.status(), '未连接');
  assert.equal(app.updates(), 0);
  assert.equal(app.timers.size, 0);
});

test('unsafe or unsolicited login URLs are ignored and unmount stops status polling', async t => {
  const app = fixture(t, [
    ['/codex', status('login_required')],
    ['/codex/login', status('pending', { login_url: 'javascript:alert(1)' })],
    ['/codex', status('pending', { login_url: 'https://auth.example.test/unsolicited' })],
  ]);
  await flush();
  await app.action('登录 ChatGPT');
  assert.equal(app.link(), undefined);
  await app.poll();
  assert.equal(app.link(), undefined);
  app.unmount();
  assert.equal(app.timers.size, 0);
});

test('reusing the local login requires an explicit confirmation and never starts login', async t => {
  const shared = { mode: 'shared' };
  const confirmation = { ...shared, confirm_reuse: true };
  const app = fixture(t, [
    ['/codex', status('disconnected', shared)],
    ['/codex/connect', status('login_required', shared), confirmation],
    ['/codex/connect', status('ready', shared), confirmation],
    ['/codex/disconnect', status('disconnected', shared)],
  ]);
  await flush();
  assert.equal(app.mode(), 'isolated');
  assert.doesNotMatch(app.text(), /同一账号的额度/);
  await app.selectMode('shared');
  assert.match(app.text(), /运行工作台的电脑上的 Codex 登录/);
  assert.match(app.text(), /CLI 会读取个人配置/);
  assert.match(app.text(), /已识别的 MCP 服务，其他个人配置或组织策略仍可能生效/);
  assert.match(app.text(), /同一账号的额度/);
  assert.match(app.text(), /断开接入后仍保留本机 Codex 登录/);
  assert.equal(app.requests.length, 1);
  await app.action('确认复用并连接');
  assert.match(app.text(), /请先在运行工作台的电脑上登录 Codex/);
  assert.doesNotMatch(app.text(), /登录 ChatGPT/);
  await app.action('确认复用并连接');
  assert.equal(app.status(), '已连接 · 复用本机 Codex 登录');
  await app.action('断开连接');
  assert.equal(app.mode(), 'isolated');
});

test('an enabled profile can be disconnected after a failed check and connected again in a different mode', async t => {
  const app = fixture(t, [
    ['/codex', status('checking', { enabled: true, mode: 'shared' })],
    ['/codex', status('error', { enabled: true, mode: 'shared' })],
    ['/codex/disconnect', status('disconnected')],
    ['/codex/connect', status('checking'), { mode: 'isolated' }],
    ['/codex', status('ready')],
  ]);
  await flush();
  assert.equal(app.status(), '正在检查连接… · 复用本机 Codex 登录');
  assert.equal(app.mode(), undefined);
  await app.poll();
  assert.equal(app.status(), '连接检查失败 · 复用本机 Codex 登录');
  assert.equal(app.updates(), 1);
  await app.action('断开连接');
  assert.equal(app.mode(), 'isolated');
  assert.equal(app.updates(), 2);
  await app.action('连接');
  await app.poll();
  assert.equal(app.status(), '已连接 · 独立登录');
  assert.equal(app.updates(), 3);
});

test('connection guidance is presented in Chinese when the CLI reports diagnostics in English', async t => {
  const app = fixture(t, [
    ['/codex', status('disconnected')],
    ['/codex/connect', status('missing', { message: 'Codex CLI was not found on the system PATH.' }), { mode: 'isolated' }],
    ['/codex/connect', status('error', { message: 'Unable to verify the Codex CLI connection.' }), { mode: 'isolated' }],
  ]);
  await flush();
  await app.action('连接');
  assert.match(app.text(), /请在运行工作台的电脑上安装 Codex CLI/);
  assert.doesNotMatch(app.text(), /system PATH/);
  await app.action('重新检查');
  assert.equal(app.status(), '连接检查失败');
  assert.match(app.text(), /请确认运行工作台的电脑能使用 Codex CLI，再重试/);
  assert.doesNotMatch(app.text(), /Unable to verify/);
});
