import assert from 'node:assert/strict';

const message = 'Fixture register a project from Web chat';
const projectName = 'approval history fixture';
const holdMessage = 'Fixture hold the active reply';
const queuedMessage = 'Fixture keep the queued message';
const sendSelector = '.web-send[aria-label="发送"]:not(.web-stop)';
const stopSelector = '.web-send.web-stop[aria-label="停止本轮"]';
const queueSelector = 'ol.chat-queue > li[data-queue-id]';
const queueRow = id => `${queueSelector}[data-queue-id="${id}"]`;

function queueRows(evaluate) {
  return evaluate(`[...document.querySelectorAll(${JSON.stringify(queueSelector)})].map(row => ({
    id: Number(row.dataset.queueId),
    message: row.querySelector('.queued-text').textContent,
    canSteer: !!row.querySelector('.queue-steer'),
  }))`);
}

function activeHeldTurn(evaluate) {
  return evaluate(`fetch('/api/chat/messages').then(response => response.json()).then(page => {
    const id = page.active_turn?.id;
    return page.messages.some(row => row.turn_id === id && row.role === 'user' &&
      row.content === ${JSON.stringify(holdMessage)}) ? id : null;
  })`);
}

function dispatchKey(evaluate, selector, key, modifiers = {}) {
  return evaluate(`(() => {
    const target = document.querySelector(${JSON.stringify(selector)});
    if (!target || target.disabled) return null;
    target.focus();
    return !target.dispatchEvent(new KeyboardEvent('keydown', {
      key: ${JSON.stringify(key)}, bubbles: true, cancelable: true, ...${JSON.stringify(modifiers)},
    }));
  })()`);
}

