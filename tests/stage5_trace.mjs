import assert from 'node:assert/strict';
import { mkdir, readdir, readFile } from 'node:fs/promises';
import { join } from 'node:path';

// Measure the browser's next frame, not just the completion of a network
// request. The controlled fixture has a paced part and a burst in one turn.
function sampleFrames() {
  const times = [], labels = [], chunks = [], stalls = [];
  let previous = 0, label = '', length = 0, handle;
  const observer = new PerformanceObserver(entries => {
    for (const entry of entries.getEntries()) stalls.push(entry.duration);
  });
  observer.observe({ type: 'longtask' });
  const frame = stamp => {
    if (previous) times.push(stamp - previous);
    previous = stamp;
    const current = [...document.querySelectorAll('.trace-group > summary[data-live]')].at(-1)?.innerText.trim();
    if (current !== label && current) labels.push([current, performance.timeOrigin + performance.now()]);
    label = current;
    const next = document.querySelector('article.web-streaming')?.textContent.length;
    if (next && next > length) {
      chunks.push(performance.now());
      length = next;
    }
    handle = requestAnimationFrame(frame);
  };
  handle = requestAnimationFrame(frame);
  window.finishTraceSample = () => {
    cancelAnimationFrame(handle);
    observer.disconnect();
    delete window.finishTraceSample;
    return { times, labels, chunks, stalls };
  };
}

function percentile(data, fraction) {
  return Math.round([...data].sort((a, b) => a - b)[Math.ceil(data.length * fraction) - 1] * 10) / 10;
}

