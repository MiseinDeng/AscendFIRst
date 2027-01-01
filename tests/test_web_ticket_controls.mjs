// Run with: node --test tests/test_web_ticket_controls.mjs
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url));
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { createRenderer } = requireFrontend('vue');
const ts = requireFrontend('typescript');
const base = new URL('../frontend/src/features/evidence/', import.meta.url);
const filename = 'EvidenceView.vue';
const { descriptor, errors } = parse(readFileSync(new URL(filename, base), 'utf-8'), { filename });
assert.deepEqual(errors, []);
const componentScript = compileScript(descriptor, { id: 'web-ticket-controls' }).content;

function load(source, resolve = requireFrontend) {
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const module = { exports: {} };
  new Function('require', 'exports', 'window', outputText)(resolve, module.exports, { setInterval, clearInterval, setTimeout, clearTimeout });
  return module.exports;
}

const ticket = load(readFileSync(new URL('ticket.ts', base), 'utf-8'));
const id = 'a'.repeat(32);
const connection = { id: 'b'.repeat(32), name: 'test', origin: '', token: 'fixture' };
const initial = {
  id, version: 4, status: 'paused', goal: '保留草稿后继续研究', attempt_no: 2,
  can_resume_draft: true, consumed: { cycles: 1 }, budget: { max_cycles: 3 },
  cycles: [{ attempt_no: 1, status: 'completed' }, { attempt_no: 2, status: 'queued' }],
};

async function mount(t, request, variant = 'web', route = {}) {
  class WorkspaceError extends Error {
    constructor(status) {
      super('fixture error');
      this.status = status;
    }
  }
  const calls = [];
  const component = load(componentScript, name => {
    if (name === 'vue') return requireFrontend(name);
    if (name === './ticket') return ticket;
    if (name === './workActivity' || name === './ticketRuns')
      return load(readFileSync(new URL(name + '.ts', base), 'utf-8'), dependency => {
        if (dependency === './ticket') return ticket;
        if (dependency === '../../api/ids') return load(readFileSync(new URL('../../api/ids.ts', base), 'utf-8'));
        return requireFrontend(dependency);
      });
    if (name === '../chat/approval') return { workApprovalBlocked: () => '' };
    if (name === '../../api/ids') return { isWorkspaceId: value => /^[a-f0-9]{32}$/.test(value) };
    if (name === '../../api/workspace') return {
      WorkspaceError, messageFor: cause => cause.message,
      request: (...args) => {
        calls.push([args[0], args[2]]);
        return request(...args);
      },
    };
    if (name === './download' || name === '../../platform/context-menu' || name.endsWith('.vue')) return {};
    throw new Error('Unexpected import: ' + name);
  }).default;
  // Exercise the component's actual setup and unmount hooks without DOM or HTTP.
  component.render = () => null;
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} });
  const app = renderer.createApp(component, { connection, taskId: id, variant, ...route });
  const instance = app.mount({});
  t.after(() => app.unmount());
  await setImmediate();
  return { state: instance.$.setupState, calls, WorkspaceError };
}

async function mountForm(t, file, props, request, imports = {}) {
  const { descriptor, errors } = parse(readFileSync(new URL(file, base), 'utf-8'), { filename: file });
  assert.deepEqual(errors, []);
  const component = load(compileScript(descriptor, { id: 'web-budget-forms' }).content, name => {
    if (name === 'vue') return requireFrontend(name);
    if (name === '../evidence/ticket') return ticket;
    if (name === './unsaved' || name === '../settings/unsaved') {
      return load(readFileSync(new URL('../settings/unsaved.ts', base), 'utf-8'));
    }
    if (name === '../../api/ids') return { isWorkspaceId: value => /^[a-f0-9]{32}$/.test(value) };
    if (name === '../../api/workspace') return { request, WorkspaceError: class extends Error {},
      messageFor: cause => cause.message };
    if (name in imports) return imports[name];
    if (name.endsWith('.css')) return {};
    throw new Error('Unexpected import: ' + name);
  }).default;
  component.render = () => null;
  const app = createRenderer({ createComment: () => ({}), insert() {}, remove() {} }).createApp(component, { connection, ...props });
  const instance = app.mount({});
  t.after(() => app.unmount());
  await setImmediate();
  return instance.$.setupState;
}

