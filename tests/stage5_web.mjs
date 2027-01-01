import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdir, readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';
import { verifyWorkspaceApprovalHistory } from './stage5_operations.mjs';
import { verifyWebTrace } from './stage5_trace.mjs';
import { verifyReplyExperience } from './stage5_reply.mjs';
import { verifyDecisions } from './stage5_decisions.mjs';

export async function verifyWebWorkbench({ evaluate, press, contains, fill, seen, requests, until, send, profile,
  ticketId, deliveryId, digest, approvalId, approvalDigest, assessmentTicketId, inlineApprovalId, handoffProjectId,
  observedProtocol }) {
  const snapshot = fn => evaluate(`(${fn.toString()})()`);
  const read = (selector, expression) => evaluate(`(${expression.toString()})(document.querySelector(${JSON.stringify(selector)}))`);
  const click = (selector, label, count = 1) => evaluate(`(() => {
    const element = [...document.querySelectorAll(${JSON.stringify(selector)})].find(item => !item.disabled
      && item.getClientRects().length && getComputedStyle(item).visibility === 'visible'
      && (${JSON.stringify(label ?? null)} === null || item.textContent.trim() === ${JSON.stringify(label ?? null)}));
    if (!element) return false;
    for (let attempt = 0; attempt < ${count}; attempt++) element.click();
    return true;
  })()`);
  const setValue = (selector, value) => evaluate(`(() => {
    const field = document.querySelector(${JSON.stringify(selector)});
    if (!field || field.disabled) return false;
    field.value = ${JSON.stringify(value)};
    field.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
  const draft = () => read('.web-shell textarea[aria-label="消息"]', element => element?.value);
  const searchButton = '#project-navigation button[aria-label="搜索工单"]';
  const searchField = '#ticket-search[open] input[aria-label="搜索工单"]';
  async function key(key, code, modifiers = 0) {
    // Native dialog cancellation requires the browser's virtual key code.
    const windowsVirtualKeyCode = { Escape: 27, ArrowDown: 40, Enter: 13, KeyK: 75 }[code];
    const event = { key, code, modifiers, windowsVirtualKeyCode };
    await send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...event });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', ...event });
  }
  const projectToggle = '.web-shell button[aria-controls="web-projects"]';
  async function showSearch(selector = searchButton) {
    await until(() => click(selector), 'Web ticket search entry is unavailable');
    await until(() => read(searchField, field => !!field && field === document.activeElement), 'Search did not focus its input');
  }
  const closeWork = () => until(() => press('关闭工单详情'), 'Could not close the ticket');
  const selectProject = async name => {
    await until(() => click(projectToggle), 'Web project selector is unavailable');
    await until(() => click('#web-projects button', name), 'Web project is unavailable: ' + name);
  };
  const openListedTicket = async (id, title) => {
    await showSearch();
    await until(() => click(`#ticket-search a[href*="task=${id}"]`), 'Ticket was missing from search: ' + id);
    await until(async () => await read('#task-detail-heading h2', element => element?.textContent) === title,
      'Web details did not open the selected ticket: ' + title);
  };
  const approvalDetails = id => `#approval-${id} details[data-approval-disclosure]`;

  await until(() => snapshot(() => !!document.querySelector('.web-shell textarea[aria-label="消息"]')), 'Web composer failed to mount');
  assert.equal(await snapshot(() => location.pathname), '/');

  const approval = approvalDetails(approvalId);
  await until(() => read(approval, element => !!element && !element.open), 'The original Web approval did not start collapsed');
  assert.equal(await read(approval, element => [...element.querySelectorAll('button')].some(button => button.getClientRects().length > 0)), false);
  assert.equal(await snapshot(() => !!document.querySelector('.rail-all, .web-open-work') ||
    document.querySelector('.web-shell').innerText.includes('后台工作')), false);
  await showSearch('#project-navigation .rail-pending');
  await until(() => click('#ticket-search button.web-work-item > span', '运行命令'), 'Original pending approval was missing');
  await until(() => read(approval, element => element?.open), 'Search did not expand the same approval ID');
  assert.equal(await snapshot(() => document.querySelector('#web-work')?.getClientRects().length), 0);
  assert.equal(await read(approval, element => element.querySelector('summary') === document.activeElement), true);
  assert.match(await read(approval, element => element.innerText), /echo fixture/);
  assert.doesNotMatch(await read(approval, element => element.innerText), new RegExp(approvalDigest));
  assert.ok(await click(`${approval} .approval-body summary`, '已冻结的操作参数'));
  assert.match(await read(approval, element => element.innerText), new RegExp(approvalDigest));
  await until(() => click(`${approval} .panel-actions button`, '批准', 2), 'Could not authorize the real command');
  const commandPath = `/api/approvals/${approvalId}/approve`;
  const approved = await until(() => seen('POST', commandPath)[0], 'Web approval did not call the real endpoint');
  assert.deepEqual(approved.body, { expected_digest: approvalDigest, continue_turn: true });
  await until(() => read(approval, element => !!element && !element.open && element.querySelector('summary')?.innerText.includes('已执行')),
    'The resolved Web approval did not collapse to its real receipt');
  assert.equal(seen('POST', commandPath).length, 1);
  await click(`${approval} > summary`);
  await until(() => click(`${approval} .approval-body summary`, '执行回执'), 'Real command receipt was unavailable');
  assert.match(await read(approval, element => element.innerText), /"stdout"\s*:\s*".*fixture/);
  await click(`${approval} > summary`);

  const rejected = approvalDetails(inlineApprovalId);
  await until(() => click(`${rejected} > summary`), 'Web inline request was unavailable');
  await until(() => click(`${rejected} .proposal-execution > summary`), 'Could not inspect the execution contract');
  const scriptPreview = `${rejected} .proposal-script`;
  await until(() => read(scriptPreview, element => element && !element.open), 'Long approval script should start collapsed');
  await until(() => click(`${scriptPreview} > summary`), 'Could not expand the script awaiting approval');
  const scriptText = await until(() => read(`${scriptPreview}[open] pre`, element => element?.innerText),
    'Expanded approval script was not visible');
  assert.match(scriptText, /Review line 20/);
  assert.match(scriptText, /<script>window\.approvalPreviewRan/);
  assert.equal(await snapshot(() => window.approvalPreviewRan), undefined);
  const review = await read(rejected, element => element.innerText);
  assert.match(review, /可写范围\s+kernel\.asc/);
  assert.match(review, /正确性读取 checks_passed（布尔值）/);
  assert.match(review, /指标 latency 读取 elapsed_us/);
  assert.match(review, /受保护文件 verify\.py、bench\.py/);
  assert.match(review, /环境变量\s+FIXTURE_TOKEN/);
  assert.doesNotMatch(review, /inline-secret-fixture/);
  await until(() => click(`${rejected} .panel-actions button`, '拒绝'), 'Could not reject the inline request');
  const rejectedPath = `/api/approvals/${inlineApprovalId}/reject`;
  assert.match((await until(() => seen('POST', rejectedPath)[0], 'Web rejection did not call the real endpoint')).body.expected_digest,
    /^[0-9a-f]{64}$/);
  await until(() => read(rejected, element => !!element && !element.open && element.querySelector('summary')?.innerText.includes('已拒绝')),
    'The rejected Web approval did not collapse to the real rejection');
  assert.equal(seen('POST', '/api/tickets').length, 0);
  console.log('Web approvals: one disclosure per approval ID, sidebar return, frozen digest, real command receipt and rejection passed');

  const unboundMessage = 'Web browser draft without a project';
  const delegatedMessage = 'Fixture delegate background verification';
  await fill(unboundMessage);
  const previousCatalogReads = seen('GET', '/api/models').length;
  await until(() => press('选择模型'), 'Could not open the model picker');
  await until(() => click('#model-role-main'), 'Main model options unavailable');
  await until(() => seen('GET', '/api/models').length > previousCatalogReads &&
    read('#web-model-list button[aria-pressed=true]', item => !!item && !item.disabled),
    'The picker did not reload available models from the workspace');
  await until(() => click('#web-model-list button[aria-pressed=true]'), 'Current model was not selectable');
  assert.equal(seen('POST', '/api/models/default').length, 0);
  await until(() => click('.web-tools .web-policy'), 'Composer permission shortcut missing');
  await until(() => read('#web-policy-list', list => list?.querySelectorAll('button[aria-pressed]').length === 3
    && !!list.querySelector('button[aria-pressed=true]') && !document.querySelector('dialog[open]')),
    'The permission selector should open in place without the settings dialog');
  const policyWrites = seen('PUT', '/api/settings/approval').length;
  assert(await click('#web-policy-list button[aria-pressed=true]'));
  await until(() => read('#web-policy-list', list => !list), 'The current permission did not close the menu');
  assert.equal(seen('PUT', '/api/settings/approval').length, policyWrites);
  assert.equal(await draft(), unboundMessage);
  await until(() => click(projectToggle), 'Could not search projects');
  assert(await setValue('#web-projects input', 'handoff fixture'));
  await until(() => read('#web-projects', list => list?.querySelectorAll('[aria-pressed]').length === 1),
    'The default workspace hid the unique search match');
  await read('#web-projects input', input => input.dispatchEvent(new KeyboardEvent('keydown',
    { key: 'Enter', bubbles: true, cancelable: true })));
  await until(() => read(projectToggle, el => el?.textContent.trim() === 'handoff fixture'),
    'Enter did not select the uniquely matched project');
  assert.equal(await draft(), '');
  await fill(delegatedMessage);
  await selectProject('默认工作区');
  assert.match(await read(projectToggle, button => button?.title), /文件保存在默认工作区/);
  assert.equal(await draft(), unboundMessage);
  await snapshot(() => document.querySelector('.web-shell textarea[aria-label="消息"]')
    .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, isComposing: true })));
  assert.equal(seen('POST', '/api/chat/messages').length, 0);
  for (let attempt = 1; attempt <= 2; attempt++) {
    await until(() => press('发送'), 'Web composer could not send the unbound draft');
    await until(() => seen('POST', '/api/chat/messages').length >= attempt, 'Web chat request was not sent');
    if (attempt === 1) await until(() => read('.web-entry [role="alert"]', element => !!element),
      'Web did not preserve an error and draft after the committed reply was dropped');
  }
  const attempts = seen('POST', '/api/chat/messages').slice(0, 2);
  for (const attempt of attempts) {
    assert.equal(attempt.body.project_id, null);
    assert.equal(attempt.body.message, unboundMessage);
  }
  assert.equal(attempts[0].body.client_turn_id, attempts[1].body.client_turn_id);
  await until(() => contains('Acceptance reply'), 'Web chat did not show the accepted answer');
  await until(() => evaluate(`document.querySelector('.web-thread').innerText.split(${JSON.stringify(unboundMessage)}).length === 2`),
    'Web chat duplicated the committed user message');
  await selectProject('handoff fixture');
  assert.equal(await draft(), delegatedMessage);
  await until(() => press('发送'), 'Could not send the project draft from Web');
  const delegated = await until(() => seen('POST', '/api/chat/messages').find(request => request.body.message === delegatedMessage),
    'Web handoff did not submit the selected project draft');
  assert.equal(delegated.body.project_id, handoffProjectId);
  const handoffId = await until(() => evaluate(`(() => {
    const ticket = [...document.querySelectorAll('[data-handoff-ticket]')].find(item =>
      item.querySelector('a strong')?.textContent === ${JSON.stringify(delegatedMessage)});
    return ticket?.querySelector('a')?.innerText.includes('等待存储空间') && ticket.dataset.handoffTicket;
  })()`), 'Web did not show a single real work handoff and waiting state');
  const handoff = `[data-handoff-ticket="${handoffId}"]`;
  assert.equal(await evaluate(`document.querySelectorAll(${JSON.stringify(handoff)}).length`), 1);
  assert.equal(seen('GET', `/api/tickets/${handoffId}`).length, 0);

  const retainedDraft = 'Preserve this selected-project draft while browsing';
  await fill(retainedDraft);
  await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: false });
  await until(() => click(`${handoff} a`), 'Web handoff link did not open');
  await until(() => read('#task-detail-heading h2', element => !!element && element.textContent === 'Fixture delegate background verification'),
    'Narrow Web work panel did not load the handoff ticket');
  assert.match(await snapshot(() => location.hash), new RegExp(`task=${handoffId}(?:&|$)`));
  await until(() => click('#web-work button[aria-controls="project-navigation"]'),
    'Narrow ticket view did not offer the project drawer');
  await until(() => snapshot(() => !!document.querySelector('#project-navigation')?.getClientRects().length &&
    document.querySelector('#web-work')?.inert), 'The narrow drawer did not open over the same ticket');
  await showSearch();
  assert.ok(await setValue(searchField, handoffId));
  await until(() => read('#ticket-search .work-ticket', item => !!item), 'The drawer search did not find the current ticket');
  await key('ArrowDown', 'ArrowDown');
  assert.ok(await read('#ticket-search .work-ticket', item => item === document.activeElement));
  await key('Enter', 'Enter');
  await until(() => snapshot(() => !document.querySelector('#ticket-search') &&
    !!document.activeElement?.closest('#web-work .web-bar')), 'Selecting the current ticket left focus in the drawer');
  await until(() => click('#web-work button[aria-controls="project-navigation"]'), 'Could not reopen the narrow drawer');
  await until(() => click('#project-navigation .rail-head button'), 'Could not dismiss the narrow project drawer');
  await until(() => snapshot(() => !document.querySelector('#project-navigation')?.getClientRects().length &&
    !document.querySelector('#web-work')?.inert), 'Closing the narrow drawer did not restore the ticket controls');
  assert.match(await snapshot(() => location.hash), new RegExp(`task=${handoffId}(?:&|$)`));
  await closeWork();
  await until(() => read('.web-shell textarea[aria-label="消息"]', element => element?.getClientRects().length > 0),
    'Narrow Web work panel did not return to the conversation');
  assert.equal(await draft(), retainedDraft);
  assert.equal(await snapshot(() => location.hash), '');
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  console.log('Web conversation: IME protection, idempotent retry, project draft isolation and narrow handoff navigation passed');

  const postsBeforeBrowse = requests.filter(item => item.method === 'POST').length;
  await verifyProjectNavigation({ snapshot, read, click, until, draft, projectToggle, ticketId, retainedDraft, fill });
  assert.equal(requests.filter(item => item.method === 'POST').length, postsBeforeBrowse,
    'Switching project via a ticket must not send a message or resume work');

  await openListedTicket(ticketId, 'Frontend acceptance ticket');
  assert.equal(await read('#task-assessment h3', element => element?.textContent), '当前验收');
  assert.equal(await read('#task-delivery h3', element => element?.textContent), '可下载版本');
  await send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: profile });
  await until(() => click(`#delivery-${deliveryId} button`, '下载并校验 ZIP'), 'Web did not offer the frozen version download');
  await until(() => seen('GET', `/api/tickets/${ticketId}/deliveries/${deliveryId}`).length,
    'Web did not fetch the requested immutable archive');
  const filename = await until(async () => (await readdir(profile)).find(name => name.endsWith('.zip')),
    'Web checked download did not appear in the browser download directory');
  assert.equal(createHash('sha256').update(await readFile(join(profile, filename))).digest('hex'), digest);
  await closeWork();

  await read(searchButton, button => button.focus());
  await key('k', 'KeyK', 2);
  await until(() => setValue(searchField, assessmentTicketId), 'Ctrl+K did not open ticket search');
  await until(() => read('#ticket-search .web-work-list', element => element?.querySelectorAll('a').length === 1),
    'Ticket search did not filter to one matching ticket');
  await until(() => click(`#ticket-search a[href*="task=${assessmentTicketId}"]`), 'Web evidence ticket link was missing');
  await until(() => read('.ticket-metric .headline', element => element?.innerText.includes('84')),
    'The slower, later measurement replaced the selected version');
  assert.equal(await read('.ticket-metric [role=slider]', slider => slider?.ariaValueMax), '3');
  await until(() => read('.delivery-current summary', row => row?.innerText.includes('89 us')),
    'The frozen version lost its own measurement');
  await until(() => click('#task-assessment > summary'), 'Could not expand the current assessment');
  const protocol = '#task-assessment .measurement-protocol';
  await until(() => read(protocol, detail => detail && !detail.open), 'Measured protocol should start collapsed');
  assert.match(await read(`${protocol} summary`, element => element?.innerText),
    /实测计时口径\s+分别预热 32 次 · 31 个样本 · 已请求缓存驱逐，效果未证实/);
  await until(() => click(`${protocol} > summary`), 'Could not inspect the recorded measurement protocol');
  assert.deepEqual(JSON.parse(await read(`${protocol} pre`, element => element?.innerText)), observedProtocol);
  const comparisons = await read('#task-assessment .criteria', element => element.innerText);
  assert.match(comparisons, /配对改善中位数\s+2\.8%/);
  assert.match(comparisons, /配对结果方向相反，稳定收益待确认。/);
  await click('#task-assessment > summary');
  const usagePanel = '#task-status .runtime-details';
  await until(() => click(`${usagePanel} > summary`), 'Could not expand model usage');
  const usage = await read(`${usagePanel} dl`, element => element.innerText);
  assert.match(usage, /模型调用\s+4 次/);
  assert.match(usage, /已记录 HTTP 尝试\s+4 次/);
  assert.match(usage, /输入 1,000（2\/4 次上报） · 输出 17（1\/4 次上报）/);
  assert.match(usage, /3 次 HTTP 尝试缺完整用量 · 1 次逻辑调用缺请求计量/);
  await until(() => click(`${usagePanel} details > summary`, '分角色用量'), 'Could not expand per-role usage');
  const roles = await read(`${usagePanel} details`, element => element.innerText);
  assert.match(roles, /规划器 · 逻辑调用 1 次 · HTTP 2 次/);
  assert.match(roles, /编排器 · 逻辑调用 2 次 · HTTP 2 次/);
  await click(`${usagePanel} > summary`);
  await read('.delivery-current summary', row => row.dispatchEvent(new PointerEvent('pointerenter')));
  await until(() => read('.ticket-metric .point-hint', hint => /第 2 次 · 89 us.*交付版/.test(hint?.textContent)),
    'Hovering over a delivery highlighted the wrong measurement');
  await read('.delivery-current summary', row => row.dispatchEvent(new PointerEvent('pointerleave')));
  await until(() => read('.ticket-metric .point-hint', hint => !hint), 'Delivery highlight did not clear');
  await until(() => click('#task-tab-changes'), 'Could not open selected source');
  await until(() => click('.version-files .changed-file summary'), 'Could not load the selected source comparison');
  await until(() => read('.version-files .source-diff .add code', line => line?.textContent.includes('print(3)')),
    'Default changes do not show the selected version');
  assert.match(await read('.version-files .source-diff .remove code', line => line?.textContent), /print\(1\)/);
  await until(() => click('#web-work .web-bar button', '工单详情'), 'Could not return from selected source');
  await until(() => click('#task-tab-evidence'), 'Web evidence tab was missing');
  await until(() => read('#task-result-panel', element => element?.getAttribute('aria-labelledby') === 'task-tab-evidence'),
    'Web evidence tab did not open its results');
  assert.ok(seen('GET', `/api/tickets/${assessmentTicketId}`).length);
  assert.equal(await read('.ticket-metric [role=slider]', slider => slider?.ariaValueMax), '4');
  assert.equal(await read('#task-dual-timing', group => group?.querySelectorAll('.run-body').length), 0);
  await until(() => click('#task-dual-timing li[id^="run-"] > details > summary'), 'Web did not show a recorded verification run');
  await until(() => read('#task-dual-timing', element => element?.innerText.includes('源码 SHA-256')),
    'Run details did not load on demand');
  await until(() => press('查看本次源码改动'), 'Web evidence did not link to the same run’s source change');
  await until(() => read('#task-result-panel', element => element?.getAttribute('aria-labelledby') === 'task-tab-changes'),
    'Web evidence did not open the source changes tab');
  await until(() => click('.version-files .changed-file summary'), 'Could not open the linked source');
  await until(() => read('.version-files pre', file => file?.innerText.includes('print(4)')),
    'A linked trial opened the champion instead of its own source');
  await until(() => click('#web-work .web-bar button', '评测详情'), 'Could not return from the linked source');
  await until(() => read('#task-dual-timing details[open] .run-body', row => row?.innerText.includes('88 us')),
    'Returning from source lost the open measurement');
  await until(() => click('#web-work .web-bar button', '工单详情'), 'Could not return from measurements');
  await key('Escape', 'Escape');
  await until(async () => (await read(searchField, field => field?.value)) === assessmentTicketId &&
    read('#ticket-search .work-ticket', row => row === document.activeElement), 'Back did not restore search query and focus');
  await key('Escape', 'Escape');
  await until(() => read(searchButton, button => button === document.activeElement &&
    !document.querySelector('#ticket-search') && !location.hash), 'Closing restored search lost the original trigger');
  await openListedTicket(assessmentTicketId, 'Frontend assessment ticket');
  await until(() => click('#task-tab-history'), 'Web did not expose the research timeline');
  await until(() => click('.timeline button.active'), 'Timeline did not tag the selected run');
  await until(() => read('#task-dual-timing details[open] .run-body', row => row?.innerText.includes('84 us')),
    'Timeline opened the wrong measurement');
  console.log('Web ticket: distinct frozen, promoted and latest versions, real source diff, history and return paths passed');
  await closeWork();

  await until(() => press('工作区设置'), 'Could not open Web settings');
  await until(() => press('模型'), 'Web model settings page was unavailable');
  await until(() => click('dialog[open] .web-model-settings .management-list button[data-edit-provider]'),
    'Could not edit the saved model');
  const modelField = 'dialog[open] .web-model-settings form input[list="discovered-models"]:not([readonly], :disabled)';
  const { value: original } = await until(() => read(modelField, field => field && { value: field.value }),
    'Web model settings had no editable text field');
  const entered = original + '-unsaved-fixture';
  const activeSettingsPage = () => read('dialog[open] nav [aria-current="page"]', button => button?.textContent.trim());
  await snapshot(() => {
    window.__settingsConfirmProbe = { original: window.confirm, calls: 0 };
    window.confirm = () => { window.__settingsConfirmProbe.calls++; return false; };
  });
  try {
    assert(await setValue(modelField, entered));
    assert(await press('权限与额度'));
    assert.equal(await activeSettingsPage(), '模型');
    assert.equal(await read(modelField, field => field?.value), entered);
    assert.equal(await snapshot(() => window.__settingsConfirmProbe.calls), 1);

    const snapshots = seen('GET', '/api/chat/messages').length;
    await snapshot(() => {
      window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
    });
    await until(() => seen('GET', '/api/chat/messages').length > snapshots, 'Could not reconnect with a settings draft');
    await until(() => read(modelField, field => !!field), 'Model editing did not resume after reconnect');
    assert.equal(await read(modelField, field => field?.value), entered);

    assert(await setValue(modelField, original));
    assert(await press('权限与额度'));
    assert.equal(await activeSettingsPage(), '权限与额度');
    assert.equal(await snapshot(() => window.__settingsConfirmProbe.calls), 1);
  } finally {
    await snapshot(() => {
      window.confirm = window.__settingsConfirmProbe.original;
      delete window.__settingsConfirmProbe;
    });
  }
  await until(() => read('dialog[open] input[name="approval-mode"][value="project_turbo"]', element => element?.checked),
    'Web did not show the actual project permission mode');
  await until(() => press('工程与执行'), 'Web project settings page was unavailable');
  await until(() => evaluate(`(() => {
    const project = [...document.querySelectorAll('dialog[open] .management-list li')]
      .find(item => item.querySelector('strong')?.textContent === 'handoff fixture');
    const button = [...(project?.querySelectorAll('button') ?? [])].find(item => item.textContent.trim() === '验证规则');
    if (!button || button.disabled) return false;
    button.click();
    return true;
  })()`), 'Could not open the real local Web project rules');
  await until(() => click('dialog[open] summary', '高级建单'), 'Web advanced intake form was unavailable');
  const manualGoal = 'Fixture accepted through Web advanced intake';
  const intake = 'dialog[open] details.management-details';
  await until(() => setValue(`${intake} textarea`, manualGoal), 'Web manual intake goal was unavailable');
  await until(() => setValue(`${intake} input[type="number"]`, '1'), 'Web manual intake execution budget was unavailable');
  await until(() => click(`${intake} summary`, '验收条款'), 'Web manual intake verification options were unavailable');
  assert(await evaluate(`(() => {
    const label = [...document.querySelectorAll(${JSON.stringify(`${intake} label`)})]
      .find(item => item.textContent.trim() === '通过独立校验并完成契约测量');
    const field = label?.querySelector('input[type="checkbox"]');
    if (!field) return false;
    if (!field.checked) field.click();
    return field.checked;
  })()`));
  await until(() => press('授权并创建'), 'Could not authorize Web manual intake');
  const manual = await until(() => seen('POST', '/api/tickets').find(request => request.body?.goal === manualGoal),
    'Web advanced intake did not submit a real ticket');
  assert.equal(manual.body.project_id, handoffProjectId);
  assert.deepEqual(manual.body.options.criteria, { verified: { op: 'verified' } });
  assert.equal(manual.body.options.budget_grant.max_seconds, 3600);
  await until(() => evaluate(`document.querySelector('#task-detail-heading h2')?.textContent === ${JSON.stringify(manualGoal)}`),
    'Real Web manual intake did not open the created ticket');
  await closeWork();
  assert.equal(await draft(), retainedDraft);
  assert.equal(requests.some(request => request.path.startsWith('/api/side-chats')), false);
  console.log('Web work and settings: search, real evidence, SHA-256 delivery and authorized manual intake passed');

  await selectProject('默认工作区');
  await until(() => press('工作区设置'), 'Could not open the Web knowledge settings');
  await until(() => press('资料与记忆'), 'Web knowledge settings were unavailable');
  await until(() => press('外部资料来源'), 'External sources tab was unavailable');
  await until(() => setValue('dialog[open] input[maxlength="96"]', 'GetBlockIdx'), 'Could not enter the official source query');
  assert.ok(await evaluate(`(() => {
    const input = [...document.querySelectorAll('dialog[open] label')]
      .find(label => label.textContent.trim() === 'CANN 查询版本')?.querySelector('input');
    if (!input) return false;
    input.value = '7.9.1';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`));
  await until(() => press('检索'), 'Could not submit the official source query');
  await until(() => press('GetBlockIdx'), 'Could not open the found official source');
  await until(() => contains('Original official fixture.'), 'Official source excerpt was unavailable');
  await until(() => press('查看已保存的原文'), 'Could not list the saved official sources');
  await until(() => contains('工作区已保存的原文'), 'Saved sources did not replace the search results');
  await until(() => press('GetBlockIdx'), 'The saved official source was unavailable');
  await until(() => contains('Original official fixture.'), 'Saved official source could not be read');
  assert.equal(seen('POST', '/api/knowledge/official/search').length, 1);
  await until(() => press('关闭设置'), 'Could not return to the Web conversation');

  await verifyReplyExperience({ evaluate, press, fill, seen, until, send });
  await verifyWorkspaceApprovalHistory({ evaluate, press, fill, seen, until, send, read, click, selectProject });
  await verifyDecisions({ evaluate, press, fill, seen, requests, until, send, read, click, selectProject, draft, setValue });
  await selectProject('默认工作区');
  await verifyStreamingReply({ evaluate, press, fill, seen, until, read });
  await verifyTemporaryPanel({ evaluate, press, click, fill, draft, setValue, seen, requests, until, read, send });
  await selectProject('handoff fixture');
  await verifyCommittedReply({ evaluate, press, fill, seen, until, read, click, send, profile,
    projectId: handoffProjectId, ticketId, deliveryId, digest });
  await selectProject('默认工作区');
  await verifyWebTrace({ evaluate, press, fill, seen, until, read, click, send, profile });
}