export async function verifyWebTrace({ evaluate, press, fill, seen, until, read, click, send, profile }) {
  const goal = 'Fixture exercise the Web operation transcript';
  const release = id => evaluate("fetch('/api/chat/messages', {headers:{'X-AscendFIRst-Test-Release':" +
    JSON.stringify(id) + "}}).then(r=>r.json())");
  const traceCalls = () => seen('GET', '/api/chat/trace').length;
  const initial = traceCalls();
  const slowdown = Number(process.env.ASCENDFIRST_TRACE_CPU ?? 1);
  assert.ok(Number.isFinite(slowdown) && slowdown >= 1 && slowdown <= 8);
  if (slowdown > 1) await send('Emulation.setCPUThrottlingRate', { rate: slowdown });
  await send('Emulation.setDeviceMetricsOverride', { width: 1366, height: 768, deviceScaleFactor: 1, mobile: false });
  await evaluate('(' + sampleFrames.toString() + ')()');
  await until(() => fill(goal), 'Cannot type before the long operation run');
  await until(() => press('发送'), 'Cannot submit the long operation run');
  const turn = await until(() => read('.web-thread', el => {
    const group = [...el.querySelectorAll('.trace-group')].at(-1);
    return group?.querySelector('summary[data-live]')?.innerText.includes('正在查看工程') && group.dataset.turnId;
  }), 'Long operation turn did not start');
  const group = '.trace-group[data-turn-id="' + turn + '"]';
  const summary = group + ' > summary';
  const size = () => read(group, el => el?.querySelectorAll('[data-operation]').length);
  const firstClick = await evaluate('performance.now()');
  assert.ok(await click(summary));
  await until(() => read(group, el => el?.open), 'Live history did not open');
  const update = await evaluate('performance.now()') - firstClick;
  assert.equal(traceCalls(), initial, 'No history should load until there is a saved step');
  await release('trace-start');
  await until(async () => await size() >= 8, 'Tool results did not grow in the open group');
  const keyboard = await read('.web-entry textarea', field => field.getBoundingClientRect().top);
  assert.ok(await fill('输入草稿应该保持不动。'));
  await until(async () => await size() >= 70, 'Open operation group lost a burst of steps');
  assert.equal(await read(group, el => el.open), true, 'Live results closed the group early');
  assert.equal(await read('.web-entry textarea', field => field.value), '输入草稿应该保持不动。');
  assert.ok(Math.abs(await read('.web-entry textarea', field => field.getBoundingClientRect().top) - keyboard) <= 2);
  await fill('');
  await release('trace-end');
  await until(() => read('article.web-streaming', el => el?.innerText.includes('核对完成。')), 'No incremental reply');
  await until(() => read(group, el => el && !el.open), 'The reply did not close its live activity');
  await until(() => read('.web-thread', el => !el.querySelector('article.web-streaming') &&
    [...el.querySelectorAll('article[data-message-id] .web-reply')].some(reply =>
      reply.textContent.split('用于检查滚动位置').length === 97)), 'Long operation turn did not settle');
  const { times, labels, chunks, stalls } = await evaluate('window.finishTraceSample()');
  const starts = await release('trace-times');
  assert.equal(starts.length, 72);
  const latencies = starts.slice(1, 27).flatMap(([key, start], index) => {
    const expected = key === 'projects' ? '正在查看工程' : '正在查看工单列表';
    const shown = labels.find(([title, time]) => title === expected && time >= start - 3 && time < starts[index + 2][1] - 3);
    return shown ? [Math.max(0, shown[1] - start)] : [];
  });
  console.log('Trace frames ' + JSON.stringify({ slowdown, sampled: times.length, p95_ms: percentile(times, .95),
    gaps_over_34_ms: times.filter(t => t > 34).length,
    max_ms: percentile(times, 1), long_tasks_ms: stalls, paced_updates: latencies.length, paced_total: 26,
    action_p50_ms: percentile(latencies, .5), action_p95_ms: percentile(latencies, .95), chunks: chunks.length,
    stream_gap_p95_ms: percentile(chunks.slice(1).map((t, i) => t - chunks[i]), .95),
    initial_click_ms: Math.round(update), detail_requests: traceCalls() - initial }));
  assert.ok(latencies.length > 8 && chunks.length > 8, 'The main thread missed most live updates');
  assert.doesNotMatch(await read(summary, s => s.innerText), /次|项操作|失败|未成功/);
  const current = traceCalls();
  const sessions = seen('GET', '/api/session').length;
  await send('Page.reload', { ignoreCache: true });
  await until(() => seen('GET', '/api/session').length > sessions, 'The page did not start a new session request');
  await until(() => read(group, el => el && !el.open), 'Reload did not restore the collapsed operation group');
  assert.equal(traceCalls(), current, 'Reopening the application eagerly fetched old activity');
  const openAt = await evaluate('performance.now()');
  assert.ok(await click(summary));
  await until(async () => await size() === 48, 'Did not get one bounded page of saved operations');
  const elapsed = await evaluate('performance.now()') - openAt;
  assert.equal(traceCalls(), current + 1);
  assert.ok(await read(group, el => el.querySelector('.web-activity-body').clientHeight >
    document.querySelector('.web-feed').clientHeight), 'Expanded operation list is trapped in a small inner scroll area');
  assert.ok(await click(group + ' button', '更早的操作'));
  await until(async () => await size() === 72, 'The preceding page did not join the latest 48 rows');
  const ids = await read(group, el => [...el.querySelectorAll('[data-operation]')].map(x => Number(x.dataset.operation)));
  assert.deepEqual(ids, [...new Set(ids)].sort((a, b) => a - b));
  assert.equal(traceCalls(), current + 2);
  assert.ok(await click(summary));
  await until(async () => await size() === 0, 'Collapsed details remained mounted');
  console.log('Trace history: 72 ordered steps across reload, 48 + 24 on demand, open <= ' + Math.round(elapsed) + ' ms');

  const downloads = join(profile, 'direct-file-test');
  await mkdir(downloads);
  await send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloads });
  const tickets = seen('POST', '/api/tickets').length;
  assert.ok(await fill('Fixture save a directly downloadable file'));
  assert.ok(await press('发送'));
  const file = '.chat-file-change:has(button[aria-label="下载 sample.py"])';
  await until(() => read('.web-thread', el => el.innerText.includes('已保存演示脚本。')), 'No direct file result');
  await until(() => read(file, el => el?.querySelector('strong')?.innerText === 'sample.py'), 'Missing file summary');
  assert.equal(await read(file, el => el.querySelector('.source-diff')), null);
  assert.ok(await click(file + ' .file-summary'));
  await until(() => read(file, el => el.querySelector('.source-diff')?.innerText.includes('print(2)')), 'No final diff');
  assert.doesNotMatch(await read(file, el => el.innerText), /print\(1\)/);
  assert.ok(await click(file + ' .file-download'));
  await until(async () => (await readdir(downloads)).includes('sample.py'), 'File was not saved by the browser');
  assert.equal(await readFile(join(downloads, 'sample.py'), 'utf8'), 'print(2)\n');
  assert.equal(seen('POST', '/api/tickets').length, tickets);
  if (slowdown > 1) await send('Emulation.setCPUThrottlingRate', { rate: 1 });
  console.log('Trace edits: second save verified through the diff and exact browser download');
}
