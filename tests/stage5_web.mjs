import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';
import { verifyWorkspaceApprovalHistory } from './stage5_operations.mjs';
import { verifyReplyExperience } from './stage5_reply.mjs';

export async function verifyWebWorkbench({ evaluate, press, contains, fill, seen, requests, until, send, profile,
  ticketId, deliveryId, digest, approvalId, approvalDigest, assessmentTicketId, inlineApprovalId, handoffProjectId }) {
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
  const workToggle = '.web-shell button[aria-controls="web-work"]';
  const projectToggle = '.web-shell button[aria-controls="web-projects"]';
  const showWork = () => until(() => click(workToggle), 'Web background work entry is unavailable');
  const closeWork = () => until(() => press('关闭后台工作'), 'Could not close the work panel');
  const selectProject = async name => {
    await until(() => click(projectToggle), 'Web project selector is unavailable');
    await until(() => click('#web-projects button', name), 'Web project is unavailable: ' + name);
  };
  const openListedTicket = async (id, title) => {
    await showWork();
    await until(() => click(`#web-work a[href*="task=${id}"]`), 'Ticket was missing from Web background work: ' + id);
    await until(async () => await read('#task-detail-heading h2', element => element?.textContent) === title,
      'Web details did not open the selected ticket: ' + title);
  };
  const approvalDetails = id => `#approval-${id} details[data-approval-disclosure]`;

  await until(() => snapshot(() => !!document.querySelector('.web-shell textarea[aria-label="消息"]')), 'Web composer failed to mount');
  assert.equal(await snapshot(() => !!window.__TAURI_INTERNALS__ || !!document.querySelector('.workspace-button')), false);

  const approval = approvalDetails(approvalId);
  await until(() => read(approval, element => !!element && !element.open), 'The original Web approval did not start collapsed');
  assert.equal(await read(approval, element => [...element.querySelectorAll('button')].some(button => button.getClientRects().length > 0)), false);
  await showWork();
  await until(() => click('#web-work button.web-work-item > span', '运行命令'), 'Original approval was missing from Web background work');
  await until(() => read(approval, element => element?.open), 'Background work did not expand the same approval ID');
  assert.equal(await snapshot(() => document.querySelector('#web-work')?.getClientRects().length), 0);
  assert.equal(await read(approval, element => element.querySelector('summary') === document.activeElement), true);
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
  await until(() => click(`${rejected} .panel-actions button`, '拒绝'), 'Could not reject the inline request');
  const rejectedPath = `/api/approvals/${inlineApprovalId}/reject`;
  assert.match((await until(() => seen('POST', rejectedPath)[0], 'Web rejection did not call the real endpoint')).body.expected_digest,
    /^[0-9a-f]{64}$/);
  await until(() => read(rejected, element => !!element && !element.open && element.querySelector('summary')?.innerText.includes('已拒绝')),
    'The rejected Web approval did not collapse to the real rejection');
  assert.equal(seen('POST', '/api/tickets').length, 0);
  console.log('Web approvals: one disclosure per approval ID, task-list return, frozen digest, real command receipt and rejection passed');

  const unboundMessage = 'Web browser draft without a project';
  const delegatedMessage = 'Fixture delegate background verification';
  await fill(unboundMessage);
  await selectProject('handoff fixture');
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
  await closeWork();
  await until(() => read('.web-shell textarea[aria-label="消息"]', element => element?.getClientRects().length > 0),
    'Narrow Web work panel did not return to the conversation');
  assert.equal(await draft(), retainedDraft);
  assert.equal(await snapshot(() => location.hash), '');
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  console.log('Web conversation: IME protection, idempotent retry, project draft isolation and narrow handoff navigation passed');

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

  await showWork();
  await until(() => setValue('#web-work input[aria-label="搜索后台工作"]', assessmentTicketId), 'Web work search was unavailable');
  await until(() => read('#web-work .web-work-list', element => element?.querySelectorAll('a').length === 1),
    'Web work search did not filter to one matching ticket');
  await until(() => click(`#web-work a[href*="task=${assessmentTicketId}"]`), 'Web evidence ticket link was missing');
  await until(() => click('#task-tab-evidence'), 'Web evidence tab was missing');
  await until(() => read('#task-result-panel', element => element?.getAttribute('aria-labelledby') === 'task-tab-evidence'),
    'Web evidence tab did not open its results');
  assert.ok(seen('GET', `/api/tickets/${assessmentTicketId}`).length);
  await until(() => click('#task-dual-timing li[id^="run-"] > details > summary'), 'Web did not show a recorded verification run');
  assert.match(await read('#task-dual-timing', element => element.innerText), /源码 SHA-256/);
  await until(() => press('查看本次源码改动'), 'Web evidence did not link to the same run’s source change');
  await until(() => read('#task-result-panel', element => element?.getAttribute('aria-labelledby') === 'task-tab-changes'),
    'Web evidence did not open the source changes tab');
  await closeWork();

  await until(() => press('工作区设置'), 'Could not open Web settings');
  await until(() => press('模型'), 'Web model settings page was unavailable');
  const modelField = 'dialog[open] section[aria-label="模型"] form input:is([type="text"], :not([type])):not([readonly], :disabled)';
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
  await verifyReplyExperience({ evaluate, press, fill, seen, until, send });
  await verifyWorkspaceApprovalHistory({ evaluate, press, fill, seen, until, send, read, click, selectProject });
}