async function verifyProjectNavigation({ snapshot, read, click, until, draft, projectToggle, ticketId, retainedDraft, fill }) {
  const chat = '#project-navigation .rail-chat';
  const ticket = `#project-navigation a[href*="task=${ticketId}"]`;
  const fixtureGroup = '#project-navigation .rail-group:has(.rail-folder button[title="example"])';
  const layout = () => snapshot(() => {
    const panel = selector => {
      const rect = document.querySelector(selector)?.getBoundingClientRect();
      return rect?.width && rect.height ? { left: rect.left, right: rect.right, width: rect.width } : null;
    };
    return { rail: panel('#project-navigation'), work: panel('#web-work'), chat: panel('.web-main'),
      input: panel('.web-main textarea[aria-label="消息"]') };
  });
  const active = selector => read(selector, element => element?.getAttribute('aria-current') === 'page');
  const scope = () => read(projectToggle, element => element?.getAttribute('aria-label'));
  const selected = () => snapshot(() => new URLSearchParams(location.hash.slice(1)).get('task'));
  const initial = await until(async () => {
    const panels = await layout();
    return panels.rail && panels.chat && !panels.work && await active(chat) && panels;
  }, 'Wide Web did not open with the persistent project sidebar and main conversation');
  assert.ok(initial.rail.right <= initial.chat.left + 1, 'The persistent project sidebar overlaps the main conversation');
  const originalScope = await scope();
  assert.ok(originalScope, 'The existing conversation had no project scope');

  const folder = `${fixtureGroup} .rail-folder button[aria-expanded]`;
  const ticketProject = await until(() => read(folder, element => element?.title), 'The sidebar did not show the delivery project');
  assert.notEqual(ticketProject, originalScope, 'The navigation fixture needs a ticket in a different project');
  if (await read(folder, element => element?.getAttribute('aria-expanded')) === 'false') {
    assert.ok(await click(folder), 'Could not expand the project tree');
  }
  if (!await read(ticket, element => !!element)) {
    assert.ok(await click(`${fixtureGroup} .rail-more[aria-expanded="false"]`), 'Could not reveal older sidebar tickets');
  }
  await until(() => click(ticket), 'Could not open the delivery ticket from the project tree');
  await until(() => read('#task-detail-heading h2', element => !!element?.textContent.trim()),
    'The selected sidebar ticket did not load its details');
  assert.equal(await selected(), ticketId);
  assert.ok(await active(ticket), 'The sidebar did not mark the selected ticket');
  assert.equal(await active(chat), false, 'The main conversation remained marked active while viewing a ticket');
  const opened = await layout();
  assert.ok(opened.rail && opened.work && opened.chat && opened.input, 'Opening a ticket did not keep three usable columns');
  assert.ok(opened.rail.right <= opened.work.left + 1 && opened.work.right <= opened.chat.left + 1,
    'The project sidebar, ticket and conversation are not ordered left to right');
  assert.ok(opened.chat.width < initial.chat.width && opened.input.left >= opened.chat.left - 1 &&
    opened.input.right <= opened.chat.right + 1, 'The conversation did not shrink with its composer inside the right column');
  assert.equal(await scope(), originalScope);
  assert.equal(await draft(), retainedDraft);

  await until(() => click('#project-navigation .rail-head button'), 'Could not collapse the persistent sidebar');
  const collapsed = await layout();
  assert.equal(collapsed.rail, null);
  assert.ok(collapsed.work?.width > opened.work.width && collapsed.input,
    'Collapsing the sidebar did not reclaim space while preserving the ticket and composer');
  assert.equal(await selected(), ticketId);
  await until(() => click('#web-work button[aria-controls="project-navigation"]'), 'Could not reopen the sidebar from the ticket');
  await until(() => active(ticket), 'Reopening the sidebar lost the active ticket');

  await until(() => click(chat), 'Could not return to the main conversation from the sidebar');
  await until(async () => await active(chat) && !(await layout()).work, 'Returning to the conversation left the ticket open');
  assert.ok((await layout()).chat.width > opened.chat.width, 'Returning to the main conversation did not expand it');
  assert.equal(await selected(), null);
  assert.equal(await scope(), originalScope);
  assert.equal(await draft(), retainedDraft);
  await until(() => click(ticket), 'Could not reopen the ticket for explicit continuation');
  await until(() => click('#web-work button[aria-label="在主对话中继续"]'), 'Ticket project continuation was unavailable');
  await until(() => read(projectToggle, button => button?.textContent.trim() === 'example'), 'Continuation chose the wrong project');
  assert.equal(await draft(), '', 'A different project inherited the source draft');
  assert.equal(await selected(), null);
  const secondDraft = 'Keep the ticket project draft separate';
  await fill(secondDraft);
  const returnToSource = '#project-navigation .rail-use[aria-label="在主对话中使用handoff fixture"]';
  await until(() => click(returnToSource), 'Cannot return to the source project');
  assert.equal(await draft(), retainedDraft);
  await until(() => click(ticket), 'Cannot inspect the ticket again');
  await until(() => click('#web-work button[aria-label="在主对话中继续"]'), 'Cannot return to the ticket project');
  assert.equal(await draft(), secondDraft);
  await until(() => click(returnToSource), 'Cannot restore the source project');
  assert.equal(await draft(), retainedDraft);
  console.log('Web project navigation: sidebar, three-column ticket, search, explicit continuation and isolated drafts passed');
}

