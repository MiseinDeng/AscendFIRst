// Executes the frontend validators against a frozen ZIP from WorkspaceServer.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { registerHooks } from 'node:module';

const [origin, ticket, delivery, digest, token] = process.argv.slice(2);
registerHooks({
  resolve(specifier, context, next) {
    return next(specifier === '../../api/ids' ? specifier + '.ts' : specifier, context);
  },
});
const { isWorkspaceId } = await import('../frontend/src/api/ids.ts');
const { fetchVerifiedDelivery, fetchVerifiedRunSource, isDeliveryReference, ticketDeliveryReference } =
  await import('../frontend/src/features/evidence/download.ts');

assert(isWorkspaceId(ticket));
assert(isWorkspaceId(delivery));
for (const invalid of ['T-1234567890abcdef', 'J-1234567890abcdef', ticket + 'a', ticket + '\n', 'F'.repeat(32), null]) {
  assert.equal(isWorkspaceId(invalid), false);
}
const reference = ticketDeliveryReference(ticket, delivery, digest);
assert.equal(reference.href, '/api/tickets/' + ticket + '/deliveries/' + delivery);
assert.equal(isDeliveryReference({ ...reference, href: reference.href + '?different' }), false);
const connection = { origin, token };
const { blob } = await fetchVerifiedDelivery(connection, reference);
const bytes = new Uint8Array(await blob.arrayBuffer());
assert.equal(createHash('sha256').update(bytes).digest('hex'), digest);
assert.equal((await fetchVerifiedDelivery(connection, ticketDeliveryReference(ticket, null, digest))).blob.size, blob.size);
const realFetch = globalThis.fetch;
try {
  globalThis.fetch = async () => new Response(bytes, { headers: { ETag: '"' + '0'.repeat(64) + '"' } });
  await assert.rejects(fetchVerifiedDelivery(connection, reference), /服务器的交付指纹/);
  globalThis.fetch = async () => new Response(new Uint8Array([...bytes, 0]), { headers: { ETag: '"' + digest + '"' } });
  await assert.rejects(fetchVerifiedDelivery(connection, reference), /SHA-256/);
} finally {
  globalThis.fetch = realFetch;
}
console.log('E02/E07: executed the Vue UUID and ZIP validators against real responses, incorrect ETag, and modified bytes');

const run = 'a'.repeat(32);
const sourceHeaders = { ETag: '"' + digest + '"', 'Content-Type': 'application/zip' };
const sourcePath = origin + '/api/tickets/' + ticket + '/runs/' + run + '/source.zip';
try {
  globalThis.fetch = async (url, options) => {
    assert.equal(url, sourcePath);
    assert.equal(options.headers['X-Workspace-Token'], token);
    assert.equal(options.redirect, 'error');
    return new Response(bytes, { headers: sourceHeaders });
  };
  const source = await fetchVerifiedRunSource(connection, ticket, run);
  assert.equal(source.filename, '候选源码-' + run + '.zip');
  assert.equal(source.blob.size, bytes.length);
  await assert.rejects(fetchVerifiedRunSource(connection, ticket, '../delivery'), /运行编号无效/);
  globalThis.fetch = async () => new Response(bytes, { headers: { ...sourceHeaders, ETag: 'W/"' + digest + '"' } });
  await assert.rejects(fetchVerifiedRunSource(connection, ticket, run), /未提供候选源码归档的 SHA-256/);
  globalThis.fetch = async () => new Response(new Uint8Array([...bytes, 0]), { headers: sourceHeaders });
  await assert.rejects(fetchVerifiedRunSource(connection, ticket, run), /候选源码 ZIP 的 SHA-256/);
  globalThis.fetch = async () => new Response('{}', { headers: { ...sourceHeaders, 'Content-Type': 'application/json' } });
  await assert.rejects(fetchVerifiedRunSource(connection, ticket, run), /未返回候选源码 ZIP/);
} finally {
  globalThis.fetch = realFetch;
}
console.log('Candidate source ZIP: checked exact run path, ZIP response and fingerprint independently of delivery.');
