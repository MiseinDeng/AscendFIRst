import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const { compileScript, parse } = require('@vue/compiler-sfc');
const { renderToString } = require('@vue/server-renderer');
const { createRenderer, createSSRApp, h, nextTick, ref } = require('vue');
const src = new URL('../src/', import.meta.url);

function load(path, imports = {}) {
  const source = readFileSync(new URL(path, src), 'utf8');
  const script = path.endsWith('.vue')
    ? compileScript(parse(source, { filename: path }).descriptor, { id: path, inlineTemplate: true }).content
    : source;
  const { outputText } = ts.transpileModule(script, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(name => imports[name] ?? require(name), exports);
  return exports;
}

const evidence = path => `features/evidence/${path}`;
const ids = load('api/ids.ts');
const ticket = load(evidence('ticket.ts'));
const helpers = load(evidence('runFailure.ts'), { './ticket': ticket });
const connection = { id: 'workspace-one', name: 'Local', origin: '', token: 'test-token' };
const ticketId = 'a'.repeat(32);
const runId = 'b'.repeat(32);
const sourceHash = 'c'.repeat(64);
const diagnostic = {
  run_id: runId, code: 'unverified', stage: 'verify', exit_code: 0, failed_side: 'reference',
  error: 'The verification stage explicitly reported false.', next_step: 'Open the recorded artifact.',
  report_excerpt: '{"verified": false}', artifacts: ['2/verify/stdout', '2/verify/stderr', '2/build/stdout', '2/verify/files/result.json'],
};

function summaryComponent(api) {
  return load(evidence('RunFailureSummary.vue'), {
    '../../api/ids': ids, '../../api/workspace': api, './ticket': ticket, './runFailure': helpers,
  });
}

test('failure previews prefer usable recorded fields and restrict output to one failed sample and stage', () => {
  assert.equal(helpers.diagnosticFailureSummary(diagnostic), '');
  assert.equal(helpers.genericFailureSummary(diagnostic), '独立校验未通过。');
  assert.equal(helpers.diagnosticFailureSummary({ ...diagnostic, report_excerpt: 'case 4 failed' }), 'case 4 failed');
  assert.equal(helpers.diagnosticFailureSummary({ ...diagnostic, error: 'RuntimeError: no device' }), 'RuntimeError: no device');
  assert.deepEqual(helpers.failureOutputKeys(diagnostic), ['2/verify/stderr', '2/verify/stdout']);
  assert.deepEqual(helpers.failureOutputKeys({ ...diagnostic, code: 'cancelled' }), []);
  assert.deepEqual(helpers.failureOutputKeys({ ...diagnostic, artifacts: ['1/verify/stderr', '2/verify/stdout'] }), []);
  assert.match(helpers.outputFailureSummary(['compilation failed', `check: expected ${'0'.repeat(200)}, got 1`]), /实际 1$/);
  assert.equal(helpers.outputFailureSummary(['info complete', 'warning only']), '');
});

test('Web failed runs expose a summary plus the original disclosure, with the desktop view unchanged', async () => {
  const api = { request: () => assert.fail('SSR issued a request') };
  const component = load(evidence('RunEvidence.vue'), {
    '../../api/ids': ids, '../../api/workspace': api, './RunFailureSummary.vue': summaryComponent(api),
    './RunDiagnostic.vue': load(evidence('RunDiagnostic.vue'), { './ticket': ticket }),
    './RunChanges.vue': { default: { render: () => null } },
  }).default;
  const props = { connection, ticketId, run: { id: runId, source_hash: sourceHash, verified: false,
    status: 'unverified', diagnostic } };
  const render = value => renderToString(createSSRApp(component, value));
  const web = await render({ ...props, mode: 'artifacts' });
  assert.match(web, /评测失败摘要.*参考版本.*独立校验未通过。/);
  assert.match(web, /下一步.*查看完整诊断.*阶段报告摘录.*Open the recorded artifact/);
  assert.doesNotMatch(web, /查看诊断详情/);
  const desktop = await render(props);
  assert.doesNotMatch(desktop, /评测失败摘要|查看完整诊断/);
  assert.match(desktop, /查看诊断详情/);
  const verified = await render({ ...props, mode: 'artifacts', run: { ...props.run, verified: true } });
  assert.doesNotMatch(verified, /评测失败摘要|查看完整诊断/);
  const unrelated = await render({ ...props, mode: 'artifacts', run: { ...props.run, id: ticketId } });
  assert.doesNotMatch(unrelated, /评测失败摘要|Open the recorded artifact/);
});

function node(tag, text = '') {
  const listeners = new Map();
  return { tag, text, children: [], open: false,
    addEventListener(name, fn) { listeners.set(name, fn); },
    removeEventListener(name) { listeners.delete(name); },
    toggle(open) { this.open = open; listeners.get('toggle')?.(); },
    closest(name) { return this.tag === name ? this : this.parent?.closest(name); },
  };
}
function remove(child) {
  if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1);
  child.parent = undefined;
}
const renderer = createRenderer({
  createElement: tag => node(tag), createText: text => node('#text', text), createComment: () => node('#comment'),
  setText: (child, text) => { child.text = text; },
  setElementText: (child, text) => { child.text = text; child.children = []; },
  patchProp: () => {}, remove,
  parentNode: child => child.parent, nextSibling: child => child.parent?.children[child.parent.children.indexOf(child) + 1],
  insert(child, parent, before) {
    remove(child);
    child.parent = parent;
    parent.children.splice(before ? parent.children.indexOf(before) : parent.children.length, 0, child);
  },
});
const content = child => child.text + child.children.map(content).join('');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(t, activeDiagnostic = diagnostic) {
  const requests = [];
  const api = { request(path, active, _, { signal }) {
    return new Promise(resolve => requests.push({ path, active, signal, reply: fields => resolve({ run_id: runId,
      source_hash: sourceHash, artifact: new URL(path, 'http://localhost').searchParams.get('artifact'),
      offset: 0, next_offset: null, content: '', ...fields }) }));
  } };
  const scope = ref({ connection, ticketId, sourceHash, diagnostic: activeDiagnostic });
  const component = summaryComponent(api).default;
  const root = node('root');
  const app = renderer.createApp({ render: () => h('details', null, [h(component, scope.value)]) });
  app.mount(root);
  t.after(() => app.unmount());
  return { record: root.children[0], scope, requests };
}

