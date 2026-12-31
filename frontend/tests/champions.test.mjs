import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

function load(name, dependencies = {}) {
  const source = readFileSync(new URL('../src/features/evidence/' + name + '.ts', import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(key => dependencies[key], exports);
  return exports;
}

const { championVersions } = load('./ticketRuns', { './ticket': load('./ticket') });
const { fetchVerifiedChampion } = load('./download', { '../../api/ids': load('../../api/ids') });
const id = n => String(n).padStart(32, '0');

test('champion history survives skipped refreshes and keeps different promotions of the same source', () => {
  const runs = [100, 90, 80, 80, 60].map((cost, i) => ({
    id: id(i), source_hash: i % 2 ? 'same-source' : 'other', metrics: { cost },
    verified: true, was_champion: [0, 1, 3].includes(i), attempt_no: i < 3 ? 1 : 2,
  }));
  const versions = championVersions({ runs, champion_run_id: id(3) });
  assert.equal(versions.visible, true);
  assert.equal(versions.current, runs[3]);
  assert.deepEqual(versions.history.map(row => row.id), [id(1), id(0)]);
  const afterReplan = championVersions({ runs, champion_run_id: null });
  assert.equal(afterReplan.current, undefined);
  assert.deepEqual(afterReplan.history.map(row => row.id), [id(3), id(1), id(0)]);
  assert.equal(runs[0].metrics.cost, 100);
});

test('an incomplete reference opens the measurement explanation without inventing a champion', () => {
  const baseline = { id: id(1), verified: true, measurement_issues: ['Run has no observed comparison context'] };
  const ticket = { baseline_run_id: baseline.id, runs: [baseline] };
  assert.deepEqual(championVersions(ticket), { current: undefined, history: [], blocked: baseline, visible: true });
  assert.equal(championVersions({ ...ticket, runs: [{ ...baseline, measurement_issues: [] }] }).visible, false);
});

test('downloads the exact promoted run with a token and checks its archive fingerprint', async t => {
  const conn = { origin: 'http://localhost', token: 'fixture' };
  const bytes = new Uint8Array([80, 75, 3, 4]);
  const digest = createHash('sha256').update(bytes).digest('hex');
  const headers = { 'Content-Type': 'application/zip', ETag: '"' + digest + '"' };
  const fetch = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, conn.origin + '/api/tickets/' + id(1) + '/runs/' + id(2) + '/champion.zip');
    assert.equal(options.headers['X-Workspace-Token'], conn.token);
    assert.equal(options.redirect, 'error');
    return new Response(bytes, { headers });
  });
  const archive = await fetchVerifiedChampion(conn, id(1), id(2));
  assert.equal(archive.filename, '冠军版本-' + id(2) + '.zip');
  assert.equal(archive.blob.size, bytes.length);
  await assert.rejects(fetchVerifiedChampion(conn, id(1), '../delivery'), /编号无效/);
  assert.equal(fetch.mock.callCount(), 1);
  headers.ETag = '"' + '0'.repeat(64) + '"';
  await assert.rejects(fetchVerifiedChampion(conn, id(1), id(2)), /SHA-256/);
  headers['Content-Type'] = 'text/html';
  await assert.rejects(fetchVerifiedChampion(conn, id(1), id(2)), /未返回冠军版本 ZIP/);
});
