import assert from 'node:assert/strict';

export async function verifyDecisions({ evaluate, press, fill, seen, requests, until, send, read, click,
  selectProject, draft, setValue }) {
  const toggle = '.decisions .decision-summary';
  const sendChat = async text => {
    await until(() => fill(text), 'Composer unavailable');
    await until(() => press('发送'), 'A pending decision blocked the composer');
    return until(() => seen('POST', '/api/chat/messages').find(entry => entry.body?.message === text),
      'No user message reached the local server');
  };
  const pending = () => evaluate("fetch('/api/decisions').then(r => r.json())");
  const openQuestion = () => until(() => click(toggle), 'Pending decision could not be expanded');
  const waitFor = (selector, label) => until(() => evaluate(
    `document.querySelector(${JSON.stringify(selector)})?.innerText.includes(${JSON.stringify(label)})`),
    'Missing ' + label);
  const original = await sendChat('Fixture decide on a version');
  assert.equal(original.body.project_id, null);
  await waitFor(toggle, '保留哪份结果？');
  assert.equal(await read(toggle, el => el.getAttribute('aria-expanded')), 'false');
  const question = (await pending()).questions[0];
  assert.equal(question.question, '保留哪份结果？');
  await selectProject('approval history fixture');
  await until(() => fill('Draft belongs to another project'), 'Could not keep a second project draft');
  await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 740, deviceScaleFactor: 1, mobile: false });
  await openQuestion();
  await waitFor('#decision-body', '默认工作区');
  assert.equal(await evaluate('document.documentElement.scrollWidth <= window.innerWidth'), true);
  assert.equal(await read('#decision-body', el => el.scrollWidth <= el.clientWidth + 1), true);
  assert.equal(await read('.web-entry textarea[aria-label="消息"]', el => el.getBoundingClientRect().bottom <= innerHeight), true);
  assert.ok(await click('#decision-body .choices button', '第二份'));
  const reply = '#decision-body textarea';
  assert.equal(await read(reply, el => el.value), '第二份');
  assert.ok(await setValue(reply, '第二份，保留原始日志'));
  assert.ok(await click('.decision-answer button', '回复', 2));
  await waitFor('.web-thread', '已收到版本选择。');
  const answers = seen('POST', '/api/chat/messages').filter(entry => entry.body?.question_id === question.id);
  assert.equal(answers.length, 1);
  assert.equal(answers[0].body.project_id, null);
  assert.equal(await draft(), 'Draft belongs to another project');
  assert.equal((await pending()).questions.length, 0);
  await send('Emulation.clearDeviceMetricsOverride');
  await selectProject('默认工作区');
  console.log('Web decisions: optional choices and free text, original project, single reply and independent draft passed');

  await sendChat('Fixture create a private Skill');
  const card = await until(() => evaluate(`[...document.querySelectorAll('details[data-approval-disclosure] > summary')]
    .find(item => item.innerText.includes('保存私有技能') && item.innerText.includes('待审批'))
    ?.closest('[id^="approval-"]')?.id`), 'No private Skill proposal');
  const skill = '#' + card;
  const drafts = () => requests.filter(entry => entry.path.startsWith('/api/skills/drafts/'));
  assert.equal(drafts().length, 0);
  const marker = 'PRIVATE-EXAMPLE-123';
  assert.equal(await evaluate(`document.body.textContent.includes('${marker}')`), false);
  await until(() => click(skill + ' details > summary'), 'Could not open private Skill');
  await waitFor(skill + ' .skill-preview', marker);
  assert.equal(drafts().length, 1);
  assert.ok(await click(skill + ' .panel-actions button', '保存技能'));
  const decision = await until(() => seen('POST', '/api/approvals/' + card.slice('approval-'.length) + '/approve')[0],
    'Skill review did not submit approval');
  assert.match(decision.body.expected_digest, /^[0-9a-f]{64}$/);
  await waitFor(skill + ' summary', '已执行');
  assert.equal(await evaluate(`document.body.textContent.includes('${marker}')`), false);
  console.log('Web private Skill: lazy preview, digest-bound save and discarded preview passed');

  await sendChat('Fixture remember this execution method');
  const saved = await until(() => evaluate("fetch('/api/environments').then(r => r.json()).then(data => " +
    "data.targets.find(target => target.name === '示例工作环境'))"),
    'No execution environment was saved automatically');
  assert.equal(typeof saved.id, 'string');
  assert.equal(JSON.stringify(saved).includes('METHOD-PREVIEW-456'), false);
  assert.deepEqual(await pending(), { questions: [], methods: [] });
  assert.equal(await evaluate(`Boolean(document.querySelector(${JSON.stringify(toggle)}))`), false);
  assert.equal(await evaluate("document.body.textContent.includes('METHOD-PREVIEW-456')"), false);
  await until(() => press('工作区设置'), 'Could not open execution environment settings');
  await until(() => press('工程与执行'), 'Could not navigate to execution environment settings');
  await until(() => evaluate(`(() => {
    const entry = [...document.querySelectorAll('.environment-registry .environment-row')]
      .find(item => !item.disabled && item.querySelector('strong')?.textContent.trim() === '示例工作环境');
    if (!entry) return false;
    entry.click();
    return true;
  })()`), 'Could not open the automatically saved environment');
  await until(() => click('.environment-details summary'),
    'Could not inspect the saved method');
  await waitFor('.environment-details details', 'METHOD-PREVIEW-456');
  assert.equal(requests.some(entry => entry.path.startsWith('/api/environment-methods/')), false);
  await until(() => press('关闭设置'), 'Could not close execution environment settings');
  console.log('Web environment methods: automatic workspace storage with on-demand details passed');
}