async function verifyQueuedEdits({ evaluate, press, fill, seen, until, read, click, field }) {
  const editText = 'Fixture withdraw this queue entry into the draft';
  const deleteText = 'Fixture delete this queue entry';
  const overwritten = 'Fixture draft that editing should overwrite';
  const waitQueue = (...messages) => until(async () => {
    const queue = await queueRows(evaluate);
    return queue.length === messages.length && messages.every((text, index) => queue[index].message === text)
      ? queue : null;
  }, 'The queue did not match the expected message order');
  const draft = () => read(field, input => input?.value);
  const submits = () => seen('POST', '/api/chat/messages').length;

  await until(() => fill(editText), 'Could not prepare the queue keyboard fixture');
  await read(field, input => { input.focus(); input.setSelectionRange(input.value.length, input.value.length); });
  const submissionsBeforeNewline = submits();
  assert.equal(await dispatchKey(evaluate, field, 'Enter', { ctrlKey: true }), true);
  assert.equal(await draft(), editText + '\n', 'Ctrl+Enter did not insert a physical newline');
  assert.equal(await dispatchKey(evaluate, field, 'Enter'), false, 'Plain Enter suppressed native newline insertion in a multiline draft');
  assert.equal(submits(), submissionsBeforeNewline, 'A newline shortcut submitted the draft');
  await fill(editText);
  assert.equal(await dispatchKey(evaluate, field, 'Enter'), true);
  const [edit] = await waitQueue(editText);

  await fill(deleteText);
  await until(() => press('发送'), 'Could not queue the second message');
  const [, remove] = await waitQueue(editText, deleteText);
  assert.notEqual(edit.id, remove.id);
  assert.deepEqual(seen('POST', '/api/chat/messages').slice(submissionsBeforeNewline).map(request => request.body.message),
    [editText, deleteText]);
  const grip = `${queueRow(remove.id)} .queue-grip`;
  await until(() => read(grip, button => button && !button.disabled), 'The queue reorder handle was not keyboard-accessible');
  await dispatchKey(evaluate, grip, 'ArrowUp');
  await waitQueue(deleteText, editText);
  const reorder = await until(() => seen('POST', '/api/chat/queue/reorder').at(-1), 'Queue order did not reach the API');
  assert.deepEqual(reorder.body, { turn_ids: [remove.id, edit.id], previous_turn_ids: [edit.id, remove.id] });
  await until(() => evaluate(`fetch('/api/chat/messages?activity=1').then(response => response.json()).then(page =>
    page.queue?.length === 2 && page.queue[0].id === ${remove.id} && page.queue[1].id === ${edit.id}
  )`), 'The new queue order did not persist');

  await fill(overwritten);
  await until(() => click(`${queueRow(edit.id)} button[aria-label="编辑"]:enabled`), 'Could not withdraw the queued draft for editing');
  await waitQueue(deleteText);
  await until(async () => (await read(field, input => input && input === document.activeElement &&
    input.selectionStart === input.value.length ? input.value : null)) === editText,
    'Queue edit did not replace the draft and return focus to the end');
  assert.equal(seen('POST', `/api/chat/queue/${edit.id}/delete`).length, 1);

  await until(() => click(`${queueRow(remove.id)} button[aria-label="删除"]:enabled`), 'Could not delete the other queued message');
  await waitQueue();
  assert.equal(seen('POST', `/api/chat/queue/${remove.id}/delete`).length, 1);
  assert.equal(await draft(), editText, 'Deleting a queued message changed the edited draft');
  await fill('');
}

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
  assert.equal(await read(card, details => !!details.closest('.trace-group')), false);
  assert.equal(await read(card, details => details.querySelector('.approval-icon')?.dataset.icon), 'shield');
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
  const group = `.trace-group[data-turn-id="${recorded.originalTurn}"]`;
  await until(() => read(group, details => details && !details.open &&
    details.querySelector('summary')?.innerText.includes('登记工程')), 'Registration was missing from the collapsed action group');
  assert.equal(await read(row, element => !!element), false, 'Settled action was left at the bottom of the chat');
  await until(() => seen('GET', '/api/projects').length > projectReads, 'Chat registration did not refresh the project catalog');
  assert.equal(await selectedProject(), '默认工作区', 'Registering a project should leave the composer selection unchanged');

  const before = seen('GET', path).length;
  const sessions = seen('GET', '/api/session').length;
  const eventStreams = seen('GET', '/api/events').length;
  await send('Page.reload');
  await until(() => seen('GET', '/api/session').length > sessions && seen('GET', '/api/events').length > eventStreams,
    'The reloaded page did not finish its initial readback');
  await until(() => read(group, details => details && !details.open &&
    details.querySelector('summary')?.innerText.includes('登记工程')), 'The group lost the approved operation on reload');
  assert.equal(seen('GET', path).length, before, 'The action group fetched receipt details on reload');
  assert.equal(seen('GET', '/api/chat/trace').length, 0, 'A collapsed action group read old history');
  await until(() => click(`${group} > summary`), 'Could not expand the historical action group');
  await until(() => read(card, details => !!details && !details.open && details.querySelector('summary')?.innerText.includes('已执行')),
    'The persisted approval was not restored as a collapsed receipt');
  assert.equal(await read(card, details => !!details.closest('.trace-group')), true);
  assert.match(await read(`${card} > summary`, summary => summary.innerText), /登记工程/);
  assert.equal(seen('GET', path).length, before, 'The collapsed historical receipt fetched approval details eagerly');
  assert.equal(seen('GET', '/api/chat/trace').length, 1, 'Opening a group should read only that group');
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
  await click(`${group} > summary`);
  await until(() => read(row, element => !element), 'Closing the group kept a second copy of the receipt in the page');
  assert.equal(await selectedProject(), '默认工作区');
  await selectProject(projectName);
  assert.equal(await selectedProject(), projectName);
  console.log('Web approval history: registered through chat, restored one collapsed receipt, read on demand and selected manually');

  await fill(holdMessage);
  await until(() => press('发送'), 'Could not start the held turn');
  await until(() => read(`.web-entry ${stopSelector}`, button => button && !button.disabled), 'No composer stop control for active turn');
  const active = await until(() => activeHeldTurn(evaluate), 'The held reply did not become active');
  await until(() => read('.web-thread', el => [...el.querySelectorAll('.web-me')].at(-1)?.querySelector('.web-scope')?.textContent.trim() === 'approval history fixture'),
    'The sent message did not retain the selected project');
  await selectProject('默认工作区');
  await fill(queuedMessage);
  await until(() => press('发送'), 'The next message was blocked by a running turn');
  const crossProject = await until(async () => (await queueRows(evaluate)).find(row => row.message === queuedMessage),
    'The message for the default workspace did not enter the queue');
  assert.equal(crossProject.canSteer, false, 'The queue offered steering across project scopes');
  assert.equal(await read('.web-turn', el => el?.innerText.includes('新消息已排队') ?? false), false);
  await until(() => click(`.web-entry ${stopSelector}`), 'Could not stop the active turn');
  await until(() => read('.web-thread', el => el?.innerText.includes('Queued reply received')), 'Queued message did not continue');
  assert.deepEqual(seen('POST', '/api/chat/stop').map(item => item.body), [{ turn_id: active }]);
  assert.equal(await read('.web-thread', el => el.innerText.includes('Late response from cancelled turn')), false);
  assert.equal(await read('.web-thread', el => [...el.querySelectorAll('.web-scope')].at(-1)?.textContent.trim()), '默认工作区');
  console.log('Web chat: kept both project scopes and stopped just the active turn while the next was queued');

  await until(() => fill(holdMessage), 'Could not prepare the same-workspace steering turn');
  await until(() => press('发送'), 'Could not start the same-workspace steering turn');
  const steerFrom = await until(() => activeHeldTurn(evaluate), 'The same-workspace steering turn did not become active');
  assert.notEqual(steerFrom, active);
  await until(() => fill(queuedMessage), 'Could not prepare a queued message to steer with');
  await until(() => press('发送'), 'Could not queue the same-workspace message');
  const steering = await until(async () => (await queueRows(evaluate))
    .find(row => row.message === queuedMessage && row.canSteer), 'The same workspace did not offer steering');
  const steerPath = `/api/chat/queue/${steering.id}/steer`;
  await until(() => click(`${queueRow(steering.id)} .queue-steer`), 'Could not steer using the same-workspace message');
  const steer = await until(() => seen('POST', steerPath)[0], 'The steering request did not reach the queue API');
  assert.deepEqual(steer.body, { active_turn_id: steerFrom });
  const steered = await until(() => evaluate(`fetch('/api/chat/messages').then(response => response.json()).then(page => {
    const input = page.messages.find(row => row.turn_id === ${steering.id} && row.role === 'user');
    const reply = page.messages.find(row => row.turn_id === ${steering.id} && row.role === 'assistant' &&
      row.content === 'Queued reply received');
    return input && reply ? input : null;
  })`), 'The steered queue entry did not run as its own turn');
  assert.equal(steered.content, queuedMessage);
  assert.equal(steered.meta.steer_from, steerFrom);
  await until(() => read(queueRow(steering.id), row => !row), 'The steered message stayed in the queue after it ran');
  assert.equal(await read('.web-thread', el => el.innerText.includes('Late response from cancelled turn')), false);
  assert.equal(seen('POST', '/api/chat/stop').length, 1, 'Steering used the standalone stop action');
  console.log('Web chat: same-workspace steering reached the correct active turn and resumed the chosen message');

  await verifyLiveOperations({ evaluate, press, fill, seen, until, read, click });
  await verifyCommentaryTimeline({ evaluate, press, fill, seen, until });
}

