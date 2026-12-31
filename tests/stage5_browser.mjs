// Run through python -m tests.test_frontend_desktop_integration --browser.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, readdir, realpath, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { verifyWebWorkbench } from './stage5_web.mjs';
import { verifyCommentaryTimeline } from './stage5_operations.mjs';

const [origin, ticketId, deliveryId, digest, approvalId, approvalDigest,
  assessmentTicketId, projectId, sameTarget, otherTarget, freezeCases, inlineApprovalId, handoffProjectId,
  desktopBootstrap] = process.argv.slice(2);
const desktop = desktopBootstrap ? JSON.parse(desktopBootstrap) : null;
const freezeFixtures = JSON.parse(freezeCases ?? '{}');
const smallSampleTicketId = freezeFixtures.blocked;
const registeredApprovalId = 'b'.repeat(32);
const registeredApproval = {
  id: registeredApprovalId, digest: 'c'.repeat(64), status: 'pending', kind: 'create_ticket',
  arguments: { project_id: projectId, goal: 'Run the registered engineering project.', options: { environment: {
    target_id: otherTarget, python: '/opt/requested/python', env: { FIXTURE_NEW: 'registered-secret-fixture' },
    packages: ['fixture-accel==4.0.0'],
  }, continue_research: true, budget_grant: { max_seconds: 4 } } },
  execution_budget: { max_seconds: 36 * 3600, max_model_calls: 240 },
  execution_target: { type: 'ssh', host: 'fixture-approved-host', python: '/opt/approved/bin/python',
    product: '910C', arch: 'A3', cann_version: '9.0.0', packages: ['fixture-accel==4'],
    environment_keys: ['FIXTURE_NEW', 'PREEXISTING_KEY'],
  },
  execution_stages: [{ name: 'registered-check', command: ['fixture-verify'], verify: true }],
};

const observedProtocol = {
  warmups: 32, samples: 31, warmup_scope: 'each clock separately per input',
  clocks: { wrapper: 'entry to synchronized return' }, aggregation: 'median per case, sum of case medians',
  cache: { eviction: 'requested_unconfirmed' }, other_boundary: { source: 'device event receipt' },
};
const archivedProtocol = 'Device event clock\nBoundary: from enqueue to synchronized completion.';

function addAssessmentEvidence(assessment, protocol) {
  if (!assessment?.criteria.some(row => row.op === 'improve_percent')) return;
  const legacyRow = { id: 'fixture-legacy-latency', metric: '旧版时延', op: 'improve_percent', state: 'unmet',
    value: 10, unit: '%', metric_unit: 'us', actual: 0, baseline: 94 };
  assessment.criteria.push(legacyRow, { ...legacyRow, id: 'fixture-paired-latency', metric: '配对时延', actual: 2.8,
    paired_improvements: [-4.2, 9.8], mixed_directions: true });
  assessment.measured_protocol = protocol;
}

const samplingNote = '配对数较少，无法给出有限的 95% 中位数区间，验收仅反映本次测量';