test('only one unambiguous failure opens in Web evidence and a manual close survives refresh', async t => {
  const failure = id => ({ id, status: 'failed', verified: false, diagnostic: { code: 'failed', run_id: id } });
  const one = failure('c'.repeat(32)), two = failure('e'.repeat(32));
  const route = { tab: 'evidence' };
  const failed = { ...initial, status: 'failed', runs: [one, { ...two, verified: true }] };
  const { state } = await mount(t, async () => ({ ...failed }), 'web', route);
  assert.deepEqual([...state.openRecords], [one.id]);
  state.toggleRecord(one.id, { currentTarget: { open: false } });
  await state.load();
  await setImmediate();
  assert.equal(state.openRecords.size, 0);
  for (const [variant, params, detail] of [
    ['web', {}, failed], ['desktop', route, failed], ['web', { ...route, anchor: 'run-' + two.id }, failed],
    ['web', route, { ...failed, status: 'running' }], ['web', route, { ...failed, status: 'queued' }],
    ['web', route, { ...failed, runs: [one, two] }],
    ['web', route, { ...failed, runs: [{ ...one, diagnostic: two.diagnostic }] }],
  ]) {
    const other = await mount(t, async () => detail, variant, params);
    assert.equal(other.state.openRecords.size, 0);
  }
});

test('only the initial unused queued cycle can be labelled start and still uses resume', async t => {
  const queued = { ...initial, version: 2, attempt_no: 1, cycles: [{ attempt_no: 1, status: 'queued' }],
    consumed: { cycles: 0, model_calls: 0, evals: 0, physical_runs: 0, repairs: 0 } };
  const { state } = await mount(t, async () => queued);
  assert.deepEqual(state.primaryControl, { key: 'resume', label: '启动' });
  assert.equal(ticket.webResumeLabel({ ...queued, can_resume_draft: false }), undefined);
  assert.equal(ticket.webResumeLabel({ ...queued, can_resume_draft: undefined }), '继续排队');
  assert.equal(ticket.webResumeLabel({ ...queued, consumed: { ...queued.consumed, model_calls: 1 } }), '继续排队');
  assert.equal(ticket.webResumeLabel({ ...queued, runs: [{ id }] }), '继续排队');
  assert.equal(ticket.webResumeLabel({ ...queued, cycles: [{ attempt_no: 1, status: 'paused' }] }), '继续工单');
});

test('a paused Web ticket uses the current queued cycle even after another cycle ran', async t => {
  const { state } = await mount(t, async () => initial);
  assert.equal(state.primaryControl.label, '继续排队');
  const oldView = await mount(t, async () => initial, 'desktop');
  assert.equal(oldView.state.primaryControl.label, '继续当前草稿');
  const recovering = { ...initial, baseline_run_id: 'c'.repeat(32),
    cycles: [{ attempt_no: 2, status: 'paused' }] };
  assert.equal(ticket.webResumeLabel(recovering), '继续当前草稿');
  assert.equal(ticket.webResumeLabel({ ...recovering, can_resume_draft: false }), undefined);
  assert.equal(ticket.webResumeLabel({ ...recovering, status: 'stopped' }), undefined);
  assert.equal(ticket.webResumeLabel({ ...recovering, status: 'failed' }), '继续当前草稿');
});

test('the Web ticket preserves the full goal, leads with progress and prioritizes pending approvals', async t => {
  const goal = '🧪'.repeat(77) + '\n保留原始测试步骤。';
  const full = { ...initial, goal, summary: goal };
  const web = await mount(t, async () => full);
  assert.deepEqual(web.state.webGoal, { label: '🧪'.repeat(76) + '…', compact: true });
  assert.equal(web.state.task.goal, goal);
  assert.equal(web.state.overviewSummary, undefined);
  // Web exposes the current assessment in the title disclosure, above progress.
  assert.deepEqual(web.state.overviewSections, ['progress', 'delivery', 'approvals']);
  assert.equal(web.state.requirement, '查看完整目标');

  const desktop = await mount(t, async () => full, 'desktop');
  assert.equal(desktop.state.overviewSummary, goal);
  assert.deepEqual(desktop.state.overviewSections, ['progress', 'assessment', 'delivery']);

  const short = await mount(t, async () => initial);
  assert.deepEqual(short.state.webGoal, { label: initial.goal, compact: false });
  const chineseGoal = '现在请把当前工程按现有的验证规则做一次正式独立验收，交付带源码、日志和验证证据的 ZIP。';
  const chinese = await mount(t, async () => ({ ...initial, goal: chineseGoal }));
  assert.deepEqual(chinese.state.webGoal, { label: chineseGoal.split('，')[0], compact: true });
  assert.equal(chinese.state.task.goal, chineseGoal);
});

