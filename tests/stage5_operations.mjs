import assert from 'node:assert/strict';

const message = 'Fixture register a project from Web chat';
const projectName = 'approval history fixture';

export async function verifyWorkspaceApprovalHistory({ evaluate, press, fill, seen, until, send, read, click, selectProject }) {
  const projectButton = 'button[aria-controls="web-projects"]';
  const selectedProject = () => read(projectButton, button => button?.textContent.trim());
  await until(() => fill(message), 'Web composer was unavailable for the registration fixture');
  await until(() => press('发送'), 'Could not submit the project registration request');
  const submitted = await until(() => seen('POST', '/api/chat/messages').find(request => request.body?.message === message),
    'Project registration did not start through real chat');
  assert.equal(submitted.body.project_id, null);

  const id = await until(() => evaluate(`(() => {
    const summary = [...document.querySelectorAll('details[data-approval-disclosure] > summary')]
      .find(item => item.innerText.includes('登记工程') && item.innerText.includes('待审批'));
    return summary?.closest('[id^="approval-"]')?.id.slice('approval-'.length);
  })()`), 'Web did not show the real pending workspace operation');
  assert.match(id, /^[0-9a-f]{32}$/);
  const row = `#approval-${id}`;
  const card = `${row} details[data-approval-disclosure]`;
  const path = `/api/approvals/${id}`;
  await until(() => click(`${card} > summary`), 'Could not expand the registration approval');
  const projectReads = seen('GET', '/api/projects').length;
  await until(() => click(`${card} .panel-actions button`, '批准'), 'Could not approve the real registration');
  const decision = await until(() => seen('POST', `${path}/approve`)[0], 'Registration did not reach the approval API');
  assert.match(decision.body.expected_digest, /^[0-9a-f]{64}$/);
  assert.equal(decision.body.continue_turn, true);

  const recorded = await until(() => evaluate(`fetch('/api/chat/messages').then(async response => {
    if (!response.ok) throw new Error('Could not read persisted approval history: ' + response.status);
    const { messages } = await response.json();
    const original = messages.find(item => item.role === 'user' && item.content === ${JSON.stringify(message)});
    const approvals = messages.filter(item => item.role === 'approval' && item.content?.id === ${JSON.stringify(id)});
    return original && approvals.length ? { originalTurn: original.turn_id, approvals } : null;
  })`), 'The real chat API did not persist an approval row with this ID');
  assert.equal(recorded.approvals.length, 1);
  assert.equal(recorded.approvals[0].turn_id, recorded.originalTurn);
  assert.equal(recorded.approvals[0].content.status, 'succeeded');
  assert.equal(recorded.approvals[0].content.digest, decision.body.expected_digest);
  await until(() => seen('GET', '/api/projects').length > projectReads, 'Chat registration did not refresh the project catalog');
  assert.equal(await selectedProject(), '默认工作区', 'Registering a project should leave the composer selection unchanged');

  const before = seen('GET', path).length;
  const sessions = seen('GET', '/api/session').length;
  const eventStreams = seen('GET', '/api/events').length;
  await send('Page.reload');
  await until(() => seen('GET', '/api/session').length > sessions && seen('GET', '/api/events').length > eventStreams,
    'The reloaded page did not finish its initial readback');
  await until(() => read(card, details => !!details && !details.open && details.querySelector('summary')?.innerText.includes('已执行')),
    'The persisted approval was not restored as a collapsed receipt');
  assert.equal(seen('GET', path).length, before, 'The collapsed historical receipt fetched approval details eagerly');
  assert.equal(await evaluate(`document.querySelectorAll(${JSON.stringify(row)}).length`), 1);

  await until(() => click(`${card} > summary`), 'Could not expand the historical registration receipt');
  await until(() => seen('GET', path).length > before, 'Expanding the receipt did not fetch this approval ID');
  await until(() => read(`${card} .web-receipt`, result => result && [...result.querySelectorAll('dd')]
    .some(field => field.innerText.trim() === 'approval history fixture')), 'Expanded receipt did not show the registered project name');
  assert.match(await read(`${card} > summary`, summary => summary.innerText), /登记工程/);
  assert.equal(await read(card, details => [...details.querySelectorAll('button')]
    .some(button => ['批准', '批准并继续', '拒绝'].includes(button.textContent.trim()))), false);
  assert.equal(await read(card, details => [...details.querySelectorAll('details')]
    .find(nested => nested.querySelector('summary')?.textContent.trim() === '执行回执')?.open), false);
  await until(() => click(`${card} details summary`, '执行回执'), 'The raw execution receipt was unavailable');
  const raw = await read(card, details => [...details.querySelectorAll('details')]
    .find(nested => nested.querySelector('summary')?.textContent.trim() === '执行回执')?.querySelector('pre')?.textContent);
  assert.equal(JSON.parse(raw).name, projectName);
  assert.equal(JSON.parse(raw).operation, 'register_project');
  assert.equal(seen('POST', `${path}/approve`).length, 1);
  assert.equal(seen('POST', `${path}/reject`).length, 0);
  assert.equal(await selectedProject(), '默认工作区');
  await selectProject(projectName);
  assert.equal(await selectedProject(), projectName);
  console.log('Web approval history: registered through chat, restored one collapsed receipt, read on demand and selected manually');

  await fill('Fixture hold the active reply');
  await until(() => press('发送'), 'Could not start the held turn');
  await until(() => read('.web-turn button', button => button?.textContent === '停止本轮'), 'No stop control for active turn');
  const active = await evaluate("fetch('/api/chat/messages').then(r => r.json()).then(data => data.active_turn.id)");
  await until(() => read('.web-thread', el => [...el.querySelectorAll('.web-me')].at(-1)?.querySelector('.web-scope')?.textContent.trim() === 'approval history fixture'),
    'The sent message did not retain the selected project');
  await selectProject('默认工作区');
  await fill('Fixture keep the queued message');
  await until(() => press('发送'), 'The next message was blocked by a running turn');
  await until(() => read('.web-turn', el => el?.innerText.includes('新消息已排队')), 'The queue hid the active turn');
  await until(() => press('停止本轮'), 'Could not stop the active turn');
  await until(() => read('.web-thread', el => el?.innerText.includes('Queued reply received')), 'Queued message did not continue');
  assert.deepEqual(seen('POST', '/api/chat/stop').map(item => item.body), [{ turn_id: active }]);
  assert.equal(await read('.web-thread', el => el.innerText.includes('Late response from cancelled turn')), false);
  assert.equal(await read('.web-thread', el => [...el.querySelectorAll('.web-scope')].at(-1)?.textContent.trim()), '默认工作区');
  console.log('Web chat: kept both project scopes and stopped just the active turn while the next was queued');

  await verifyLiveOperations({ evaluate, press, fill, seen, until, read, click });
}

