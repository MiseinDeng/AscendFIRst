import { h, type VNodeChild } from 'vue';
import { createLowlight } from 'lowlight';
import bash from 'highlight.js/lib/languages/bash';
import cpp from 'highlight.js/lib/languages/cpp';
import diff from 'highlight.js/lib/languages/diff';
import javascript from 'highlight.js/lib/languages/javascript';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import typescript from 'highlight.js/lib/languages/typescript';

const syntax = createLowlight({ bash, cpp, diff, javascript, json, python, typescript });
syntax.registerAlias({ cpp: ['ascendc', 'asc', 'c', 'h'], bash: ['shell', 'zsh'] });
type Fragment = ReturnType<typeof syntax.highlight>['children'][number];

function fragment(node: Fragment): VNodeChild {
  if (node.type === 'text') return node.value;
  if (node.type !== 'element' || node.tagName !== 'span') throw new Error('Invalid code span');
  return h('span', { class: node.properties.className }, node.children.map(fragment));
}

export function highlight(language: string, source: string): VNodeChild {
  const name = language.toLowerCase();
  if (!name || source.length > 32_000 || !syntax.registered(name)) return source;
  try {
    return syntax.highlight(name, source).children.map(fragment);
  } catch {
    return source;
  }
}
