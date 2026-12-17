import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const requireFrontend = createRequire(import.meta.url);
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { createRenderer, nextTick } = requireFrontend('vue');
const ts = requireFrontend('typescript');
const src = new URL('../src/', import.meta.url);

function load(file, imports = {}) {
  const source = readFileSync(new URL(file, src), 'utf8');
  const code = file.endsWith('.vue')
    ? compileScript(parse(source, { filename: file }).descriptor, { id: file, inlineTemplate: true }).content
    : source;
  const { outputText } = ts.transpileModule(code, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const module = { exports: {} };
  new Function('require', 'exports', outputText)(name => name in imports ? imports[name] : requireFrontend(name), module.exports);
  return module.exports;
}

class Element {
  constructor(tag, data = '') {
    this.tag = tag;
    this.tagName = tag.toUpperCase();
    this.data = data;
    this.props = {};
    this.children = [];
    this.listeners = {};
  }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  removeEventListener(name) { delete this.listeners[name]; }
  get options() { return this.children.filter(child => child.tag === 'option'); }
  focus() {}
}

const render = createRenderer({
  createElement: tag => new Element(tag),
  createText: value => new Element('#text', value),
  createComment: value => new Element('#comment', value),
  setText: (node, value) => { node.data = value; },
  setElementText: (node, value) => { node.data = value; node.children = []; },
  patchProp: (node, key, _old, next) => { node.props[key] = next; },
  insert(node, parent, anchor = null) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1);
    node.parent = parent;
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node);
  },
  remove(node) {
    node.parent.children.splice(node.parent.children.indexOf(node), 1);
    node.parent = undefined;
  },
  parentNode: node => node.parent,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1],
});
globalThis.HTMLDetailsElement = Element;
globalThis.document = { activeElement: undefined };

const text = node => [node.tag === '#comment' ? '' : node.data, ...node.children.map(text)].join(' ');
function find(node, predicate) {
  if (predicate(node)) return node;
  return node.children.map(child => find(child, predicate)).find(Boolean);
}
const button = (node, label) => find(node, item => item.tag === 'button' && text(item).trim() === label);
const details = (node, label) => find(node, item => item.tag === 'details' && text(item.children[0]).trim() === label);

const folder = 'features/knowledge/';
const ids = load('api/ids.ts');
const knowledge = load(folder + 'knowledge.ts', { '../../api/ids': ids });
const projectA = 'a'.repeat(32), projectB = 'b'.repeat(32);
const card = (id, title, scope, extra) => ({
  id: id.repeat(32), version: 1, title, topic: title, body: '内容 ' + title, scope,
  source: 'user', anchors: [], confirmed: true, state: 'active', pinned: false, ...extra,
});