async function verifyLiveOperations({ evaluate, press, fill, seen, until, read, click }) {
  const prompt = 'Fixture inspect projects and the execution environment';
  await until(() => fill(prompt), 'Web composer was unavailable for the live operations fixture');
  await until(() => press('发送'), 'Could not start the two-operation turn');
  await until(() => seen('POST', '/api/chat/messages').some(item => item.body?.message === prompt),
    'The real chat API did not receive the two-operation turn');
  const turn = await until(() => evaluate(`fetch('/api/chat/messages').then(response => response.json()).then(page => {
    const original = page.messages.find(row => row.role === 'user' && row.content === ${JSON.stringify(prompt)});
    return original && original.turn_id === page.active_turn?.id ? original.turn_id : null;
  })`), 'The two-operation turn did not become active');
  assert.ok(Number.isSafeInteger(turn));
  const details = `details.web-activity[data-turn-id="${turn}"]`;
  const summary = `${details} > summary`;
  const body = `${details} .web-activity-body`;
  const shows = (selector, text) => read(selector, el => el?.innerText).then(value => value?.includes(text));
  const count = () => evaluate(`document.querySelectorAll(${JSON.stringify(details)}).length`);
  const release = name => evaluate(`fetch('/api/chat/messages', {
    headers: { 'X-AscendFIRst-Test-Release': ${JSON.stringify(name)} },
  }).then(response => response.ok)`);
  const open = async () => {
    if (!await read(details, el => el?.open)) {
      await until(() => click(summary), 'Could not expand the two-operation summary');
      await until(() => read(details, el => el?.open), 'The two-operation details did not open');
    }
  };

  await until(() => shows(summary, '正在查看工程'), 'The first tool did not show its live progress');
  assert.equal(await count(), 1);
  await open();
  assert.ok(await release('projects'));
  await until(() => shows(summary, '正在检查执行环境'), 'The same turn did not update to the second tool');
  assert.equal(await count(), 1);
  assert.equal(await read(details, el => el?.open), true, 'The live update closed the already expanded row');
  await until(() => shows(body, '查看工程'), 'The first completed tool was missing while the second was running');
  assert.ok(await release('environment'));

  await until(() => shows(summary, '已完成 2 项操作'), 'The summary did not settle with both operations');
  await until(() => shows('.web-thread', 'Fixture operations finished.'), 'The model did not finish the original turn');
  assert.equal(await count(), 1);
  if (await read(details, el => el?.open)) {
    await until(() => click(summary), 'Could not collapse the completed operation summary');
    await until(() => read(details, el => !!el && !el.open), 'The completed operation summary did not collapse');
  }
  await open();
  const operations = await read(body, el => el?.innerText);
  assert.equal(typeof operations, 'string', 'The completed operation history was missing');
  assert.equal([...operations.matchAll(/查看工程/g)].length, 1);
  assert.equal([...operations.matchAll(/检查执行环境/g)].length, 1);
  assert.doesNotMatch(operations, /list_projects|probe_environment|executables/);
  assert.doesNotMatch(await read(details, el => el?.outerHTML), /fixture-private-probe-executable/);
  assert.doesNotMatch(await read('.web-thread', el => el?.innerText), /fixture-private-probe-executable/);
  assert.equal(await count(), 1);
  console.log('Web operations: one live summary for two real tools, with expandable history and no raw arguments');
}
