import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import ts from 'typescript';

const requireFrontend = createRequire(import.meta.url);
const { compileScript, parse } = requireFrontend('@vue/compiler-sfc');
const { renderToString } = requireFrontend('@vue/server-renderer');
const { createSSRApp } = requireFrontend('vue');
const folder = new URL('../src/features/evidence/', import.meta.url);

function load(source, imports = {}) {
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  } });
  const exports = {};
  new Function('require', 'exports', outputText)(name => imports[name] ?? requireFrontend(name), exports);
  return exports;
}

function component(file, imports) {
  const { descriptor } = parse(readFileSync(new URL(file, folder), 'utf8'), { filename: file });
  return load(compileScript(descriptor, { id: file, inlineTemplate: true }).content, imports);
}

const format = load(readFileSync(new URL('sourceDiff.ts', folder), 'utf8'));
const { diffRows, splitRunDiff } = format;

test('run diff preserves exact paths and distinguishes hunk contents from text and binary headers', () => {
  const path = '子目录/tab\t 表  ';
  const binary = 'blob\u2028副本.bin';
  const { lines, files } = splitRunDiff([
    `--- a/${path}`, `+++ b/${path}`, '@@ -7,3 +8,3 @@ heading', ' start',
    '--- a/from-body', '+++ b/from-body', ' Binary file changed: literal.bin',
    `Binary file changed: ${binary}`,
    '--- /dev/null', '+++ b/new.py', '@@ -0,0 +1 @@', '+first', '\\ No newline at end of file',
    '--- a/old.py', '+++ /dev/null', '@@ -1 +0,0 @@', '-last', '\\ No newline at end of file', '',
  ].join('\n'));
  assert.deepEqual(files.map(({ path, kind, added, removed }) => ({ path, kind, added, removed })), [
    { path, kind: '修改', added: 1, removed: 1 },
    { path: binary, kind: '二进制变动', added: 0, removed: 0 },
    { path: 'new.py', kind: '新增', added: 1, removed: 0 },
    { path: 'old.py', kind: '删除', added: 0, removed: 1 },
  ]);
  const rows = file => diffRows(lines.slice(file.start, file.end));
  assert.deepEqual(rows(files[0]), [
    { type: 'hunk', text: '@@ -7,3 +8,3 @@ heading' },
    { type: 'context', text: 'start', prefix: ' ', left: 7, right: 8 },
    { type: 'remove', text: '-- a/from-body', prefix: '-', left: 8, right: '' },
    { type: 'add', text: '++ b/from-body', prefix: '+', left: '', right: 9 },
    { type: 'context', text: 'Binary file changed: literal.bin', prefix: ' ', left: 9, right: 10 },
  ]);
  assert.deepEqual(rows(files[1]), []);
  assert.deepEqual(rows(files[2]).slice(1), [
    { type: 'add', text: 'first', prefix: '+', left: '', right: 1 },
    { type: 'note', text: '\\ No newline at end of file' },
  ]);
  assert.deepEqual(rows(files[3]).slice(1), [
    { type: 'remove', text: 'last', prefix: '-', left: 1, right: '' },
    { type: 'note', text: '\\ No newline at end of file' },
  ]);
});

test('invalid and unmatched hunk lines remain visible without adding phantom changes', () => {
  const badHeader = '@@ -9007199254740992,0 +1 @@';
  const { lines, files } = splitRunDiff([
    '--- unknown', '+++ unknown', badHeader, '+raw',
    '--- a/short.txt', '+++ b/short.txt', '@@ -1,0 +1,2 @@', '+first',
    '--- a/next.txt', '+++ b/next.txt', '@@ -1 +1 @@', '-old', '+new', '+unexpected',
  ].join('\n'));
  assert.deepEqual(files.map(({ path, added, removed }) => [path, added, removed]), [
    ['原始差异', 0, 0], ['short.txt', 1, 0], ['next.txt', 1, 1],
  ]);
  const [raw, , next] = files;
  assert.deepEqual(diffRows(lines.slice(raw.start, raw.end)),
    ['--- unknown', '+++ unknown', badHeader, '+raw'].map(text => ({ type: 'note', text })));
  assert.deepEqual(diffRows(lines.slice(next.start, next.end)).at(-1), { type: 'note', text: '+unexpected' });
});

test('direct file diff restarts coordinates and preserves spaces and literal markup', () => {
  const rows = diffRows(['--- a/source', '+++ b/source', '@@ -2,2 +2,2 @@', '-<before>', '+<after>',
    ' \tkeep  ', '@@ -24 +25 @@', '-snow', '\\ No newline at end of file', '+雪']);
  assert.deepEqual(rows.map(row => [row.type, row.text, row.left, row.right]), [
    ['hunk', '@@ -2,2 +2,2 @@', undefined, undefined], ['remove', '<before>', 2, ''],
    ['add', '<after>', '', 2], ['context', '\tkeep  ', 3, 3], ['hunk', '@@ -24 +25 @@', undefined, undefined],
    ['remove', 'snow', 24, ''], ['note', '\\ No newline at end of file', undefined, undefined],
    ['add', '雪', '', 25],
  ]);
});

test('closed run disclosures render summaries without mounting file bodies', async () => {
  const source = component('SourceDiff.vue', { './sourceDiff': format });
  const changes = component('RunChanges.vue', { './sourceDiff': format, './SourceDiff.vue': source });
  const lines = ['--- /dev/null', '+++ b/new.py', '@@ -0,0 +1 @@', '+<example>', ''];
  const markup = await renderToString(createSSRApp(changes.default, {
    diff: [...lines.slice(0, -1), 'Binary file changed: blob.bin', ''].join('\n'),
  }));
  assert.match(markup, /<summary><code>new.py<\/code>/);
  assert.match(markup, /<summary><code>blob.bin<\/code>/);
  assert.doesNotMatch(markup, /source-diff|<details\b[^>]*\bopen\b|example/);
  const preview = await renderToString(createSSRApp(source.default, { lines, path: 'new.py' }));
  assert.match(preview, /class="source-diff" role="region"/);
  assert.match(preview, /&lt;example&gt;/);
});
