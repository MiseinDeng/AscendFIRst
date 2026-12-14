import MarkdownIt, { type Token } from 'markdown-it';
import temml from 'temml';
import { h, type VNodeChild } from 'vue';
import ReplyCode from './ReplyCode.vue';

const markdown = new MarkdownIt({ html: false, linkify: true, maxNesting: 32 });
markdown.linkify.set({ fuzzyLink: false, fuzzyEmail: false });

// Recognize TeX before Markdown consumes backslash escapes. Code spans and
// fenced blocks are handled by the parser and never reach this rule.
const pairs = new Map([['$$', '$$'], ['$', '$'], ['\\[', '\\]'], ['\\(', '\\)']]);
markdown.inline.ruler.before('escape', 'formula', (state, silent) => {
  const { src, pos, posMax } = state;
  if (src[pos] !== '$' && src[pos] !== '\\') return false;
  const pair = src.slice(pos, pos + 2);
  const open = pairs.has(pair) ? pair : src[pos];
  const close = pairs.get(open);
  if (!close) return false;
  const start = pos + open.length;
  if (open === '$' && /\s/.test(src[start])) return false;
  const limit = Math.min(posMax, start + 4096);
  for (let end = start; end < limit; end++) {
    if (open === '$' && src[end] === '\n') return false;
    if (!src.startsWith(close, end)) {
      if (src[end] === '\\') end++;
      continue;
    }
    if (end === start || end + close.length > posMax) return false;
    if (open === '$' && (/\s/.test(src[end - 1]) || /\d/.test(src[end + 1]))) return false;
    if (!silent) {
      const token = state.push('formula', '', 0);
      token.markup = open;
      token.content = src.slice(start, end);
    }
    state.pos = end + close.length;
    return true;
  }
  return false;
});

function formula({ content, markup }: Token): VNodeChild {
  const displayMode = markup === '$$' || markup === '\\[';
  const raw = markup + content + pairs.get(markup);
  try {
    const holder = document.createElement('span');
    temml.render(content, holder, {
      displayMode, trust: false, strict: true, throwOnError: true,
      maxExpand: 300, maxSize: [10, 10], wrap: 'none',
    });
    const math = holder.querySelector('math');
    if (!math || math.querySelector('merror')) return raw;
    // Only native MathML crosses into the document. In particular, take no
    // links, styles, arbitrary attributes or surrounding markup from TeX.
    return h('span', { class: displayMode ? 'web-equation' : 'web-inline-math' }, [mathNode(math)]);
  } catch {
    return raw;
  }
}

const mathAttrs = new Set([
  'display', 'displaystyle', 'mathvariant', 'accent', 'accentunder', 'stretchy', 'fence',
  'separator', 'symmetric', 'largeop', 'movablelimits', 'linethickness', 'columnalign',
  'rowalign', 'scriptlevel', 'lspace', 'rspace', 'minsize', 'maxsize', 'width', 'height', 'depth',
]);
function mathNode(node: Node): VNodeChild {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent;
  if (!(node instanceof Element) || node.namespaceURI !== 'http://www.w3.org/1998/Math/MathML'
    || !/^m[a-z]+$/.test(node.localName)) throw new Error('Invalid formula');
  const attrs: Record<string, string> = {};
  for (const attr of node.attributes) if (mathAttrs.has(attr.name)) attrs[attr.name] = attr.value;
  return h(node.localName, attrs, Array.from(node.childNodes, mathNode));
}

function link(href: string, children: VNodeChild[]): VNodeChild {
  if (!/^https?:\/\//i.test(href)) return children;
  try {
    const target = new URL(href);
    if (target.username || target.password) return children;
    return h('a', {
      href: target.href, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
    }, children);
  } catch {
    return children;
  }
}

const elements = new Set([
  'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'em', 's', 'blockquote',
  'ul', 'ol', 'li', 'thead', 'tbody', 'tr', 'th', 'td',
]);

function wrap(token: Token, children: VNodeChild[]): VNodeChild {
  if (token.hidden) return children;
  const tag = token.tag;
  if (tag === 'a') return link(String(token.attrGet('href') ?? ''), children);
  if (tag === 'table') {
    return h('div', { class: 'web-table', tabindex: 0, role: 'region', 'aria-label': '表格' }, [
      h('table', children),
    ]);
  }
  if (!elements.has(tag)) return children;
  const attrs: Record<string, string> = {};
  if (tag === 'ol' && token.attrGet('start') != null) attrs.start = String(token.attrGet('start'));
  if (tag === 'th') attrs.scope = 'col';
  if (tag === 'th' || tag === 'td') {
    const align = /^text-align:(right|center)$/.exec(String(token.attrGet('style') ?? ''));
    if (align) attrs.class = 'web-cell-' + align[1];
  }
  return h(tag, attrs, children);
}

function leaf(token: Token): VNodeChild {
  switch (token.type) {
    case 'inline': return nodes(token.children || []);
    case 'softbreak':
    case 'hardbreak': return h('br');
    case 'hr': return h('hr');
    case 'code_inline': return h('code', token.content);
    case 'code_block':
    case 'fence': return h(ReplyCode, {
      language: token.info.trim().split(/\s+/)[0].slice(0, 48),
      source: token.content.replace(/\n$/, ''),
    });
    case 'formula': return formula(token);
    case 'image': return token.content || '图片';
    default: return token.content;
  }
}

function nodes(tokens: Token[]): VNodeChild[] {
  const stack: { token: Token; parent: VNodeChild[] }[] = [];
  let children: VNodeChild[] = [];
  for (const token of tokens) {
    if (token.nesting === 1) {
      stack.push({ token, parent: children });
      children = [];
    } else if (token.nesting === -1) {
      const entry = stack.pop()!;
      entry.parent.push(wrap(entry.token, children));
      children = entry.parent;
    } else children.push(leaf(token));
  }
  return children;
}

export function renderReply(text: string): VNodeChild[] {
  try {
    if (text.length <= 250_000) return nodes(markdown.parse(text, {}));
  } catch {
    // A malformed reply must not prevent the rest of the conversation loading.
  }
  return [h('div', { class: 'web-plain' }, text)];
}
