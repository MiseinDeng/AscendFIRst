import assert from 'node:assert/strict';

const prompt = 'Fixture render a long Markdown reply in Web';
const heading = 'Web Markdown reply fixture';
const normalizeLineEndings = source => source.replace(/\r\n/g, '\n');

export async function verifyReplyExperience({ evaluate, press, fill, seen, until, send }) {
  const inspectReply = (inspect, ...args) => evaluate(`(() => {
    const reply = [...document.querySelectorAll('.web-reply')].find(element =>
      [...element.querySelectorAll('h1, h2')].some(title => title.textContent.trim() === ${JSON.stringify(heading)}));
    return reply && (${inspect.toString()})(reply, ...${JSON.stringify(args)});
  })()`);

  // A failed image-safety assertion must never send the fixture URL outside the browser.
  await send('Network.setBlockedURLs', { urls: ['*://web-reply-probe.invalid/*'] });
  try {
    await until(() => fill(prompt), 'Web composer was unavailable for the long reply fixture');
    await until(() => press('发送'), 'Could not submit the long Web reply fixture');
    const posted = await until(() => seen('POST', '/api/chat/messages').find(request => request.body?.message === prompt),
      'Long reply fixture was not sent through the real main chat API');
    assert.equal(posted.body.project_id, null);
    const original = await until(() => evaluate(`fetch('/api/chat/messages').then(async response => {
      if (!response.ok) throw new Error('Cannot read persisted reply: ' + response.status);
      const { messages } = await response.json();
      return messages.find(row => row.role === 'assistant' && typeof row.content === 'string'
        && row.content.startsWith(${JSON.stringify('# ' + heading)}))?.content;
    })`), 'Long Markdown reply was not saved in the test conversation');
    const originalCode = /^```javascript\n([\s\S]*?)\n```$/m.exec(normalizeLineEndings(original))?.[1];
    assert.ok(originalCode?.includes('title="&">雪') && originalCode.includes('\n  printf') && originalCode.endsWith('\n'),
      'Code-copy fixture must contain special characters, indentation and a real trailing blank line');

    const rendered = await until(() => inspectReply(reply => ({
      headings: [...reply.querySelectorAll('h1, h2, h3, h4, h5, h6')].map(title => title.textContent.trim()),
      nested: reply.querySelector('ol ul li')?.textContent.trim(),
      header: reply.querySelector('table th')?.textContent.trim(),
      tableCell: reply.querySelector('table tbody td')?.textContent.trim(),
      inlineCode: reply.querySelector('strong code')?.textContent,
      code: reply.querySelector('.web-code pre code')?.textContent,
      keyword: reply.querySelector('.web-code code .hljs-keyword')?.textContent,
      literal: reply.textContent.includes('$5 与 $10') && reply.textContent.includes('\\unknownmacro{}'),
      math: reply.querySelectorAll('math').length,
      links: [...reply.querySelectorAll('a[href]')].map(a => ({ href: a.href, target: a.target, rel: a.rel })),
      injected: [...reply.querySelectorAll('script,img,iframe,object,embed,svg image')].map(element => element.tagName),
      handlers: [...reply.querySelectorAll('*')].flatMap(element => [...element.getAttributeNames()].filter(name => /^on/i.test(name))),
      attemptedImage: performance.getEntriesByType('resource').some(entry => entry.name.includes('web-reply-probe.invalid')),
      executed: window.__webReplyScript === 1 || window.__webReplyImage === 1,
    })), 'Web did not render the long reply as Markdown');
    assert(rendered.headings.includes('步骤与结果') && rendered.headings.includes('长回复结束标记'));
    assert.equal(rendered.nested, '嵌套说明');
    assert.equal(rendered.header, '执行范围');
    assert.equal(rendered.tableCell, '局部验证');
    assert.equal(rendered.inlineCode, 'inline_value');
    assert.equal(rendered.code, originalCode);
    assert.equal(rendered.keyword, 'const');
    assert.equal(rendered.literal, true, 'Currency and invalid TeX should stay readable');
    assert.equal(rendered.math, 2, 'Both inline and block formulas must produce MathML');
    for (const href of ['https://example.invalid/markdown-report?from=fixture#result',
      'https://example.invalid/markdown-raw', 'http://example.invalid/markdown-http']) {
      const link = rendered.links.find(item => item.href === href);
      assert.ok(link, 'Missing usable Web reply link: ' + href);
      assert.equal(link.target, '_blank');
      assert.match(link.rel, /\bnoopener\b/);
    }
    assert(rendered.links.every(link => /^https?:\/\//i.test(link.href)), 'Reply made an unsafe URL navigable');
    assert.deepEqual(rendered.injected, []);
    assert.deepEqual(rendered.handlers, []);
    assert.equal(rendered.attemptedImage || rendered.executed, false);

    // Record the browser clipboard API argument without changing the host clipboard.
    await evaluate(`(() => {
      window.__webReplyCopies = [];
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
        writeText: async text => { window.__webReplyCopies.push(text); },
      } });
    })()`);
    for (const [label, selector, expected] of [
      ['复制代码', '.web-code button', originalCode],
      ['复制回复', 'button', original],
    ]) {
      assert.equal(await inspectReply((reply, pick, name) => {
        const button = [...reply.querySelectorAll(pick)].find(item =>
          (item.getAttribute('aria-label') || item.textContent.trim() || item.title) === name && !item.disabled);
        if (!button) return false;
        button.click();
        return true;
      }, selector, label), true, `Could not use ${label}`);
      const copied = await until(() => evaluate('window.__webReplyCopies.shift()'), `${label} did not call the clipboard API`);
      assert.equal(copied, expected, `${label} should preserve the original text`);
    }

    await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: false });
    await evaluate(`(() => { document.querySelector('.web-feed').scrollTop = 0; })()`);
    const layout = await until(() => inspectReply(reply => {
      const feed = document.querySelector('.web-feed');
      const button = document.querySelector('.web-latest button');
      if (!button || !button.getClientRects().length) return false;
      const reading = feed.getBoundingClientRect();
      const control = button.getBoundingClientRect();
      return {
        narrow: innerWidth === 390,
        pageOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        feedOverflow: feed.scrollWidth - feed.clientWidth,
        replyFits: reply.getBoundingClientRect().width <= feed.clientWidth + 1,
        overlapWidth: Math.min(reading.right, control.right) - Math.max(reading.left, control.left),
        overlapHeight: Math.min(reading.bottom, control.bottom) - Math.max(reading.top, control.top),
        name: button.getAttribute('aria-label') || button.textContent.trim(),
      };
    }), 'Scrolling up a long reply did not reveal the return-to-latest button');
    assert.equal(layout.name, '回到最新');
    assert(layout.narrow && layout.pageOverflow <= 1 && layout.feedOverflow <= 1 && layout.replyFits,
      'Long reply overflowed the narrow viewport or conversation');
    assert(layout.overlapWidth <= 1 || layout.overlapHeight <= 1,
      'Return-to-latest must not overlap the conversation reading area');
    assert.equal(await evaluate(`(() => {
      const button = document.querySelector('.web-latest button');
      if (!button) return false;
      button.click();
      return true;
    })()`), true);
    await until(() => evaluate(`(() => {
      const feed = document.querySelector('.web-feed');
      return feed.scrollHeight - feed.clientHeight - feed.scrollTop <= 4 && !document.querySelector('.web-latest button');
    })()`), 'Return-to-latest did not take the reader to the end of the long reply');
  } finally {
    await evaluate('delete navigator.clipboard; delete window.__webReplyCopies;');
    await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
    await send('Network.setBlockedURLs', { urls: [] });
  }
  console.log('Web Markdown: real chat reply, structured content, safe links and math, exact copy, and unobstructed narrow scrolling passed');
}
