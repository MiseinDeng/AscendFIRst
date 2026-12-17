import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import ts from 'typescript';

const require = createRequire(import.meta.url);
const source = readFileSync(new URL('../src/features/chat/highlight.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true,
} });
const exports = {};
new Function('require', 'exports', outputText)(require, exports);
const { highlight } = exports;

function textOf(nodes, classes) {
  return nodes.map(node => {
    if (typeof node === 'string') return node;
    assert.equal(node.type, 'span');
    assert.deepEqual(Object.keys(node.props), ['class']);
    for (const name of node.props.class.split(' ')) classes.add(name);
    return textOf(node.children, classes);
  }).join('');
}

test('reply code highlights explicitly labelled terminal and configuration snippets', () => {
  for (const [languages, source, expected] of [
    [['PowerShell', 'ps1'], '$env:PATH = "<local>&雪"\nWrite-Output $env:PATH\n', 'hljs-variable'],
    [['cmake'], 'cmake_minimum_required(VERSION 3.20)', 'hljs-keyword'],
    [['ini', 'toml'], '[project]\nname = "AscendFIRst"', 'hljs-attr'],
    [['yaml', 'yml'], 'services:\n  agent: true', 'hljs-literal'],
  ]) {
    for (const language of languages) {
      const classes = new Set();
      assert.equal(textOf(highlight(language, source), classes), source, language);
      assert.ok(classes.has(expected), `${language}: ${expected}`);
    }
  }
});

test('reply code keeps plain and oversized fences as plain text', () => {
  const source = '<script>雪 & test</script>';
  assert.equal(highlight('', source), source);
  assert.equal(highlight('unknown-language', source), source);
  const oversized = '$env:PATH\n'.repeat(3_300);
  assert.equal(highlight('powershell', oversized), oversized);
});