function pane(t, web = true, { ticketId, official } = {}) {
  const saved = [
    card('1', '工作区习惯', 'workspace', { preference: { phase: 'task' }, provenance: { kind: 'user_quote', message_id: 42 } }),
    card('2', '甲的用机约定', 'project:' + projectA, {
      preference: { phase: 'usage', environment_id: 'saved:lab' }, provenance: { kind: 'manual' },
    }),
    card('3', '乙的约定', projectB, { preference: { phase: 'selection' }, state: 'disabled' }),
    card('4', '参考性能记录', projectA, { source: 'ticket' }),
  ];
  const calls = [];
  const connector = {
    WorkspaceError: Error, messageFor: String,
    async request(path, _conn, body, options = {}) {
      calls.push({ path, body, method: options.method });
      const url = new URL(path, 'https://local.test');
      const scope = url.searchParams.get('project_id');
      if (url.pathname === '/projects') return { projects: [{ id: projectA, name: '甲' }, { id: projectB, name: '乙' }] };
      if (url.pathname === '/environments') return { targets: [{ target_id: 'saved:lab', name: '实验环境' }] };
      if (url.pathname === '/knowledge/mounts') return { mounts: [] };
      if (url.pathname.startsWith('/knowledge/official/') && official) return official(url, body);
      if (url.pathname === '/memory') return { cards: structuredClone(saved) };
      if (url.pathname === '/memory/project-rules') return { rules: [{
        path: 'AGENTS.md', version: 'b'.repeat(64), body: '只读规则 ' + scope,
      }] };
      if (url.pathname === '/memory/index') return {
        path: 'memory/MEMORY.md', project_id: scope, revision: 'same-index',
        entries: [saved[url.searchParams.has('reference') ? 1 : 0]],
        next_reference: url.searchParams.has('reference') ? null : 'memory/MEMORY.md#1',
      };
      const current = saved.find(item => '/memory/' + item.id === url.pathname);
      if (current && options.method === 'PUT') {
        assert.equal(body.expected_version, current.version);
        Object.assign(current, body, { version: current.version + 1 });
      }
      if (current) return structuredClone(current);
      throw Error('Unexpected request: ' + path);
    },
  };
  const common = { './knowledge': knowledge, '../../api/workspace': connector };
  const panel = load(folder + 'KnowledgePanel.vue', {
    ...common, '../../api/ids': ids, '../../platform/context-menu': {}, '../../platform/desktop': { desktop: {} },
    '../intake/intake': {}, '../settings/unsaved': { confirmDiscard: () => true, sameWorkspace: () => false },
    '../models/management.css': {},
    './AgreementList.vue': load(folder + 'AgreementList.vue', common),
    './MemoryReferences.vue': load(folder + 'MemoryReferences.vue', common),
  }).default;
  const root = new Element('root');
  const app = render.createApp(panel, { web, connection: { id: 'test' }, projectId: projectA, ticketId });
  app.mount(root);
  t.after(() => app.unmount());
  return { root, calls, saved };
}