test('opened detail reads only the matching streams once and rejects superseded replies and wrong page identities', async t => {
  const { record, scope, requests } = fixture(t);
  assert.equal(requests.length, 0);
  record.toggle(true);
  record.toggle(false);
  record.toggle(true);
  scope.value = { ...scope.value, diagnostic: { ...diagnostic } };
  await nextTick();
  assert.equal(requests.length, 2);
  assert.deepEqual(requests.map(call => decodeURIComponent(call.path)), [
    `/tickets/${ticketId}/runs/${runId}/evidence?artifact=2/verify/stderr&offset=0`,
    `/tickets/${ticketId}/runs/${runId}/evidence?artifact=2/verify/stdout&offset=0`,
  ]);

  const nextTicket = 'd'.repeat(32);
  const nextRun = 'e'.repeat(32);
  scope.value = { ...scope.value, ticketId: nextTicket, diagnostic: { ...diagnostic, run_id: nextRun },
    connection: { ...connection, id: 'workspace-two', token: 'updated-token' } };
  await nextTick();
  assert.equal(requests.length, 4);
  assert.ok(requests.slice(0, 2).every(call => call.signal.aborted));
  assert.ok(requests.slice(2).every(call => call.active.token === 'updated-token'
    && call.path.startsWith(`/tickets/${nextTicket}/runs/${nextRun}/evidence?`)));
  requests[0].reply({ content: 'RuntimeError: previous ticket failure' });
  requests[1].reply({ content: 'RuntimeError: old stdout' });
  requests[2].reply({ run_id: nextRun, source_hash: 'wrong', content: 'RuntimeError: other source' });
  requests[3].reply({ run_id: nextRun, next_offset: 2400,
    content: 'check[4]: expected 6, got 8\nRuntimeError: expected 21, got 2' });
  await flush();
  assert.match(content(record), /check\[4\]: 预期 6，实际 8/);
  assert.doesNotMatch(content(record), /previous ticket|old stdout|other source|实际 2/);
});

test('an open record with a useful recorded diagnostic needs no artifact request', t => {
  const { record, requests } = fixture(t, { ...diagnostic, report_excerpt: 'case 4 failed' });
  record.toggle(true);
  assert.equal(requests.length, 0);
  assert.match(content(record), /case 4 failed/);
});