async function verifyCommittedReply({ evaluate, press, fill, seen, until, read, click, send, profile,
  projectId, ticketId, deliveryId, digest }) {
  const prompt = 'Fixture render committed thinking and a source link in Web';
  const href = 'web-reply-preview.md#L2';
  const external = 'https://example.invalid/web-reply-reference';
  const thought = 'Checked which workspace file contains the referenced line.';
  const ticketPath = `/api/tickets/${ticketId}`;
  const archivePath = `${ticketPath}/deliveries/${deliveryId}`;
  const ticketRequests = seen('GET', ticketPath).length;
  const archiveRequests = seen('GET', archivePath).length;
  await until(() => fill(prompt), 'Could not enter the source preview fixture');
  await until(() => press('发送'), 'Could not submit the source preview fixture');
  const submitted = await until(() => seen('POST', '/api/chat/messages').find(request => request.body?.message === prompt),
    'The committed reply fixture did not use the main chat API');
  assert.equal(submitted.body.project_id, projectId);
  const reply = await until(() => evaluate(`fetch('/api/chat/messages?activity=1&thinking=1').then(async response => {
    if (!response.ok) throw new Error('Cannot read committed chat: ' + response.status);
    const { messages } = await response.json();
    return messages.find(row => row.role === 'assistant' && row.phase === 'final'
      && row.content?.includes(${JSON.stringify(href)}));
  })`), 'The file reference was not committed as a real assistant reply');
  const article = `.web-thread article[data-message-id="${reply.id}"]`;
  const thinking = `details[data-thinking][data-turn-id="${reply.turn_id}"]`;
  const sourceLink = `${article} button.reply-file-link`;
  await until(() => read(`${thinking} summary`, summary => summary?.textContent.includes('思考过程')),
    'The committed assistant reply did not render a thinking disclosure');
  assert.equal(await read(thinking, details => details.open), false);
  assert(await click(`${thinking} summary`), 'Could not expand the thinking disclosure');
  await until(async () => await read(`${thinking}[open] .process-thought`, element => element?.innerText) === thought,
    'The expanded transcript did not display the provider reasoning');

  await until(() => read(sourceLink, button => button?.textContent.trim() === '工作区说明'), 'Missing inline file link');
  const location = await evaluate('window.location.href');
  assert.equal(await read(`${article} a[href="${external}"]`, link => link?.target), '_blank');
  assert.deepEqual(seen('POST', '/api/chat/file'), [], 'Opening the conversation must not read the linked file');
  assert(await click(sourceLink), 'Could not open the inline file link');
  const preview = await until(() => seen('POST', '/api/chat/file')[0], 'The inline link did not request its preview');
  assert.deepEqual(preview.body, { message_id: reply.id, href });
  const dialog = 'dialog.reply-file-preview[open]';
  const highlighted = await until(() => read(`${dialog} [aria-current="location"]`, line => line && ({
    number: line.querySelector('.reply-file-number').textContent,
    text: line.querySelector('code').textContent,
  })), 'The preview did not highlight the requested source line');
  assert.deepEqual(highlighted, { number: '2', text: 'This is the referenced line.' });
  assert(await click(`${dialog} button`, '关闭'), 'Could not close the file preview');
  await until(() => read(dialog, element => !element), 'The file preview stayed open');
  assert.equal(await read(sourceLink, button => button?.textContent.trim()), '工作区说明');
  assert.equal(await evaluate('window.location.href'), location);
  console.log('Web committed reply: collapsed thinking and an on-demand line-highlighted file preview passed');

  assert.deepEqual(await read(article, element => [...element.querySelectorAll('button.reply-delivery-link')]
    .map(button => button.textContent.trim())), Array(3).fill('下载并校验 ZIP'));
  assert.equal(seen('GET', ticketPath).length, ticketRequests, 'Rendering a reply read the delivery record');
  assert.equal(seen('GET', archivePath).length, archiveRequests, 'Rendering a reply fetched the ZIP');
  const downloadPath = join(profile, 'reply-downloads');
  await mkdir(downloadPath);
  await send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath });
  assert(await click(`${article} button.reply-delivery-link`, '下载并校验 ZIP'), 'Could not download the referenced ZIP');
  await until(() => seen('GET', ticketPath).length === ticketRequests + 1, 'Reply did not recheck the exact ticket');
  await until(() => seen('GET', archivePath).length === archiveRequests + 1, 'Reply did not fetch the exact frozen version');
  const filename = await until(async () => (await readdir(downloadPath)).find(name => name.endsWith('.zip')),
    'No verified ZIP was saved from the reply');
  assert.equal(createHash('sha256').update(await readFile(join(downloadPath, filename))).digest('hex'), digest);
  assert.equal(await evaluate('window.location.href'), location);
  console.log('Web committed reply: inline delivery links checked the exact ticket, ZIP version and SHA-256');
}