test('a live change replaces the old replan confirmation with a question about the current state', async t => {
  let current = initial;
  const { state, calls } = await mount(t, async () => current);
  state.toggleReplan();
  current = { ...initial, version: 5, status: 'running' };
  await state.load();
  state.control('replan');
  assert.equal(calls.length, 2);
  assert.equal(state.showReplan, true);
  assert.match(state.replanQuestion, /已暂停.*运行中.*中断当前执行.*？/);
  state.control('replan', 5);
  await setImmediate();
  assert.deepEqual(calls.filter(([p]) => p.endsWith('/replan')), [
    ['/tickets/' + id + '/replan', { reason: '', expected_version: 5 }],
  ]);
  assert.equal(state.showReplan, false);
});

test('a replan conflict reloads but never auto-submits the new version', async t => {
  let current = initial;
  const { state, calls, WorkspaceError } = await mount(t, async (path, _, body) => {
    if (!path.endsWith('/replan')) return current;
    if (body.expected_version === 4) {
      current = { ...initial, version: 5, status: 'delivered' };
      throw new WorkspaceError(409);
    }
    return current;
  });
  state.toggleReplan();
  state.replanReason = 'check the comparison';
  state.control('replan');
  await setImmediate();
  assert.equal(state.showReplan, true);
  assert.match(state.replanQuestion, /已交付.*重新排队.*？/);
  assert.equal(state.replanReason, 'check the comparison');
  state.control('replan');
  assert.equal(calls.filter(([p]) => p.endsWith('/replan')).length, 1);
  state.control('replan', 5);
  await setImmediate();
  assert.deepEqual(calls.filter(([p]) => p.endsWith('/replan')).map(([, body]) => body.expected_version), [4, 5]);
});

test('a timed-out control stays unconfirmed across failed and stale reads without resending', async t => {
  const responses = [
    () => initial,
    () => { throw new DOMException('The operation timed out', 'TimeoutError'); },
    () => { throw new TypeError('The read connection failed'); },
    () => ({ ...initial, version: 3 }),
    () => ({ ...initial, version: 5, status: 'queued', can_resume_draft: false }),
  ];
  const { state, calls } = await mount(t, async () => responses.shift()());
  state.control('resume');
  await setImmediate();
  assert.equal(state.operationsDisabled, true);
  assert.match(state.statusNotice, /操作结果待确认/);
  assert.match(state.error, /read connection failed/);
  state.control('resume');
  assert.equal(calls.filter(([, body]) => body !== undefined).length, 1);
  await state.load();
  assert.equal(state.task.version, 4);
  assert.equal(state.operationsDisabled, true);
  await state.load();
  assert.equal(state.task.status, 'queued');
  assert.equal(state.operationsDisabled, false);
  assert.match(state.statusNotice, /操作回执未返回/);
  assert.equal(state.error, '');
  assert.deepEqual(calls.map(([path]) => path), [
    '/tickets/' + id, '/tickets/' + id + '/resume', '/tickets/' + id, '/tickets/' + id, '/tickets/' + id,
  ]);
});

test('a delivered ticket offers resume only for a retained resumable draft', async t => {
  const delivered = { ...initial, status: 'delivered' };
  const { state } = await mount(t, async () => delivered);
  assert.equal(state.primaryControl.label, '继续当前草稿');
  assert.equal(ticket.webResumeLabel({ ...delivered, can_resume_draft: false }), undefined);
  assert.equal(ticket.webResumeLabel({ ...delivered, can_resume_draft: undefined }), undefined);
});