async function settled() {
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

test('Web memory keeps instructions scoped and preserves the technical memory entry', async t => {
  const { root, calls } = pane(t);
  await settled();
  assert.match(text(root), /工作区习惯.*主对话中的用户原话.*消息 42/);
  assert.match(text(root), /甲的用机约定.*工程 甲.*使用环境时.*实验环境/);
  assert.match(text(root), /技术经验.*参考性能记录/);
  assert.doesNotMatch(text(root), /乙的约定/);
  assert.equal(calls.filter(call => call.path.startsWith('/memory/')).length, 0);
  const select = find(root, node => node.tag === 'select');
  select.props.onChange({ target: { value: projectB } });
  await nextTick();
  assert.match(text(root), /工作区习惯.*乙的约定.*已撤销/);
  assert.doesNotMatch(text(root), /甲的用机约定/);
});

test('opening reference views reads only the selected project and uses the returned index cursor', async t => {
  const { root, calls } = pane(t);
  await settled();
  for (const label of ['仓库规则（只读）', '私有记忆索引（只读）']) {
    const disclosure = details(root, label);
    disclosure.open = true;
    disclosure.props.onToggle({ currentTarget: disclosure });
  }
  await settled();
  assert.ok(calls.some(call => call.path === '/memory/project-rules?project_id=' + projectA && !call.method));
  assert.ok(calls.some(call => call.path === '/memory/index?project_id=' + projectA && !call.method));
  assert.match(text(root), /AGENTS.md.*只读规则/);
  button(root, '继续读取').props.onClick();
  await settled();
  const indexCall = calls.at(-1);
  assert.equal(new URL(indexCall.path, 'https://local.test').searchParams.get('reference'), 'memory/MEMORY.md#1');
  assert.equal(indexCall.method, undefined);
  assert.equal(button(root, '继续读取'), undefined);
});

test('editing and revoking an agreement use optimistic versions without changing its scope or phase', async t => {
  const { root, saved, calls } = pane(t);
  await settled();
  button(root, '甲的用机约定').props.onClick();
  await settled();
  const editor = find(root, node => node.tag === 'section' && text(node.children[0]).trim() === '甲的用机约定');
  const input = find(editor, node => node.tag === 'textarea');
  input.value = '新的用户约定';
  input.listeners.input({ target: input });
  find(editor, node => node.tag === 'form').props.onSubmit({ preventDefault() {} });
  await settled();
  button(root, '撤销约定').props.onClick();
  await settled();
  const writes = calls.filter(call => call.method === 'PUT');
  assert.deepEqual(writes.map(call => call.body), [
    { title: '甲的用机约定', body: '新的用户约定', expected_version: 1 },
    { state: 'disabled', expected_version: 2 },
  ]);
  assert.equal(saved[1].scope, 'project:' + projectA);
  assert.deepEqual(saved[1].preference, { phase: 'usage', environment_id: 'saved:lab' });
  assert.ok(button(root, '重新启用约定'));
});

test('the desktop memory pane keeps its existing operations and makes no new reads', async t => {
  const { root, calls } = pane(t, false);
  await settled();
  assert.doesNotMatch(text(root), /查看范围|仓库规则（只读）|私有记忆索引（只读）/);
  assert.ok(button(root, '新建'));
  assert.deepEqual(calls.map(call => call.path), ['/memory?q=']);
});

test('document lookup shows the requested target, retains partial results and uses the same scope when paging', async t => {
  const ticketId = 'c'.repeat(32);
  const sourceUrl = 'https://example.com/actual-source';
  const source = {
    reference: 'original', title: 'DataCopy 原文', document_version: null, source_kind: 'devkit',
    version_relation: 'unconfirmed', source_revision: 'latest-ref', source_path: 'docs/DataCopy.md',
    source_sha256: 'a'.repeat(64), product_scope: [],
  };
  const { root, calls } = pane(t, true, {
    ticketId,
    official(url, body) {
      if (url.pathname.endsWith('/search')) {
        assert.deepEqual(body, { query: 'DataCopy', project_id: projectA, ticket_id: ticketId, cann_version: '9.2.2' });
        return {
          status: 'partial', target_version: '9.2.2', results: [source],
          query_target: { cann_version: '9.2.2', product: 'Ascend', source: 'request' },
          target_evidence: { cann_version: '9.1.0', version_conflicts: { request: '9.2.2', project_context: '8.5.0' } },
          attempts: [{ source: 'devkit', status: 'ok' }, { source: 'manual', status: 'unavailable', reason: 'http_403' }],
        };
      }
      assert.equal(url.searchParams.get('ticket_id'), ticketId);
      if (url.pathname.endsWith('/history')) return { results: [{ ...source, title: '旧资料', version_relation: 'different' }] };
      assert.equal(url.pathname, '/knowledge/official/read');
      const first = url.searchParams.get('start_line') === '1';
      return { ...source, content: first ? '第一页' : '下一页', source_url: sourceUrl, next_line: first ? 3 : null };
    },
  });
  await settled();
  button(root, '外部资料来源').props.onClick();
  await settled();
  const form = find(root, node => node.tag === 'form' && text(node).includes('Ascend C API 或主题'));
  const query = find(form, node => node.tag === 'input' && node.props.type === 'search');
  const version = find(form, node => node.tag === 'input' && node !== query);
  for (const [input, value] of [[query, 'DataCopy'], [version, '9.2.2']]) {
    input.value = value;
    input.listeners.input({ target: input });
  }
  form.props.onSubmit({ preventDefault() {} });
  await settled();
  assert.match(text(root), /本次查询.*查询版本 9\.2\.2.*工程版本 9\.1\.0.*HTTP 403.*版本未确认/);
  assert.doesNotMatch(text(root), /8\.5\.0|与工单版本不同/);
  button(root, 'DataCopy 原文').props.onClick();
  await settled();
  assert.equal(find(root, node => node.tag === 'a' && text(node).trim() === '打开来源')?.props.href, sourceUrl);
  assert.match(text(root), /latest-ref.*docs\/DataCopy\.md.*第一页/);
  button(root, '继续阅读原文').props.onClick();
  await settled();
  assert.match(text(root), /第一页\s+下一页/);
  assert.match(calls.at(-1).path, /start_line=3/);

  button(root, '查看已保存的原文').props.onClick();
  await settled();
  assert.match(text(root), /本工单已保存的原文.*旧资料/);
  assert.doesNotMatch(text(root), /本次查询|与查询版本不同|HTTP 403/);
  assert.equal(calls.at(-1).path, '/knowledge/official/history?q=DataCopy&ticket_id=' + ticketId);
});

test('document labels distinguish an unconfirmed version, missing sources and a path without an upstream URL', () => {
  const result = { status: 'version_unavailable', target_version: '9.1.0', results: [],
    target_evidence: { cann_version: '9.1.0', version_conflicts: { contract: '8.5.0' } } };
  assert.match(knowledge.officialStatus.version_unavailable, /未提供该版本/);
  assert.match(knowledge.officialStatus.unconfigured, /没有配置/);
  assert.equal(knowledge.officialQueryLabel(result), '查询版本 9.1.0');
  assert.equal(knowledge.officialSourceUrl({ source_path: 'docs/only-local.md' }), undefined);
  assert.equal(knowledge.officialSourceUrl({ source_url: 'javascript:void(0)' }), undefined);
  assert.equal(knowledge.officialSourceLabel({ source_kind: 'ascend_repo', version_relation: 'unconfirmed' }),
    '昇腾开源仓库 · 版本未确认');
  assert.equal(knowledge.officialSourceLabel({ source_kind: 'ascend_doc', version_channel: '700',
    version_relation: 'different', excerpt_only: true }), '昇腾文档服务 · 版本通道 700 · 与查询版本不同 · 仅有上游摘录');
});

test('built-in and registered skills share the list and the scoped toggle, while only registered skills can be removed', async t => {
  const builtin = { id: 'builtin-design', name: 'ascendc-design', enabled: true, virtual_path: 'skills/ascendc-design/SKILL.md' };
  const registered = { id: 'registered', name: 'registered skill', enabled: true, path: '/local/SKILL.md' };
  const calls = [];
  const panel = load('features/skills/SkillsPanel.vue', {
    './skills': load('features/skills/skills.ts'), '../../api/ids': ids, '../models/management.css': {},
    '../intake/intake': { listProjects: async () => ({ projects: [{ id: projectA, name: '甲' }] }) },
    '../../api/workspace': {
      messageFor: String,
      async request(path, _connection, body) {
        calls.push({ path, body });
        if (path.startsWith('/knowledge/read?')) return { content: '内置技能原文' };
        if (path.includes('/toggle?')) builtin.enabled = body.enabled;
        return { skills: [registered], operator_skills: [builtin] };
      },
    },
  }).default;
  const root = new Element('root');
  const app = render.createApp(panel, { web: true, connection: { id: 'test' }, initialProject: projectA });
  app.mount(root);
  t.after(() => app.unmount());
  await settled();
  const nativeCard = find(root, node => node.tag === 'li' && text(node).includes('ascendc-design'));
  assert.match(text(nativeCard), /内置.*已启用/);
  assert.equal(button(nativeCard, '移除技能'), undefined);
  assert.ok(button(root, '移除技能'));
  button(nativeCard, '查看原文').props.onClick();
  await settled();
  assert.match(text(nativeCard), /内置技能原文/);
  assert.equal(new URLSearchParams(calls.at(-1).path.split('?')[1]).get('path'), builtin.virtual_path);
  button(nativeCard, '停用').props.onClick();
  await settled();
  assert.deepEqual(calls.at(-2), { path: '/skills/builtin-design/toggle?project_id=' + projectA, body: { enabled: false } });
  assert.match(text(nativeCard), /已停用/);
});

test('tool activity uses concise names for document and profile operations', () => {
  const activity = load('features/chat/turnActivity.ts');
  assert.equal(activity.label('search_official_docs'), '检索昇腾资料');
  assert.equal(activity.label('list_official_docs'), '查看已保存原文');
  assert.equal(activity.action('analyze_profile', 'long/internal/artifact/path'), '分析性能报告');
});
