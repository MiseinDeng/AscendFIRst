// Run through the Python Web integration test with --browser web.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, realpath, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { verifyWebWorkbench } from './stage5_web.mjs';

const [origin, ticketId, deliveryId, digest, approvalId, approvalDigest,
  assessmentTicketId, inlineApprovalId, handoffProjectId] = process.argv.slice(2);

const observedProtocol = {
  warmups: 32, samples: 31, warmup_scope: 'each clock separately per input',
  clocks: { wrapper: 'entry to synchronized return' }, aggregation: 'median per case, sum of case medians',
  cache: { eviction: 'requested_unconfirmed' }, other_boundary: { source: 'device event receipt' },
};
function addAssessmentEvidence(assessment, protocol) {
  if (!assessment?.criteria.some(row => row.op === 'improve_percent')) return;
  const legacyRow = { id: 'fixture-legacy-latency', metric: '旧版时延', op: 'improve_percent', state: 'unmet',
    value: 10, unit: '%', metric_unit: 'us', actual: 0, baseline: 94 };
  assessment.criteria.push(legacyRow, { ...legacyRow, id: 'fixture-paired-latency', metric: '配对时延', actual: 2.8,
    paired_improvements: [-4.2, 9.8], mixed_directions: true });
  assessment.measured_protocol = protocol;
}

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
      } else if (assessmentTicketId && request.method === 'GET' && responseStatusCode === 200
          && new URL(request.url).pathname === '/api/tickets/' + assessmentTicketId) {
        command = rewriteJson(requestId, snapshot => addAssessmentEvidence(snapshot.assessment, observedProtocol));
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
  await send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
    if (location.origin !== ${JSON.stringify(new URL(origin).origin)}) return;
    localStorage.setItem('ascendfirst.shell.appearance', JSON.stringify({ version: 1, preferred_shell: 'eve' }));
  })()` });
  await send('Fetch.enable', { patterns: [
    { urlPattern: origin + '/api/events*', requestStage: 'Request' },
    { urlPattern: origin + '/api/chat/messages', requestStage: 'Response' },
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
  const contains = text => evaluate('document.body.innerText.includes(' + JSON.stringify(text) + ')');
  const fill = message => evaluate(
    '(() => { const field = document.querySelector(".web-shell textarea[aria-label=消息]");' +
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

  assert.equal(await evaluate("JSON.parse(localStorage.getItem('ascendfirst.shell.appearance')).preferred_shell"), 'eve');
  await verifyWebWorkbench({ evaluate, press, contains, fill, seen, requests, until, send, profile,
    ticketId, deliveryId, digest, approvalId, approvalDigest, assessmentTicketId, inlineApprovalId, handoffProjectId,
    observedProtocol });
  assert.equal(await evaluate('Boolean(document.querySelector(".web-shell"))'), true);
  assert.equal(await evaluate('location.pathname'), '/');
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
