import MarkdownIt, { type Token } from 'markdown-it';
import temml from 'temml';
import { h, type VNodeChild } from 'vue';
import type { Connection } from '../../api/workspace';
import ReplyCode from './ReplyCode.vue';
import ReplyDeliveryLink from './ReplyDeliveryLink.vue';
import { isReplyDelivery, replyDeliveryLinks } from './replyDelivery';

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

type OpenFile = (href: string) => void;
type DeliveryLink = (href: string) => VNodeChild;
interface ReplyActions { openFile?: OpenFile; deliveryLink?: DeliveryLink }

function isFileReference(href: string): boolean {
  if (!href || href.length > 4096) return false;
  try {
    const target = decodeURIComponent(href).replaceAll('\\', '/');
    if (target.startsWith('//') || target.startsWith('/api/tickets/') || target.trim() !== target
      || /[\x00-\x1f\x7f@?<>|]/.test(target)) return false;
    const line = /(?:#L[1-9]\d*|:[1-9]\d*)$/i.exec(target);
    const path = (line ? target.slice(0, line.index) : target).replace(/^[a-z]:\//i, '/');
    if (path.startsWith('//') || /[:%]/.test(path)) return false;
    const filename = path.split('/').at(-1);
    if (!filename || filename.includes('#') || path.split('/').includes('..') || filename === '.') return false;
    return !!line || /\.\w{1,16}$/.test(filename) || /^(?:Makefile|Dockerfile|README|LICENSE)$/i.test(filename);
  } catch {
    return false;
  }
}

function textWithDeliveries(content: string, deliveryLink: DeliveryLink): VNodeChild {
  if (!content.includes('/api/tickets/')) return content;
  const children: VNodeChild[] = [];
  let end = 0;
  for (const match of replyDeliveryLinks(content)) {
    children.push(content.slice(end, match.index), deliveryLink(match[0]));
    end = match.index + match[0].length;
  }
  if (end === 0) return content;
  children.push(content.slice(end));
  return children;
}

function link(href: string, children: VNodeChild[], { openFile, deliveryLink }: ReplyActions): VNodeChild {
  if (!/^https?:\/\//i.test(href)) {
    if (deliveryLink && isReplyDelivery(href)) return deliveryLink(href);
    if (!openFile || !isFileReference(href)) return children;
    return h('button', {
      type: 'button', class: 'reply-file-link', 'aria-haspopup': 'dialog',
      onClick(event: MouseEvent) {
        const selection = event.detail ? window.getSelection() : null;
        if (selection?.type === 'Range' && selection.containsNode(event.currentTarget as Node, true)) return;
        openFile(href);
      },
    }, children);
  }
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

function wrap(token: Token, children: VNodeChild[], actions: ReplyActions): VNodeChild {
  if (token.hidden) return children;
  const tag = token.tag;
  if (tag === 'a') return link(String(token.attrGet('href') ?? ''), children, actions);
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

function leaf(token: Token, actions: ReplyActions, deliveryLink?: DeliveryLink): VNodeChild {
  switch (token.type) {
    case 'inline': return nodes(token.children || [], actions);
    case 'text': return deliveryLink ? textWithDeliveries(token.content, deliveryLink) : token.content;
    case 'softbreak':
    case 'hardbreak': return h('br');
    case 'hr': return h('hr');
    case 'code_inline': return deliveryLink && isReplyDelivery(token.content)
      ? deliveryLink(token.content) : h('code', token.content);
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

function nodes(tokens: Token[], actions: ReplyActions): VNodeChild[] {
  const stack: { token: Token; parent: VNodeChild[] }[] = [];
  let children: VNodeChild[] = [];
  let inLink = false;
  for (const token of tokens) {
    if (token.nesting === 1) {
      stack.push({ token, parent: children });
      children = [];
      if (token.tag === 'a') inLink = true;
    } else if (token.nesting === -1) {
      const entry = stack.pop()!;
      entry.parent.push(wrap(entry.token, children, actions));
      children = entry.parent;
      if (token.tag === 'a') inLink = false;
    } else children.push(leaf(token, actions, inLink ? undefined : actions.deliveryLink));
  }
  return children;
}

// Only adjust the unfinished last line. The original text is parsed again
// without these provisional changes when the reply becomes permanent.
function previewLastLine(tokens: Token[]) {
  let i = tokens.length - 1;
  while (i >= 0 && tokens[i].nesting === -1) --i;
  const token = tokens[i];
  if (token?.type === 'fence') {
    // A closing fence can arrive one character at a time. Do not briefly
    // paint those characters as a new line of code and then remove the line.
    const start = token.content.lastIndexOf('\n') + 1;
    const tail = token.content.slice(start).replace(/^ {0,3}/, '');
    if (tail && tail.length < token.markup.length && token.markup.startsWith(tail)) {
      token.content = token.content.slice(0, start);
    }
    return;
  }
  if (token?.type !== 'inline') return;
  const original = token.content;
  if (original.length > 4096 || /[\\$\[\]\n]|``|\*\*\*|:\/\//.test(original)) return;
  let text = original;
  if ((text.match(/`/g)?.length ?? 0) % 2)
    text = text.endsWith('`') ? text.slice(0, -1) : text + '`';
  const plain = text.replace(/`[^`]*`/g, 'x');
  if ((plain.match(/\*\*/g)?.length ?? 0) % 2) {
    const open = plain.lastIndexOf('**');
    if (open === 0 || !/[\w*]/.test(plain[open - 1])) {
      if (open + 2 === plain.length) text = text.slice(0, -2);
      else if (!/\s/.test(plain[open + 2])) text += text.endsWith('*') ? '*' : '**';
    }
  }
  if (text !== original) token.children = markdown.parseInline(text, {})[0].children;
}

export function renderReply(text: string, streaming = false, openFile?: OpenFile, connection?: Connection): VNodeChild[] {
  try {
    if (text.length <= 250_000) {
      const tokens = markdown.parse(text, {});
      if (streaming && !text.endsWith('\n')) previewLastLine(tokens);
      let index = 0;
      const deliveryLink = connection ? (href: string) => h(ReplyDeliveryLink, {
        key: `${connection.id}:${connection.origin}:${href}:${index++}`, href, connection,
      }) : undefined;
      return nodes(tokens, streaming ? {} : { openFile, deliveryLink });
    }
  } catch {
    // A malformed reply must not prevent the rest of the conversation loading.
  }
  return [h('div', { class: 'web-plain' }, text)];
}