test('a budget editor cannot submit its values against a different ticket version', async t => {
  let conflict;
  const responses = [
    () => initial,
    () => ({ ...initial, version: 5, budget: { max_cycles: 4 } }),
    () => { throw conflict; },
    () => ({ ...initial, version: 6, budget: { max_cycles: 5 } }),
  ];
  const { state, calls, WorkspaceError } = await mount(t, async () => responses.shift()());
  conflict = new WorkspaceError(409);
  state.editBudget();
  state.expandedBudget.max_cycles = 7;
  await state.load();
  state.saveBudget();
  assert.equal(state.showBudget, false);
  assert.equal(calls.filter(([, body]) => body !== undefined).length, 0);

  state.editBudget();
  state.expandedBudget.max_cycles = 7;
  state.saveBudget();
  await setImmediate();
  assert.equal(state.showBudget, false);
  assert.equal(state.task.budget.max_cycles, 5);
  assert.match(state.statusNotice, /已读取最新工单/);
  assert.deepEqual(calls.filter(([, body]) => body !== undefined), [
    ['/tickets/' + id + '/budget', { budget: { max_cycles: 7 }, expected_version: 5 }],
  ]);
});

test('Web extends an existing absolute deadline in integer seconds without resuming', async t => {
  const seconds = Math.floor(Date.now() / 1000);
  const deadline = seconds - 7200;
  const paused = { ...initial, budget: { deadline_at: deadline } };
  const { state, calls } = await mount(t, async (_path, _connection, body) => body
    ? { ...paused, version: 5, budget: { ...paused.budget, ...body.budget } } : paused);
  assert.equal(state.canAddBudget, true);
  state.editBudget();
  state.deadlineExtensionHours = 1;
  state.saveBudget();
  assert.match(state.error, /仍已过期/);
  assert.equal(calls.length, 1);
  state.deadlineExtensionHours = 3;
  assert.equal(state.projectedDeadline.valueOf(), (seconds + 3600) * 1000);
  state.saveBudget();
  await setImmediate();
  assert.deepEqual(calls.slice(1), [
    ['/tickets/' + id + '/budget', { budget: { deadline_at: seconds + 3600 }, expected_version: 4 }],
  ]);
  assert.equal(state.task.status, 'paused');
});

test('the stricter elapsed cap still determines the preview when extending the absolute deadline', async t => {
  const seconds = Math.floor(Date.now() / 1000);
  const { state } = await mount(t, async () => ({
    ...initial, budget: { max_seconds: 1800, deadline_at: seconds + 900 },
    timing: { approved_at: new Date(seconds * 1000).toISOString() },
  }));
  state.editBudget();
  state.deadlineExtensionHours = 1;
  assert.equal(state.projectedDeadline.valueOf(), (seconds + 1800) * 1000);
});

test('Web distinguishes a retained ordinary draft and the additional budget for a performance comparison', async t => {
  const { state } = await mount(t, async () => ({
    ...initial, status: 'queued', wait_reason: 'no_new_evidence', assessment: { continue_research: false },
    comparison_budget: { pairs: 3, evals: 1, physical_runs: 6, shortfall: { max_evals: 1, max_physical_runs: 4 } },
    cycles: [{ attempt_no: 1, progress: {} }, { attempt_no: 2, progress: { resume_draft: true } }],
  }));
  assert.equal(state.ordinaryDraftWaiting, true);
  assert.equal(state.comparisonShortfall, '1 次逻辑评测、4 次物理运行');
});

test('Web names the first qualified repair and keeps the original failed verification link', async () => {
  const { createSSRApp } = requireFrontend('vue');
  const { renderToString } = requireFrontend('@vue/server-renderer');
  const name = 'AssessmentSummary.vue';
  const { descriptor } = parse(readFileSync(new URL(name, base), 'utf-8'), { filename: name });
  const summary = load(compileScript(descriptor, { id: 'web-baseline', inlineTemplate: true }).content,
    dependency => dependency === './ticket' ? ticket : requireFrontend(dependency)).default;
  const assessment = {
    status: 'met', revision: 2, evidence_run_id: 'current', baseline_run_id: 'repair', initial_run_id: 'original',
    performance_baseline: { basis: 'first_qualified_repair', run_id: 'repair', initial_run_id: 'original' },
    criteria: [{ id: 'cost', metric: 'cost', op: 'improve_percent', value: 5, actual: 10, baseline: 80,
      metric_unit: 'us', state: 'met', baseline_basis: 'first_qualified_repair' }],
  };
  const html = await renderToString(createSSRApp(summary, { assessment, web: true }));
  assert.match(html, /首个合格修复 80 us/);
  assert.match(html, /原始版本未通过独立校验/);
  assert.match(html, /查看首个合格修复/);
  assert.match(html, /查看原始版本校验/);

  const desktop = await renderToString(createSSRApp(summary, { assessment }));
  assert.match(desktop, /起始基线 80 us/);
  assert.doesNotMatch(desktop, /查看原始版本校验/);
});