async function verifyLiveOperations({ evaluate, press, fill, seen, until, read, click }) {
  const earlierReads = seen('GET', '/api/chat/trace').length;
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
  assert.equal(seen('GET', '/api/chat/trace').length, earlierReads, 'Collapsed traces must not preload history');
  await open();
  assert.ok(await release('projects'));
  await until(() => shows(summary, '正在检查执行环境'), 'The same turn did not update to the second tool');
  assert.equal(await count(), 1);
  assert.equal(await read(details, el => el?.open), true, 'The live update closed the already expanded row');
  await until(() => shows(body, '查看工程'), 'The first completed tool was missing while the second was running');
  assert.ok(await release('environment'));

  await until(() => shows(summary, '已查看工程并检查执行环境'), 'The summary did not describe the actual operations');
  await until(() => shows('.web-thread', 'Fixture operations finished.'), 'The model did not finish the original turn');
  assert.equal(await count(), 1);
  await until(() => read(details, el => !!el && !el.open), 'The completed operation summary did not automatically collapse');
  assert.doesNotMatch(await read(summary, el => el.innerText), /项操作|次命令|项未成功/);
  await open();
  await until(() => shows(body, '已检查执行环境'), 'The persisted operation page was not loaded');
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

export async function verifyCommentaryTimeline({ evaluate, press, fill, seen, until, desktop = false }) {
  const read = (selector, fn) => evaluate(`(${fn})(document.querySelector(${JSON.stringify(selector)}))`);
  const click = selector => read(selector, el => { if (el) el.click(); return !!el; });
  const threadSelector = desktop ? '.stream > .messages' : '.web-thread';
  const composer = '.web-entry';
  const field = `${composer} textarea[aria-label="消息"]`;
  const replySelector = 'article[data-message-id] .web-reply';
  const previewSelector = threadSelector + ' > article[aria-busy="true"]';
  const prompt = 'Fixture explain the project and environment checks as they run';
  const first = '我先查看工作区有哪些工程。';
  const second = '工程已查看，接下来检查执行环境。';
  const answer = '工程清单和执行环境均已核对。';
  await until(() => fill(prompt), 'Composer was unavailable for the commentary fixture');
  await until(() => press('发送'), 'Could not start the commentary turn');
  await until(() => seen('POST', '/api/chat/messages').some(item => item.body?.message === prompt),
    'The real chat API did not receive the commentary turn');
  const turn = await until(() => evaluate(`fetch('/api/chat/messages').then(response => response.json()).then(page => {
    const original = page.messages.find(row => row.role === 'user' && row.content === ${JSON.stringify(prompt)});
    return original && original.turn_id === page.active_turn?.id ? original.turn_id : null;
  })`), 'The commentary turn did not become active');
  assert.ok(Number.isSafeInteger(turn));

  const process = `${threadSelector} .web-process[data-turn-id="${turn}"]`;
  const collapsed = `${threadSelector} details.web-process[data-turn-id="${turn}"]`;
  const live = `${process}:not(details)`;
  const release = name => evaluate(`fetch('/api/chat/messages', {
    headers: { 'X-AscendFIRst-Test-Release': ${JSON.stringify(name)} },
  }).then(response => response.ok)`);
  const parts = () => read(process, element => [...element.querySelectorAll('article.web-commentary, details.web-activity > summary, div.web-activity li')]
    .map(part => part.matches('article')
      ? ['comment', part.innerText.trim()]
      : ['tool', part.innerText.trim()]));
  const visibleThread = () => read(threadSelector, thread => thread.innerText);
  const assertPrivate = async () => {
    assert.doesNotMatch(await read(process, element => element.outerHTML), /list_projects|probe_environment|executables/);
    assert.doesNotMatch(await read(threadSelector, thread => thread.outerHTML),
      /fixture-private-timeline-(?:executable|reasoning)/);
  };
  const desktopStopPosition = async () => {
    const position = await evaluate(`(() => {
      const buttons = document.querySelectorAll('.web-stop');
      const stop = document.querySelector('.web-turn .web-stop');
      if (buttons.length !== 1 || !stop || stop.disabled || !stop.getClientRects().length ||
          getComputedStyle(stop).visibility !== 'visible') return null;
      const rect = stop.getBoundingClientRect();
      return { top: rect.top, bottom: rect.bottom,
        feedBottom: document.querySelector('.stream').getBoundingClientRect().bottom,
        entryTop: document.querySelector('.composer').getBoundingClientRect().top };
    })()`);
    assert.ok(position, 'Expected one enabled stop button in the bottom turn controls');
    assert.ok(position.top >= position.feedBottom && position.bottom <= position.entryTop,
      'The stop button was not between the scrolling conversation and the composer');
    return position;
  };
  const actionPosition = async (selector, label) => {
    const position = await until(() => evaluate(`(() => {
      const container = document.querySelector(${JSON.stringify(composer)});
      const visible = [...document.querySelectorAll('.web-send, .web-stop')].filter(button =>
        button.getClientRects().length && getComputedStyle(button).visibility === 'visible');
      const action = visible[0];
      if (visible.length !== 1 || !action.matches(${JSON.stringify(selector)}) ||
          action.disabled || !container?.contains(action)) return null;
      const button = action.getBoundingClientRect();
      const entry = container.getBoundingClientRect();
      return { button: button.toJSON(), entry: entry.toJSON() };
    })()`), `Expected one enabled ${label} button inside the composer`);
    const { button, entry } = position;
    assert.ok(button.left >= entry.left && button.right <= entry.right &&
      button.top >= entry.top && button.bottom <= entry.bottom, `The ${label} button left the composer bounds`);
    return button;
  };
  const stopPosition = () => desktop ? desktopStopPosition() : actionPosition(stopSelector, 'stop');
  const readingLine = () => evaluate(`(() => {
    const feed = document.querySelector('.web-feed');
    const prompt = [...feed.querySelectorAll('.web-thread > .web-me')].at(-1);
    return { top: prompt.getBoundingClientRect().top, height: feed.clientHeight };
  })()`);
  const assertStable = (first, next, description) => {
    assert.ok(Math.abs(next.top - first.top) <= 4 && (desktop || Math.abs(next.right - first.right) <= 4), description);
  };
  const awaitTool = (position, label) => until(() => read(live, element => {
    const summaries = element?.querySelectorAll('details.web-activity > summary');
    return [...(summaries ?? [])].map(summary => summary.innerText.trim());
  }).then(summaries => summaries[position]?.includes(label)), `The timeline did not show ${label}`);
  const assertParts = (actual, expected) => {
    assert.deepEqual(actual.map(([kind]) => kind), expected.map(([kind]) => kind));
    expected.forEach(([, text], index) => {
      if (typeof text === 'string') assert.equal(actual[index][1], text);
      else assert.match(actual[index][1], text);
    });
  };
  const completedParts = [['comment', first], ['tool', /查看工程/], ['comment', second], ['tool', /检查执行环境/]];

  await awaitTool(0, '正在查看工程');
  assertParts(await parts(), completedParts.slice(0, 2));
  assert.ok((await visibleThread()).includes(first));
  if (!desktop) {
    assert.ok(await click(`${process} details.web-activity > summary`));
    await until(() => read(process, el => el?.querySelector('details')?.open), 'Cannot open the first live group');
  }
  const firstStopPosition = await stopPosition();
  if (!desktop) {
    await fill('Fixture show the shared send control');
    assertStable(firstStopPosition, await actionPosition(sendSelector, 'send'), 'The shared button moved from stop to send');
    await verifyQueuedEdits({ evaluate, press, fill, seen, until, read, click, field });
    assertStable(firstStopPosition, await stopPosition(), 'The shared button moved after the queue cleared');
  }
  await assertPrivate();
  assert.ok(await release('commentary-projects'));

  await awaitTool(1, '正在检查执行环境');
  if (!desktop) {
    assert.equal(await read(process, el => el.querySelector('details').open), false,
      'Spoken progress should close the preceding group');
    await read(process, el => el.querySelectorAll('details.web-activity > summary')[1].click());
    await until(() => read(process, el => el?.querySelectorAll('details')[1]?.open), 'Cannot expand next live group');
  }
  assertParts(await parts(), completedParts);
  assert.ok((await visibleThread()).includes(second));
  assertStable(firstStopPosition, await stopPosition(), 'The stop button moved when the next tool started');
  const beforeAnswer = !desktop && await readingLine();
  await assertPrivate();
  assert.ok(await release('commentary-environment'));

  const closed = () => desktop ? read(collapsed, el => el?.open === false)
    : read(process, el => el?.querySelectorAll('details.web-activity:not([open])').length === 2);
  await until(async () => await closed()
    && await read(previewSelector, element => element?.innerText.trim()) === '工程清单和执行环境',
    'The process did not fold as the first answer text streamed in');
  const streaming = await visibleThread();
  assert.doesNotMatch(streaming, /AF_FINAL|均已核对/);
  if (!desktop) assert.ok(streaming.includes(first) && streaming.includes(second), 'Progress must stay between groups');
  assert.equal(streaming.split('工程清单和执行环境').length, 2);
  assertStable(firstStopPosition, await stopPosition(), 'The stop control moved during the answer');
  if (!desktop) {
    const firstChunk = await readingLine();
    assert.equal(firstChunk.height, beforeAnswer.height, 'The feed resized when the answer started');
    if (beforeAnswer.top >= 0) assert.ok(firstChunk.top <= beforeAnswer.top + 1, 'Folding the process pushed the prompt down');
  }
  await assertPrivate();
  assert.ok(await release('commentary-answer'));

  const finalReplies = () => evaluate(`[...document.querySelectorAll('${threadSelector} > ${replySelector}')]
    .map(reply => reply.innerText.trim()).filter(text => text === ${JSON.stringify(answer)})`);
  await until(async () => (await finalReplies()).length && await closed()
    && await read('.web-stop, ' + previewSelector, element => !element), 'The commentary turn did not finish as one disclosure and a separate reply');
  assert.equal(await evaluate(`document.querySelectorAll(${JSON.stringify(process)}).length`), 1);
  assert.ok(await closed(), 'The completed process should start collapsed');
  const hidden = await visibleThread();
  assert.equal(hidden.includes(first), !desktop);
  assert.equal(hidden.includes(second), !desktop);
  assert.deepEqual(await finalReplies(), [answer]);
  if (!desktop) {
    const finished = await readingLine();
    assert.equal(finished.height, beforeAnswer.height, 'The feed resized on completion');
    if (beforeAnswer.top >= 0) assert.ok(finished.top <= beforeAnswer.top + 1, 'Completion pushed the prompt down');
  }

  if (desktop) {
    await until(() => click(`${collapsed} > summary`), 'Could not expand the completed process');
    await until(() => read(collapsed, element => element.open), 'The completed process did not expand');
  } else {
    await until(() => click(`${process} details.web-activity > summary`), 'Could not open the first history section');
    await until(() => read(process, el => el.querySelector('.trace-line')?.innerText.includes('查看工程')),
      'History did not load on explicit expansion');
    assert.equal(await read(process, el => el.querySelectorAll('details[open]').length), 1);
  }
  assertParts(await parts(), completedParts);
  const expanded = await visibleThread();
  assert.ok(expanded.includes(first) && expanded.includes(second), 'Expanded process did not display both explanations');
  assert.equal(await read(process, element => element.textContent).then(text => text.includes(answer)), false);
  const thread = await read(threadSelector, element => element.textContent);
  assert.deepEqual([first, second, answer].map(text => thread.split(text).length - 1), [1, 1, 1],
    'The thread duplicated commentary or the final reply');
  await assertPrivate();
  console.log(desktop
    ? 'Desktop commentary: ordered steps, stable stop, collapsed on first answer chunk, one separate reply'
    : 'Web commentary: stable shared send/stop, keyboard queue management, ordered steps, one separate reply');
}