async function verifyTemporaryPanel({ evaluate, press, click, fill, draft, setValue, seen, requests, until, read, send }) {
  const side = '#web-temporary';
  const field = side + ' textarea[aria-label="临时对话消息"]';
  const submitted = seen('POST', '/api/chat/messages').length;
  await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => fill('主对话草稿'), 'Missing main composer');
  await until(() => press('临时对话'), 'Missing temporary conversation entry');
  const opened = await until(() => seen('POST', '/api/side-chats')[0], 'Temporary session did not start');
  assert.equal(Object.hasOwn(opened.body, 'model_id'), false);
  assert.ok(opened.client);
  await until(() => read(side, aside => {
    const main = document.querySelector('.web-main').getBoundingClientRect();
    return main.width > 0 && aside?.getBoundingClientRect().left >= main.right - 1 &&
      !document.querySelector('dialog[open]') && aside.querySelector('textarea') === document.activeElement;
  }), 'Temporary chat was not focused at the right of the main conversation');
  assert.ok(await setValue(field, 'Temporary question'));
  async function changeMain(choice, expected, id) {
    const before = seen('POST', '/api/models/selection').length;
    await until(() => press('选择模型'), 'Missing shared model picker with the temporary chat open');
    await until(() => click('#model-role-main'), 'Cannot select the main role');
    await until(() => evaluate(`(() => {
      const button = [...document.querySelectorAll('#model-choices button:enabled')]
        .find(item => item.textContent.includes(${JSON.stringify(choice)}));
      if (button) button.click();
      return !!button;
    })()`), 'Cannot choose ' + choice);
    await until(async () => (await read(side + ' .temporary-actions small', el => el?.textContent))?.includes(expected),
      'Open temporary chat did not follow ' + choice);
    const writes = seen('POST', '/api/models/selection').slice(before);
    assert.deepEqual(writes.map(request => request.body), [{ role: 'main', model_id: id }]);
    assert.equal(await draft(), '主对话草稿');
    assert.equal(seen('POST', '/api/side-chats').length, 1);
  }
  await changeMain('Background model', 'Background model', 'browser-worker');
  assert.equal(await read(field, el => el.value), 'Temporary question');
  await until(() => click(side + ' .web-send'), 'Missing side send button');
  await until(() => read(side, panel => panel?.querySelector('.temporary-assistant')?.innerText.includes('Acceptance reply')),
    'No reply appeared in the side panel');
  const answer = requests.find(item => item.method === 'POST' && item.path.startsWith('/api/side-chats/') && item.path.endsWith('/messages'));
  assert.equal(answer.client, opened.client);
  assert.deepEqual(answer.body, { message: 'Temporary question' });
  await changeMain('工作区默认', 'Browser fixture', null);
  assert.ok(await read(side, panel => panel.querySelector('.temporary-assistant')?.innerText.includes('Acceptance reply')));
  assert.ok(await setValue(field, '临时草稿'));
  await until(() => press('收起临时对话'), 'Cannot collapse side chat');
  await until(() => read(side, aside => aside && !aside.getClientRects().length), 'Collapsed chat did not remain mounted');
  assert.equal(await draft(), '主对话草稿');
  await until(() => press('临时对话'), 'Could not return to the side chat');
  await until(() => read(field, el => el?.getClientRects().length && el.value === '临时草稿'), 'Lost the temporary draft');
  assert.equal(seen('POST', '/api/side-chats').length, 1);
  await until(() => press('放入主对话草稿'), 'Temporary reply could not be reused');
  assert.equal(await draft(), '主对话草稿\n\nAcceptance reply');
  assert.equal(seen('POST', '/api/chat/messages').length, submitted);
  await until(() => press('关闭临时对话'), 'Could not end temporary chat');
  await until(() => seen('DELETE', answer.path.slice(0, -'/messages'.length)).length, 'Close did not clear the side session');
  assert.equal(await read('.web-thread', el => el.innerText.includes('Temporary question')), false);
  console.log('Web side chat: live main model changes, independent drafts, owner-bound replies, reuse without sending, cleanup passed');
}