test('Web intake leaves ordinary totals to the backend until the user enters a positive limit', async t => {
  const created = [];
  const settings = { max_cycles: null, max_evals: null, max_repairs_per_cycle: 1 };
  const authorization = {};
  const contract = { acceptance: { paired_pairs: 3 } };
  const state = await mountForm(t, '../intake/IntakeControl.vue', { web: true, draft: '' }, async (path, _connection, body) => {
    if (path === '/settings/advanced') return { ...settings };
    if (path === '/settings/approval') return { budget_grant: { ...authorization } };
    if (path === '/tickets') { created.push(body.options.budget_grant); return { id }; }
    throw new Error('Unexpected request: ' + path);
  }, { './intake': { loadContract: async () => ({ ...contract }) }, '../../platform/desktop': { desktop: {} } });
  const project = { id, name: '测试工程' };
  state.editWebProject(project);
  await setImmediate();
  assert.equal(state.cycles, '');
  assert.equal(state.evals, '');
  assert.equal(state.theoretical, undefined);
  state.goal = '普通工单';
  state.create();
  await setImmediate();
  assert.deepEqual(created, [{}], 'An inherited repair limit must not become an explicit grant');

  settings.max_cycles = 8;
  settings.max_evals = 12;
  contract.budget = { max_evals: 9 };
  authorization.max_evals = 7;
  state.editWebProject(project);
  await setImmediate();
  assert.match(state.ordinaryCountHint('max_cycles'), /工作台默认 8/);
  assert.match(state.ordinaryCountHint('max_evals'), /授权上限 7/);
  assert.equal(state.repairs, '');
  assert.match(state.ordinaryCountHint('max_repairs_per_cycle'), /工作台默认 1/);
  assert.equal(state.theoretical, 37);
  state.goal = '保留已有授权';
  for (const invalid of [null, 0, NaN, Infinity]) {
    state.evals = invalid;
    state.create();
    assert.match(state.error, /正整数/);
    assert.equal(created.length, 1);
  }
  state.evals = 3;
  state.cycles = 4;
  state.repairs = 0;
  contract.budget = { max_evals: 5 };
  state.create();
  await setImmediate();
  assert.equal(created.length, 1, 'Do not create with an externally changed contract');
  assert.match(state.error, /运行契约已在其他操作中更新/);
  assert.equal(state.goal, '保留已有授权');
  contract.budget = { max_evals: 9 };
  state.create();
  await setImmediate();
  assert.deepEqual(created[1], { max_repairs_per_cycle: 0, max_cycles: 4, max_evals: 3 });
});

test('advanced settings retain explicit limits and serialize cleared defaults as null', async t => {
  const saved = [];
  const settings = { version: 2, max_chat_calls: 80, max_cycles: 2, max_evals: 5 };
  const state = await mountForm(t, '../settings/SettingsPanel.vue', { webPage: 'advanced', error: '' }, async (path, _connection, body) => {
    if (path === '/settings/approval') return { mode: 'confirm', roots: [], budget_grant: {} };
    if (body) { saved.push(body); Object.assign(settings, body); }
    return { ...settings };
  });
  assert.equal(state.advanced.max_chat_calls, 80);
  assert.equal(state.advanced.max_cycles, 2);
  state.numeric('max_cycles', { target: { value: '0' } });
  await state.save('advanced');
  assert.deepEqual(saved, []);
  state.numeric('max_cycles', { target: { value: '' } });
  state.numeric('max_evals', { target: { value: '' } });
  await state.save('advanced');
  assert.deepEqual(saved, [{ max_cycles: null, max_evals: null, expected_version: 2 }]);
});

test('an unset or invalid limit is not shown as a one-ticket quota', async t => {
  const { state } = await mount(t, async () => ({ ...initial, budget: {} }));
  for (const unset of [undefined, null, 0, Infinity, NaN]) {
    assert.equal(state.usageWithLimit(4, unset, '', true), '4（未设上限）');
  }
  assert.equal(state.usageWithLimit(4, 8, '', true), '4 / 8');
  assert.match(ticket.unsetResearchLimits({ max_evals: 0, max_seconds: Infinity }), /未设总次数上限/);
});