const verificationLabel = '通过独立校验并完成契约测量';
const freezeLabel = '冻结已验证版本';
const executable = process.env.ASCENDFIRST_TEST_BROWSER ??
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
const tempRoot = await realpath(tmpdir());
const profile = await mkdtemp(join(tempRoot, 'ascendfirst-browser-'));
const isolatedTestHost = process.env.ASCENDFIRST_TEST_NO_SANDBOX === '1' ? ['--no-sandbox'] : [];
const browser = spawn(executable, ['--headless=new', '--disable-gpu', '--no-first-run',
  '--disable-background-networking', '--enable-logging=stderr', '--remote-debugging-port=0',
  '--user-data-dir=' + profile, ...isolatedTestHost, 'about:blank'],
  { windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'] });
let startupError;
let diagnostic = '';
browser.stderr.on('data', chunk => { diagnostic = (diagnostic + chunk).slice(-3000); });
browser.on('error', error => { startupError = error; });
const exited = new Promise(resolve => browser.once('close', resolve));

async function until(check, description, timeout = 10000) {
  const deadline = Date.now() + timeout;
  do {
    const result = await check();
    if (result) return result;
    await sleep(35);
  } while (Date.now() < deadline);
  assert.fail(description);
}

const portFile = join(profile, 'DevToolsActivePort');
let socket;
let send;
try {
  const port = await until(async () => {
    if (startupError) throw startupError;
    if (browser.exitCode !== null) throw new Error('Headless browser closed before opening its local test port.');
    return (await readFile(portFile, 'utf8').catch(() => '')).split('\n')[0];
  }, 'Headless browser did not start', 20000);
  const version = await (await fetch('http://127.0.0.1:' + port + '/json/version')).json();
  socket = new WebSocket(version.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  const pending = new Map();
  const requests = [];
  const errors = [];
  let serial = 0;
  let sessionId;
  send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++serial;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error('Browser command timed out: ' + method));
    }, 10000);
    pending.set(id, { resolve, reject, timer, method });
    const session = sessionId && !/^(?:Browser|Target)\./.test(method) ? { sessionId } : {};
    socket.send(JSON.stringify({ id, method, params, ...session }));
  });
  const rewriteJson = (requestId, change) => send('Fetch.getResponseBody', { requestId }).then(({ body, base64Encoded }) => {
    const snapshot = JSON.parse(base64Encoded ? Buffer.from(body, 'base64').toString('utf8') : body);
    change(snapshot);
    return send('Fetch.fulfillRequest', { requestId, responseCode: 200,
      responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
      body: Buffer.from(JSON.stringify(snapshot)).toString('base64') });
  });
  socket.addEventListener('close', () => {
    for (const item of pending.values()) {
      clearTimeout(item.timer);
      item.reject(new Error('Browser debugging connection closed during ' + item.method));
    }
    pending.clear();
  });
  let staleSse = false;
  let closedSse = false;
  let lostReply = false;
  socket.addEventListener('message', ({ data }) => {
    const frame = JSON.parse(data);
    if (frame.id) {
      const callback = pending.get(frame.id);
      if (callback) {
        pending.delete(frame.id);
        clearTimeout(callback.timer);
        if (frame.error) callback.reject(new Error(frame.error.message));
        else callback.resolve(frame.result);
      }
    } else if (frame.method === 'Network.requestWillBeSent') {
      const request = frame.params.request;
      if (request.url.startsWith(origin + '/api/')) {
        requests.push({ method: request.method, path: new URL(request.url).pathname,
          body: request.postData ? JSON.parse(request.postData) : null, url: request.url,
          client: Object.entries(request.headers).find(([name]) => name.toLowerCase() === 'x-client-id')?.[1] });
      }
    } else if (frame.method === 'Runtime.exceptionThrown') {
      errors.push(frame.params.exceptionDetails.exception?.description ?? frame.params.exceptionDetails.text);
    } else if (frame.method === 'Fetch.requestPaused') {
      const { requestId, request, responseStatusCode } = frame.params;
      let command;
      if (!staleSse && new URL(request.url).pathname === '/api/events') {
        staleSse = true;
        const stale = new URL(request.url);
        stale.searchParams.set('event_epoch', 'previous-engine');
        command = send('Fetch.continueRequest', { requestId, url: stale.href });
      } else if (!closedSse && new URL(request.url).pathname === '/api/events') {
        closedSse = true;
        command = send('Fetch.fulfillRequest', { requestId, responseCode: 200,
          responseHeaders: [{ name: 'Content-Type', value: 'text/event-stream' }],
          body: Buffer.from(': closed by fixture\n\n').toString('base64') });
      } else if (!lostReply && request.method === 'POST' && responseStatusCode === 202
          && new URL(request.url).pathname === '/api/chat/messages') {
        lostReply = true;
        command = send('Fetch.failRequest', { requestId, errorReason: 'ConnectionReset' });
      } else if (assessmentTicketId && request.method === 'POST' && new URL(request.url).pathname === '/api/tickets'
          && ['Fixture verification-only request', 'Fixture timed request', 'Fixture continuous request'].includes(JSON.parse(request.postData ?? '{}').goal)) {
        command = send('Fetch.fulfillRequest', { requestId, responseCode: 200,
          responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
          body: Buffer.from(JSON.stringify({ id: assessmentTicketId })).toString('base64') });
      } else if (assessmentTicketId && request.method === 'GET' && responseStatusCode === 200
          && new URL(request.url).pathname === '/api/approvals') {
        command = rewriteJson(requestId, snapshot => snapshot.approvals.push(registeredApproval));
      } else if (assessmentTicketId && request.method === 'GET' && responseStatusCode === 200
          && new URL(request.url).pathname === '/api/tickets/' + assessmentTicketId) {
        command = rewriteJson(requestId, snapshot => {
          addAssessmentEvidence(snapshot.assessment, observedProtocol);
          for (const delivery of snapshot.deliveries) addAssessmentEvidence(delivery.manifest?.assessment, archivedProtocol);
        });
      } else {
        command = send(responseStatusCode ? 'Fetch.continueResponse' : 'Fetch.continueRequest', { requestId });
      }
      command.catch(error => errors.push(
        `${requestId} ${request.method} ${new URL(request.url).pathname} (${responseStatusCode ?? 'request'}): ${error.message}`,
      ));
    }
  });
  const target = await send('Target.createTarget', { url: 'about:blank' });
  ({ sessionId } = await send('Target.attachToTarget', { targetId: target.targetId, flatten: true }));
  await send('Runtime.enable');
  await send('Network.enable');
  await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  if (desktop) {
    await send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
      const bootstrap = ${JSON.stringify(desktop)};
      if (location.origin !== new URL(bootstrap.url).origin) return;
      localStorage.setItem('ascendfirst.shell.appearance', JSON.stringify({ version: 1, preferred_shell: 'eve' }));
      window.__TAURI_INTERNALS__ = { invoke: async command => {
        if (command === 'desktop_bootstrap') return bootstrap;
        if (command === 'desktop_set_backdrop') return 'solid';
        if (command === 'desktop_notify') return;
        throw new Error('Unimplemented test desktop command: ' + command);
      } };
    })()` });
  }
  await send('Fetch.enable', { patterns: [
    { urlPattern: origin + '/api/events*', requestStage: 'Request' },
    { urlPattern: origin + '/api/chat/messages', requestStage: 'Response' },
    { urlPattern: origin + '/api/tickets', requestStage: 'Request' },
    { urlPattern: origin + '/api/approvals?status=pending', requestStage: 'Response' },
    ...(assessmentTicketId ? [{ urlPattern: origin + '/api/tickets/' + assessmentTicketId, requestStage: 'Response' }] : []),
  ] });

  const evaluate = async expression => {
    const response = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (response.exceptionDetails) throw new Error(response.exceptionDetails.exception?.description ?? 'Page evaluation failed');
    return response.result.value;
  };
  const press = label => evaluate(
    '(() => { const wanted = ' + JSON.stringify(label) +
    '; const button = [...document.querySelectorAll("button")].find(b => !b.disabled && b.getClientRects().length' +
    ' && (b.textContent.trim() === wanted || b.getAttribute("aria-label") === wanted || b.title === wanted));' +
    ' if (!button) return false; button.click(); return true; })()');
  const decideCard = (selector, label) => evaluate(`(() => {
    const card = document.querySelector(${JSON.stringify(selector)});
    const button = [...(card?.querySelectorAll('button') ?? [])].find(item => !item.disabled && item.textContent.trim() === ${JSON.stringify(label)});
    if (!button) return false;
    button.click();
    return true;
  })()`);
  const contains = text => evaluate('document.body.innerText.includes(' + JSON.stringify(text) + ')');
  const fill = message => evaluate(
    '(() => { const field = document.querySelector("textarea[aria-label=消息]") ?? document.querySelector("textarea");' +
    ' if (!field || field.disabled) return false; field.value = ' + JSON.stringify(message) +
    '; field.dispatchEvent(new Event("input", { bubbles: true })); return true; })()');
  const seen = (method, path) => requests.filter(request => request.method === method && request.path === path);

  await send('Page.navigate', { url: origin + '/' });
  for (const api of ['/session', '/chat/messages', '/approvals', '/tickets', '/projects', '/events']) {
    await until(() => seen('GET', '/api' + api).length, 'Missing startup request ' + api);
  }
  assert.equal(requests[0].path, '/api/session');
  assert.equal(await evaluate('location.pathname'), '/');
  await until(() => seen('GET', '/api/session').length >= 3 && seen('GET', '/api/events').length >= 3,
    'SSE epoch mismatch or stream termination did not reload the session and reconnect');
  assert(staleSse && closedSse);
  assert(seen('GET', '/api/events').some(request => new URL(request.url).searchParams.has('event_epoch')));
  assert(!requests.some(request => /^\/api\/(?:chat(?:\/(?:changes|turns|attention|proposals))?|tasks|model-settings)$/
    .test(request.path)));
  console.log('E01/E03: published app loaded on loopback; stale epoch and closed SSE each triggered a fresh session and snapshot');

  const client = { evaluate, press, decideCard, contains, fill, seen, requests, until };
  if (desktop) {
    await until(() => evaluate('Boolean(document.querySelector(".workspace-button") && !document.querySelector(".web-shell"))'),
      'Desktop fallback did not load through the test host bridge');
    await verifyDesktopWorkbench(client, () => lostReply);
  } else {
    await verifyWebWorkbench({ ...client, send, profile, ticketId, deliveryId, digest, approvalId, approvalDigest,
      assessmentTicketId, inlineApprovalId, handoffProjectId });
  }
  assert.deepEqual(errors, []);
} catch (error) {
  const failures = diagnostic.split(/\r?\n/).filter(line => /(?:ERROR|FATAL):.*(?:sandbox|renderer|crash|DevTools)/i.test(line));
  if (failures.length) console.error(failures.join('\n'));
  throw error;
} finally {
  if (send && socket?.readyState === WebSocket.OPEN) {
    await Promise.race([send('Browser.close').catch(() => null), sleep(800)]);
  }
  if (browser.exitCode === null) browser.kill();
  socket?.close();
  await Promise.race([exited, sleep(3000)]);
  const resolved = await realpath(profile);
  assert.equal(dirname(resolved), tempRoot);
  assert(basename(resolved).startsWith('ascendfirst-browser-'));
  await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
}

async function verifyDesktopWorkbench({ evaluate, press, decideCard, contains, fill, seen, requests }, lostReply) {
  if (assessmentTicketId) {
    const approvedTarget = await until(() => evaluate(`(() => {
      const card = document.getElementById(${JSON.stringify('approval-' + registeredApprovalId)});
      if (!card) return false;
      card.querySelector('details').open = true;
      return { text: card.innerText, facts: card.querySelector('.proposal-facts').innerText, all: card.textContent };
    })()`), 'Registered project approval unavailable');
    for (const label of ['SSH · fixture-approved-host', '/opt/approved/bin/python', '910C · A3 · CANN 9.0.0',
      '变更环境变量', 'FIXTURE_NEW', 'fixture-accel==4']) assert(approvedTarget.facts.includes(label), label);
    assert(!approvedTarget.facts.includes('/opt/requested/python'));
    assert(!approvedTarget.facts.includes('PREEXISTING_KEY'));
    assert(!approvedTarget.all.includes('registered-secret-fixture'));
    assert.match(approvedTarget.text, /工单批准.*必要依赖.*评测临时虚拟环境.*wheelhouse/);
    assert.match(approvedTarget.text, /远端连不上 PyPI.*按目标平台从 PyPI 下载并转送 wheel.*目标机仍会校验/);
    assert.match(approvedTarget.text, /registered-check\s+· 独立校验\s+\["fixture-verify"\]/);
    assert.match(approvedTarget.text, /正确性读取 \{result_path\} 中的 verified（布尔值）/);
    assert.match(approvedTarget.facts, /研发时长上限\s+36 小时/);
    assert.match(approvedTarget.facts, /规划器和编排器总调用\s+240/);
    assert.match(approvedTarget.text, /持续优化，直到叫停/);
    assert(!approvedTarget.text.includes('未设时长上限'));
    assert(!approvedTarget.text.includes('未设总次数上限'));
    assert.equal((approvedTarget.facts.match(/执行目标/g) ?? []).length, 1);
  }

  if (approvalId) {
    await until(() => decideCard('#approval-' + approvalId, '批准并继续'), 'Approval card unavailable');
    const request = await until(() => seen('POST', '/api/approvals/' + approvalId + '/approve')[0], 'Approval not sent');
    assert.equal(request.body.expected_digest, approvalDigest);
    assert.equal(request.body.continue_turn, true);
    await evaluate('document.querySelector(".workspace-button").click()');
    await until(() => press('工作区设置'), 'Workspace settings unavailable');
    const settingLayout = await until(() => evaluate(
      '(() => { const panel=document.querySelector("dialog[open][aria-labelledby=settings-title]");' +
      ' const advanced=panel && [...panel.querySelectorAll("details")].find(item => item.textContent.includes("高级设置"));' +
      ' if (!advanced?.querySelector("fieldset")) return false;' +
      ' return { base: panel.querySelectorAll("section.management-card").length, advanced: advanced.open,' +
      ' controls: advanced.querySelectorAll("fieldset input, fieldset select").length,' +
      ' selected: panel.querySelector("input[name=approval-mode]:checked")?.value,' +
      ' calls: [...advanced.querySelectorAll("label")].find(el=>el.textContent.includes("每轮主对话调用上限"))?.querySelector("input").value,' +
       ' cycles: [...advanced.querySelectorAll("label")].find(el=>el.textContent.includes("普通工单默认研究周期上限"))?.querySelector("input").value,' +
       ' evals: [...advanced.querySelectorAll("label")].find(el=>el.textContent.includes("普通工单默认逻辑评测上限"))?.querySelector("input").value,' +
      ' modes: [...panel.querySelectorAll("input[name=approval-mode]")].map(input => input.value) }; })()'),
    'Settings panel did not load');
    assert.deepEqual(settingLayout, { base: 4, advanced: false, controls: 11, selected: 'project_turbo', calls: '', cycles: '', evals: '',
      modes: ['confirm', 'project_turbo', 'unrestricted_turbo'] });
    if (assessmentTicketId) {
      for (const [offset, hours] of ['36', '', '36'].entries()) {
        await evaluate(`(() => {
          const panel = document.querySelector('dialog[open][aria-labelledby="settings-title"]');
          const field = [...panel.querySelectorAll('label')].find(label => label.textContent.includes('单轮长时研发预授权')).querySelector('input');
          field.value = ${JSON.stringify(hours)};
          field.dispatchEvent(new Event('input', { bubbles: true }));
        })()`);
        await until(() => press('保存审批模式'), 'Could not save the time allowance');
        const saved = await until(() => seen('PUT', '/api/settings/approval')[offset], 'Time allowance was not submitted');
        assert.deepEqual(saved.body.budget_grant, hours ? { max_model_calls: 240, max_seconds: 129600 } : { max_model_calls: 240 });
        await until(() => contains('设置已保存。'), 'Time allowance did not finish saving');
      }
    }
    await evaluate('document.querySelector("input[value=unrestricted_turbo]").click()');
    await until(() => contains('宿主机'), 'Unrestricted mode has no host-side risk notice');
    await until(() => press('关闭设置'), 'Unable to close Settings');
    console.log('E05: browser sent the displayed digest and showed the project default, main chat limit and all eleven advanced controls');
  }

  await until(() => fill('Browser original message'), 'No chat composer');
  await until(() => press('发送'), 'Cannot submit chat message');
  await until(lostReply, 'Did not intercept a submitted response');
  await until(async () => {
    if (seen('POST', '/api/chat/messages').length >= 2) return true;
    return (await press('重试发送')) || await press('发送');
  }, 'Chat did not offer retry');
  await until(() => seen('POST', '/api/chat/messages').length >= 2, 'Chat retry was not sent');
  const firstTwo = seen('POST', '/api/chat/messages').slice(0, 2);
  assert(firstTwo[0].body.client_turn_id);
  for (const request of firstTwo) assert.equal(request.body.project_id, null);
  assert.equal(firstTwo[0].body.client_turn_id, firstTwo[1].body.client_turn_id);
  await until(() => contains('Acceptance reply'), 'Main answer did not appear');
  console.log('E04: dropping HTTP 202 after commit caused retry with the same client turn ID');
  await verifyCommentaryTimeline({ evaluate, press, fill, seen, until, desktop: true });

  await until(() => press('新建临时对话'), 'Side-chat control unavailable');
  const openedSide = await until(() => seen('POST', '/api/side-chats')[0], 'Side Chat creation was not sent');
  await until(() => evaluate('Boolean(document.querySelector(".stream[aria-label=\\\"临时对话 1\\\"]"))'),
    'The first side tab did not become active');
  await until(() => fill('Private local side text'), 'Side composer unavailable');
  await until(() => press('发送'), 'Cannot send in the side tab');
  const side = await until(() => requests.find(request => request.method === 'POST'
    && /^\/api\/side-chats\/[0-9a-f]{32}\/messages$/.test(request.path)), 'No side-chat message sent');
  assert.equal(side.body.message, 'Private local side text');
  assert(openedSide.client);
  assert.equal(side.client, openedSide.client);
  await until(() => contains('Acceptance reply'), 'Side answer did not appear');
  await until(() => press('转交主对话'), 'No explicit side-chat forward action');
  await evaluate('(() => { const field = document.querySelector("textarea[aria-label=转交内容]");' +
    ' field.value = "Only this edited summary"; field.dispatchEvent(new Event("input", { bubbles: true })); })()');
  await until(() => press('确认转交'), 'Cannot confirm side-chat forward');
  const sideRoot = side.path.slice(0, -'/messages'.length);
  const forwarded = await until(() => seen('POST', sideRoot + '/forward')[0], 'No side-chat forward request');
  assert.equal(forwarded.body.message, 'Only this edited summary');
  await until(() => contains('Only this edited summary'), 'Forwarded text did not reach main chat');
  assert.equal(await contains('Private local side text'), false);
  await until(() => press('关闭临时对话 1'), 'No side-tab close action');
  await until(() => seen('DELETE', sideRoot).length, 'Side-tab close did not destroy the session');
  await until(() => press('新建临时对话'), 'Cannot start a second side tab');
  await until(() => contains('临时对话 2'), 'Second side tab did not appear');
  const pageSessionCount = seen('GET', '/api/session').length;
  await send('Page.reload');
  await until(() => seen('GET', '/api/session').length > pageSessionCount, 'Reload did not request the session');
  await until(() => contains('Browser original message'), 'Main history did not reappear');
  assert.equal(await contains('Private local side text'), false);
  assert.equal(await contains('临时对话 2'), false);
  console.log('E06: browser forwarded only edited text, explicitly destroyed the first tab, and discarded the second on reload');

  const ticketTitle = 'Frontend acceptance ticket';
  await until(() => contains(ticketTitle), 'Ticket did not appear');
  const previousDetails = seen('GET', '/api/tickets/' + ticketId).length;
  await evaluate('location.hash = ' + JSON.stringify('task=' + ticketId + '&tab=overview'));
  await until(() => seen('GET', '/api/tickets/' + ticketId).length > previousDetails, 'UUID deep link did not load');
  await send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: profile });
  await until(async () => (await press('下载交付')) || await evaluate(
    '(() => { const item = [...document.querySelectorAll("button")].find(b => b.getClientRects().length &&' +
    ' !b.disabled && /下载.*(ZIP|交付)|下载/.test(b.textContent)); if (!item) return false; item.click(); return true; })()'),
  'Frozen ZIP button unavailable');
  await until(() => seen('GET', '/api/tickets/' + ticketId + '/deliveries/' + deliveryId)[0],
    'Frozen delivery request not sent');
  const saved = await until(async () => (await readdir(profile)).find(name => name.endsWith('.zip')),
    'Verified ZIP did not reach the browser download directory');
  assert.equal(createHash('sha256').update(await readFile(join(profile, saved))).digest('hex'), digest);
  console.log('E02/E07: a 32-hex ticket opened and the downloaded frozen ZIP matched its recorded digest');

  if (assessmentTicketId) {
    const assessedPath = '/api/tickets/' + assessmentTicketId;
    await evaluate('location.hash = ' + JSON.stringify('task=' + assessmentTicketId + '&tab=overview'));
    await until(() => contains('目标验收'), 'Assessment panel missing');
    for (const text of ['未达标', '缺少证据', '保持既有接口', '达标后继续研究', '实际相对改善', '起始基线 94 us', verificationLabel]) {
      assert.equal(await contains(text), true, text);
    }
    assert.match(await evaluate('document.querySelector("#task-status").innerText'), /持续优化，直到叫停/);
    const assertMixedComparison = async selector => {
      const rows = await evaluate(`Array.from(document.querySelectorAll(${JSON.stringify(selector + ' .criteria > li')}), row => row.textContent)`);
      const mixed = rows.find(row => row.includes('配对时延'));
      assert.match(mixed, /未达标/);
      assert.match(mixed, /配对改善中位数\s+2\.8%/);
      assert.match(mixed, /配对改善（按测量顺序）\s+-4\.2%、\+9\.8%/);
      assert.match(mixed, /配对结果方向相反，稳定收益待确认。/);
      const legacy = rows.find(row => row.includes('旧版时延'));
      assert.match(legacy, /实际相对改善\s+0%/);
      assert.doesNotMatch(legacy, /方向相反|按测量顺序/);
    };
    await assertMixedComparison('#task-assessment');
    const readProtocol = selector => evaluate(`(() => {
      const item = document.querySelector(${JSON.stringify(selector + ' .measurement-protocol')});
      const collapsed = !item.open;
      item.querySelector('summary').click();
      return { collapsed, summary: item.querySelector('summary').innerText, expanded: item.open,
        content: item.querySelector('pre').innerText };
    })()`);
    const measured = await readProtocol('#task-assessment');
    assert(measured.collapsed && measured.expanded);
    assert.match(measured.summary, /实测计时口径\s+分别预热 32 次 · 31 个样本 · 已请求缓存驱逐，效果未证实/);
    assert.deepEqual(JSON.parse(measured.content), observedProtocol);
    const usage = await evaluate("document.querySelector('#task-status dl').innerText");
    assert.match(usage, /逻辑模型调用\s+4 次/);
    assert.match(usage, /已记录 HTTP 尝试\s+4 次/);
    assert.match(usage, /输入 1,000（2\/4 次上报） · 输出 17（1\/4 次上报）/);
    assert.match(usage, /46%（2\/4 次可计算）/);
    assert.match(usage, /3 次 HTTP 尝试缺完整用量 · 1 次逻辑调用缺请求计量/);
    const roles = await evaluate(`(() => {
      const roles = document.querySelector('#task-status details');
      if (roles.open) throw Error('Role usage detail should start collapsed');
      roles.open = true;
      return roles.innerText;
    })()`);
    assert.match(roles, /规划器 · 逻辑调用 1 次 · HTTP 2 次/);
    assert.match(roles, /编排器 · 逻辑调用 2 次 · HTTP 2 次/);
    assert.match(roles, /输出 未报告（0\/2 次上报）/);
    await until(() => press('查看验收证据'), 'Assessment evidence link missing');
    await until(() => contains('运行证据'), 'Assessment evidence link did not open the evidence tab');
    await press('概览');
    await until(() => press(freezeLabel), 'Completed ticket had no freeze action');
    await until(() => seen('POST', assessedPath + '/deliveries').length, 'Freeze did not use the explicit delivery endpoint');
    await until(() => contains('已冻结，可下载并校验 ZIP'), 'Freeze did not update the workbench');
    await until(() => evaluate(`(() => {
      const assessment = document.querySelector('#task-delivery details');
      if (!assessment?.textContent.includes('配对时延')) return false;
      assessment.open = true;
      return true;
    })()`), 'Frozen assessment unavailable');
    await assertMixedComparison('#task-delivery');
    const archived = await readProtocol('#task-delivery');
    assert(archived.collapsed && archived.expanded);
    assert.match(archived.summary, /实测计时口径\s+Device event clock/);
    assert(!archived.summary.includes('Boundary'));
    assert.equal(archived.content, archivedProtocol);
    await until(() => press('在主对话修订条款'), 'Could not start an assessment revision');
    assert.equal(await evaluate(`document.querySelector('[aria-label="消息"]').value.includes('${assessmentTicketId}')`), true);
    await fill('Fixture refine assessment');
    await until(() => press('发送'), 'Could not submit the revision');
    await until(() => contains('latency 改善至少 15%'), 'Structured clause was not shown on the approval card');
    for (const text of ['Fixture refine assessment', '删除条款 review', '达标后收尾', verificationLabel]) assert.equal(await contains(text), true, text);
    await until(() => decideCard('[aria-label="审批：追加工单引导"]', '拒绝'), 'Revision approval could not be rejected');
    await until(() => evaluate(`Boolean(document.getElementById(${JSON.stringify('approval-' + inlineApprovalId)}))`), 'Inline approval missing');
    const inlineApproval = await evaluate(`(() => {
      const card = document.getElementById(${JSON.stringify('approval-' + inlineApprovalId)});
      const explanation = card.querySelector('.proposal-execution');
      const script = explanation.querySelector('.proposal-script');
      const initiallyCollapsed = !script.open && !script.innerText.includes('Review line 20');
      script.querySelector('summary').click();
      return { text: card.innerText, exact: explanation.innerText, all: card.textContent, expanded: explanation.open,
        stages: Array.from(explanation.querySelectorAll('ol > li'), stage => stage.innerText),
        names: Array.from(explanation.querySelectorAll('ol > li > strong'), stage => stage.textContent),
        initiallyCollapsed, script: script.querySelector('pre').innerText,
        scriptExecuted: Boolean(window.approvalPreviewRan), executableScript: Boolean(script.querySelector('script')) };
    })()`);
    assert.match(inlineApproval.text, /inline fixture/);
    assert.match(inlineApproval.text, /可写范围\s+kernel\.asc/);
    assert(inlineApproval.expanded);
    assert.deepEqual(inlineApproval.names, ['10', '2']);
    assert.match(inlineApproval.stages[0], /\["\{python\}","\{script\}"\]/);
    assert.match(inlineApproval.stages[0], /超时 8 秒/);
    assert.match(inlineApproval.stages[0], /正确性读取 checks_passed（布尔值）/);
    assert.match(inlineApproval.stages[1], /\["\{python\}","bench\.py"\]/);
    assert.match(inlineApproval.stages[1], /指标 latency 读取 elapsed_us/);
    assert.match(inlineApproval.exact, /受保护文件 verify\.py、bench\.py/);
    assert(inlineApproval.initiallyCollapsed);
    assert.match(inlineApproval.script, /Review line 20/);
    assert(inlineApproval.script.includes('<script>window.approvalPreviewRan = true</script>'));
    assert(!inlineApproval.scriptExecuted && !inlineApproval.executableScript);
    assert.match(inlineApproval.text, /命令和脚本以所选环境的账户权限运行，源码副本不提供系统级隔离/);
    assert.match(inlineApproval.text, /执行目标\s+本地设备/);
    assert.match(inlineApproval.text, /环境变量\s+FIXTURE_TOKEN/);
    assert(!inlineApproval.all.includes('inline-secret-fixture'));
    await until(() => decideCard('#approval-' + inlineApprovalId, '拒绝'), 'Inline approval could not be rejected');
    const inlineRejection = await until(() => seen('POST', '/api/approvals/' + inlineApprovalId + '/reject')[0],
      'Inline approval decision did not issue a request');
    assert.match(inlineRejection.body.expected_digest, /^[0-9a-f]{64}$/);
    assert.equal(inlineRejection.body.continue_turn, true);

    const assertSmallSample = async selector => {
      const assessment = await evaluate(`document.querySelector(${JSON.stringify(selector + ' .assessment')}).innerText`);
      assert.match(assessment, /已达标 · 同向配对时延 改善至少 10%/);
      assert.match(assessment, /配对改善（按测量顺序）\s+\+11\.2%、\+13\.4%/);
      assert(assessment.includes(samplingNote + '。'));
      assert.doesNotMatch(assessment, /配对结果方向相反/);
    };
    for (const [variant, id] of Object.entries(freezeFixtures)) {
      const status = variant === 'stopped-with-champion' ? 'stopped' : variant;
      const detailsPath = '/api/tickets/' + id;
      await evaluate('location.hash = ' + JSON.stringify('task=' + id + '&tab=overview'));
      await until(() => evaluate(`document.querySelector('#task-detail-heading h2')?.textContent === 'Frontend ${variant} freeze fixture'`),
        `Ticket not visible for ${status}`);
      if (id === smallSampleTicketId) await assertSmallSample('#task-assessment');
      const overview = await evaluate(`(() => {
        const status = document.querySelector('#task-status');
        return { text: status.innerText, buttons: Array.from(status.querySelectorAll('button'), button => button.textContent.trim()) };
      })()`);
      assert.equal(overview.buttons.includes('继续当前草稿'), status === 'blocked');
      if (status === 'paused') assert(!overview.buttons.includes('继续排队'));
      const retry = variant === 'stopped' ? '从基线重试' : '从冠军重试';
      assert(overview.buttons.includes(retry), `Retry source missing for ${status}`);
      assert(overview.text.includes(retry + '会另起工作副本，保留已有本地草稿。'));
      if (variant === 'stopped-with-champion') {
        assert.match(overview.text, /研发时长上限\s+36 小时/);
        assert.match(overview.text, /逻辑模型调用\s+0 \/ 240 次/);
        assert.doesNotMatch(overview.text, /逻辑评测\s+1 \/|物理运行\s+1 \//);
        await until(() => press('追加预算'), 'Could not open the timed budget');
        const fields = await evaluate(`(() => [...document.querySelectorAll('#task-status .ticket-form input[type=number]')]
          .map(input => input.closest('label').textContent.trim()))()`);
        assert(fields.includes('研发时长上限（小时）'));
        assert(fields.includes('规划器和编排器总调用'));
        assert(!fields.includes('逻辑评测'));
        assert.match(await evaluate('document.querySelector("#task-status").innerText'), /时长从原授权时刻累计。新截止 .*从现在起剩余约/s);
        await until(() => press('追加预算'), 'Could not close the timed budget');
      }
      if (status === 'blocked' || status === 'failed') {
        if (status === 'blocked') assert.match(overview.text, /继续会沿用已保留的本地草稿/);
        if (status === 'failed') assert.match(overview.text, /目标资源保持隔离，等待确认清理/);
        await until(() => press('查看最新评测诊断'), `Missing diagnostic link for ${status}`);
        const diagnostic = await until(() => evaluate(`(() => {
          const row = document.querySelector('#task-dual-timing .records > li > details[open]');
          const diagnosis = row?.querySelector('.run-diagnostic');
          if (!diagnosis) return false;
          const summary = row.querySelector('summary').innerText;
          const preview = diagnosis.innerText;
          diagnosis.querySelector('details > summary').click();
          return { summary, preview, full: diagnosis.innerText };
        })()`), `Run diagnostic did not open for ${status}`);
        if (status === 'blocked') {
          assert.match(diagnostic.preview, /依赖准备[\s\S]*Package download timed out[\s\S]*重新审批/);
          assert.match(diagnostic.full, /fixture==1[\s\S]*pypi · install · network_unavailable · failed/);
        } else {
          assert.match(diagnostic.preview, /参考版本 · 阶段 verify · 退出码 9/);
          assert.match(diagnostic.preview, /清理后，再继续评测/);
          assert.doesNotMatch(diagnostic.preview, /Cleanup tail marker/);
          assert.match(diagnostic.full, /1\/verify\/stderr\.log[\s\S]*Cleanup tail marker/);
          const failedRunId = await evaluate(`(() => {
            const row = document.querySelector('#task-dual-timing .records > li > details[open]');
            row.querySelector('.run-diagnostic .artifact-link').click();
            return row.closest('li').id.slice(4);
          })()`);
          await until(() => contains('Begin stage log'), 'Failed-run artifact did not open');
          assert(await contains('+print(8)'), 'Expected the failed candidate diff, not the champion');
          await until(() => press('读取下一段'), 'Missing next page');
          await until(() => contains('End stage log'), 'Missing final log fragment');
          await until(() => decideCard('#run-' + failedRunId, '下载候选源码'), 'Candidate download unavailable');
          const candidatePath = detailsPath + '/runs/' + failedRunId + '/source.zip';
          const fetched = await until(() => requests.find(r => r.path.endsWith('/source.zip')), 'Candidate was not requested');
          assert.equal(fetched.path, candidatePath);
          const name = await until(async () => (await readdir(profile)).find(entry => entry.endsWith(failedRunId + '.zip')),
            'Candidate download did not finish');
          const etag = await evaluate(`fetch('${candidatePath}').then(r => r.headers.get('ETag'))`);
          assert.equal('"' + createHash('sha256').update(await readFile(join(profile, name))).digest('hex') + '"', etag);
        }
        assert.doesNotMatch(diagnostic.summary, /Package download timed out|Cleanup receipt missing/);
        await until(() => press('概览'), `Unable to return to overview for ${status}`);
      }
      if (status === 'paused' || variant === 'stopped') {
        assert.equal(await evaluate(`document.querySelector('#task-delivery').textContent.includes('${freezeLabel}')`), false);
        if (status === 'paused') {
          assert.equal(await evaluate("Boolean(document.querySelector('#task-assessment .measurement-protocol'))"), false);
          await press('审计');
          await until(() => evaluate(`document.querySelector('#task-result-panel')?.textContent.includes('${verificationLabel}')`),
            'Verification clause missing from authorized revision history');
        }
      } else {
        const before = await evaluate(`fetch('${detailsPath}').then(response => response.json())`);
        if (id === smallSampleTicketId) assert.equal(before.assessment.sampling_note, samplingNote);
        await until(() => press(freezeLabel), `${status} ticket had no freeze action`);
        await until(() => contains('已冻结，可下载并校验 ZIP'), `Freeze failed for ${status}`);
        if (id === smallSampleTicketId) {
          await until(() => evaluate(`(() => {
            const archive = document.querySelector('#task-delivery details');
            if (!archive?.textContent.includes(${JSON.stringify(samplingNote)})) return false;
            archive.open = true;
            return true;
          })()`), 'Sampling note missing from frozen delivery');
          await assertSmallSample('#task-delivery');
        }
        const after = await evaluate(`fetch('${detailsPath}').then(response => response.json())`);
        assert.equal(after.status, status);
        assert.equal(after.attempt_no, before.attempt_no);
        assert.equal(after.runs.length, before.runs.length);
        assert.equal(after.deliveries[0].manifest.assessment.status, before.assessment.status);
        assert.deepEqual(after.deliveries[0].manifest.assessment.criteria, before.assessment.criteria);
        assert.equal(await evaluate(`document.querySelector('#task-delivery').textContent.includes('${freezeLabel}')`), false);
      }
    }
    if (freezeCases) await until(() => press('← 返回对话'), 'Could not close the audit view');

    await evaluate('document.querySelector(".workspace-button").click()');
    await until(() => press('工程与执行目标'), 'Target management unavailable');
    const contractPath = '/api/projects/' + projectId + '/contract';
    const select = (id) => evaluate(`(() => {
      const select = [...document.querySelectorAll('dialog[open] select:not([disabled])')]
        .find(item => [...item.options].some(option => option.value === ${JSON.stringify(id)}));
      if (!select) return false;
      select.value = ${JSON.stringify(id)};
      select.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    const contract = () => evaluate(`fetch(${JSON.stringify(contractPath)}).then(response => response.json())`);
    await until(() => select(projectId), 'Fixture project not visible in execution target panel');
    await until(() => select(sameTarget), 'Same-host target not visible');
    await press('保存到工程契约');
    await until(() => contains('保留同一执行位置'), 'Same-host assignment did not reconcile environment');
    let target = (await contract()).target;
    assert.equal(target.python, '/opt/original/bin/python');
    assert.equal(target.env.AF_NPU_ARCH, 'fixture');
    assert.equal(target.resource_id, 'physical-a');
    await select(otherTarget);
    await press('保存到工程契约');
    await until(() => contains('已切换执行位置'), 'Other-host assignment did not complete');
    target = (await contract()).target;
    assert.equal(target.host, 'fixture-b');
    assert.equal(target.python, '/opt/other/bin/python');
    assert.deepEqual(target.env, { AF_CANN_HOME: '/opt/other' });
    assert.equal(target.resource_id, undefined);
    assert.equal(target.environment_fingerprint, undefined);
    console.log('Assessment: evidence, explicit freeze, main-chat revision and execution target handoff passed');

    await press('关闭管理面板');
    await evaluate('document.querySelector(".workspace-button").click()');
    await until(() => press('经验记忆'), 'Knowledge panel unavailable');
    await until(() => press('外部资料来源'), 'Sources tab unavailable');
    await until(() => contains('检索昇腾资料'), 'Official source query unavailable');
    await evaluate(`(() => {
      const set = (text, val) => {
        const label = [...document.querySelectorAll('label')].find(item => item.textContent.trim() === text);
        const field = label.querySelector('input');
        field.value = val;
        field.dispatchEvent(new Event('input', { bubbles: true }));
      };
      set('Ascend C API 或主题', 'GetBlockIdx'); set('CANN 查询版本', '7.9.1');
    })()`);
    await until(() => press('检索'), 'Could not submit official source search');
    await until(() => press('GetBlockIdx'), 'Could not open official source snapshot');
    await until(() => contains('Original official fixture.'), 'Original source excerpt was not displayed');
    await until(() => press('查看已保存的原文'), 'Could not open saved sources');
    await until(() => press('GetBlockIdx'), 'Previously retained source disappeared');
    await until(() => contains('Original official fixture.'), 'Cached original source could not be read');
    assert.equal(seen('POST', '/api/knowledge/official/search').length, 1);
    console.log('Official sources: empty-workspace search and subsequent offline reread passed');

    await press('关闭管理面板');
    await until(() => press('＋ 添加材料'), 'Intake form unavailable');
    await until(() => select(projectId), 'Fixture project not available to intake');
    await until(() => evaluate(`(() => {
      const panel = document.querySelector('dialog[open][aria-labelledby="intake-title"]');
      const goal = [...(panel?.querySelectorAll('label') ?? [])]
        .find(label => label.textContent.trim().startsWith('研究目标'))?.querySelector('textarea');
      if (!goal) return false;
      goal.value = 'Fixture verification-only request';
      goal.dispatchEvent(new Event('input', { bubbles: true }));
      const criteria = [...panel.querySelectorAll('summary')].find(summary => summary.textContent.trim() === '验收条款');
      criteria.click();
      [...criteria.parentElement.querySelectorAll('label')].find(label => label.textContent.trim() === '${verificationLabel}').querySelector('input').click();
      return true;
    })()`), 'Intake did not load the project contract');
    await until(() => press('授权并创建'), 'Could not submit verification-only intake');
    const creation = await until(() => seen('POST', '/api/tickets').find(request => request.body?.goal === 'Fixture verification-only request'),
      'Verification-only intake did not submit the ticket');
    assert.deepEqual(creation.body.options.criteria, { verified: { op: 'verified' } });
    assert.equal(creation.body.options.continue_research, false);
    assert.equal(creation.body.options.budget_grant.max_seconds, undefined);
    assert.equal(creation.body.options.budget_grant.max_cycles, undefined);
    assert.equal(creation.body.options.budget_grant.max_evals, undefined);
    assert.equal(creation.body.options.budget_grant.max_physical_runs, undefined);
    assert.equal(creation.body.options.budget_grant.max_repairs_per_cycle, undefined);
    await until(() => contains('工单已创建：'), 'Verification-only intake did not finish');
    await evaluate(`(() => {
      const panel = document.querySelector('dialog[open][aria-labelledby="intake-title"]');
      for (const [label, value] of [['研究目标', 'Fixture timed request'], ['研发时长（小时，可选）', '40']]) {
        const input = [...panel.querySelectorAll('label')].find(item => item.textContent.trim().startsWith(label)).querySelector('input,textarea');
        input.value = value;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
    })()`);
    await until(() => contains('填写的时长超过主对话自动预授权的 36 小时。'), 'Explicit authorization did not show the preapproval limit');
    await until(() => press('授权并创建'), 'Could not submit timed intake');
    const timedCreation = await until(() => seen('POST', '/api/tickets').find(request => request.body?.goal === 'Fixture timed request'),
      'Timed intake did not submit the ticket');
    assert.deepEqual(timedCreation.body.options.budget_grant, { max_seconds: 144000 });
    await until(() => contains('工单已创建：'), 'Timed intake did not finish');
    await evaluate(`(() => {
      const panel = document.querySelector('dialog[open][aria-labelledby="intake-title"]');
      const labels = [...panel.querySelectorAll('label')];
      for (const [label, value] of [['研究目标', 'Fixture continuous request'], ['研发时长（小时，可选）', '']]) {
        const input = labels.find(item => item.textContent.trim().startsWith(label)).querySelector('input,textarea');
        input.value = value;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
      labels.find(item => item.textContent.trim() === '持续优化，直到叫停').querySelector('input').click();
    })()`);
    await until(() => contains('留空沿用工作区的时长上限 36 小时。'), 'Continuous intake did not preview inherited hours');
    await until(() => press('授权并创建'), 'Could not submit continuous intake');
    const continuousCreation = await until(() => seen('POST', '/api/tickets').find(request => request.body?.goal === 'Fixture continuous request'),
      'Continuous intake did not submit the ticket');
    assert.equal(continuousCreation.body.options.continue_research, true);
    assert.deepEqual(continuousCreation.body.options.budget_grant, {});

    if (handoffProjectId) {
      await until(() => contains('工单已创建：'), 'Continuous intake did not finish');
      await until(() => press('关闭工程面板'), 'Could not close the intake form');
      await until(() => press('＋ 添加材料'), 'Could not select the handoff project');
      await until(() => select(handoffProjectId), 'Handoff project unavailable');
      await until(() => press('绑定到当前对话'), 'Handoff project could not be bound');
      const submit = async value => {
        await until(() => fill(value), 'No composer for ' + value);
        await until(() => press('发送'), 'Could not send ' + value);
      };
      const readHandoff = value => evaluate(`(() => {
        const source = [...document.querySelectorAll('article.message.user')]
          .find(row => row.querySelector('p')?.textContent === ${JSON.stringify(value)});
        const card = source?.nextElementSibling;
        return card?.dataset.handoffTicket ? { id: card.dataset.handoffTicket, text: card.innerText, messageId: card.dataset.messageId,
          receipt: card.querySelector('p').innerText,
          duplicate: document.querySelectorAll('[data-handoff-ticket="' + card.dataset.handoffTicket + '"]').length,
          extraAnswer: card.nextElementSibling?.classList.contains('assistant') ?? false } : false;
      })()`);
      const handoffMessage = 'Fixture delegate background verification';
      await submit(handoffMessage);
      const pending = await until(async () => {
        const card = await readHandoff(handoffMessage);
        return card && card.text.includes('等待存储空间') && card;
      }, 'Background wait did not appear beside the original message');
      assert.equal(pending.receipt, '已交给后台研发。');
      assert.equal(seen('POST', '/api/chat/messages').find(row => row.body.message === handoffMessage).body.project_id, handoffProjectId);
      assert.equal(pending.duplicate, 1);
      assert(!pending.extraAnswer);
      await until(() => evaluate('!document.querySelector(".dock > .web-turn")'), 'Main chat did not finish at handoff');
      const path = '/api/tickets/' + pending.id;
      assert.equal(seen('GET', path).length, 0, 'Visible handoff fetched per-ticket details');

      await submit('Fixture keep the verified result after storage is available');
      const completed = await until(async () => {
        const card = await readHandoff(handoffMessage);
        return card && card.text.includes('下载交付') && card;
      }, 'Background delivery did not refresh the handoff', 15000);
      assert.match(completed.text, /已交付[\s\S]*当前验收 · 已达标/);
      assert.equal(completed.id, pending.id);
      assert.equal(completed.messageId, pending.messageId);
      assert.equal(seen('GET', path).length, 0, 'Delivery refresh fetched per-ticket details');

      const sessionRequests = seen('GET', '/api/session').length;
      await send('Page.reload');
      await until(() => seen('GET', '/api/session').length > sessionRequests, 'Handoff reload did not reconnect');
      const restored = await until(() => readHandoff(handoffMessage), 'Reload did not restore the original handoff');
      assert.equal(restored.id, pending.id);
      assert.equal(restored.messageId, pending.messageId);
      assert.equal(restored.duplicate, 1);
      await until(async () => (await readHandoff(handoffMessage))?.text.includes('当前验收 · 已达标'), 'Reload did not restore assessment');

      const receiptSelector = '[data-handoff-ticket="' + pending.id + '"]';
      const existingFiles = new Set(await readdir(profile));
      await until(() => decideCard(receiptSelector, '下载交付'), 'Verified handoff download unavailable');
      await until(() => requests.some(request => request.method === 'GET' && request.path.startsWith(path + '/deliveries/')),
        'Handoff did not request the exact frozen archive');
      await until(async () => (await readdir(profile)).some(name => name.endsWith('.zip') && !existingFiles.has(name)),
        'Verified handoff archive did not reach the browser download directory');
      assert.equal(seen('GET', path).length, 0, 'Download fetched per-ticket details');

      await until(() => press('＋ 添加材料'), 'Could not bind the reopened conversation');
      await until(() => select(handoffProjectId), 'Could not reselect the handoff project');
      await until(() => press('绑定到当前对话'), 'Could not restore the handoff project binding');
      const manualMessage = 'Fixture delegate beyond the preapproval';
      await submit(manualMessage);
      const handoffApproval = await until(() => evaluate(`(() => {
        const card = [...document.querySelectorAll('[aria-label="审批：创建工单"]')]
          .find(item => item.textContent.includes('Fixture one-time approval beyond 36 hours'));
        const wrapper = card?.closest('[id^="approval-"]');
        const digest = card?.querySelector('.approval-digest code')?.textContent;
        return wrapper && digest && { wrapperId: wrapper.id, digest };
      })()`), 'Explicitly larger mandate did not require approval');
      assert.match(handoffApproval.digest, /^[0-9a-f]{64}$/);
      assert.equal(await readHandoff(manualMessage), false);
      await until(() => press('移除工程绑定'), 'Could not unbind the selected project');
      await submit('Fixture ask a separate question before approving');
      await until(() => contains('Fixture ask a separate question before approving'), 'The intervening user message was not saved');
      assert.equal(seen('POST', '/api/chat/messages').at(-1).body.project_id, null);
      await until(() => decideCard('#' + handoffApproval.wrapperId, '批准并继续'), 'Could not approve the handoff');
      const approvalPath = '/api/approvals/' + handoffApproval.wrapperId.slice('approval-'.length) + '/approve';
      const decision = await until(() => seen('POST', approvalPath)[0], 'Handoff approval did not reach the workspace');
      assert.deepEqual(decision.body, { expected_digest: handoffApproval.digest, continue_turn: true });
      const manual = await until(() => readHandoff(manualMessage), 'Delayed approval did not attach to the original message');
      assert.notEqual(manual.id, pending.id);
      assert.equal(manual.receipt, '已交给后台研发。');
      assert.equal(manual.duplicate, 1);

      await evaluate(`document.querySelector(${JSON.stringify(receiptSelector + ' a')}).click()`);
      await until(() => seen('GET', path).length > 0, 'Opening details did not load the handoff ticket');
      await until(() => evaluate(`document.querySelector('#task-detail-heading h2')?.textContent === ${JSON.stringify(handoffMessage)}`),
        'Handoff link did not open the corresponding ticket');
      console.log('Background handoff: single receipt, waiting, follow-up, reload, verified ZIP and delayed approval passed');
    }
  }
}