async function verifyStreamingReply({ evaluate, press, fill, seen, until, read }) {
  const first = '流式首段：正在整理证据。';
  const second = '流式续段：验证结果已经核对。';
  const partial = 'article.web-streaming';
  const finished = () => evaluate(`[...document.querySelectorAll('.web-thread article[data-message-id] .web-reply')]
    .filter(reply => reply.textContent.includes(${JSON.stringify(first)}))
    .map(reply => [...reply.querySelectorAll('p')].map(paragraph => paragraph.textContent))`);
  const submit = async message => {
    await until(() => fill(message), 'Web composer did not accept ' + message);
    await until(() => press('发送'), 'Web composer could not send ' + message);
    return until(() => seen('POST', '/api/chat/messages').find(request => request.body?.message === message),
      'Web streaming fixture did not submit ' + message);
  };
  const visiblePartial = () => read(partial, article =>
    article?.getClientRects().length && article.innerText.trim().replace(/\s+/g, ' '));

  await until(() => press('选择模型'), 'Model selector missing');
  await until(() => read('#web-model-list', list => list?.getAttribute('aria-busy') === 'false'),
    'Model assignments did not load');
  assert.deepEqual(await evaluate("[...document.querySelectorAll('#web-model-list .model-roles button')].map(el => el.getAttribute('aria-label'))"),
    ['主对话', '规划器', '编排器']);
  assert.equal(await read('#model-choices', item => !!item), false, 'A submenu opened before choosing a role');
  await read('#model-role-planner', tab => tab.click());
  await until(() => read('#model-choices button[aria-pressed=true]', item => item?.textContent.includes('工作区默认')),
    'Planner did not initially use the workspace default');
  await evaluate("[...document.querySelectorAll('#model-choices button')].find(item => item.textContent.includes('Background model')).click()");
  await until(() => read('#model-role-planner', item => item?.textContent.includes('Background model')),
    'Planner model selection was not applied');
  const saved = await until(() => seen('POST', '/api/models/selection').at(-1), 'Planner choice was not saved in the workspace');
  assert.deepEqual(saved.body, { role: 'planner', model_id: 'browser-worker' });
  await read('#model-role-planner', tab => tab.click());
  await until(() => read('#model-choices button[aria-pressed=true]', item => item?.textContent.includes('Background model')),
    'Planner assignment did not persist on reopening');
  await read('#model-role-coder', tab => tab.click());
  await until(() => read('#model-choices button[aria-pressed=true]', item => item?.textContent.includes('工作区默认')),
    'Changing the planner changed the other role');
  await press('选择模型');
  const submitted = await submit('Fixture stream a Web reply in two parts');
  assert.equal(Object.hasOwn(submitted.body, 'role_models'), false);
  assert.equal(Object.hasOwn(submitted.body, 'model_id'), false);
  assert.equal(Object.hasOwn(submitted.body, 'model_efforts'), false);
  assert.equal(submitted.body.project_id, null);
  await until(async () => await visiblePartial() === first, 'The first real Web reply segment did not appear while generation was held');
  assert.deepEqual(await finished(), []);
  // The fixture holds each provider continuation until the browser has observed the previous state.
  await submit('Fixture allow the next Web reply part');
  await until(async () => await visiblePartial() === first + ' ' + second, 'Web did not append the second reply segment while generation was held');
  assert.deepEqual(await finished(), []);
  await submit('Fixture let the Web reply finish');
  await until(async () => {
    const replies = await finished();
    return replies.length > 0 && await read(partial, article => !article) && replies;
  }, 'Web did not replace the partial reply with final Markdown');
  assert.deepEqual(await finished(), [[first, second]]);
  await until(() => read('.web-thread', thread => thread?.innerText.includes('已处理流式结束消息。')),
    'The queued message did not resume after the streamed reply');
  const replyCounts = await evaluate(`[${JSON.stringify(first)}, ${JSON.stringify(second)}].map(fragment =>
    document.querySelector('.web-thread').textContent.split(fragment).length - 1)`);
  assert.deepEqual(replyCounts, [1, 1], 'Streaming left a duplicate segment in the thread');
  console.log('Web streaming: both provider segments arrived before completion and became one final reply');
}
